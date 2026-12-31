"""Build and resolve bounded, scope-specific historical request summaries."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from sys import float_info

_SCOPE = ("environment", "cluster_id", "namespace", "service")
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
_MAX_HISTORY = timedelta(days=28)
_MAX_OBSERVATIONS = 250_000


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware ISO 8601 values")
    return value.astimezone(timezone.utc)


def _scope(value):
    if not isinstance(value, Mapping) or any(
        not isinstance(value.get(key), str) or not value[key].strip() for key in _SCOPE
    ):
        raise ValueError("scope requires environment, cluster_id, namespace and service")
    return {key: value[key] for key in _SCOPE}


def _hour(value):
    return str(value.weekday() * 24 + value.hour)


def _duration(value):
    return type(value) in (int, float) and 0 <= value <= float_info.max


def _traffic_bucket(value):
    """Classify RPS into [0, 1), [1, 10), [10, 100), and [100, infinity)."""
    if not _duration(value):
        return None
    for limit, bucket in ((1, "0-1"), (10, "1-10"), (100, "10-100")):
        if value < limit:
            return bucket
    return "100+"


def _quantiles(values):
    if not values:
        return {}
    ordered = sorted(values)
    return {
        f"p{percentile}": ordered[ceil(percentile * len(ordered) / 100) - 1]
        for percentile in (50, 95, 99)
    }


def _summarize(rows):
    statuses, outcomes, cache = Counter(), Counter(), Counter()
    dependency_requests, calls_by_service = Counter(), Counter()
    durations, call_counts = [], []
    for row in rows:
        outcome = row["outcome"]
        outcomes[outcome] += 1
        duration = row.get("duration_ms")
        if outcome == "ok" and _duration(duration):
            durations.append(duration)
        code = row.get("status_code")
        if type(code) is int and 100 <= code <= 599:
            statuses[str(code)] += 1
        status = row.get("cache_status")
        if status in ("hit", "miss"):
            cache[status] += 1
        spans = row.get("spans")
        if isinstance(spans, list) and all(
            isinstance(span, Mapping) and isinstance(span.get("service"), str)
            and span["service"].strip() for span in spans
        ):
            services = Counter(
                span["service"] for span in spans if span["service"] != row["scope"]["service"]
            )
            dependency_requests.update(services.keys())
            calls_by_service.update(services)
            call_counts.append(sum(services.values()))
    return {
        "request_count": len(rows),
        "outcome_counts": dict(outcomes),
        "error_rate": outcomes["error"] / len(rows),
        "status_counts": dict(statuses),
        "ok_duration_samples": len(durations),
        "latency_ms": _quantiles(durations),
        "dependency_request_counts": dict(dependency_requests),
        "dependency_call_counts": dict(calls_by_service),
        "call_count_samples": len(call_counts),
        "calls_per_request": _quantiles(call_counts),
        "cache_counts": dict(cache),
    }


def build_baselines(observations, *, scope, start, end, exclusions=()):
    """Summarize observations in [start, end), excluding known incident intervals.

    Each observation supplies its own scope, timestamp, normalized route and
    outcome. Optional HTTP status, duration, dependency spans and cache state
    are counted when present. A valid optional requests_per_second value
    also contributes to a traffic bucket. The caller supplies known
    contaminated intervals.
    """
    scope, start, end = _scope(scope), _time(start), _time(end)
    if not timedelta(0) < end - start <= _MAX_HISTORY:
        raise ValueError("historical window must be positive and at most 28 days")
    exclusions = [(_time(first), _time(last)) for first, last in exclusions]
    if any(first >= last for first, last in exclusions):
        raise ValueError("excluded windows must be positive")
    buckets = defaultdict(lambda: defaultdict(list))
    traffic = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for index, row in enumerate(observations, 1):
        if index > _MAX_OBSERVATIONS:
            raise ValueError("too many observations")
        if not isinstance(row, Mapping):
            raise ValueError("observations must be JSON objects")
        if _scope(row.get("scope")) != scope:
            continue
        timestamp = _time(row.get("timestamp"))
        if not start <= timestamp < end or any(first <= timestamp < last for first, last in exclusions):
            continue
        route = row.get("route")
        if not isinstance(route, str) or not route.strip() or row.get("outcome") not in ("ok", "error"):
            raise ValueError("observation requires a normalized route and known outcome")
        hour = _hour(timestamp)
        buckets[hour][route].append(row)
        bucket = _traffic_bucket(row.get("requests_per_second"))
        if bucket is not None:
            traffic[hour][route][bucket].append(row)
    artifact = {
        "version": 1,
        "scope": scope,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "excluded_windows": [[first.isoformat(), last.isoformat()] for first, last in exclusions],
        "utc_hour_of_week": {
            hour: {route: _summarize(rows) for route, rows in routes.items()}
            for hour, routes in buckets.items()
        },
    }
    if traffic:
        artifact["traffic_by_utc_hour_of_week"] = {
            hour: {
                route: {bucket: _summarize(rows) for bucket, rows in groups.items()}
                for route, groups in routes.items()
            }
            for hour, routes in traffic.items()
        }
    return artifact


def _load_routes(path, scope, start, max_age):
    with Path(path).open("rb") as handle:
        data = handle.read(MAX_ARTIFACT_BYTES + 1)
    if len(data) > MAX_ARTIFACT_BYTES:
        return {}, {}
    artifact = json.loads(data)
    if not isinstance(artifact, dict) or type(artifact.get("version")) is not int or artifact["version"] != 1:
        return {}, {}
    if artifact.get("scope") != scope:
        return {}, {}
    first, last = _time(artifact.get("window_start")), _time(artifact.get("window_end"))
    if not timedelta(0) < last - first <= _MAX_HISTORY or not timedelta(0) <= start - last <= max_age:
        return {}, {}
    buckets = artifact.get("utc_hour_of_week")
    routes = buckets.get(_hour(start)) if isinstance(buckets, dict) else None
    traffic = artifact.get("traffic_by_utc_hour_of_week")
    traffic_routes = traffic.get(_hour(start)) if isinstance(traffic, dict) else None
    return (
        routes if isinstance(routes, dict) else {},
        traffic_routes if isinstance(traffic_routes, dict) else {},
    )


def _threshold(summary, minimum):
    if not isinstance(summary, dict):
        return None
    count, quantiles = summary.get("ok_duration_samples"), summary.get("latency_ms")
    if type(count) is not int or count < minimum or not isinstance(quantiles, dict):
        return None
    p50, p95, p99 = (quantiles.get(key) for key in ("p50", "p95", "p99"))
    if all(map(_duration, (p50, p95, p99))) and p50 <= p95 <= p99 and p95 > 0:
        return p95
    return None


def resolve_baselines(settings, *, scope, start):
    """Resolve routes by UTC hour and optional settings['route_rps'][route].

    Missing, invalid, or sparse traffic buckets fall back to the pooled
    hour-of-week summary. Both summaries require min_samples OK durations.
    """
    if not isinstance(settings, Mapping) or settings.get("enabled") is not True:
        return {}
    minimum = settings.get("min_samples", 20)
    max_age_hours = settings.get("max_age_hours", 168)
    path = settings.get("artifact_path")
    if (type(minimum) is not int or minimum < 1 or type(max_age_hours) is not int
            or not 1 <= max_age_hours <= 28 * 24 or not isinstance(path, str) or not path.strip()):
        return {}
    try:
        routes, traffic_routes = _load_routes(
            path, _scope(scope), _time(start), timedelta(hours=max_age_hours),
        )
    except (OSError, ValueError, RecursionError, OverflowError):
        return {}
    resolved = {}
    route_rps = settings.get("route_rps")
    if not isinstance(route_rps, Mapping):
        route_rps = {}
    for route, pooled in routes.items():
        if not route.strip():
            continue
        bucket = _traffic_bucket(route_rps.get(route))
        groups = traffic_routes.get(route)
        summary = groups.get(bucket) if bucket is not None and isinstance(groups, dict) else None
        threshold = _threshold(summary, minimum)
        if threshold is None:
            summary = pooled
            threshold = _threshold(summary, minimum)
        if threshold is not None:
            resolved[route] = {**summary, "latency_threshold_ms": threshold}
    return resolved
