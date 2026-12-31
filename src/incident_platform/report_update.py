"""Build the optional, evidence-backed update to an existing SLI report."""

import re
from datetime import datetime, timezone

from .hypothesis_gate import assess
from .investigation_policy import needs_investigation
from .viewer_investigation import investigation_payload


_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+<>-]{0,254}")
_FAMILIES = {"exhaustion", "saturation", "contention", "availability", "performance"}
_LEVELS = ("suspected", "likely", "highly_likely", "confirmed")


def latest_sli_report_id(detail):
    """Reports are ordered newest first by the Viewer repository."""
    reports = [row["report"] for row in detail.get("reports", [])]
    if detail.get("truncated", {}).get("reports") or any(
        row.get("root_cause") is not None or row.get("status") == "conclusive" for row in reports
    ):
        return None
    return next(
        (
            row["report_id"] for row in reports
            if needs_investigation(row) or row.get("sli_assessment") == {}
        ),
        None,
    )


def _confirmed(candidate, evidence_scopes):
    resource, family = candidate["resource"], candidate["family"]
    matching = [
        (service, evidence, finding)
        for service, evidence in evidence_scopes
        for finding in evidence["findings"]
        if finding["role"] == "direct"
        and (finding["subject"], finding["family"]) == (resource, family)
    ]
    support_ids = set(candidate["support_ids"])
    if any(
        finding["counter_ids"] or finding["missing_signals"]
        or finding["level"] != "confirmed" or set(finding["support_ids"]) != support_ids
        or evidence.get("status", {}).get("execution") != "completed"
        or "result_missing" in evidence.get("status", {}).get("reasons", [])
        or evidence.get("model_crosscheck", {}).get("status") in {"held", "counterevidence"}
        for _, evidence, finding in matching
    ):
        return False
    for service, evidence, _ in matching:
        assessments = assess(
            evidence["observations"], service=service,
            start=datetime.min.replace(tzinfo=timezone.utc),
            end=datetime.max.replace(tzinfo=timezone.utc),
        )
        if any(
            row["subject"] == resource and row["family"] == family
            and row["level"] == "confirmed"
            and set(row["support_ids"]) == support_ids
            for row in assessments
        ):
            return True
    return False


def analysis_update(incident_id, report_id, result):
    if not isinstance(result, dict) or result.get("source_report_id") != report_id:
        return None
    projected = investigation_payload(incident_id, result)
    investigation = projected["investigation"]
    status = projected.get("status", {})
    stop = investigation.get("stop_reason")
    if stop in {"investigation_error", "result_missing"} or status.get("execution") == "failed":
        return None
    attribution = investigation.get("attribution")
    if attribution is None:
        return None

    evidence_scopes = [(attribution["investigated_service"], {**investigation, "status": status})]
    evidence_scopes.extend(
        (row["service"], row)
        for row in investigation.get("cross_service", {}).get("services", [])
    )
    candidates = {}
    for row in attribution["cause_candidates"]:
        resource, family = row["resource"], row["family"]
        support_ids = list(dict.fromkeys(row["support_ids"]))
        if (
            family not in _FAMILIES or not _IDENTIFIER.fullmatch(resource)
            or not all(_IDENTIFIER.fullmatch(key) for key in support_ids)
        ):
            continue
        candidate = {**row, "support_ids": support_ids}
        # A single corroborated direct candidate can support a confirmed update.
        if candidate["level"] == "confirmed" and (
            status.get("execution") != "completed"
            or "result_missing" in status.get("reasons", [])
            or stop in {"time_budget", "cost_budget", "probe_budget"}
            or not _confirmed(candidate, evidence_scopes)
        ):
            candidate["level"] = "suspected"
        key = (resource, family)
        previous = candidates.get(key)
        if previous is None or _LEVELS.index(candidate["level"]) > _LEVELS.index(previous["level"]):
            candidates[key] = candidate

    confirmed = len(candidates) == 1 and next(iter(candidates.values()))["level"] == "confirmed"
    if not confirmed:
        for candidate in candidates.values():
            if candidate["level"] == "confirmed":
                candidate["level"] = "suspected"
    return {
        "report_id": report_id,
        "status": "confirmed" if confirmed else "suspected" if candidates else "inconclusive",
        "cause_candidates": list(candidates.values()),
        "stop_reason": stop,
    }
