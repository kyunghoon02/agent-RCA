"""Collect bounded, scoped request samples from Tempo for differential analysis."""
from __future__ import annotations

import json
import re
import time
from base64 import b64decode
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import ceil

from .deep_probes import (
    _Batch, _dict, _list, _ns, _NS, _PROVIDER_TIMEOUT, _RESOURCES, _url, _wire_ns,
)
from .errors import ProviderError
from .investigation_probes import _identifier
from .providers.http import BoundedJSONTransport, ProviderNotFound

MAX_TRACES = 16
MAX_HTTP_REQUESTS = MAX_TRACES + 2
_HTTP_CODES = ("http.response.status_code", "http.status_code")
_STATUS_CODES = {"STATUS_CODE_UNSET": 0, "STATUS_CODE_OK": 1, "STATUS_CODE_ERROR": 2}
_SERVER = (2, "SPAN_KIND_SERVER")


@dataclass(frozen=True)
class _Span:
    service: str
    parent: str
    start: int
    end: int
    error: bool | None
    route: str | None = None
    outcome: str | None = None
    cache_hit: bool | None = None


def _attributes(raw: object, keys: set[str]) -> dict:
    selected = {}
    for item in _list(raw):
        attribute = _dict(item)
        key = attribute.get("key")
        if isinstance(key, str) and key in keys:
            if key in selected:
                raise ValueError("duplicate Tempo attribute")
            selected[key] = _dict(attribute.get("value"))
    return selected


def _id(value: object, size: int) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid Tempo identity")
    if re.fullmatch(rf"[0-9a-f]{{{size * 2}}}", value):
        decoded = bytes.fromhex(value)
    else:
        decoded = b64decode(value, validate=True)
    if len(decoded) != size or not any(decoded):
        raise ValueError("invalid Tempo identity")
    return decoded.hex()


def _span_status(span: dict, attrs: dict) -> tuple[bool | None, str | None]:
    raw = _dict(span.get("status", {})).get("code", 0)
    status = _STATUS_CODES.get(raw) if isinstance(raw, str) else raw
    if type(status) is not int or status not in (0, 1, 2):
        raise ValueError("unknown Tempo span status")
    codes = set()
    for key in _HTTP_CODES:
        if key in attrs:
            code = attrs[key].get("intValue")
            if isinstance(code, str) and re.fullmatch(r"[1-5][0-9]{2}", code):
                code = int(code)
            if type(code) is not int or not 100 <= code <= 599:
                raise ValueError("unknown Tempo HTTP status")
            codes.add(code)
    if len(codes) > 1:
        raise ValueError("conflicting Tempo HTTP status")
    code = next(iter(codes), 0)
    error = status == 2 or code >= 400
    outcome = "error" if error else "ok" if status == 1 or 200 <= code < 400 else None
    return (error if status or code else None), outcome


def _read_spans(payload, trace_id, scope, services, routes, entrypoint):
    spans = {}
    foreign = False
    for item in _list(payload.get("batches", payload.get("resourceSpans", []))):
        batch = _dict(item)
        resource = _dict(batch.get("resource"))
        attrs = _attributes(resource.get("attributes", []), set(_RESOURCES.values()))
        resource_scope = {
            key: attrs.get(attribute, {}).get("stringValue")
            for key, attribute in _RESOURCES.items()
        }
        service = resource_scope.pop("service")
        if resource_scope != scope or not isinstance(service, str) or service not in services:
            foreign = True
            continue
        for group in _list(batch.get("scopeSpans")):
            for raw in _list(_dict(group).get("spans")):
                span = _dict(raw)
                span_id = _id(span.get("spanId"), 8)
                if _id(span.get("traceId"), 16) != trace_id or span_id in spans:
                    raise ValueError("unexpected or duplicate Tempo span identity")
                start = _wire_ns(span.get("startTimeUnixNano"))
                end = _wire_ns(span.get("endTimeUnixNano"))
                if not 0 <= start < end < 2**63:
                    raise ValueError("invalid Tempo span interval")
                parent = span.get("parentSpanId", "")
                parent = _id(parent, 8) if parent != "" else ""
                attrs = _attributes(span.get("attributes", []), {"http.route", "cache.hit", *_HTTP_CODES})
                error, outcome = _span_status(span, attrs)
                template = attrs.get("http.route", {}).get("stringValue")
                route = None
                kind = span.get("kind")
                if (
                    service == entrypoint and type(kind) in (str, int) and kind in _SERVER
                    and isinstance(template, str)
                ):
                    route = routes.get(template)
                hit = attrs.get("cache.hit", {}).get("boolValue")
                spans[span_id] = _Span(service, parent, start, end, error, route, outcome,
                                       hit if type(hit) is bool else None)
    return spans, foreign


