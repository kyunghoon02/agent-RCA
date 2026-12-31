"""Public projection of the stored additional investigation."""

import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from math import isfinite
from sys import float_info
from typing import Any

from .deep_probes import _SIGNALS as _DEEP_SIGNALS
from .errors import ContractViolation
from .evidence import parse_time
from .finding_attribution import attribute_findings
from .hypothesis_gate import _RULES, _SIGNALS
from .investigation_probes import _IDENTIFIER as _PROBE_SUBJECT
from .investigation_status import aggregate_status, investigation_status, probe_summary


_LEVELS = (
    "confirmed", "highly_likely", "likely", "suspected", "unknown", "rejected",
)
_FINDING_TEXT = ("family", "subject", "explanation")
_FINDING_LISTS = ("support_ids", "counter_ids", "missing_signals")
_OBSERVATION_TEXT = ("evidence_id", "service", "subject", "signal", "source")
_RANKING_REASONS = (
    "error_request_difference", "error_request_counterevidence",
    "latency_request_difference", "latency_request_counterevidence",
    "direct_finding_counterevidence", "supported_direct_finding",
    "independent_observation_sources", "deployment_code_overlap",
    "possible_propagation", "earlier_corroborating_onset", "counterevidence_caps_priority",
)
_COMPARISON_STATUSES = ("insufficient", "positive", "negative", "neutral", "mixed")
_COLLECTION_STATUSES = (
    "success", "insufficient", "unavailable", "failed", "invalid_config", "budget_exceeded",
)
_MAX_COMPARISON_ROUTES = 16
_MAX_COMPARISON_SERVICES = 16
_MAX_MEMORY_KEYS = 32
_MEMORY_STATUSES = ("matched", "no_match", "review", "unavailable", "shadow")
_MEMORY_SIGNALS = _SIGNALS | {signal for signals in _DEEP_SIGNALS.values() for signal in signals}
_STOP_REASONS = (
    "time_budget", "cost_budget", "probe_budget", "result_missing",
    "investigation_error", "probes_exhausted", "sufficient_evidence",
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+<>-]{0,254}")
EVIDENCE_REF_PATTERN = r"evref-[0-9a-f]{32}"
_SEGMENT_CATEGORIES = {
    "version": (), "region": (), "datastore_instance": (), "external_dependency": (),
    "cache_hit": ("hit", "miss"), "db_call_count": ("0", "1", "2-3", "4-7", "8+"),
}


def _rows(result: Mapping, field: str) -> list[Mapping]:
    rows = result.get(field)
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _text_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _memory_guidance(value: Any) -> dict | None:
    if not isinstance(value, Mapping) or value.get("status") not in _MEMORY_STATUSES:
        return None
    projected = {"status": value["status"]}
    for field in ("suggested_keys", "used_keys", "countercheck_keys", "missing_keys"):
        keys = value.get(field)
        valid = {}
        if isinstance(keys, list):
            for key in keys[:_MAX_MEMORY_KEYS]:
                if not isinstance(key, str) or len(key) > 128 + 1 + 64:
                    continue
                subject, _, signal = key.partition(":")
                if _PROBE_SUBJECT.fullmatch(subject) and signal in _MEMORY_SIGNALS:
                    valid[key] = None
        projected[field] = list(valid)
    return projected


def _measurement(value: Any) -> str | float | int | bool | None:
    if isinstance(value, float) and not isfinite(value):
        return None
    return value if isinstance(value, (str, float, int, bool)) else None


