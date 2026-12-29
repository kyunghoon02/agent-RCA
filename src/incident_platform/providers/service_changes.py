"""Collect the runtime metrics and log counts that an adapter declares."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    TypeVar,
)

from ..errors import PermanentProviderError, RetryableProviderError
from ..evidence import CollectionRequest, EvidenceDraft, ProviderBatch, format_time
from ..service_changes import (
    LOG_FEATURE_SET,
    LOG_UNIT,
    SIGNAL_FEATURE_SET,
    ComparisonWindow,
    LogPattern,
    LogPolicy,
    SignalPolicy,
    compare_log_counts,
    compare_signal,
    unavailable,
)
from ..sli import SLIAssessmentRequest
from .prometheus import PrometheusQuerySpec, PrometheusRangeClient, _parse_timestamp


_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QUERY_ATTEMPTS = 2
# Judged as written, because a float would already be rounded. Loki counts in floats,
# which are exact for every number of this length.
_COUNT = re.compile(r"[0-9]{1,15}")
_Result = TypeVar("_Result")
_Number = TypeVar("_Number", int, float)


@dataclass(frozen=True)
class SignalSpec:
    """One declared metric: its scoped query and what counts as a change."""

    policy: SignalPolicy
    query: PrometheusQuerySpec


@dataclass(frozen=True)
class LogQuerySpec:
    """The labels that select a service's lines, and the patterns to count."""

    namespace_label: str
    service_label: str
    patterns: Tuple[LogPattern, ...]
    policy: LogPolicy
    cluster_label: Optional[str] = None
    cluster_id: Optional[str] = None

    def __post_init__(self) -> None:
        labels = [
            label
            for label in (self.namespace_label, self.service_label, self.cluster_label)
            if label is not None
        ]
        if len(labels) != len(set(labels)) or any(
            not _LABEL_NAME.fullmatch(label) for label in labels
        ):
            raise ValueError("log label names must be valid and distinct")
        if (self.cluster_label is None) != (self.cluster_id is None):
            raise ValueError("log cluster_label and cluster_id go together")
        pattern_ids = [item.pattern_id for item in self.patterns]
        if len(pattern_ids) != len(set(pattern_ids)):
            raise ValueError("log pattern_id values must be unique")
        if not self.patterns:
            raise ValueError("log collection needs a pattern to count")

    def selector(self, namespace: str, services: Sequence[str]) -> str:
        names = "|".join(re.escape(name) for name in services)
        matchers = [
            f"{self.namespace_label}={json.dumps(namespace)}",
            f"{self.service_label}=~{json.dumps(f'^(?:{names})$')}",
        ]
        if self.cluster_label is not None:
            matchers.append(f"{self.cluster_label}={json.dumps(self.cluster_id)}")
        return "{" + ",".join(matchers) + "}"


class LogCountClient(Protocol):
    def count_range(
        self,
        expression: str,
        *,
        start: str,
        end: str,
        step_seconds: int,
        timeout_seconds: float,
    ) -> Tuple[Mapping[str, Any], ...]:
        ...


def _comparison_window(
    request: CollectionRequest,
    sli: SLIAssessmentRequest,
    step_seconds: int,
) -> ComparisonWindow:
    return ComparisonWindow(
        start=_parse_timestamp(request.window.start),
        boundary=_parse_timestamp(sli.incident_start) - sli.policy.onset_lead_seconds,
        end=_parse_timestamp(request.window.end),
        step_seconds=step_seconds,
        minimum_baseline_samples=sli.policy.minimum_baseline_samples,
    )


