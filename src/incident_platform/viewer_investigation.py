"""Public projection of the stored additional investigation."""

import re
from collections.abc import Mapping
from datetime import datetime
from math import isfinite
from sys import float_info
from typing import Any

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


def _rows(result: Mapping, field: str) -> list[Mapping]:
    rows = result.get(field)
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _text_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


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


def _code_overlaps(result: Mapping, service: str, evidence_ids: set[str]) -> list[dict]:
    overlaps = []
    for row in _rows(result, "code_correlations")[:32]:
        file, function, before_sha, after_sha = (
            _text(row.get(key)) for key in ("file", "function", "before_sha", "after_sha")
        )
        if (
            not service or row.get("service", service) != service
            or len(file) > 255 or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", file)
            or {".", "..", ".git"}.intersection(file.lower().split("/"))
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+<>-]{0,254}", function)
            or not all(re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", sha)
                       for sha in (before_sha, after_sha))
        ):
            continue
        ids = list(dict.fromkeys(
            key for key in _text_list(row.get("evidence_ids")) if key in evidence_ids
        ))[:32]
        lines = [
            {side: _line_span(change.get(side)) for side in ("old", "new")}
            for change in _rows(row, "changed_lines")[:16]
        ]
        lines = [span for span in lines if span["old"] or span["new"]]
        if ids and lines:
            overlaps.append({
                "file": file, "function": function, "before_sha": before_sha,
                "after_sha": after_sha, "changed_lines": lines, "evidence_ids": ids,
            })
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


def _differential(value: Any) -> dict:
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
    return projected


def _collection_summary(value: Any) -> dict | None:
    if not isinstance(value, Mapping) or value.get("status") not in _COLLECTION_STATUSES:
        return None
    summary = {"status": value["status"]}
    http_requests, cost = value.get("http_requests"), value.get("cost")
    if _count(http_requests):
        summary["http_requests"] = http_requests
    if type(cost) in (int, float) and 0 <= cost <= float_info.max:
        summary["cost"] = cost
    return summary


def _cross_service(result: Mapping) -> dict | None:
    services = {}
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
        if len(services) <= _MAX_COMPARISON_SERVICES:
            ranking = _ranking(row.get("ranking"))
            if ranking is not None:
                services[service]["ranking"] = ranking
            differential = _differential(row.get("differential"))
            if differential:
                services[service]["differential"] = differential
    if not services:
        return None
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


def investigation_payload(incident_id: str, result: dict | None) -> dict:
    investigation = None
    status = None
    if result is not None:
        investigation = _evidence(result)
        selection = result.get("selection")
        if isinstance(selection, Mapping):
            service = _text(selection.get("service"))
            entrypoint = _text(selection.get("entrypoint"))
            reason = _text(selection.get("reason"))
            if service.strip() and entrypoint.strip() and reason in ("unique_leader", "entrypoint"):
                investigation["selection"] = {
                    "service": service, "entrypoint": entrypoint, "reason": reason,
                }

        observations = investigation["observations"]
        owners = {item["service"] for item in observations if item["service"]}
        selection = investigation.get("selection")
        service = selection["service"] if selection else ""
        if not service and len(owners) == 1:
            service, = owners
        foreign_ids = {item["evidence_id"] for item in observations if item["service"] != service}
        ids = {item["evidence_id"] for item in observations if item["evidence_id"]} - foreign_ids
        overlaps = _code_overlaps(result, service, ids)
        if overlaps:
            investigation["code_correlations"] = overlaps

        cross_service = result.get("cross_service")
        if isinstance(cross_service, Mapping):
            projected = _cross_service(cross_service)
            if projected:
                investigation["cross_service"] = projected
                status = aggregate_status([row["status"] for row in projected["services"]])

        if status is None and ("steps" in result or "stop_reason" in result):
            scoped_evidence = {
                **investigation,
                "observations": [row for row in observations if row["evidence_id"] in ids],
            }
            status = investigation_status(probe_summary(result), scoped_evidence)
    else:
        status = investigation_status(probe_summary(None), {"findings": [], "observations": []})

    return {
        "schema_version": "1.0.0",
        "incident_id": incident_id,
        "investigation": investigation,
        **({"status": status} if status is not None else {}),
    }
