"""Scoped, read-only deep observations for open investigation."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from base64 import b64encode
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from functools import partial
from threading import Lock
from urllib.parse import urlencode, urlsplit

from .errors import ProviderError
from .investigation_probes import _identifier, _matchers
from .providers.http import BoundedJSONTransport

_NS = 1_000_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LOG_LIMIT = 256
_TRACE_LIMIT = 8
_REQUEST_TIMEOUT = 2.0
_PROVIDER_TIMEOUT = 12.0
_RESOURCES = {
    "cluster_id": "k8s.cluster.name",
    "namespace": "k8s.namespace.name",
    "environment": "deployment.environment.name",
    "service": "service.name",
}
_SIGNALS = {
    "path": ("deep_path_ok_count", "deep_path_error_count"),
    "exception": ("deep_new_exception_count",),
    "frame": ("deep_new_frame_count",),
    "span": ("deep_span_p95_ms_increase",),
}


def _ns(value: datetime) -> int:
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * _NS + delta.microseconds * 1000


def _wire_ns(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value):
        raise ValueError("invalid provider timestamp")
    return int(value)


def _dict(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return value


def _url(provider: str) -> str | None:
    raw = os.environ.get(f"RCA_DEEP_{provider.upper()}_URL")
    if not raw:
        return None
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in ("http", "https") or not parsed.hostname
        or parsed.username is not None or parsed.query or parsed.fragment
        or any(char.isspace() for char in raw) or parsed.port == 0
    ):
        raise ValueError("invalid deep probe endpoint")
    return raw.rstrip("/")


def _p95(values: list[float]) -> float:
    return sorted(values)[math.ceil(len(values) * .95) - 1]


class _Batch:
    def __init__(
        self, scope: dict[str, str], tenant: str, entries: dict[str, dict[str, str]],
        urls: dict[str, str], start: datetime, end: datetime,
    ) -> None:
        self.scope = scope
        self.resources = {attribute: scope[key] for key, attribute in _RESOURCES.items()}
        self.headers = {"X-Scope-OrgID": tenant}
        self.entries = entries
        self.urls = urls
        self.end = end.astimezone(timezone.utc)
        first, last = _ns(start), _ns(end)
        self.windows = ((first, last), (2 * first - last, first))
        self.transport = BoundedJSONTransport(max_response_bytes=512 * 1024)
        self.lock = Lock()
        self.cache: dict[str, dict[str, dict]] = {}

    def get(self, provider: str, path: str, deadline: float, **parameters: object) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("deep probe deadline exhausted")
        payload = self.transport.get_json(
            f"{self.urls[provider]}{path}?{urlencode(parameters)}",
            headers=self.headers, timeout_seconds=min(_REQUEST_TIMEOUT, remaining),
        )
        if time.monotonic() >= deadline or payload.get("warnings"):
            raise ValueError("incomplete deep probe response")
        return payload

    def logs(self, first: int, last: int, deadline: float) -> dict[str, list[float]]:
        payload = self.get(
            "loki", "/loki/api/v1/query_range", deadline,
            query="{" + _matchers(self.scope) + "}", start=first, end=last,
            limit=_LOG_LIMIT, direction="forward",
        )
        data = _dict(payload.get("data"))
        if payload.get("status") != "success" or data.get("resultType") != "streams" or data.get("warnings"):
            raise ValueError("incomplete Loki response")
        counts = defaultdict(list)
        total = 0
        for raw_stream in _list(data.get("result")):
            stream = _dict(raw_stream)
            labels = _dict(stream.get("stream"))
            if any(labels.get(key) != value for key, value in self.scope.items()):
                raise ValueError("Loki stream is outside scope")
            for raw_row in _list(stream.get("values")):
                row = _list(raw_row)
                total += 1
                if (
                    len(row) not in (2, 3) or not first <= _wire_ns(row[0]) < last
                    or not isinstance(row[1], str) or total >= _LOG_LIMIT
                ):
                    raise ValueError("invalid or truncated Loki response")
                try:
                    line = json.loads(row[1])
                except (ValueError, RecursionError):
                    continue
                if isinstance(line, dict):
                    self.count_log(counts, line)
        return counts

    def count_log(self, counts: dict[str, list[float]], line: dict) -> None:
        for kind in ("path", "exception", "frame"):
            value = line.get(kind)
            alias = self.entries[kind].get(value) if isinstance(value, str) else None
            if alias is None:
                continue
            signals = _SIGNALS[kind]
            if kind == "path":
                outcome = line.get("outcome")
                if outcome not in ("ok", "error"):
                    continue
                signal = signals[int(outcome == "error")]
            else:
                signal = signals[0]
            counts[f"{alias}:{signal}"].append(1)

    def scoped_spans(self, payload: dict, trace_id: str) -> Iterator[dict]:
        encoded_id = b64encode(bytes.fromhex(trace_id)).decode("ascii")
        for raw_batch in _list(payload.get("batches", payload.get("resourceSpans"))):
            batch = _dict(raw_batch)
            resource = _dict(batch.get("resource"))
            scoped = {}
            for raw_attribute in _list(resource.get("attributes", [])):
                attribute = _dict(raw_attribute)
                key = attribute.get("key")
                if isinstance(key, str) and key in self.resources:
                    if key in scoped:
                        raise ValueError("duplicate Tempo scope attribute")
                    scoped[key] = _dict(attribute.get("value")).get("stringValue")
            if scoped != self.resources:
                continue
            for group in _list(batch.get("scopeSpans")):
                for raw_span in _list(_dict(group).get("spans")):
                    span = _dict(raw_span)
                    if span.get("traceId") not in (trace_id, encoded_id):
                        raise ValueError("unexpected Tempo span trace identity")
                    yield span

    def spans(self, first: int, last: int, deadline: float) -> dict[str, list[float]]:
        constraints = " && ".join(
            f"resource.{attribute} = {json.dumps(value)}"
            for attribute, value in self.resources.items()
        )
        start, end = first // _NS, (last + _NS - 1) // _NS
        payload = self.get(
            "tempo", "/api/search", deadline, q="{ " + constraints + " }",
            start=start, end=end, limit=_TRACE_LIMIT,
        )
        traces = _list(payload.get("traces", []))
        if len(traces) >= _TRACE_LIMIT:
            raise ValueError("Tempo search reached its trace limit")
        durations = defaultdict(list)
        seen = set()
        for trace in traces:
            trace_id = _dict(trace).get("traceID")
            if not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-f]{1,32}", trace_id):
                raise ValueError("invalid Tempo search trace identity")
            trace_id = trace_id.zfill(32)
            if trace_id == "0" * 32 or trace_id in seen:
                raise ValueError("invalid Tempo search trace identity")
            seen.add(trace_id)
            trace = self.get("tempo", f"/api/traces/{trace_id}", deadline, start=start, end=end)
            for span in self.scoped_spans(trace, trace_id):
                began = _wire_ns(span.get("startTimeUnixNano"))
                finished = _wire_ns(span.get("endTimeUnixNano"))
                if finished <= began:
                    raise ValueError("invalid Tempo span duration")
                name = span.get("name")
                if not first <= began < finished <= last or not isinstance(name, str):
                    continue
                alias = self.entries["span"].get(name)
                if alias is not None:
                    durations[f"{alias}:{_SIGNALS['span'][0]}"].append((finished - began) / 1_000_000)
        return durations

    def collect(self, provider: str) -> dict[str, dict]:
        deadline = time.monotonic() + _PROVIDER_TIMEOUT
        reader = self.logs if provider == "loki" else self.spans
        current, baseline = (reader(first, last, deadline) for first, last in self.windows)
        observations = {}
        for key in current.keys() | baseline.keys():
            incident, previous = current.get(key, []), baseline.get(key, [])
            subject, signal = key.split(":")
            if provider == "tempo":
                if not incident or not previous:
                    continue
                value, reference = _p95(incident), _p95(previous)
                if value <= reference:
                    continue
            else:
                if signal.startswith("deep_new_") and (not incident or previous):
                    continue
                value, reference = len(incident), len(previous)
            identity = json.dumps([self.scope, self.headers, self.windows, provider, key], sort_keys=True)
            observations[key] = {
                "evidence_id": f"deep-{hashlib.sha256(identity.encode()).hexdigest()[:32]}",
                "service": self.scope["service"],
                "subject": subject,
                "signal": signal,
                "source": provider,
                "at": (self.end - timedelta(microseconds=1)).isoformat(),
                "value": value,
                "baseline": reference,
            }
        return observations

    def run(self, provider: str, key: str) -> list[dict]:
        with self.lock:
            if provider not in self.cache:
                try:
                    self.cache[provider] = self.collect(provider)
                except (ProviderError, ValueError, OverflowError):
                    self.cache[provider] = {}
            observation = self.cache[provider].get(key)
            return [dict(observation)] if observation is not None else []


def build_deep_probes(
    config: dict, *, service: str, start: datetime, end: datetime,
) -> dict[str, Callable[[], list[dict]]]:
    """Build lazy probes for an operator-allowlisted service.

    Loki expects scope labels and JSON path/outcome, exception and frame fields.
    Use a route template for path and a normalized symbol for frame. Tempo uses
    scoped OTLP resources and exact span names. Counts describe matching log
    entries and p95 describes fetched spans. Compare the preceding equal-duration
    window. Only configured aliases and aggregates enter the per-build cache.

    Endpoint base URLs come from RCA_DEEP_LOKI_URL and RCA_DEEP_TEMPO_URL.
    A missing endpoint disables that provider. Both requests use the configured
    tenant header. Capped or failed reads leave that provider without observations.
    """
    deep = _dict(config.get("deep_probes", {}))
    enabled = deep.get("enabled", False)
    if type(enabled) is not bool or deep.keys() - {"enabled", "tenant", "services"}:
        raise ValueError("invalid deep probe configuration")
    if not enabled:
        return {}
    scope = {key: _identifier(config.get(key)) for key in _RESOURCES if key != "service"}
    scope["service"] = _identifier(service)
    tenant = _identifier(deep.get("tenant"))
    settings = _dict(_dict(deep.get("services")).get(service, {}))
    if settings.keys() - _SIGNALS.keys():
        raise ValueError("invalid deep probe allowlist kind")
    if not settings:
        return {}
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("deep probe window requires timezone-aware timestamps")
    first, last = _ns(start), _ns(end)
    if not 30 * _NS <= last - first <= 3600 * _NS or not 0 <= 2 * first - last <= last < 2**63:
        raise ValueError("deep probe window must span 30 to 3600 seconds in Unix nanosecond range")
    entries = {kind: _dict(settings.get(kind, {})).copy() for kind in _SIGNALS}
    if sum(map(len, entries.values())) > 12:
        raise ValueError("deep probe allowlist exceeds configuration limit")
    for allowed in entries.values():
        if len(set(map(_identifier, allowed.values()))) != len(allowed) or any(
            not isinstance(match, str) or not 1 <= len(match) <= 256 or not match.isprintable()
            for match in allowed
        ):
            raise ValueError("invalid deep probe match or duplicate alias")
    kinds = {"loki": ("path", "exception", "frame"), "tempo": ("span",)}
    urls = {
        provider: url for provider, fields in kinds.items()
        if any(entries[field] for field in fields) and (url := _url(provider)) is not None
    }
    batch = _Batch(scope, tenant, entries, urls, start, end)
    probes = {}
    for provider in urls:
        for kind in kinds[provider]:
            for alias in sorted(entries[kind].values()):
                for signal in _SIGNALS[kind]:
                    key = f"{alias}:{signal}"
                    probes[key] = partial(batch.run, provider, key)
    return probes
