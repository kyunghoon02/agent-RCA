"""Run optional follow-up investigations against an operator-configured scope."""

from __future__ import annotations

import json
import logging
from inspect import Parameter, signature
from pathlib import Path
from typing import Any, Callable, Mapping

from .evidence import parse_time

_LOGGER = logging.getLogger(__name__)


def _ranked_service(assessment, localization, scope, services) -> str | None:
    leaders = assessment.get("leading_services")
    if (
        assessment.get("outcome") != "ASSOCIATED_HOP"
        or not isinstance(leaders, list)
        or len(leaders) != 1
        or not isinstance(leaders[0], str)
        or leaders[0] not in services
        or any(assessment.get(key) != scope[key] for key in ("cluster_id", "namespace"))
    ):
        return None
    leader = leaders[0]
    if localization is None:
        return leader
    if (
        not isinstance(localization, Mapping)
        or localization.get("method") != "sli-association"
        or localization.get("status") != "TOP_N_READY"
        or localization.get("alerting_api") != assessment["entrypoint"]
    ):
        return None
    candidates = localization.get("candidates")
    if not isinstance(candidates, list) or any(not isinstance(item, Mapping) for item in candidates):
        return None
    first = [item for item in candidates if item.get("rank") == 1]
    api = first[0].get("api") if len(first) == 1 else None
    if not isinstance(api, Mapping) or api.get("service") != leader:
        return None
    entity = first[0].get("entity")
    if entity is not None and (
        not isinstance(entity, Mapping)
        or entity.get("name") != leader
        or any(entity.get(key, value) != value for key, value in scope.items())
    ):
        return None
    return leader


def _optional_lookup(lookup, default, /, *args, **kwargs):
    try:
        return lookup(*args, **kwargs)
    except Exception:
        _LOGGER.warning("Investigation hints unavailable", exc_info=True)
        return default


def investigation_from_environment(
    environment: Mapping[str, str],
    connect: Callable,
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None:
    config_path = environment.get("ACTIVE_INVESTIGATION_CONFIG", "").strip()
    prometheus_url = environment.get("PROMETHEUS_URL", "").strip()
    if not config_path or not prometheus_url:
        return None
    model_enabled = (
        environment.get("ACTIVE_INVESTIGATION_MODEL_ENABLED", "").strip().lower()
        == "true"
    )

    def follow_up(incident: Mapping[str, Any], report: Mapping[str, Any]) -> None:
        if not report.get("sli_assessment"):
            return
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        _investigate(
            incident, report, config, prometheus_url, connect, model_enabled
        )

    return follow_up


def _investigate(
    incident: Mapping[str, Any],
    report: Mapping[str, Any],
    config: dict,
    prometheus_url: str,
    connect: Callable,
    model_enabled: bool,
    *,
    history_factory: Callable | None = None,
    probe_factory: Callable | None = None,
    investigator: Callable | None = None,
    planner_factory: Callable | None = None,
    signal_hint_factory: Callable | None = None,
) -> None:
    assessment = report.get("sli_assessment")
    if not assessment or incident["status"] != "REPORTED":
        return
    labels = incident["alert"]["labels"]
    source = incident.get("source_entity") or {}
    scope_sources = {
        "environment": (
            labels.get("environment"), source.get("environment"), assessment.get("environment"),
        ),
        "cluster_id": (
            labels.get("cluster_id"), labels.get("cluster"), source.get("cluster_id"),
            assessment.get("cluster_id"),
        ),
        "namespace": (
            labels.get("namespace"), source.get("namespace"), assessment.get("namespace"),
        ),
    }
    scope = {}
    for key, values in scope_sources.items():
        expected = config.get(key)
        if not isinstance(expected, str) or not expected.strip():
            return
        observed = tuple(value for value in values if value not in (None, ""))
        if any(value != expected for value in observed):
            return
        if not observed and config.get("single_scope") is not True:
            return
        scope[key] = expected

    entrypoint = assessment["entrypoint"]["service"]
    symptom = assessment["sli_kind"]
    services = config.get("services")
    if not isinstance(entrypoint, str) or not isinstance(services, dict):
        return
    leader = None
    if config.get("prefer_ranked_service") is True:
        leader = _ranked_service(assessment, report.get("fault_localization"), scope, services)
    service = leader if leader is not None else entrypoint
    if service not in services:
        return
    selection = dict(
        service=service, entrypoint=entrypoint,
        reason="unique_leader" if leader is not None else "entrypoint",
    )
    if symptom not in ("failure_rate", "latency"):
        return
    window = incident["window"]
    # Firing alerts have no end time. Use the persisted report timestamp as
    # their observation cutoff so retries use the same interval.
    end_at = window.get("incident_end") or report.get("generated_at")
    if not end_at:
        return
    start = parse_time(window["incident_start"], "Incident start")
    end = parse_time(end_at, "Investigation window end")
    if start >= end:
        return

    if history_factory is None:
        from .investigation_history import InvestigationHistory

        history_factory = InvestigationHistory
    history = history_factory(connect)
    incident_id = incident["incident_id"]
    if history.get(incident_id) is not None:
        return
    identity = dict(incident_id=incident_id, service=service, symptom=symptom, **scope)
    if probe_factory is None:
        from .investigation_probes import build_probes

        probe_factory = build_probes
    if signal_hint_factory is None:
        from . import investigation_probes

        signal_hint_factory = getattr(investigation_probes, "signal_hints", None)
    if investigator is None:
        from .active_investigation import investigate

        investigator = investigate
    if model_enabled and planner_factory is None:
        from .active_investigation import make_planner_from_environment

        planner_factory = make_planner_from_environment
    # Older investigators still accept the original runtime arguments.
    parameters = signature(investigator).parameters
    accepts_kwargs = any(param.kind == Parameter.VAR_KEYWORD for param in parameters.values())
    def run(target, budget=None):
        target_identity = {**identity, "service": target}
        prior_keys = _optional_lookup(history.prior_keys, [], **target_identity, before=start)
        prior_proposals = []
        if hasattr(history, "prior_proposals"):
            prior_proposals = _optional_lookup(
                history.prior_proposals, [], **target_identity, before=start
            )
        probes = probe_factory(
            config, service=target, start=start, end=end, prometheus_url=prometheus_url
        )
        hints = dict(prior_proposals=prior_proposals, signal_hints={})
        if budget is not None:
            if accepts_kwargs or "max_probes" in parameters:
                hints["max_probes"] = budget
            else:
                ordered = dict.fromkeys([key for key in prior_keys if key in probes] + sorted(probes))
                probes = {key: probes[key] for key in list(ordered)[:budget]}
        if signal_hint_factory is not None:
            hints["signal_hints"] = _optional_lookup(
                signal_hint_factory, {}, config, target, list(probes)
            )
        return investigator(
            service=target, start=start, end=end, probes=probes,
            prior_keys=prior_keys, planner=planner_factory() if model_enabled else None,
            **{key: value for key, value in hints.items() if accepts_kwargs or key in parameters},
        )

    multi_service = config.get("multi_service")
    if isinstance(multi_service, Mapping) and multi_service.get("enabled") is True:
        from .cross_service_investigation import run_cross_service, select_targets

        targets = select_targets(
            assessment, report.get("fault_localization"), scope, services, service, entrypoint
        )
        result = run_cross_service(assessment, targets, service, run)
    else:
        result = run(service)
    history.save(**identity, result={**result, "selection": selection})