def _evidence(result: Mapping) -> dict:
    findings = []
    for row in _rows(result, "findings"):
        level, role = row.get("level"), row.get("role")
        family = _text(row.get("family"))
        title = _text(row.get("title"))
        if family == "open":
            role = "upstream"
            if level in ("confirmed", "highly_likely"):
                level = "likely"
        if role not in ("direct", "upstream"):
            continue
        findings.append({
            **{field: _text(row.get(field)) for field in _FINDING_TEXT},
            **{field: _text_list(row.get(field)) for field in _FINDING_LISTS},
            **({"title": title} if family == "open" and title.strip() else {}),
            "level": level if level in _LEVELS else "unknown",
            "role": role,
        })

    observations = []
    for row in _rows(result, "observations"):
        at = row.get("at")
        observations.append({
            **{field: _text(row.get(field)) for field in _OBSERVATION_TEXT},
            "at": at if isinstance(at, (str, datetime)) else None,
            "value": _measurement(row.get("value")),
            "baseline": _measurement(row.get("baseline")),
        })
    return {"findings": findings, "observations": observations}


def _line_span(value: Any) -> list[int] | None:
    if (isinstance(value, list) and len(value) == 2
        and all(type(line) is int for line in value)
        and 1 <= value[0] <= value[1] <= 2**31 - 1):
        return value
    return None


def _scoped_ids(row: Mapping, evidence_ids: set[str], field: str = "evidence_ids") -> list[str]:
    values = row.get(field)
    return list(dict.fromkeys(
        key for key in values[:32] if isinstance(key, str) and key in evidence_ids
    )) if isinstance(values, list) else []


def _revision_overlap(row: Mapping, ids: list[str]) -> dict | None:
    kind, changed_at = row.get("revision_kind"), _text(row.get("changed_at"))
    # The first ID is the revision event; the rest are matching observations.
    if (
        kind not in ("feature_flag", "config") or len(ids) < 2
        or ids[0] != row["evidence_ids"][0] or not 1 <= len(changed_at) <= 40
    ):
        return None
    try:
        changed_at = parse_time(changed_at, "revision change").isoformat()
    except (ContractViolation, OverflowError):
        return None
    return {
        "assessment": "revision-observation-overlap", "revision_kind": kind,
        "changed_at": changed_at, "evidence_ids": ids,
    }


def _code_overlaps(result: Mapping, service: str, evidence_ids: set[str]) -> list[dict]:
    overlaps = []
    for row in _rows(result, "code_correlations")[:32]:
        if not service or row.get("service", service) != service:
            continue
        ids = _scoped_ids(row, evidence_ids)
        if row.get("assessment") == "revision-observation-overlap":
            if row.get("service") == service and (revision := _revision_overlap(row, ids)):
                overlaps.append(revision)
            continue
        file, function, before_sha, after_sha = (
            _text(row.get(key)) for key in ("file", "function", "before_sha", "after_sha")
        )
        if (
            len(file) > 255 or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", file)
            or {".", "..", ".git"}.intersection(file.lower().split("/"))
            or not _IDENTIFIER.fullmatch(function)
            or not all(re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", sha)
                       for sha in (before_sha, after_sha))
        ):
            continue
        lines = [
            {side: _line_span(change.get(side)) for side in ("old", "new")}
            for change in _rows(row, "changed_lines")[:16]
        ]
        lines = [span for span in lines if span["old"] or span["new"]]
        if ids and lines:
            overlap = {
                "file": file, "function": function, "before_sha": before_sha,
                "after_sha": after_sha, "changed_lines": lines, "evidence_ids": ids,
            }
            # Match kinds have no per-kind evidence mapping in storage.
            # Keep them only when every referenced observation survived scoping.
            matches = row.get("runtime_matches")
            if isinstance(matches, list) and len(matches) <= 2 and ids == row["evidence_ids"]:
                kinds = [kind for kind in ("trace-operation", "stack-frame") if kind in matches]
                if kinds:
                    overlap["runtime_matches"] = kinds
            if row.get("hypothesis") == "n-plus-one-loop":
                sql_ids = _scoped_ids(row, set(ids), "sql_evidence_ids")
                if sql_ids:
                    overlap.update(hypothesis="n-plus-one-loop", sql_evidence_ids=sql_ids)
            overlaps.append(overlap)
    return overlaps


def _rank(value: Any) -> int | None:
    return value if type(value) is int and 1 <= value <= 2**31 - 1 else None


