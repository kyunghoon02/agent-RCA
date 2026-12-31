"""Run optional follow-up investigations against an operator-configured scope."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from inspect import Parameter, signature
from pathlib import Path
from typing import Any, Callable, Mapping

from .evidence import parse_time
from .evidence_details import EvidenceDetails
from .investigation_policy import needs_investigation

_LOGGER = logging.getLogger(__name__)


def investigation_memory_mode(environment: Mapping[str, str]) -> str:
    mode = environment.get("ACTIVE_INVESTIGATION_MEMORY_MODE", "off").strip().lower()
    if mode not in {"off", "shadow", "guided"}:
        raise ValueError("ACTIVE_INVESTIGATION_MEMORY_MODE must be off, shadow or guided")
    return mode


def _memory_query(incident, assessment, service):
    terms = [assessment["sli_kind"], service]
    alert = incident.get("alert") or {}
    entrypoint = assessment["entrypoint"]
    if service == entrypoint["service"]:
        annotations = alert.get("annotations") or {}
        terms.extend((alert.get("name"), annotations.get("summary"), entrypoint.get("operation")))
        signals = (assessment.get("impact") or {},)
    else:
        hops = [hop for hop in assessment.get("hops", ()) if hop["service"] == service]
        terms.extend(hop.get("operation") for hop in hops)
        signals = (hop.get("signal") or {} for hop in hops)
    for signal in signals:
        terms.extend((signal.get("kind"), signal.get("status"), *signal.get("reason_codes", ())))
    return " ".join(dict.fromkeys(term[:160] for term in terms if isinstance(term, str)))[:512]


def _memory_suggestions(history, identity, start, query, probes, **search):
    lookup = getattr(history, "guided_keys", None)
    if lookup is None:
        return "unavailable", []
    response = _optional_lookup(
        lookup, None, **identity, before=start, query_text=query, available_keys=list(probes),
        **search,
    )
    if not isinstance(response, Mapping):
        return "unavailable", []
    status = response.get("status")
    if status in ("no_match", "review"):
        return status, []
    keys = response.get("keys")
    if status != "matched" or not isinstance(keys, list):
        return "unavailable", []
    allowed = list(dict.fromkeys(key for key in keys if isinstance(key, str) and key in probes))
    return ("matched", allowed) if allowed else ("no_match", [])


def _evidence_refresher(history, identity, start, query, probes):
    from .investigation_history import _observation_directions, _refresh_anchors

    catalog = set(probes)
    attempted = False

    def directions_for(rows):
        return _observation_directions(rows, identity["service"], catalog)

    def ready(rows):
        return bool(_refresh_anchors(directions_for(rows)))

    def refresh(rows):
        nonlocal attempted
        if attempted:
            return []
        directions = directions_for(rows)
        if not _refresh_anchors(directions):
            return []
        attempted = True
        _, keys = _memory_suggestions(
            history, identity, start, query, probes, observation_directions=directions
        )
        return [key for key in keys if key not in directions]

    return refresh, ready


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


def _priority_settings(settings):
    from .probe_priority import ProbePriority

    priority = settings.get("priority")
    if not isinstance(priority, dict) or priority.get("enabled") is not True:
        return None
    try:
        ProbePriority((), (), priority)
    except ValueError:
        _LOGGER.warning("Invalid investigation priority configuration", exc_info=True)
        # An invalid estimate must never allow spending past an explicit cap.
        if priority.get("max_total_cost") is not None:
            return {"enabled": True, "max_total_cost": 0}
        return None
    return priority


def _calibrate_result(settings, labels: dict | None, identity, start, connect, result):
    from .incident_replay import MAX_LIMIT, MAX_PERIOD
    from .investigation_calibration import (
        DowngradePolicy, HistoryScope, ReviewedInvestigation,
        _cohort_matches, calibrate_finding, load_history,
    )

    if not _cohort_matches(labels, "real") or not result.get("findings"):
        return result
    days = settings.get("lookback_days", MAX_PERIOD.days)
    limit = settings.get("limit", MAX_LIMIT)
    minimum = settings.get("minimum_cases", 30)
    accuracy = settings.get("required_accuracy", 0.9)
    if type(days) is not int or type(limit) is not int or type(minimum) is not int:
        raise ValueError("calibration lookback_days, limit and minimum_cases must be integers")
    if type(accuracy) not in (int, float):
        raise ValueError("calibration required_accuracy must be numeric")
    policy = DowngradePolicy(enabled=True, minimum_cases=minimum, required_accuracy=accuracy)
    scope = HistoryScope(
        environment=identity["environment"], cluster=identity["cluster_id"],
        namespace=identity["namespace"], service=identity["service"], cohort="real",
        since=start - timedelta(days=days), until=start, as_of=start, limit=limit,
    )
    history, _ = load_history(connect, scope)
    current = ReviewedInvestigation(
        identity["incident_id"], scope.environment, scope.cluster, scope.namespace,
        scope.service, scope.cohort, start, result,
    )
    return {**result, "findings": [
        calibrate_finding(finding, current, history, policy)
        for finding in result["findings"]
    ]}


def investigation_from_environment(
    environment: Mapping[str, str],
    connect: Callable,
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None:
    memory_mode = investigation_memory_mode(environment)
    config_path = environment.get("ACTIVE_INVESTIGATION_CONFIG", "").strip()
    prometheus_url = environment.get("PROMETHEUS_URL", "").strip()
    if not config_path or not prometheus_url:
        return None
    model_enabled = (
        environment.get("ACTIVE_INVESTIGATION_MODEL_ENABLED", "").strip().lower()
        == "true"
    )

    def follow_up(incident: Mapping[str, Any], report: Mapping[str, Any]) -> None:
        if not needs_investigation(report):
            return
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        _investigate(
            incident, report, config, prometheus_url, connect, model_enabled,
            memory_mode=memory_mode,
            evidence_details=environment.get("RCA_EVIDENCE_DETAILS") == "1",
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
    memory_mode: str = "off",
    evidence_details: bool = False,
    history_factory: Callable | None = None,
    probe_factory: Callable | None = None,
    investigator: Callable | None = None,
    planner_factory: Callable | None = None,
    signal_hint_factory: Callable | None = None,
    request_collector: Callable | None = None,
) -> None:
    if not needs_investigation(report) or incident["status"] != "REPORTED":
        return
    assessment = report["sli_assessment"]
    alert = incident.get("alert")
    labels = alert.get("labels") if isinstance(alert, Mapping) else None
    calibration_labels = labels if isinstance(labels, dict) else None
    if not isinstance(labels, Mapping):
        labels = {}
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
    default_probe_factory = probe_factory is None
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

    def accepts(name):
        return accepts_kwargs or name in parameters

    settings = config.get("investigation")
    settings = settings if isinstance(settings, Mapping) else {}
    priority = _priority_settings(settings)
    calibration = settings.get("calibration")
    correlation = config.get("code_correlation")
    correlate = isinstance(correlation, Mapping) and correlation.get("enabled") is True
    deep = config.get("deep_probes")
    details = EvidenceDetails(service) if evidence_details else None

    def run(target, budget=None, cost_shares=1):
        target_identity = {**identity, "service": target}
        prior_keys = []
        prior_proposals = []
        if memory_mode != "guided":
            prior_keys = _optional_lookup(history.prior_keys, [], **target_identity, before=start)
            if hasattr(history, "prior_proposals"):
                prior_proposals = _optional_lookup(
                    history.prior_proposals, [], **target_identity, before=start
                )
        detail_options = {}
        if details is not None:
            capture = details if target == service else EvidenceDetails(target)
            detail_options["detail_sink"] = capture.capture
        probes = probe_factory(
            config, service=target, start=start, end=end, prometheus_url=prometheus_url,
            **(detail_options if default_probe_factory else {}),
        )
        deep_keys = set()
        if isinstance(deep, Mapping) and deep.get("enabled") is True:
            from .deep_probes import build_deep_probes

            extra = _optional_lookup(
                build_deep_probes, {}, config, service=target, start=start, end=end, **detail_options,
            )
            deep_keys = extra.keys() - probes.keys()
            probes = {**probes, **{key: callback for key, callback in extra.items() if key in deep_keys}}
        memory_status, suggested_keys = "off", []
        if memory_mode != "off":
            query = _memory_query(incident, assessment, target)
            memory_status, suggested_keys = _memory_suggestions(
                history, target_identity, start, query, probes
            )
        hints = dict(prior_proposals=prior_proposals, signal_hints={})
        if memory_mode == "guided":
            prior_keys = suggested_keys
            hints["memory_keys"] = suggested_keys
        if priority is not None:
            hints["priority_config"] = priority
            learning = priority.get("learning")
            if (
                memory_mode != "guided"
                and isinstance(learning, Mapping) and learning.get("enabled") is True
                and accepts("priority_config") and accepts("learned_priority")
            ):
                from .learned_priority import learn_priority

                learned = _optional_lookup(
                    learn_priority, None, learning, calibration_labels, target_identity,
                    start, connect, probes,
                )
                if learned is not None:
                    hints["learned_priority"] = learned
            if priority.get("max_total_cost") is not None:
                if cost_shares > 1:
                    hints["priority_cost_shares"] = cost_shares
                if not accepts("priority_config") or (
                    cost_shares > 1 and not accepts("priority_cost_shares")
                ):
                    budget = 0
        if budget is not None:
            if accepts("max_probes"):
                hints["max_probes"] = budget
            else:
                ordered = dict.fromkeys([key for key in prior_keys if key in probes] + sorted(probes))
                probes = {key: probes[key] for key in list(ordered)[:budget]}
        if signal_hint_factory is not None:
            hints["signal_hints"] = _optional_lookup(
                signal_hint_factory, {}, config, target, [key for key in probes if key not in deep_keys]
            )
        if deep_keys:
            from .deep_probes import _SIGNALS

            public_signals = {signal for signals in _SIGNALS.values() for signal in signals}
            hints["signal_hints"] = {
                **hints["signal_hints"],
                **{key: signal for key in probes if key in deep_keys
                   and (signal := key.partition(":")[2]) in public_signals},
            }
        if memory_mode == "guided" and accepts("evidence_refresh"):
            hints["evidence_refresh"], hints["evidence_refresh_ready"] = _evidence_refresher(
                history, target_identity, start, query, probes
            )
        result = investigator(
            service=target, start=start, end=end, probes=probes,
            prior_keys=prior_keys, planner=planner_factory() if model_enabled else None,
            **{key: value for key, value in hints.items() if accepts(key)},
        )
        if memory_mode != "off":
            guidance = result.get("memory_guidance", {}) if memory_mode == "guided" else {}
            refresh = result.get("evidence_refresh", {}) if memory_mode == "guided" else {}
            suggested_keys = list(dict.fromkeys([
                *suggested_keys,
                *(key for source in (guidance, refresh) for key in source.get("suggested_keys", [])
                  if isinstance(key, str) and key in probes),
            ]))
            used_keys = list(dict.fromkeys(
                key for source in (guidance, refresh) for key in source.get("used_keys", [])
                if isinstance(key, str) and key in suggested_keys
            ))
            if memory_mode == "guided" and suggested_keys:
                memory_status = "matched"
            result = {**result, "memory_guidance": {
                "status": memory_status if memory_mode == "guided" else "shadow",
                "suggested_keys": suggested_keys,
                "used_keys": used_keys,
                "countercheck_keys": guidance.get("countercheck_keys", []),
                "missing_keys": guidance.get("missing_keys", []),
            }}
        if isinstance(calibration, Mapping) and calibration.get("enabled") is True:
            result = _optional_lookup(
                _calibrate_result, result, calibration, calibration_labels, target_identity, start, connect, result
            )
            if "attribution" in result:
                from .finding_attribution import attribute_findings

                result = {**result, "attribution": attribute_findings(
                    result["findings"], result["observations"], service=target, start=start, end=end,
                )}
        if correlate:
            from .code_correlation import correlate_code

            correlations = _optional_lookup(
                correlate_code, [], config, connect=connect, service=target,
                start=start, end=end, observations=result.get("observations", []),
            )
            result = {**result, "code_correlations": correlations}
        return result

    multi_service = config.get("multi_service")
    if isinstance(multi_service, Mapping) and multi_service.get("enabled") is True:
        from .cross_service_investigation import run_cross_service, select_targets

        targets = select_targets(
            assessment, report.get("fault_localization"), scope, services, service, entrypoint
        )
        differential = settings.get("differential")
        summary = None
        if (
            isinstance(deep, Mapping) and deep.get("enabled") is True
            and isinstance(differential, Mapping) and differential.get("enabled") is True
        ):
            from .differential_runtime import apply_differential, collect_differential

            summary, comparisons, priority = collect_differential(
                config, entrypoint=entrypoint, targets=targets, symptom=symptom,
                start=start, end=end, priority=priority, scope=scope, collector=request_collector,
            )
        result = run_cross_service(
            assessment, targets, service,
            lambda target, budget: run(target, budget, len(targets)),
            include_correlations=correlate,
        )
        if summary is not None:
            result = apply_differential(result, summary, comparisons)
    else:
        result = run(service)
    attribution = result.get("attribution")
    if isinstance(attribution, Mapping):
        impact = assessment.get("impact")
        affected = (
            [entrypoint]
            if isinstance(impact, Mapping) and impact.get("status") == "DEGRADED"
            and impact.get("kind") == symptom else []
        )
        result = {**result, "attribution": {**attribution, "affected_services": affected}}
    result = {**result, "selection": selection}
    result.pop("evidence_details", None)
    if "report_id" in report:
        result["source_report_id"] = report["report_id"]
    if details is not None:
        try:
            result = details.attach(result)
        except Exception:
            _LOGGER.warning("Investigation evidence details unavailable")
    history.save(**identity, result=result)
