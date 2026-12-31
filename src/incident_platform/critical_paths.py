"""Validation and read-only queries for sampled discovery critical paths."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from .postgresql import ConnectionFactory, _connection

if TYPE_CHECKING:
    from .discovery import DiscoveryScope

MAX_PATHS = 32
MAX_SEGMENTS = 32
MAX_QUERY_PATHS = 1000
DEFAULT_QUERY_PATHS = 100
PRUNED_BODY_SHA256 = "_pruned_body_sha256"


def normalized_body_sha256(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()

_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_LABEL = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+")
_HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"}
_ROUTE_SEGMENT = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}|\{[A-Za-z_][A-Za-z0-9_-]{0,63}\}")
_OPAQUE = re.compile(r"[0-9a-f]{16,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_PATH_FIELDS = {"root_service", "root_operation", "duration_us", "error", "incomplete", "segments"}
_SEGMENT_FIELDS = {"service", "operation", "duration_us"}


def _service(value):
    if not isinstance(value, str) or not _SERVICE.fullmatch(value):
        raise ValueError("invalid critical path service")


def _operation(value):
    if isinstance(value, str) and len(value) <= 160:
        if _LABEL.fullmatch(value) and not any(_OPAQUE.fullmatch(part) for part in value.split(".")):
            return
        method, _, route = value.partition(" ")
        if method in _HTTP_METHODS and route.startswith("/"):
            if route == "/" or all(
                _ROUTE_SEGMENT.fullmatch(part) and not _OPAQUE.fullmatch(part)
                for part in route[1:].split("/")
            ):
                return
    raise ValueError("expected a normalized HTTP route or discovery operation label")


def _duration(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("duration_us must be a nonnegative 64-bit integer")


def _array(value, maximum):
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"expected an array of at most {maximum} items")


def parse_critical_paths(value, api_keys):
    _array(value, MAX_PATHS)
    for path in value:
        if not isinstance(path, dict) or path.keys() != _PATH_FIELDS:
            raise ValueError("unexpected or missing critical path fields")
        root = (path["root_service"], path["root_operation"])
        _service(root[0])
        _operation(root[1])
        if root not in api_keys:
            raise ValueError("critical path root is missing from batch APIs")
        _duration(path["duration_us"])
        if type(path["error"]) is not bool or type(path["incomplete"]) is not bool:
            raise ValueError("critical path flags must be booleans")
        segments = path["segments"]
        _array(segments, MAX_SEGMENTS)
        for segment in segments:
            if not isinstance(segment, dict) or segment.keys() != _SEGMENT_FIELDS:
                raise ValueError("unexpected or missing critical path segment fields")
            _service(segment["service"])
            _operation(segment["operation"])
            _duration(segment["duration_us"])
        if sum(segment["duration_us"] for segment in segments) > path["duration_us"]:
            raise ValueError("segment durations exceed critical path duration")
    # Canonicalize batch retry comparisons while keeping each path in traversal order.
    return sorted(value, key=lambda path: json.dumps(path, sort_keys=True))


def query_critical_paths(
    connect: ConnectionFactory,
    scope: DiscoveryScope,
    start: datetime,
    end: datetime,
    *,
    service: str | None = None,
    limit: int = DEFAULT_QUERY_PATHS,
) -> dict:
    """Summarize recorded samples in the inclusive batch observation window.

    The service filter matches paths where the service is the root or contributes
    a segment. The report includes contributions from all segments of matched paths.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        raise ValueError("expected timezone-aware timestamps with start <= end")
    if type(limit) is not int or not 1 <= limit <= MAX_QUERY_PATHS:
        raise ValueError(f"limit must be between 1 and {MAX_QUERY_PATHS}")
    if service is not None:
        _service(service)
    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute(
            """WITH batches AS NOT MATERIALIZED (
                   SELECT observed_at, batch_id, body FROM discovery_batches
                   WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                     AND kind = 'observed' AND observed_at BETWEEN %s AND %s
               )
               SELECT retained.path, pruned.batch_count
               FROM (SELECT count(*) AS batch_count FROM batches WHERE body ? %s) AS pruned
               LEFT JOIN LATERAL (
                   SELECT sampled.path, observed_at, batch_id, sampled.position
                   FROM batches
                   CROSS JOIN LATERAL jsonb_array_elements(body->'critical_paths')
                       WITH ORDINALITY AS sampled(path, position)
                   WHERE (%s::text IS NULL OR sampled.path->>'root_service' = %s
                      OR EXISTS (
                          SELECT 1 FROM jsonb_array_elements(sampled.path->'segments') AS segment
                          WHERE segment->>'service' = %s
                      ))
                   ORDER BY observed_at DESC, batch_id DESC, sampled.position
                   LIMIT %s
               ) AS retained ON true
               ORDER BY retained.observed_at DESC, retained.batch_id DESC, retained.position""",
            (*scope.values, start, end, PRUNED_BODY_SHA256, service, service, service, limit + 1),
        )
        rows = cursor.fetchall()
    pruned_batch_count = rows[0][1]
    samples = [path for path, _ in rows if path is not None]
    paths = samples[:limit]
    contributions = Counter()
    for path in paths:
        for segment in path["segments"]:
            contributions[segment["service"], segment["operation"]] += segment["duration_us"]
    ranked = sorted(contributions.items(), key=lambda entry: (-entry[1], entry[0]))
    return {
        "scope": dict(zip(("environment", "cluster_id", "namespace"), scope.values)),
        "start": start,
        "end": end,
        "service": service,
        "sample_count": len(paths),
        "error_count": sum(path["error"] for path in paths),
        "incomplete_count": sum(path["incomplete"] for path in paths),
        "incomplete": any(path["incomplete"] for path in paths),
        "unattributed_us": sum(path["duration_us"] for path in paths) - contributions.total(),
        "truncated": len(samples) > limit,
        "pruned_batch_count": pruned_batch_count,
        "contributions_truncated": len(ranked) > limit,
        "contributions": [
            {"service": name, "operation": operation, "duration_us": duration}
            for (name, operation), duration in ranked[:limit]
        ],
        "sample_limitations": (
            "Recorded samples only. Sampling and incomplete paths can bias the results. "
            "The pruned batch count covers the whole window regardless of service filter. "
            "The report uses the latest matching samples up to the limit and cannot establish "
            "traffic-wide latency, error rates, or causality."
        ),
    }