class _QueryBudget:
    """Run each query on its own, inside a fair share of the collector's time.

    Whatever goes wrong becomes a permanent error of that query alone, so it can
    neither discard finished comparisons nor use up the time of the rest. The shares
    add up to less than the budget, which leaves time to return what was compared.
    """

    def __init__(self, timeout_seconds: float, queries: int) -> None:
        self._deadline = time.monotonic() + timeout_seconds
        self._left = queries

    def run(self, query: Callable[[float], _Result]) -> _Result:
        left, self._left = self._left, self._left - 1
        for attempt in range(1, _QUERY_ATTEMPTS + 1):
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise PermanentProviderError("no collection time was left")
            try:
                return _within(remaining / (left * _QUERY_ATTEMPTS), query)
            except RetryableProviderError as error:
                if attempt == _QUERY_ATTEMPTS:
                    raise PermanentProviderError(str(error)) from error
            except PermanentProviderError:
                raise
            except Exception as error:
                # The text of an unforeseen error may quote the response.
                raise PermanentProviderError(
                    f"unexpected {type(error).__name__}"
                ) from error
        raise AssertionError("unreachable")


def _within(seconds: float, query: Callable[[float], _Result]) -> _Result:
    """Stop waiting after ``seconds``; a socket timeout only limits each read."""

    future: Future[_Result] = Future()

    def run() -> None:
        try:
            future.set_result(query(seconds))
        except BaseException as error:  # noqa: BLE001 - handed to the waiting caller
            future.set_exception(error)

    threading.Thread(target=run, name="service-change-query", daemon=True).start()
    try:
        return future.result(timeout=seconds)
    except TimeoutError as error:
        raise RetryableProviderError("the query exceeded its share of time") from error


def _metric(raw: Any) -> Optional[float]:
    value = float(raw)
    if math.isinf(value):
        raise ValueError("a metric sample must be finite")
    return None if math.isnan(value) else value


def _count(raw: Any) -> int:
    if not isinstance(raw, str) or not _COUNT.fullmatch(raw):
        raise ValueError("a count must be a whole number of lines")
    return int(raw)


def _samples(
    values: Any,
    window: ComparisonWindow,
    maximum: int,
    parse: Callable[[Any], Optional[_Number]],
) -> Dict[float, _Number]:
    if not isinstance(values, list) or len(values) > maximum:
        raise PermanentProviderError("series is malformed or exceeds the sample limit")
    samples: Dict[float, _Number] = {}
    for raw in values:
        try:
            timestamp, value = float(raw[0]), parse(raw[1])
        except (TypeError, ValueError, LookupError) as error:
            raise PermanentProviderError("series sample is malformed") from error
        if value is None:
            continue
        if not window.start <= timestamp <= window.end or timestamp in samples:
            raise PermanentProviderError("series sample is outside its valid range")
        samples[timestamp] = value
    return samples


class _ServiceChangeProvider:
    """Shared Evidence shape: one item per service with every comparison in it."""

    provider_name: str
    source: str
    kind: str
    feature_set: str
    noun: str

    def __init__(self, *, cluster_id: str) -> None:
        if not cluster_id.strip():
            raise ValueError("service change cluster_id must not be empty")
        self._cluster_id = cluster_id

    def _batch(
        self,
        request: CollectionRequest,
        changes: Mapping[str, List[Dict[str, Any]]],
        expressions: Sequence[str],
        partial_reasons: Sequence[str],
        extra_facts: Callable[[str], Mapping[str, Any]],
    ) -> ProviderBatch:
        if len(changes) > request.scope.max_items:
            raise PermanentProviderError("service changes exceed the Evidence budget")
        items = tuple(
            self._draft(request, service, items, expressions, extra_facts(service))
            for service, items in sorted(changes.items())
        )
        reasons = tuple(dict.fromkeys(partial_reasons))
        if reasons:
            return ProviderBatch(items=items, status="PARTIAL", error="; ".join(reasons))
        return ProviderBatch(items=items)

    def _draft(
        self,
        request: CollectionRequest,
        service: str,
        changes: List[Dict[str, Any]],
        expressions: Sequence[str],
        extra_facts: Mapping[str, Any],
    ) -> EvidenceDraft:
        usable = [item for item in changes if item["status"] != "INSUFFICIENT_DATA"]
        changed = [item["change_id"] for item in changes if item["status"] == "CHANGED"]
        return EvidenceDraft(
            source=self.source,
            kind=self.kind,
            observed_at=request.window.end,
            subject={
                "cluster_id": self._cluster_id,
                "api_version": "v1",
                "kind": "Service",
                "namespace": request.scope.namespace,
                "name": service,
                "uid": None,
                "exists": True,
            },
            summary=(
                f"{len(usable)} of {len(changes)} {self.noun} were compared for "
                f"{service}; changed: {', '.join(changed) or 'none'}."
            ),
            facts={
                "feature_set": self.feature_set,
                "result_status": "HAS_DATA" if usable else "INSUFFICIENT_DATA",
                **extra_facts,
                "changes": changes,
            },
            provider=self.provider_name,
            query=" ; ".join(expressions),
            locator=(
                f"{self.source}://service-changes/{request.scope.namespace}/{service}"
            ),
            completeness=round(len(usable) / len(changes), 4) if changes else 0.0,
            confidence=1.0,
        )