def _self_ns(span: _Span, children: list[_Span]) -> int:
    cursor = span.start
    covered = 0
    for child in sorted(children, key=lambda value: value.start):
        start = max(cursor, child.start)
        end = min(span.end, child.end)
        if start < end:
            covered += end - start
            cursor = end
    return span.end - span.start - covered


def _sample(payload, trace_id, scope, services, routes, entrypoint, first, last, expected):
    spans, foreign = _read_spans(payload, trace_id, scope, services, routes, entrypoint)
    entries = [(key, span) for key, span in spans.items() if span.route is not None]
    if len(entries) != 1:
        return None
    root_id, root = entries[0]
    if root.outcome != expected or not first <= root.start < root.end <= last:
        return None
    children = defaultdict(list)
    for key, span in spans.items():
        children[span.parent].append(key)
    result = []
    pending = [(root_id, "")]
    seen = set()
    while pending:
        key, parent_id = pending.pop()
        span = spans[key]
        if key in seen or not first <= span.start < span.end <= last:
            return None
        seen.add(key)
        span_id = f"s{len(seen)}"
        row = {"service": span.service, "duration_ms": (span.end - span.start) / 1e6,
               "error": span.error, "span_id": span_id, "parent_span_id": parent_id,
               "start_ms": (span.start - root.start) / 1e6}
        if span.cache_hit is not None:
            row["cache_hit"] = span.cache_hit
        if not foreign:
            row["self_ms"] = _self_ns(span, [spans[child] for child in children[key]]) / 1e6
        result.append(row)
        pending.extend((child, span_id) for child in reversed(children[key]))
    topology_complete = not foreign and not root.parent and len(seen) == len(spans)
    return {"outcome": expected, "route": root.route, "duration_ms": (root.end - root.start) / 1e6,
            "spans": result, "topology_complete": topology_complete}


class _CountingTransport(BoundedJSONTransport):
    attempts = 0

    def get_json(self, *args, **kwargs):
        self.attempts += 1
        return super().get_json(*args, **kwargs)


