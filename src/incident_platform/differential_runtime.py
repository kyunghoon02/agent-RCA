"""Collect and apply optional request-level evidence within the probe budget."""

from collections.abc import Mapping
from json import dumps
from math import inf, nextafter
from sys import float_info

from .probe_priority import _cost
from .request_differential import compare_requests, rerank_services

_STATUSES = ("success", "insufficient", "unavailable", "failed", "invalid_config")
_MAX_SEGMENTS = 16
_MAX_SEGMENT_BYTES = 16_384


def _summary(status, http_requests=0, cost=0):
    return dict(status=status, http_requests=http_requests, cost=float(cost))


def _positive_threshold(value):
    return type(value) in (int, float) and 0 < value <= float_info.max


def _route_baselines(settings, scope, entrypoint, start):
    try:
        from .route_baseline import resolve_baselines

        resolved = resolve_baselines(settings, scope={**scope, "service": entrypoint}, start=start)
        if not isinstance(resolved, Mapping) or not resolved or not all(
            isinstance(route, str) and isinstance(baseline, Mapping)
            and _positive_threshold(baseline.get("latency_threshold_ms"))
            for route, baseline in resolved.items()
        ):
            return None
        return resolved
    except Exception:
        return None


def _segment_evidence(requests, threshold, resolved):
    try:
        from .request_segments import compare_segments

        segments = compare_segments(requests, latency_threshold_ms=threshold, route_baselines=resolved)
        if not isinstance(segments, list) or any(
            not isinstance(segment, dict) for segment in segments[:_MAX_SEGMENTS]
        ):
            return []
        bounded = segments[:_MAX_SEGMENTS]
        if len(dumps(bounded, allow_nan=False)) <= _MAX_SEGMENT_BYTES:
            return bounded
    except Exception:
        pass
    return []


def collect_differential(config, *, entrypoint, targets, symptom, start, end, priority,
                         scope=None, collector=None):
    """Return summary, service comparisons and priority settings for remaining reads."""
    settings = config["investigation"]["differential"]
    limit = settings.get("max_traces", 16)
    threshold = settings.get("latency_threshold_ms") if symptom == "latency" else None
    baseline_settings = settings.get("route_baselines")
    baseline_enabled = isinstance(baseline_settings, Mapping) and baseline_settings.get("enabled") is True
    segment_settings = settings.get("segments")
    segments_enabled = isinstance(segment_settings, Mapping) and segment_settings.get("enabled") is True
    invalid = (_summary("invalid_config"), {}, priority)
    if entrypoint not in targets or type(limit) is not int or not 2 <= limit <= 16:
        return invalid
    if symptom == "latency" and (
        not _positive_threshold(threshold) and (threshold is not None or not baseline_enabled)
    ):
        return invalid

    maximum_requests = 2 + limit
    cap = priority.get("max_total_cost") if priority is not None else None
    unit = settings.get("cost_per_request")
    try:
        cost = _cost(unit, "differential.cost_per_request") if cap is not None or unit is not None else 0
    except ValueError:
        return invalid
    reserved = maximum_requests * cost
    if cap is not None:
        cap = _cost(cap, "max_total_cost", allow_zero=True)
        if reserved > cap:
            return _summary("budget_exceeded"), {}, priority
    if reserved > float_info.max:
        return invalid

    resolved = None
    evidence = {}
    if baseline_enabled and symptom == "latency":
        if scope is not None:
            resolved = _route_baselines(baseline_settings, scope, entrypoint, start)
        evidence["route_baseline_status"] = "resolved" if resolved else "unavailable"
        if threshold is None and resolved is None:
            return {**invalid[0], **evidence}, {}, priority

    if collector is None:
        try:
            from .request_samples import collect_request_batch
        except ImportError:
            return {**_summary("unavailable"), **evidence}, {}, priority
        collector = collect_request_batch

    collector_settings = {**settings, "max_traces": limit}
    collector_settings.pop("_resolved_baselines", None)
    if symptom == "failure_rate":
        collector_settings.pop("latency_threshold_ms", None)
    if resolved:
        collector_settings["_resolved_baselines"] = resolved
    collector_config = {
        **config,
        "investigation": {**config["investigation"], "differential": collector_settings},
    }
    try:
        batch = collector(collector_config, entrypoint=entrypoint, services=list(targets),
                          start=start, end=end)
    except Exception:
        # Without a reliable count, reserve the full authorized amount.
        batch = None
    if (
        not isinstance(batch, Mapping) or batch.get("status") not in _STATUSES
        or type(batch.get("http_requests")) is not int
        or not 0 <= batch["http_requests"] <= maximum_requests
        or not isinstance(batch.get("requests"), list)
        or len(batch["requests"]) > limit
    ):
        batch = dict(status="failed", http_requests=maximum_requests, requests=[])

    attempted = batch["http_requests"]
    spent = attempted * cost
    if cap is not None and spent:
        remaining = cap - spent
        rounded = float(remaining)
        if _cost(rounded, "remaining cost", allow_zero=True) > remaining:
            rounded = nextafter(rounded, -inf)
        priority = {**priority, "max_total_cost": rounded}

    status = batch["status"]
    comparisons = {}
    if status == "success":
        options = {"route_baselines": resolved} if resolved else {}
        comparisons = compare_requests(batch["requests"], services=targets,
                                       latency_threshold_ms=threshold, **options)
        if segments_enabled:
            evidence["segments"] = _segment_evidence(batch["requests"], threshold, resolved)
        cohort = "latency" if symptom == "latency" else "error"
        if not any(item[cohort]["eligible_routes"] for item in comparisons.values()):
            status = "insufficient"
    return {**_summary(status, attempted, spent), **evidence}, comparisons, priority


def apply_differential(result, summary, comparisons):
    """Persist aggregate comparisons and request accounting on the existing result."""
    cross_service = result["cross_service"]
    rows = cross_service["services"]
    if summary["status"] == "success":
        rows = rerank_services(rows, comparisons)
    if comparisons:
        rows = [{**row, "differential": comparisons[row["service"]]} for row in rows]
    return {**result, "cross_service": {**cross_service, "services": rows, "differential": summary}}