class PrometheusSignalProvider(_ServiceChangeProvider):
    """Compare the declared runtime metrics of each service with its baseline."""

    provider_name = "prometheus-service-signal-provider"
    source = "prometheus"
    kind = "metric-summary"
    feature_set = SIGNAL_FEATURE_SET
    noun = "runtime metrics"

    def __init__(
        self,
        client: PrometheusRangeClient,
        signals: Sequence[SignalSpec],
        sli: SLIAssessmentRequest,
        *,
        cluster_id: str,
    ) -> None:
        super().__init__(cluster_id=cluster_id)
        if not signals:
            raise ValueError("at least one service signal is required")
        self._client = client
        self._signals = tuple(signals)
        self._sli = sli

    def collect(self, request: CollectionRequest) -> ProviderBatch:
        budget = _QueryBudget(request.timeout_seconds, len(self._signals))
        services = request.scope.resource_names
        changes: Dict[str, List[Dict[str, Any]]] = {name: [] for name in services}
        expressions = []
        partial = []
        for signal in self._signals:
            policy, query = signal.policy, signal.query
            window = _comparison_window(request, self._sli, query.step_seconds)
            expression = query.scoped_expression(request.scope.namespace, services)
            expressions.append(expression)

            def compare(timeout: float) -> Tuple[Dict[str, Dict[str, Any]], bool]:
                result = self._client.query_range(
                    expression,
                    start=request.window.start,
                    end=request.window.end,
                    step_seconds=query.step_seconds,
                    timeout_seconds=timeout,
                )
                series = self._by_service(query, result.series, request, window)
                compared = {
                    service: compare_signal(policy, series.get(service, {}), window)
                    for service in services
                }
                return compared, bool(result.warnings)

            try:
                compared, warned = budget.run(compare)
            except PermanentProviderError as error:
                # One wrong query must not hide what the others show.
                partial.append(f"{policy.signal_id}: {error}")
                for service in services:
                    changes[service].append(
                        unavailable(policy.signal_id, policy.unit, "QUERY_FAILED")
                    )
                continue
            if warned:
                partial.append(f"{policy.signal_id}: Prometheus returned warnings")
            for service in services:
                changes[service].append(compared[service])
        return self._batch(request, changes, expressions, partial, lambda _: {})

    @staticmethod
    def _by_service(
        query: PrometheusQuerySpec,
        series: Sequence[Mapping[str, Any]],
        request: CollectionRequest,
        window: ComparisonWindow,
    ) -> Dict[str, Dict[float, float]]:
        found: Dict[str, Dict[float, float]] = {}
        for item in series:
            labels = item.get("metric")
            if not isinstance(labels, Mapping) or not query.matches_scope(
                labels, request.scope.namespace
            ):
                raise PermanentProviderError("a series is outside the requested scope")
            service = labels.get(query.resource_label)
            if service not in request.scope.resource_names:
                raise PermanentProviderError("a series is outside the requested scope")
            if service in found:
                raise PermanentProviderError("the query returned two series for a service")
            found[service] = _samples(
                item.get("values"), window, query.max_samples, _metric
            )
        return found