def _ranking(value: Any) -> dict | None:
    if not isinstance(value, Mapping):
        return None
    score, status, adjustments = (value.get(key) for key in ("score", "status", "adjustments"))
    if (
        type(score) is not int or not -32 <= score <= 32
        or status not in ("supported", "counterevidence", "held")
        or not isinstance(adjustments, list) or len(adjustments) > len(_RANKING_REASONS)
    ):
        return None
    points_by_reason = {}
    for item in adjustments:
        if not isinstance(item, Mapping):
            return None
        reason, points = item.get("reason"), item.get("points")
        if (
            reason not in _RANKING_REASONS or reason in points_by_reason
            or type(points) is not int or not -32 <= points <= 32 or points == 0
        ):
            return None
        points_by_reason[reason] = points
    if sum(points_by_reason.values()) != score:
        return None
    return {
        "score": score,
        "status": status,
        "adjustments": [
            {"reason": reason, "points": points} for reason, points in points_by_reason.items()
        ],
    }


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 2**31 - 1


def _comparison_metric(value: Any, maximum: float, control: int, affected: int) -> dict | None:
    if not isinstance(value, Mapping):
        return None
    projected = {}
    for arm, limit in (("control", control), ("affected", affected)):
        samples, measurement = value.get(f"{arm}_samples"), value.get(f"{arm}_value")
        if not _count(samples) or samples > limit:
            return None
        if samples:
            if type(measurement) not in (int, float) or not 0 <= measurement <= maximum:
                return None
        elif measurement is not None:
            return None
        projected.update({f"{arm}_samples": samples, f"{arm}_value": measurement})
    eligible = value.get("eligible")
    if type(eligible) is not bool or (
        eligible and not (projected["control_samples"] and projected["affected_samples"])
    ):
        return None
    return {**projected, "eligible": eligible}


def _comparison_route(value: Any) -> dict | None:
    if not isinstance(value, Mapping):
        return None
    projected = {}
    for arm in ("control", "affected"):
        requests, present = value.get(f"{arm}_requests"), value.get(f"{arm}_present")
        if not _count(requests) or not _count(present) or present > requests:
            return None
        projected.update({f"{arm}_requests": requests, f"{arm}_present": present})
    for metric, maximum in (("error_rate", 1), ("duration_ms", 1e12), ("self_ms", 1e12)):
        data = _comparison_metric(
            value.get(metric), maximum, projected["control_present"], projected["affected_present"],
        )
        if data is not None:
            projected[metric] = data
    return projected


def _number(value: Any, minimum: float, maximum: float) -> bool:
    return type(value) in (int, float) and minimum <= value <= maximum


def _latency_estimate(row: Mapping) -> dict | None:
    status = row.get("status")
    if status == "insufficient":
        return {"status": status}
    samples, below = row.get("samples"), row.get("possibly_below_threshold")
    if status != "estimated" or not _rank(samples) or not _count(below) or below > samples:
        return None
    estimate = {"status": status, "samples": samples, "possibly_below_threshold": below}
    for metric in ("median_savings", "median_adjusted_duration"):
        lower, upper = f"{metric}_lower_ms", f"{metric}_upper_ms"
        if not _number(row.get(upper), 0, 1e15) or not _number(row.get(lower), 0, row[upper]):
            return None
        estimate.update({lower: row[lower], upper: row[upper]})
    return estimate


