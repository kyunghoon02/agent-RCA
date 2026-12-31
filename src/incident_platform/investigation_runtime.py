"""Run optional follow-up investigations against an operator-configured scope."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from .evidence import parse_time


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
) -> None:
    assessment = report.get("sli_assessment")
    if not assessment or incident["status"] != "REPORTED":
        return
    labels = incident["alert"]["labels"]
    source = incident.get("source_entity") or {}
    scope_sources = {
        "environment": (labels.get("environment"),),
        "cluster_id": (
            labels.get("cluster_id"), labels.get("cluster"), assessment.get("cluster_id"),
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

    service = assessment["entrypoint"]["service"]
    symptom = assessment["sli_kind"]
    if not isinstance(service, str) or service not in config["services"]:
        return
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
    prior_keys = history.prior_keys(**identity, before=start)

    if probe_factory is None:
        from .investigation_probes import build_probes

        probe_factory = build_probes
    probes = probe_factory(
        config, service=service, start=start, end=end, prometheus_url=prometheus_url
    )
    if investigator is None:
        from .active_investigation import investigate

        investigator = investigate
    planner = None
    if model_enabled:
        if planner_factory is None:
            from .active_investigation import make_planner_from_environment

            planner_factory = make_planner_from_environment
        planner = planner_factory()
    result = investigator(
        service=service, start=start, end=end, probes=probes,
        prior_keys=prior_keys, planner=planner,
    )
    history.save(**identity, result=result)
