"""Allowlisted execution and evidence summaries for the incident Viewer."""

from collections.abc import Mapping


_OUTCOMES = ("success", "failure", "missing")
_LIMITS = ("time_budget", "cost_budget", "probe_budget")
_STOPS = (*_LIMITS, "result_missing", "investigation_error", "probes_exhausted", "sufficient_evidence")
_REASONS = (
    "result_missing", "investigation_error", "query_failure", "telemetry_missing", *_LIMITS,
    "insufficient_evidence",
)
_SLI_STATUSES = ("DEGRADED", "NOT_DEGRADED", "INSUFFICIENT_DATA")


def probe_summary(result, signal_status=None):
    """Capture execution metadata before the cross-service projection drops steps."""
    steps = result.get("steps") if result is not None else None
    counts = dict.fromkeys(_OUTCOMES, 0) if isinstance(steps, list) else None
    if counts is not None:
        for step in steps:
            outcome = step.get("outcome") if isinstance(step, Mapping) else None
            if outcome in _OUTCOMES:
                counts[outcome] += 1
    stop = result.get("stop_reason") if result is not None else "result_missing"
    return {
        "queries": counts,
        "stop": stop if stop in _STOPS else None,
        "signal": signal_status if signal_status in _SLI_STATUSES else None,
    }


def _status(queries, reasons, assessments, executions=()):
    successes = queries and queries["success"]
    failed = "investigation_error" in reasons or "query_failure" in reasons
    limited = bool(reasons.intersection(("telemetry_missing", *_LIMITS)))
    any_success = successes or "completed" in executions or "partial" in executions
    if any_success and (failed or limited):
        execution = "partial"
    elif failed:
        execution = "failed"
    elif limited:
        execution = "limited"
    elif any_success:
        execution = "completed"
    else:
        execution = "unknown"
    return {
        "execution": execution,
        "assessment": (
            "anomaly_observed" if "anomaly_observed" in assessments
            else "normal_observed" if assessments == {"normal_observed"}
            else "insufficient_evidence"
        ),
        "queries": queries,
        "reasons": [reason for reason in _REASONS if reason in reasons],
    }


def investigation_status(summary, evidence):
    counts = summary.get("queries")
    counts = (
        {key: counts[key] for key in _OUTCOMES}
        if isinstance(counts, Mapping)
        and all(type(counts.get(key)) is int and 0 <= counts[key] <= 2**31 - 1 for key in _OUTCOMES)
        else None
    )
    stop, signal = summary.get("stop"), summary.get("signal")
    reasons = set()
    if stop in (*_LIMITS, "result_missing", "investigation_error"):
        reasons.add(stop)
    if counts and counts["failure"]:
        reasons.add("query_failure")
    if (counts and counts["missing"]) or signal == "INSUFFICIENT_DATA":
        reasons.add("telemetry_missing")
    if counts == dict.fromkeys(_OUTCOMES, 0) and stop == "probes_exhausted":
        reasons.add("telemetry_missing")

    ids = {row["evidence_id"] for row in evidence["observations"] if row["evidence_id"]}
    has_support = any(
        finding["level"] in ("suspected", "likely", "highly_likely", "confirmed")
        and ids.intersection(finding["support_ids"])
        for finding in evidence["findings"]
    )
    if signal == "DEGRADED" or has_support:
        assessment = "anomaly_observed"
    elif signal == "NOT_DEGRADED":
        assessment = "normal_observed"
    else:
        assessment = "insufficient_evidence"
        reasons.add(assessment)
    return _status(counts, reasons, {assessment})


def aggregate_status(statuses):
    # Keep totals unknown if any service has no recorded steps.
    counts = (
        {key: sum(status["queries"][key] for status in statuses) for key in _OUTCOMES}
        if all(status["queries"] is not None for status in statuses)
        else None
    )
    return _status(
        counts,
        {reason for status in statuses for reason in status["reasons"]},
        {status["assessment"] for status in statuses},
        {status["execution"] for status in statuses},
    )