class LogCountProvider(_ServiceChangeProvider):
    """Count matching lines in Loki. The lines themselves are never requested."""

    provider_name = "loki-service-log-count-provider"
    source = "logs"
    kind = "log-pattern"
    feature_set = LOG_FEATURE_SET
    noun = "log patterns"

    def __init__(
        self,
        client: LogCountClient,
        spec: LogQuerySpec,
        sli: SLIAssessmentRequest,
        *,
        cluster_id: str,
        step_seconds: int,
        max_samples: int,
    ) -> None:
        super().__init__(cluster_id=cluster_id)
        self._client = client
        self._spec = spec
        self._sli = sli
        self._step_seconds = step_seconds
        self._max_samples = max_samples

    def collect(self, request: CollectionRequest) -> ProviderBatch:
        # The total comes first: without it an absent match could not be told from
        # absent logs.
        budget = _QueryBudget(request.timeout_seconds, 1 + len(self._spec.patterns))
        services = request.scope.resource_names
        window = _comparison_window(request, self._sli, self._step_seconds)
        times = window.count_times()
        if not times:
            raise PermanentProviderError("the window is shorter than one step")
        selector = self._spec.selector(request.scope.namespace, services)
        # A pattern may quote sensitive text, so Evidence names it by its ID only.
        recorded: List[str] = []

        def counts(
            line_filter: str,
            name: str,
            read: Callable[[Dict[str, Dict[float, int]]], _Result],
        ) -> _Result:
            def expression(shown: str) -> str:
                return (
                    f"sum by ({self._spec.service_label}) (count_over_time("
                    f"{selector}{shown}[{self._step_seconds}s]))"
                )

            def fetch(timeout: float) -> _Result:
                found: Dict[str, Dict[float, int]] = {}
                for item in self._client.count_range(
                    expression(line_filter),
                    start=_time_text(times[0]),
                    end=_time_text(times[-1]),
                    step_seconds=self._step_seconds,
                    timeout_seconds=timeout,
                ):
                    service = item["metric"].get(self._spec.service_label)
                    if service not in services or service in found:
                        raise PermanentProviderError(
                            "a series is outside the requested scope"
                        )
                    samples = _samples(
                        item["values"], window, self._max_samples, _count
                    )
                    if not samples.keys() <= set(times):
                        raise PermanentProviderError(
                            "a count is not on the requested steps"
                        )
                    found[service] = samples
                return read(found)

            recorded.append(expression(name))
            return budget.run(fetch)

        changes: Dict[str, List[Dict[str, Any]]] = {name: [] for name in services}
        partial = []
        lines: Optional[Dict[str, Dict[float, int]]] = None
        try:
            lines = counts("", "", lambda found: found)
        except PermanentProviderError as error:
            partial.append(f"line count: {error}")
        for pattern in self._spec.patterns:
            pattern_id = pattern.pattern_id
            compared = {
                service: unavailable(pattern_id, LOG_UNIT, "QUERY_FAILED")
                for service in services
            }
            if lines is not None:
                logged = lines

                def compare(
                    matched: Dict[str, Dict[float, int]]
                ) -> Dict[str, Dict[str, Any]]:
                    return {
                        service: compare_log_counts(
                            pattern_id,
                            matched.get(service, {}),
                            logged.get(service, {}),
                            window,
                            self._spec.policy,
                        )
                        for service in services
                    }

                try:
                    compared = counts(
                        f" |~ {json.dumps(pattern.match, ensure_ascii=False)}",
                        f" |~ <{pattern_id}>",
                        compare,
                    )
                except PermanentProviderError as error:
                    partial.append(f"{pattern_id}: {error}")
            for service in services:
                changes[service].append(compared[service])

        def line_count(service: str) -> Dict[str, Any]:
            if lines is None:
                return {"line_count": None}
            return {"line_count": sum(lines.get(service, {}).values())}

        return self._batch(request, changes, recorded, partial, line_count)


def _time_text(value: int) -> str:
    return format_time(datetime.fromtimestamp(value, tz=timezone.utc))