def _request_propagation(value: Any, peers: set[str]) -> dict | None:
    if not isinstance(value, Mapping) or value.get("causality_verified") is not False:
        return None
    projected = {}
    for cohort, statuses in (
        ("error", ("possible_origin", "possible_common_dependency")),
        ("latency", ("estimated", "possible_cache_miss")),
    ):
        row = value.get(cohort)
        if not isinstance(row, Mapping):
            continue
        status = row.get("status")
        if status not in (*statuses, "insufficient", "ambiguous", "possible_relay"):
            continue
        evidence = {"status": status}
        if status == "possible_relay":
            downstream = _text(row.get("downstream"))
            if downstream not in peers:
                continue
            evidence["downstream"] = downstream
        elif status == "possible_common_dependency":
            upstream = row.get("upstream")
            if not isinstance(upstream, list) or len(upstream) > _MAX_COMPARISON_SERVICES:
                continue
            scoped = list(dict.fromkeys(
                name for name in upstream if isinstance(name, str) and name in peers
            ))
            if len(scoped) < 2:
                continue
            evidence["upstream"] = scoped
        if cohort == "latency" and isinstance(row.get("routes"), list):
            evidence["routes"] = [
                estimate for route in row["routes"][:_MAX_COMPARISON_ROUTES]
                if isinstance(route, Mapping) and (estimate := _latency_estimate(route)) is not None
            ]
        projected[cohort] = evidence
    if not projected:
        return None
    status = projected.get("error", {}).get("status", "insufficient")
    if status == "insufficient":
        status = projected.get("latency", {}).get("status", "insufficient")
    return {"status": status, **projected, "causality_verified": False}


def _differential(value: Any, peers: set[str]) -> dict:
    if not isinstance(value, Mapping):
        return {}
    projected = {}
    for cohort in ("error", "latency"):
        comparison = value.get(cohort)
        if not isinstance(comparison, Mapping):
            continue
        status, eligible, routes = (
            comparison.get(key) for key in ("status", "eligible_routes", "routes")
        )
        if (
            status not in _COMPARISON_STATUSES or not isinstance(routes, list)
            or not _count(eligible) or eligible > len(routes)
            or (eligible == 0) != (status == "insufficient")
        ):
            continue
        summaries = [
            summary for route in routes[:_MAX_COMPARISON_ROUTES]
            if (summary := _comparison_route(route)) is not None
        ]
        projected[cohort] = {
            "status": status, "eligible_routes": eligible,
            "route_count": len(routes), "routes": summaries,
        }
    propagation = _request_propagation(value.get("propagation"), peers)
    if propagation is not None:
        projected["propagation"] = propagation
    return projected


def _segment(row: Mapping) -> dict | None:
    dimension, category = _text(row.get("dimension")), _text(row.get("category"))
    route, cohort = row.get("route_index"), row.get("cohort")
    if (
        row.get("status") != "hypothesis" or not _rank(route) or route > 12
        or cohort not in ("error", "slow") or dimension not in _SEGMENT_CATEGORIES
    ):
        return None
    choices = _SEGMENT_CATEGORIES[dimension]
    if (choices and category not in choices) or (
        not choices and not re.fullmatch(r"group-(?:[1-9]|1[0-6])", category)
    ):
        return None
    projected = {
        "status": "hypothesis", "route_index": route, "cohort": cohort,
        "dimension": dimension, "category": category,
    }
    for arm in ("control", "affected"):
        counts = [f"{arm}_{kind}" for kind in ("exposed", "observed", "requests")]
        exposed, observed, requests = (row.get(key) for key in counts)
        if not all(_count(count) for count in (exposed, observed, requests)):
            return None
        if not (exposed <= observed <= requests <= 16 and observed >= 5):
            return None
        projected.update(zip(counts, (exposed, observed, requests)))
    delta, p_value, adjusted = (row.get(key) for key in ("delta", "p_value", "adjusted_p_value"))
    if not _number(delta, -1, 1) or not _number(adjusted, 0, 1) or not _number(p_value, 0, adjusted):
        return None
    return {**projected, "delta": delta, "p_value": p_value, "adjusted_p_value": adjusted}


def _collection_summary(value: Any) -> dict | None:
    if not isinstance(value, Mapping) or value.get("status") not in _COLLECTION_STATUSES:
        return None
    summary = {"status": value["status"]}
    http_requests, cost = value.get("http_requests"), value.get("cost")
    if _count(http_requests):
        summary["http_requests"] = http_requests
    if type(cost) in (int, float) and 0 <= cost <= float_info.max:
        summary["cost"] = cost
    baseline = value.get("route_baseline_status")
    if baseline in ("resolved", "unavailable"):
        summary["route_baseline_status"] = baseline
    if isinstance(value.get("segments"), list):
        summary["segments"] = [
            segment for row in value["segments"][:16]
            if isinstance(row, Mapping) and (segment := _segment(row)) is not None
        ]
    return summary


