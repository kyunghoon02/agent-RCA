"""Bounded Prometheus reads of operator-installed service recording metrics."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from threading import Lock

from .errors import ProviderError
from .hypothesis_gate import _SIGNALS as _GATE_SIGNALS
from .providers.http import BoundedJSONTransport
from .providers.prometheus import PrometheusHTTPAPI, PrometheusRangeResult

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_SIGNAL_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_MAX_DETAIL_SAMPLES = 3
_STEP = 30
_FRESHNESS = 60
_MAX_PROBES = 12
_MAX_DISCOVERY_SERIES = 48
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
_OPEN_KINDS = {"metric", "log", "trace"}
_FRACTIONS = {"utilization", "timeout_rate", "error_rate", "cpu_throttle", "cache_hit_ratio"}
_BINARY = {"change", "unavailable", "lock_conflict"}
_RUNTIME_SIGNALS = {
    "docker": "unavailable",
    "kubernetes": "unavailable",
    "postgresql": "lock_wait_ms",
}
_RESERVED_DISCOVERY_SIGNALS = _GATE_SIGNALS | set().union(*_SIGNALS.values())


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("invalid investigation probe identifier")
    return value


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _safe_signal(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 64 and bool(_SIGNAL_NAME.fullmatch(value))


def _discovery_settings(config: dict) -> tuple[bool, tuple[str, ...]]:
    discovery = config.get("discovery", {})
    if (
        not isinstance(discovery, dict)
        or discovery.keys() - {"enabled", "signal_prefixes"}
        or type(discovery.get("enabled", False)) is not bool
    ):
        raise ValueError("investigation discovery requires a boolean enabled setting")
    prefixes = discovery.get("signal_prefixes")
    if "signal_prefixes" in discovery and (
        not isinstance(prefixes, list)
        or not 1 <= len(prefixes) <= _MAX_PROBES
        or any(
            not isinstance(prefix, str) or not 2 <= len(prefix) < 64
            or not _safe_signal(prefix.removesuffix("_"))
            for prefix in prefixes
        )
        or len(set(prefixes)) != len(prefixes)
    ):
        raise ValueError("investigation discovery requires concrete signal_prefixes")
    return discovery.get("enabled", False), tuple(prefixes or ())


@dataclass(frozen=True)
class _OpenSignal:
    kind: str
    alias: str
    aggregation: str


def _open_signals(config: dict, service: str) -> dict[str, _OpenSignal]:
    services = config.get("open_signals", {})
    if not isinstance(services, dict):
        raise ValueError("open investigation signals must be an object")
    entries = services.get(service, {})
    if not isinstance(entries, dict) or len(entries) > _MAX_PROBES:
        raise ValueError("open investigation signal allowlist exceeds configuration limits")
    signals = {}
    for signal, entry in entries.items():
        if not _safe_signal(signal) or signal in _GATE_SIGNALS:
            raise ValueError("invalid or reserved open investigation signal")
        if not isinstance(entry, dict) or entry.keys() - {"aggregation"} != {"kind", "alias"}:
            raise ValueError("open investigation signal requires kind and alias")
        kind, alias = entry["kind"], entry["alias"]
        if not isinstance(kind, str) or kind not in _OPEN_KINDS or not _safe_signal(alias):
            raise ValueError("invalid open investigation signal kind or alias")
        aggregation = entry.get("aggregation", "max")
        if aggregation not in ("min", "max"):
            raise ValueError("open investigation signal aggregation must be min or max")
        signals[signal] = _OpenSignal(kind, alias, aggregation)
    return signals


def signal_hints(config: dict, service: str, keys: Sequence[str]) -> dict[str, str]:
    """Map probe keys to operator-defined public aliases for this service."""
    signals = _open_signals(config, _identifier(service))
    hints = {}
    for key in keys:
        subject, _, signal = key.partition(":")
        if _IDENTIFIER.fullmatch(subject) and signal in signals:
            hints[key] = signals[signal].alias
    return hints


def _matchers(scope: dict[str, str]) -> str:
    return ",".join(f"{key}={json.dumps(value)}" for key, value in scope.items())


def _fresh(selector: str) -> str:
    return f"({selector}) and (time() - timestamp({selector}) <= {_FRESHNESS})"


def _metric_name(signal: str) -> str:
    return f"rca_investigation_{signal}"


def _runtime_entries(config: dict, service: str) -> list[dict[str, str]]:
    runtime = config.get("runtime_probes", {})
    if (
        not isinstance(runtime, dict)
        or runtime.keys() - {"enabled", "services"}
        or type(runtime.get("enabled", False)) is not bool
    ):
        raise ValueError("runtime probes require a boolean enabled setting")
    if not runtime.get("enabled"):
        return []
    services = runtime.get("services", {})
    if not isinstance(services, dict):
        raise ValueError("runtime probe services must be an object")
    entries = services.get(service, [])
    if not isinstance(entries, list) or len(entries) > _MAX_PROBES:
        raise ValueError("runtime probe service exceeds configuration limits")
    scopes = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"kind", "subject", "origin"}:
            raise ValueError("runtime probe requires kind, subject and origin")
        kind, subject, origin = (_identifier(entry[key]) for key in ("kind", "subject", "origin"))
        if kind not in _RUNTIME_SIGNALS:
            raise ValueError("unsupported runtime probe kind")
        scopes.append(dict(kind=kind, subject=subject, origin=origin, signal=_RUNTIME_SIGNALS[kind]))
    return scopes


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


def _discover(
    client: PrometheusHTTPAPI,
    scope: dict[str, str],
    signals: dict[str, _OpenSignal],
    prefixes: tuple[str, ...],
    end: float,
) -> dict[str, dict[str, str]]:
    # Each branch binds the metric name and signal label before matching the
    # freshness vector, whose timestamp() result drops the metric name.
    branches = []
    for signal, spec in sorted(signals.items()):
        matchers = _matchers(dict(scope, kind=spec.kind, signal=signal))
        selector = f"{_metric_name(signal)}{{{matchers}}}"
        branches.append(f"({_fresh(selector)})")
    if prefixes:
        prefix_pattern = "|".join(prefixes)
        signal_pattern = f"({prefix_pattern})[a-z0-9_]*"
        kind_pattern = "|".join(sorted(_OPEN_KINDS))
        selector = (
            f'{{{_matchers(scope)},__name__=~"{_metric_name(signal_pattern)}",'
            f'signal=~"{signal_pattern}",kind=~"{kind_pattern}"}}'
        )
        branches.append(f"({_fresh(selector)})")
    deadline = time.monotonic() + _REQUEST_TIMEOUT
    try:
        result = client.query_range(
            " or ".join(branches), start=_iso(end), end=_iso(end), step_seconds=_STEP,
            timeout_seconds=_REQUEST_TIMEOUT,
        )
    except (ProviderError, ValueError, OverflowError):
        return {}
    if time.monotonic() >= deadline or result.warnings or len(result.series) > _MAX_DISCOVERY_SERIES:
        return {}

    candidates = {}
    ambiguous = set()
    for series in result.series:
        labels = series.get("metric")
        if not isinstance(labels, dict):
            continue
        try:
            kind, subject, signal = (
                _identifier(labels.get(name)) for name in ("kind", "subject", "signal")
            )
            spec = signals.get(signal)
            if spec is not None:
                if kind != spec.kind:
                    continue
            elif (
                kind not in _OPEN_KINDS or not _safe_signal(signal)
                or signal in _RESERVED_DISCOVERY_SIGNALS or not signal.startswith(prefixes)
            ):
                continue
            selectors = dict(scope, kind=kind, subject=subject, signal=signal)
            if "origin" in labels:
                selectors["origin"] = _identifier(labels["origin"])
            if labels != dict(selectors, __name__=_metric_name(signal)):
                continue
            _read_samples(PrometheusRangeResult((series,)), selectors, end, end)
        except (ValueError, OverflowError):
            continue
        key = f"{subject}:{signal}"
        if key in candidates:
            ambiguous.add(key)
        candidates[key] = selectors
    ordered = sorted(
        candidates.keys() - ambiguous, key=lambda key: (candidates[key]["signal"] not in signals, key),
    )
    return {key: candidates[key] for key in ordered}


@dataclass(frozen=True)
class _Probe:
    scope: dict[str, str]
    aggregation: str = "max"
    canonical: bool = False
    discovered: bool = False


class _ProbeBatch:
    def __init__(self, client: PrometheusHTTPAPI, detail_sink: Callable | None = None) -> None:
        self.client = client
        self.detail_sink = detail_sink
        self.lock = Lock()
        self.deadline: float | None = None
        self.cache: dict[str, list[dict]] = {}

    def run(
        self, key: str, probe: _Probe, start: float, end: float,
    ) -> list[dict]:
        detail = None
        with self.lock:
            if self.deadline is None:
                self.deadline = time.monotonic() + _TOTAL_TIMEOUT
            if key not in self.cache:
                try:
                    observation, attributes, samples = self._collect(probe, start, end)
                    self.cache[key] = [observation]
                    detail = (dict(observation), attributes, samples)
                except (ProviderError, ValueError, OverflowError):
                    self.cache[key] = []
            rows = [dict(item) for item in self.cache[key]]
        if detail is not None and self.detail_sink is not None:
            self.detail_sink(*detail)
        return rows

    def _collect(
        self, probe: _Probe, start: float, end: float,
    ) -> tuple[dict, dict, list[dict]]:
        assert self.deadline is not None
        scope = probe.scope
        name = _metric_name(scope["signal"])
        metric = f"{name}{{{_matchers(scope)}}}"
        # Range response times are evaluation times, so check source freshness in PromQL.
        baseline_end = start - _FRESHNESS - _STEP
        reads = []
        runtime = scope["kind"] in _RUNTIME_SIGNALS
        for window_start, window_end in (
            (start, end), (baseline_end - (end - start), baseline_end)
        ):
            expression = _fresh(metric)
            if runtime:
                expression += f" and (timestamp({metric}) >= {window_start})"
                # Allow a scrape to arrive within each window before evaluating it.
                window_start += _STEP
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
        if probe.canonical and incident_labels != dict(scope, __name__=name):
            raise ValueError("investigation probe series differs from canonical labels")
        direction = -1 if probe.aggregation == "min" else 1
        extremes = sorted(
            incident, key=lambda sample: (direction * sample[1], sample[0]), reverse=True,
        )[:_MAX_DETAIL_SAMPLES]
        at, value = extremes[0]
        baseline_value = max(baseline, key=lambda sample: direction * sample[1])[1]
        identity = json.dumps([scope, start, end], sort_keys=True).encode()
        origin = scope.get("origin")
        observation = {
            "evidence_id": f"probe-{hashlib.sha256(identity).hexdigest()[:32]}",
            "service": scope["service"],
            "subject": scope["subject"],
            "signal": scope["signal"],
            "source": f"prometheus:{origin}" if origin else "prometheus",
            "at": _iso(at),
            "value": value,
            "baseline": baseline_value,
        }
        attributes = {
            "kind": scope["kind"],
            "signal": scope["signal"],
            "aggregation": probe.aggregation,
            "sample_count": len(incident),
            "baseline_count": len(baseline),
            "truncated": len(incident) > len(extremes),
        }
        samples = [{"at": _iso(timestamp), "value": level} for timestamp, level in sorted(extremes)]
        return observation, attributes, samples


def build_probes(
    config: dict, *, service: str, start: datetime, end: datetime, prometheus_url: str,
    detail_sink: Callable[[dict, dict, list[dict]], None] | None = None,
) -> dict[str, Callable[[], list[dict]]]:
    """Build lazy probes from services[service], with optional origin per entry.

    Install rca_investigation_<signal> recording metrics with matching cluster_id,
    namespace, environment, service, kind, subject and signal labels. Subjects
    are opaque aliases, including for SQL fingerprints. Configure origin as
    the identifier of the measurement source and use the same origin label
    on its recording metrics. Entries without origin share one source.
    Record lock_conflict as 0 or 1 from directly observed database conflicts.
    Omit rule output when measurements are stale or incomplete.
    The two equally sized windows are compared by peak value by default. Invalid or
    unavailable reads yield [].

    For metric/log/trace kinds, use operator-allowlisted aggregate signals in
    open_signals[service]. Set a signal's aggregation to "min" to compare both
    windows by minimum value for explicit and discovered probes.
    Set discovery.enabled to true to look up fresh,
    canonical recording series at the window end and fill unused probe slots.
    Discovered series must carry exactly the scope, kind, subject and signal
    labels, plus the metric name and optional origin. Aggregate log counts and
    span durations upstream before exposing them as recording metrics.
    Add discovery.signal_prefixes to discover unregistered metric/log/trace
    signals for configured services. Prefixes match the signal suffix after
    rca_investigation_ literally. Unregistered signals use max aggregation.
    detail_sink receives each successful observation once per batch with
    counts and up to three extreme incident samples in chronological order.

    To opt in, set runtime_probes.enabled to true and add
    runtime_probes.services[service] entries with kind, subject and origin.
    Use docker and kubernetes with unavailable (0 for running/ready, 1 for
    observed stopped/not ready), and postgresql with lock_wait_ms (observed
    longest active lock wait in milliseconds, 0 after a successful scan with
    no waits). Record these gauges continuously through existing telemetry.
    Emit no sample for an unobserved target or an incomplete collection.
    Runtime series require exactly the canonical labels, including origin.
    Runtime reads start one step into each window and require source samples
    from inside that window. Upstream rules must preserve source freshness,
    including when a scrape or inventory lookup fails.
    """
    client, probes, first, last = _prepare_probes(
        config, service=service, start=start, end=end, prometheus_url=prometheus_url,
    )
    batch = _ProbeBatch(client, detail_sink)
    return {key: partial(batch.run, key, probe, first, last) for key, probe in probes.items()}


def discover_catalog(
    config: dict, *, service: str, start: datetime, end: datetime, prometheus_url: str,
) -> list[dict]:
    """List scoped probes that return complete measurements in both windows."""
    client, probes, first, last = _prepare_probes(
        config, service=service, start=start, end=end, prometheus_url=prometheus_url,
    )
    batch = _ProbeBatch(client)
    return [
        {
            "key": key,
            "kind": probe.scope["kind"],
            "signal": probe.scope["signal"],
            "subject": probe.scope["subject"],
            "discovered": probe.discovered,
        }
        for key, probe in probes.items()
        if batch.run(key, probe, first, last)
    ]


def _prepare_probes(
    config: dict, *, service: str, start: datetime, end: datetime, prometheus_url: str,
) -> tuple[PrometheusHTTPAPI, dict[str, _Probe], float, float]:
    service = _identifier(service)
    scope = {key: _identifier(config.get(key)) for key in ("cluster_id", "namespace", "environment")}
    scope["service"] = service
    services = config.get("services")
    if not isinstance(services, dict):
        raise ValueError("investigation probe services must be an object")
    entries = services.get(service, [])
    if not isinstance(entries, list) or len(entries) > _MAX_PROBES:
        raise ValueError("investigation probe service exceeds configuration limits")
    signals = _open_signals(config, service)
    discovery_enabled, prefixes = _discovery_settings(config)
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("investigation probe window requires timezone-aware timestamps")
    first, last = start.timestamp(), end.timestamp()
    if not _STEP <= last - first <= 3600:
        raise ValueError("investigation probe window must span 30 to 3600 seconds")

    grid_start = last - math.floor((last - first) / _STEP) * _STEP
    client = PrometheusHTTPAPI(
        prometheus_url, transport=BoundedJSONTransport(max_response_bytes=64 * 1024)
    )
    probes: dict[str, _Probe] = {}
    required_fields = {"kind", "subject", "signal"}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() - {"origin"} != required_fields:
            raise ValueError("investigation probe requires kind, subject and signal")
        kind, subject, signal = (_identifier(entry[name]) for name in ("kind", "subject", "signal"))
        spec = signals.get(signal)
        aggregation = "max"
        if signal not in _SIGNALS.get(kind, ()):
            if spec is None or spec.kind != kind:
                raise ValueError("unsupported investigation probe kind or signal")
            aggregation = spec.aggregation
        key = f"{subject}:{signal}"
        if key in probes:
            raise ValueError("duplicate investigation probe key")
        selectors = dict(scope, kind=kind, subject=subject, signal=signal)
        if "origin" in entry:
            selectors["origin"] = _identifier(entry["origin"])
        probes[key] = _Probe(selectors, aggregation=aggregation)
    runtime = _runtime_entries(config, service) if service in services else []
    if len(probes) + len(runtime) > _MAX_PROBES:
        raise ValueError("investigation probe service exceeds configuration limits")
    for entry in runtime:
        key = f'{entry["subject"]}:{entry["signal"]}'
        if key in probes:
            raise ValueError("duplicate investigation probe key")
        probes[key] = _Probe(dict(scope, **entry), canonical=True)
    prefixes = prefixes if service in services else ()
    if discovery_enabled and (signals or prefixes) and len(probes) < _MAX_PROBES:
        for key, selectors in _discover(client, scope, signals, prefixes, last).items():
            if key not in probes:
                spec = signals.get(selectors["signal"])
                probes[key] = _Probe(
                    selectors, aggregation=spec.aggregation if spec else "max",
                    canonical=True, discovered=True,
                )
            if len(probes) == _MAX_PROBES:
                break
    return client, probes, grid_start, last