def _collect(config, entrypoint, services, start, end, result, transport):
    settings = _dict(_dict(config.get("investigation", {})).get("differential", {}))
    deep = _dict(config.get("deep_probes", {}))
    if settings.get("enabled") is not True or deep.get("enabled") is not True:
        result["status"] = "unavailable"
        return
    threshold = settings.get("latency_threshold_ms")
    if threshold is not None and (
        type(threshold) not in (int, float) or not 0 <= threshold < 2**63 / 1e6
    ):
        return
    limit = settings.get("max_traces", MAX_TRACES)
    if type(limit) is not int or not 2 <= limit <= MAX_TRACES:
        return
    entrypoint = _identifier(entrypoint)
    services = set(map(_identifier, _list(services)))
    if entrypoint not in services:
        return
    scope = {key: _identifier(config.get(key)) for key in _RESOURCES if key != "service"}
    tenant = _identifier(deep.get("tenant"))
    entry = _dict(_dict(deep.get("services")).get(entrypoint, {}))
    routes = _dict(entry.get("path", {}))
    if not 1 <= len(routes) <= 12 or len(set(map(_identifier, routes.values()))) != len(routes):
        return
    if any(not isinstance(route, str) or not 1 <= len(route) <= 256 or not route.isprintable()
           for route in routes):
        return
    if any(not isinstance(value, datetime) or value.utcoffset() is None for value in (start, end)):
        return
    first, last = _ns(start), _ns(end)
    if not 30 * _NS <= last - first <= 3600 * _NS or not 0 <= first < last < 2**63:
        return
    url = _url("tempo")
    if url is None:
        result["status"] = "unavailable"
        return
    result["status"] = "failed"
    batch = _Batch({**scope, "service": entrypoint}, tenant, {}, {"tempo": url}, start, end)
    batch.transport = transport
    bounds = {"start": first // _NS, "end": (last + _NS - 1) // _NS}
    constraints = [f"resource.{key} = {json.dumps(value)}" for key, value in batch.resources.items()]
    route_filter = " || ".join(f"span.http.route = {json.dumps(route, ensure_ascii=False)}"
                               for route in routes)
    constraints.extend(["span:kind = server", f"({route_filter})"])
    failed = " || ".join(["span:status = error", *(f"span.{key} >= 400" for key in _HTTP_CODES)])
    succeeded = " || ".join([
        "span:status = ok",
        *(f"(span.{key} >= 200 && span.{key} < 400)" for key in _HTTP_CODES),
    ])
    queries = (("error", failed), ("ok", succeeded))
    if threshold:
        duration = f"{ceil(Decimal(str(threshold)) * 1_000_000)}ns"
        normal = f"({succeeded}) && span:status != error"
        queries = (
            ("fast", f"{normal} && span:duration < {duration}"),
            ("slow", f"{normal} && span:duration >= {duration}"),
        )
    deadline = time.monotonic() + _PROVIDER_TIMEOUT
    expected = {}
    duplicates = set()
    for (cohort, query), quota in zip(queries, (limit // 2, limit - limit // 2)):
        payload = batch.get("tempo", "/api/search", deadline,
                            q="{ " + " && ".join([*constraints, f"({query})"]) + " }",
                            limit=quota, spss=1, **bounds)
        raw_traces = payload.get("traces")
        candidates = [] if raw_traces is None else _list(raw_traces)
        if len(candidates) > quota:
            return
        for candidate in candidates:
            raw_id = _dict(candidate).get("traceID")
            if not isinstance(raw_id, str) or not re.fullmatch(r"[0-9a-f]{1,32}", raw_id):
                return
            trace_id = _id(raw_id.zfill(32), 16)
            if trace_id in expected:
                duplicates.add(trace_id)
            else:
                expected[trace_id] = cohort

    samples = []
    cohorts = defaultdict(lambda: defaultdict(int))
    for trace_id, cohort in expected.items():
        if trace_id in duplicates:
            continue
        try:
            payload = batch.get("tempo", f"/api/traces/{trace_id}", deadline, **bounds)
        except ProviderNotFound:
            continue
        outcome = "ok" if threshold else cohort
        try:
            sample = _sample(payload, trace_id, scope, services, routes, entrypoint,
                             first, last, outcome)
        except ValueError:
            continue
        if sample is None:
            continue
        if threshold and (sample["duration_ms"] >= threshold) != (cohort == "slow"):
            continue
        cohorts[sample["route"]][cohort] += 1
        samples.append(sample)
    if time.monotonic() >= deadline:
        return
    result["requests"] = [sample for sample in samples if len(cohorts[sample["route"]]) == 2]
    result["status"] = "success" if any(
        len(counts) == 2 and min(counts.values()) >= 5 for counts in cohorts.values()
    ) else "insufficient"


def collect_request_batch(
    config: dict, *, entrypoint: str, services: list[str], start: datetime, end: datetime,
) -> dict:
    """Return paired route samples, collection status, and attempted HTTP GETs.

    Both feature switches must be true. The default trace budget is 16 (8 per
    arm), with two searches and no retries. A positive latency threshold splits
    successful requests into fast and slow arms at the entry span duration.
    Otherwise the arms are failed and successful requests. A batch is sufficient
    when a paired route has at least five requests per arm. Individual service
    coverage is determined by compare_requests. Missing or invalid traces are
    skipped. Provider failures discard the batch and retain the attempt count.
    """
    result = {"requests": [], "status": "invalid_config", "http_requests": 0}
    transport = _CountingTransport(max_response_bytes=512 * 1024)
    try:
        _collect(_dict(config), entrypoint, services, start, end, result, transport)
    except (ProviderError, ValueError, OverflowError, RecursionError):
        pass
    result["http_requests"] = transport.attempts
    return result


def collect_requests(
    config: dict, *, entrypoint: str, services: list[str], start: datetime, end: datetime,
) -> list[dict]:
    """Return the paired request rows from a bounded Tempo collection."""
    return collect_request_batch(
        config, entrypoint=entrypoint, services=services, start=start, end=end,
    )["requests"]