def _hypothesis(value: Any, subjects: set[str]) -> tuple[str, str] | None:
    if isinstance(value, Mapping):
        subject, family = (_text(value.get(key)) for key in ("subject", "family"))
        if subject in subjects and _IDENTIFIER.fullmatch(subject) and family in _RULES:
            return subject, family
    return None


def _model_crosscheck(result: Mapping, observations: list[dict], ids: set[str]) -> dict | None:
    value = result.get("model_crosscheck")
    if not isinstance(value, Mapping):
        return None
    decision, status = (_text(value.get(key)) for key in ("decision", "status"))
    if (
        (decision == "hold" and status != "unresolved")
        or (decision == "use_model" and status != "resolved")
        or (decision == "keep_engine" and status not in ("agreement", "resolved", "unavailable"))
        or decision not in ("hold", "use_model", "keep_engine")
    ):
        return None
    subjects_by_id = {
        row["evidence_id"]: row["subject"] for row in observations if row["evidence_id"] in ids
    }
    subjects = set(subjects_by_id.values())
    # The validated model-selected probe can return no observation.
    model_subjects = set(subjects)
    stored_model = value.get("model_hypothesis")
    if not isinstance(stored_model, Mapping):
        return None
    for step in _rows(result, "steps")[:32]:
        if step.get("method") == "model" and step.get("family") == stored_model.get("family"):
            model_subjects.add(_text(step.get("key")).partition(":")[0])
    model = _hypothesis(stored_model, model_subjects)
    engine, groups = value.get("engine_hypotheses"), value.get("candidate_groups")
    if (
        model is None or not isinstance(engine, list) or len(engine) > 32
        or not isinstance(groups, list) or len(groups) > 32
    ):
        return None
    engine = [_hypothesis(row, subjects) for row in engine]
    if None in engine:
        return None
    candidates = {model, *engine}
    seen = set()
    projected_groups = []
    for group in groups:
        if not isinstance(group, list) or not 1 <= len(group) <= 32:
            return None
        members = [_hypothesis(row, model_subjects) for row in group]
        if not set(members) <= candidates or seen.intersection(members) or len(set(members)) != len(members):
            return None
        seen.update(members)
        projected_groups.append([dict(zip(("subject", "family"), member)) for member in members])
    checks = []
    stored_checks = value.get("checks")
    if isinstance(stored_checks, list):
        candidate_subjects = {candidate[0] for candidate in candidates}
        for key in stored_checks[:4]:
            subject, _, signal = _text(key).partition(":")
            if subject in candidate_subjects and signal in _SIGNALS:
                checks.append(key)
    projected = {
        "decision": decision, "status": status,
        "model_hypothesis": dict(zip(("subject", "family"), model)),
        "engine_hypotheses": [dict(zip(("subject", "family"), member)) for member in engine],
        "candidate_groups": projected_groups, "checks": checks,
    }
    for field in ("supporting_evidence", "counter_evidence"):
        projected[field] = []
        for row in _rows(value, field)[:32]:
            hypothesis = _hypothesis(row, subjects)
            if hypothesis not in candidates:
                continue
            subject, family = hypothesis
            references = [
                key for key in _scoped_ids(row, ids) if subjects_by_id[key] == subject
            ]
            if references:
                projected[field].append({
                    "subject": subject, "family": family, "evidence_ids": references,
                })
    return projected


