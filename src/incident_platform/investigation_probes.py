"""Bounded Prometheus reads of operator-installed service recording metrics."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from threading import Lock

from .errors import ProviderError
from .providers.http import BoundedJSONTransport
from .providers.prometheus import PrometheusHTTPAPI, PrometheusRangeResult

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_STEP = 30
_FRESHNESS = 60
_MAX_PROBES = 12
_TOTAL_TIMEOUT = 12.0
_REQUEST_TIMEOUT = 2.0
_SIGNALS = {
    "function": {"duration_ms", "error_rate", "request_rate"},
    "sql": {"duration_ms", "error_rate", "request_rate", "lock_wait_ms", "lock_conflict"},
    "pool": {"utilization", "wait_ms", "queue_depth", "timeout_rate"},
    "lock": {"lock_wait_ms", "queue_depth", "timeout_rate", "lock_conflict"},
    "dependency": {"error_rate", "latency_ms", "timeout_rate", "request_rate", "unavailable"},
    "runtime": {"cpu_throttle", "change", "unavailable"},
}
_FRACTIONS = {"utilization", "timeout_rate", "error_rate", "cpu_throttle"}
_BINARY = {"change", "unavailable", "lock_conflict"}


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("invalid investigation probe identifier")
    return value


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _read_samples(
    result: PrometheusRangeResult, scope: dict[str, str], start: float, end: float
) -> tuple[dict, list[tuple[float, float]]]:
    if result.warnings or len(result.series) != 1:
        raise ValueError("investigation probe requires one complete series")
    series = result.series[0]
    labels, values = series.get("metric"), series.get("values")
    if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in scope.items()):
        raise ValueError("investigation probe series is outside scope")
    if not isinstance(values, list) or len(values) != round((end - start) / _STEP) + 1:
        raise ValueError("investigation probe has missing or extra samples")
    signal = scope["signal"]
    samples = []
    for index, sample in enumerate(values):
        if not isinstance(sample, list) or len(sample) != 2:
            raise ValueError("investigation probe sample is malformed")
        timestamp, raw_value = sample
        if type(timestamp) not in (float, int) or not isinstance(raw_value, str):
            raise ValueError("investigation probe sample has invalid types")
        if not math.isfinite(timestamp) or abs(timestamp - (start + index * _STEP)) > 0.001:
            raise ValueError("investigation probe sample is outside its evaluation grid")
        value = float(raw_value)
        if (
            not math.isfinite(value)
            or value < 0
            or (signal in _FRACTIONS and value > 1)
            or (signal in _BINARY and value not in (0, 1))
        ):
            raise ValueError("investigation probe value is outside its signal domain")
        samples.append((start + index * _STEP, value))
    return labels, samples


class _ProbeBatch:
    def __init__(self, client: PrometheusHTTPAPI) -> None:
        self.client = client
        self.lock = Lock()
        self.deadline: float | None = None
        self.cache: dict[str, list[dict]] = {}

    def run(self, key: str, scope: dict[str, str], start: float, end: float) -> list[dict]:
        with self.lock:
            if self.deadline is None:
                self.deadline = time.monotonic() + _TOTAL_TIMEOUT
            if key not in self.cache:
                try:
                    self.cache[key] = [self._collect(scope, start, end)]
                except (ProviderError, ValueError, OverflowError):
                    self.cache[key] = []
            return [dict(item) for item in self.cache[key]]

    def _collect(self, scope: dict[str, str], start: float, end: float) -> dict:
        assert self.deadline is not None
        selectors = ",".join(f"{key}={json.dumps(value)}" for key, value in scope.items())
        metric = f'rca_investigation_{scope["signal"]}{{{selectors}}}'
        # Range response times are evaluation times, so check source freshness in PromQL.
        expression = f"({metric}) and (time() - timestamp({metric}) <= {_FRESHNESS})"
        baseline_end = start - _FRESHNESS - _STEP
        reads = []
        for window_start, window_end in (
            (start, end), (baseline_end - (end - start), baseline_end)
        ):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("investigation probe deadline exhausted")
            result = self.client.query_range(
                expression, start=_iso(window_start), end=_iso(window_end),
                step_seconds=_STEP, timeout_seconds=min(_REQUEST_TIMEOUT, remaining),
            )
            if time.monotonic() >= self.deadline:
                raise ValueError("investigation probe deadline exhausted")
            reads.append(_read_samples(result, scope, window_start, window_end))

        (incident_labels, incident), (baseline_labels, baseline) = reads
        if incident_labels != baseline_labels:
            raise ValueError("investigation probe series changed across windows")
        at, value = max(incident, key=lambda sample: (sample[1], sample[0]))
        identity = json.dumps([scope, start, end], sort_keys=True).encode()
        origin = scope.get("origin")
        return {
            "evidence_id": f"probe-{hashlib.sha256(identity).hexdigest()[:32]}",
            "service": scope["service"],
            "subject": scope["subject"],
            "signal": scope["signal"],
            "source": f"prometheus:{origin}" if origin else "prometheus",
            "at": _iso(at),
            "value": value,
            "baseline": max(sample[1] for sample in baseline),
        }


def build_probes(
    config: dict, *, service: str, start: datetime, end: datetime, prometheus_url: str
) -> dict[str, Callable[[], list[dict]]]:
    """Build lazy probes from services[service], with optional origin per entry.

    Install rca_investigation_<signal> recording metrics with matching cluster_id,
    namespace, environment, service, kind, subject and signal labels. Subjects
    are opaque aliases, including for SQL fingerprints. Configure origin as
    the identifier of the measurement source and use the same origin label
    on its recording metrics. Entries without origin share one source.
    Record lock_conflict as 0 or 1 from directly observed database conflicts.
    Omit rule output when measurements are stale or incomplete.
    The two equally sized windows are compared by peak value. Invalid or
    unavailable reads yield [].
    """
    service = _identifier(service)
    scope = {key: _identifier(config.get(key)) for key in ("cluster_id", "namespace", "environment")}
    services = config.get("services")
    if not isinstance(services, dict):
        raise ValueError("investigation probe services must be an object")
    entries = services.get(service, [])
    if not isinstance(entries, list) or len(entries) > _MAX_PROBES:
        raise ValueError("investigation probe service exceeds configuration limits")
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("investigation probe window requires timezone-aware timestamps")
    first, last = start.timestamp(), end.timestamp()
    if not _STEP <= last - first <= 3600:
        raise ValueError("investigation probe window must span 30 to 3600 seconds")

    grid_start = last - math.floor((last - first) / _STEP) * _STEP
    batch = _ProbeBatch(PrometheusHTTPAPI(
        prometheus_url, transport=BoundedJSONTransport(max_response_bytes=64 * 1024)
    ))
    probes: dict[str, Callable[[], list[dict]]] = {}
    required_fields = {"kind", "subject", "signal"}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() - {"origin"} != required_fields:
            raise ValueError("investigation probe requires kind, subject and signal")
        kind, subject, signal = (_identifier(entry[name]) for name in ("kind", "subject", "signal"))
        if signal not in _SIGNALS.get(kind, ()):
            raise ValueError("unsupported investigation probe kind or signal")
        key = f"{subject}:{signal}"
        if key in probes:
            raise ValueError("duplicate investigation probe key")
        selectors = dict(scope, service=service, kind=kind, subject=subject, signal=signal)
        if "origin" in entry:
            selectors["origin"] = _identifier(entry["origin"])
        probes[key] = partial(batch.run, key, selectors, grid_start, last)
    return probes