def _cross_service(result: Mapping) -> dict | None:
    services = {}
    comparisons = {}
    for row in _rows(result, "services"):
        service = _text(row.get("service"))
        if not service.strip() or service in services:
            continue
        evidence = _evidence(row)
        foreign_ids = {
            item["evidence_id"] for item in evidence["observations"] if item["service"] != service
        }
        evidence["observations"] = [
            item for item in evidence["observations"]
            if item["service"] == service and item["evidence_id"]
            and item["evidence_id"] not in foreign_ids
        ]
        ids = {item["evidence_id"] for item in evidence["observations"]}
        for finding in evidence["findings"]:
            for field in ("support_ids", "counter_ids"):
                finding[field] = [key for key in finding[field] if key in ids]
        onset = row.get("onset")
        summary = row.get("probe_summary")
        if not isinstance(summary, Mapping):
            summary = probe_summary(row, "DEGRADED" if isinstance(onset, (str, datetime)) and onset else None)
        services[service] = {
            "service": service,
            "original_rank": _rank(row.get("original_rank")),
            "rank": _rank(row.get("rank")),
            "onset": onset if isinstance(onset, (str, datetime)) else None,
            "role": _text(row.get("role")),
            **evidence,
            "code_correlations": _code_overlaps(row, service, ids),
            "status": investigation_status(summary, evidence),
        }
        if summary.get("stop") in _STOP_REASONS:
            services[service]["stop_reason"] = summary["stop"]
        guidance = _memory_guidance(row.get("memory_guidance"))
        if guidance is not None:
            services[service]["memory_guidance"] = guidance
        crosscheck = _model_crosscheck(row, evidence["observations"], ids)
        if crosscheck is not None:
            services[service]["model_crosscheck"] = crosscheck
        if len(services) <= _MAX_COMPARISON_SERVICES:
            ranking = _ranking(row.get("ranking"))
            if ranking is not None:
                services[service]["ranking"] = ranking
            comparisons[service] = row.get("differential")
    if not services:
        return None
    comparison_services = set(comparisons)
    for service, comparison in comparisons.items():
        differential = _differential(comparison, comparison_services - {service})
        if differential:
            services[service]["differential"] = differential
    relations = []
    for row in _rows(result, "relations"):
        source, target, reason = (_text(row.get(key)) for key in ("source", "target", "reason"))
        if source in services and target in services and source != target and reason.strip():
            relations.append({"source": source, "target": target, "reason": reason})
    projected = {"services": list(services.values()), "relations": relations}
    summary = _collection_summary(result.get("differential"))
    if summary is not None:
        projected["differential"] = summary
    return projected


def _cause_candidates(value: Any, service: str, evidence: Mapping) -> list[dict]:
    if not isinstance(value, Mapping) or value.get("investigated_service") != service:
        return []
    supported = attribute_findings(
        evidence["findings"], evidence["observations"], service=service,
        start=datetime.min.replace(tzinfo=timezone.utc),
        end=datetime.max.replace(tzinfo=timezone.utc),
    )
    reported = _rows(value, "cause_candidates")
    return [
        candidate for candidate in supported["cause_candidates"]
        if any(all(row.get(key) == item for key, item in candidate.items()) for row in reported)
    ]


def _attribution(result: Mapping, investigation: Mapping, service: str) -> dict | None:
    value = result.get("attribution")
    if not service or not isinstance(value, Mapping) or value.get("investigated_service") != service:
        return None
    entrypoint = investigation.get("selection", {}).get("entrypoint")
    affected = [entrypoint] if entrypoint in _text_list(value.get("affected_services")) else []
    candidates = _cause_candidates(value, service, investigation)
    raw_cross = result.get("cross_service")
    if isinstance(raw_cross, Mapping):
        public_rows = {
            row["service"]: row
            for row in investigation.get("cross_service", {}).get("services", [])
        }
        for row in _rows(raw_cross, "services"):
            peer = _text(row.get("service"))
            if peer != service and peer in public_rows:
                for candidate in _cause_candidates(row.get("attribution"), peer, public_rows.pop(peer)):
                    if candidate not in candidates:
                        candidates.append(candidate)
    return {
        "investigated_service": service,
        "affected_services": affected,
        "cause_candidates": candidates,
    }


def _selection(result: Mapping) -> dict | None:
    selection = result.get("selection")
    if isinstance(selection, Mapping):
        service, entrypoint, reason = (
            _text(selection.get(field)) for field in ("service", "entrypoint", "reason")
        )
        if service.strip() and entrypoint.strip() and reason in ("unique_leader", "entrypoint"):
            return {"service": service, "entrypoint": entrypoint, "reason": reason}
    return None


def _primary_scope(observations: list[dict], selection: dict | None) -> tuple[str, set[str]]:
    owners = {item["service"] for item in observations if item["service"]}
    service = selection["service"] if selection else ""
    if not service and len(owners) == 1:
        service, = owners
    foreign_ids = {item["evidence_id"] for item in observations if item["service"] != service}
    ids = {item["evidence_id"] for item in observations if item["evidence_id"]} - foreign_ids
    return service, ids


def _public_details(
    result: Mapping, observations: list[dict], service: str, ids: set[str],
) -> dict:
    if not service.strip() or not ids or "evidence_details" not in result:
        return {}

    from .evidence_details import safe_details

    id_counts = Counter(row["evidence_id"] for row in observations)
    details = safe_details(result, service)
    ref_counts = Counter(detail["raw_ref"] for detail in details.values())
    return {
        evidence_id: detail for evidence_id, detail in details.items()
        if evidence_id in ids and id_counts[evidence_id] == 1
        and ref_counts[detail["raw_ref"]] == 1
        and re.fullmatch(EVIDENCE_REF_PATTERN, detail["raw_ref"])
    }


def investigation_evidence_detail(result: dict | None, raw_ref: str) -> dict | None:
    if result is None or "evidence_details" not in result:
        return None
    if not re.fullmatch(EVIDENCE_REF_PATTERN, raw_ref):
        return None
    observations = _evidence(result)["observations"]
    service, ids = _primary_scope(observations, _selection(result))
    for evidence_id, detail in _public_details(result, observations, service, ids).items():
        if detail["raw_ref"] == raw_ref:
            return {
                "evidence_id": evidence_id,
                "raw_ref": raw_ref,
                "attributes": detail["attributes"],
                "samples": detail["samples"],
            }
    return None


def investigation_payload(incident_id: str, result: dict | None) -> dict:
    investigation = None
    status = None
    if result is not None:
        investigation = _evidence(result)
        guidance = _memory_guidance(result.get("memory_guidance"))
        if guidance is not None:
            investigation["memory_guidance"] = guidance
        if result.get("stop_reason") in _STOP_REASONS:
            investigation["stop_reason"] = result["stop_reason"]
        selection = _selection(result)
        if selection is not None:
            investigation["selection"] = selection

        observations = investigation["observations"]
        service, ids = _primary_scope(observations, selection)
        overlaps = _code_overlaps(result, service, ids)
        if overlaps:
            investigation["code_correlations"] = overlaps
        crosscheck = _model_crosscheck(result, observations, ids) if service else None
        if crosscheck is not None:
            investigation["model_crosscheck"] = crosscheck

        cross_service = result.get("cross_service")
        if isinstance(cross_service, Mapping):
            projected = _cross_service(cross_service)
            if projected:
                investigation["cross_service"] = projected
                status = aggregate_status([row["status"] for row in projected["services"]])

        attribution = _attribution(result, investigation, service)
        if attribution is not None:
            investigation["attribution"] = attribution

        if status is None and ("steps" in result or "stop_reason" in result):
            scoped_evidence = {
                **investigation,
                "observations": [row for row in observations if row["evidence_id"] in ids],
            }
            status = investigation_status(probe_summary(result), scoped_evidence)

        details = _public_details(result, observations, service, ids)
        for observation in observations:
            if detail := details.get(observation["evidence_id"]):
                observation.update(raw_ref=detail["raw_ref"], attributes=detail["attributes"])
    else:
        status = investigation_status(probe_summary(None), {"findings": [], "observations": []})

    return {
        "schema_version": "1.0.0",
        "incident_id": incident_id,
        "investigation": investigation,
        **({"status": status} if status is not None else {}),
    }
