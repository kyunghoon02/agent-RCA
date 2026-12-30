"""Bounded Prometheus feature extraction for KRCA API dependency edges."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import timedelta
from statistics import median
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ..errors import PermanentProviderError, ProviderError, RetryableProviderError
from ..evidence import (
    CollectionRequest,
    EvidenceDraft,
    ProviderBatch,
    format_time,
    parse_time,
)
from ..krca import APIRef
from ..sli import (
    MINIMUM_SEASONAL_WEEKS,
    SEASONAL_WEEK_SECONDS,
    SLI_ASSESSMENT_VERSION,
    SLI_ENTRYPOINT_FEATURE_SET,
    SLI_KINDS,
    UNOBSERVED_REASONS,
    SLIAssessmentPolicy,
    SLIAssessmentRequest,
    compare_sli,
)
from .prometheus import (
    PrometheusRangeClient,
    PrometheusRangeResult,
    _format_timestamp,
    _parse_timestamp,
)


_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RANGE = re.compile(r"\[((?:[0-9]+(?:ms|[smhdwy]))+)(?::[^\]]*)?\]")
_DURATION = re.compile(r"([0-9]+)(ms|[smhdwy])")
_DURATION_SECONDS = {
    "ms": 0.001,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
    "y": 31536000,
}
_QUOTED = re.compile(r"""\"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`""")
# The rate of one plain selector: no offset, no @ and no subquery.
_PLAIN_RATE = re.compile(
    r"\b(?P<function>rate|irate|increase)\s*\(\s*"
    r"(?P<selector>[A-Za-z_:][A-Za-z0-9_:]*\s*(?:\{(?:[^{}]|\{scope\})*\})?"
    r"|\{(?:[^{}]|\{scope\})*\})\s*"
    r"\[[^\]:]+\]\s*\)"
)


@dataclass(frozen=True)
class APIDependencySpec:
    """One allowlisted directed API edge from a versioned dependency source."""

    edge_id: str
    parent: APIRef
    child: APIRef

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{2,63}", self.edge_id):
            raise ValueError("invalid API dependency edge_id")
        if self.parent == self.child:
            raise ValueError("API dependency cannot be a self edge")


@dataclass(frozen=True)
class PrometheusAPIFeatureQuerySpec:
    """Allowlisted PromQL templates and hard limits for API feature extraction."""

    failure_rate_template: str
    latency_template: str
    qps_template: str
    latency_baseline_template: str
    namespace_label: str = "namespace"
    service_label: str = "service"
    operation_label: str = "operation"
    step_seconds: int = 30
    max_samples_per_query: int = 2_000
    minimum_aligned_samples: int = 4
    maximum_time_lag: int = 5
    epsilon: float = 1e-12
    maximum_scope_slots: int = 1
    cluster_label: Optional[str] = None
    cluster_id: Optional[str] = None
    # Traffic of the last moments; derived from the traffic query when not declared.
    recent_traffic_template: Optional[str] = None

    def __post_init__(self) -> None:
        for template in (
            self.failure_rate_template,
            self.latency_template,
            self.qps_template,
            self.latency_baseline_template,
            self.recent_traffic_template,
        ):
            if template is None:
                continue
            if not 1 <= template.count("{scope}") <= self.maximum_scope_slots:
                raise ValueError(
                    "each KRCA PromQL template must contain exactly one {scope} slot"
                    if self.maximum_scope_slots == 1
                    else "each KRCA PromQL template must contain between 1 and "
                    f"{self.maximum_scope_slots} {{scope}} slots"
                )
        if (self.cluster_label is None) != (self.cluster_id is None):
            raise ValueError("cluster_label and cluster_id must be configured together")
        labels = [
            label
            for label in (
                self.namespace_label,
                self.service_label,
                self.operation_label,
                self.cluster_label,
            )
            if label is not None
        ]
        if len(labels) != len(set(labels)):
            raise ValueError("Prometheus scope label names must be distinct")
        for label in labels:
            if not _LABEL_NAME.fullmatch(label):
                raise ValueError(f"invalid Prometheus label name: {label}")
        if self.step_seconds <= 0 or self.max_samples_per_query <= 0:
            raise ValueError("KRCA Prometheus query limits must be positive")
        if self.minimum_aligned_samples < 3:
            raise ValueError("minimum_aligned_samples must be at least 3")
        if self.maximum_time_lag < 0:
            raise ValueError("maximum_time_lag cannot be negative")
        if not math.isfinite(self.epsilon) or self.epsilon <= 0:
            raise ValueError("epsilon must be finite and positive")

    def scoped_expression(self, template: str, namespace: str, api: APIRef) -> str:
        scope = ",".join(
            f"{label}={json.dumps(value)}"
            for label, value in self.expected_labels(namespace, api).items()
        )
        return template.replace("{scope}", scope)

    def expected_labels(self, namespace: str, api: APIRef) -> Dict[str, str]:
        labels = {
            self.namespace_label: namespace,
            self.service_label: api.service,
            self.operation_label: api.operation,
        }
        if self.cluster_label is not None and self.cluster_id is not None:
            labels[self.cluster_label] = self.cluster_id
        return labels

    def template_for(self, metric: str) -> str:
        try:
            return {
                "failure_rate": self.failure_rate_template,
                "latency": self.latency_template,
                "qps": self.qps_template,
                "latency_baseline": self.latency_baseline_template,
            }[metric]
        except KeyError as error:
            raise ValueError(f"unsupported KRCA metric: {metric}") from error

    def recent_traffic_query(self) -> Optional[str]:
        """The template of the last traffic, or None when the adapter cannot tell."""

        return self.recent_traffic_template or recent_rate_template(self.qps_template)

    @property
    def longest_range_seconds(self) -> float:
        """How far back a current sample looks, as far as the queries say.

        A recording rule hides its own range.
        """

        return max(
            (
                sum(
                    int(amount) * _DURATION_SECONDS[unit]
                    for amount, unit in _DURATION.findall(duration)
                )
                for template in (
                    self.failure_rate_template,
                    self.latency_template,
                    self.qps_template,
                    self.recent_traffic_template or "",
                )
                for duration in _RANGE.findall(template)
            ),
            default=0,
        )


def recent_rate_template(template: str) -> Optional[str]:
    """Narrow every rate() of a traffic query to the last raw samples.

    rate(...[2m]) stays positive for up to two minutes after the last request, so
    it cannot show that requests still arrive. 45 seconds hold two samples of a
    15-second scrape even when one is lost. A 30-second scrape may need 60 seconds,
    which counts only next to a sample from the last 30: older ones show the past.

    A query that hides a range anywhere, as a recording rule does, is not narrowed.
    """

    masked = _QUOTED.sub(lambda match: "_" * len(match.group()), template)
    rates = list(_PLAIN_RATE.finditer(masked))
    scoped = sum(match["selector"].count("{scope}") for match in rates)
    if len(rates) != masked.count("[") or scoped != masked.count("{scope}"):
        return None
    parts, position = [], 0
    for match in rates:
        function = match["function"]
        selector = template[match.start("selector") : match.end("selector")].strip()
        parts += [
            template[position : match.start()],
            f"({function}({selector}[45s]) or ({function}({selector}[1m])"
            f" and present_over_time({selector}[30s])))",
        ]
        position = match.end()
    return "".join([*parts, template[position:]])


@dataclass(frozen=True)
class _SeriesObservation:
    samples: Mapping[float, float]
    expression: str
    warnings: Tuple[str, ...]
    truncated: bool


class PrometheusAPIFeatureProvider:
    """Compute Evidence-backed KRCA features without retaining raw samples."""

    feature_set = "krca-api-edge-v1"

    def __init__(
        self,
        client: PrometheusRangeClient,
        dependencies: Sequence[APIDependencySpec],
        query_spec: PrometheusAPIFeatureQuerySpec,
        *,
        cluster_id: Optional[str] = None,
        max_edges: int = 100,
        max_queries: int = 400,
        sli: Optional[SLIAssessmentRequest] = None,
    ) -> None:
        if not dependencies and sli is None:
            raise ValueError(
                "at least one APIDependencySpec is required without an SLI source"
            )
        if max_edges <= 0 or max_queries <= 0:
            raise ValueError("KRCA provider limits must be positive")
        identities = [(item.parent, item.child) for item in dependencies]
        edge_ids = [item.edge_id for item in dependencies]
        if len(identities) != len(set(identities)):
            raise ValueError("API dependency edges must be unique")
        if len(edge_ids) != len(set(edge_ids)):
            raise ValueError("API dependency edge_id values must be unique")
        if cluster_id is not None and not cluster_id.strip():
            raise ValueError("KRCA cluster_id must not be empty")
        if sli is not None and dependencies and sli.source not in {
            api for item in dependencies for api in (item.parent, item.child)
        }:
            raise ValueError("SLI source API is not in the dependency graph")
        self._sli = sli
        self._client = client
        self._dependencies = tuple(dependencies)
        self._query_spec = query_spec
        self._cluster_id = cluster_id
        self._max_edges = max_edges
        self._max_queries = max_queries

    def collect(self, request: CollectionRequest) -> ProviderBatch:
        allowed_services = set(request.scope.resource_names)
        if (
            not self._dependencies
            and self._sli is not None
            and self._sli.source.service in allowed_services
        ):
            return self._collect_entrypoint(self._sli, request)
        selected = tuple(
            edge
            for edge in self._dependencies
            if edge.parent.service in allowed_services
            and edge.child.service in allowed_services
        )
        if not selected:
            return ProviderBatch(
                items=(self._no_dependency_draft(request),),
            )
        if len(selected) > self._max_edges:
            raise PermanentProviderError(
                "configured API dependency set exceeds the edge budget"
            )
        predicted_queries = self._predicted_query_count(selected)
        if predicted_queries > self._max_queries:
            raise PermanentProviderError(
                "configured API dependency set exceeds the query budget"
            )
        if len(selected) > request.scope.max_items:
            raise PermanentProviderError(
                "API edge feature set exceeds the Evidence item budget"
            )

        deadline = time.monotonic() + request.timeout_seconds
        cache: Dict[Tuple[str, APIRef], _SeriesObservation] = {}
        observations = {}
        for edge in selected:
            observations[edge.edge_id] = {
                "parent_failure": self._query(
                    "failure_rate", edge.parent, request, deadline, cache
                ),
                "child_failure": self._query(
                    "failure_rate", edge.child, request, deadline, cache
                ),
                "parent_latency": self._query(
                    "latency", edge.parent, request, deadline, cache
                ),
                "child_latency": self._query(
                    "latency", edge.child, request, deadline, cache
                ),
                "parent_qps": self._query("qps", edge.parent, request, deadline, cache),
                "child_qps": self._query("qps", edge.child, request, deadline, cache),
                "child_baseline": self._query(
                    "latency_baseline", edge.child, request, deadline, cache
                ),
            }
        drafts = []
        partial_reasons = []
        if self._sli is not None and self._sli.policy.seasonal_weeks:
            source_queries = sum(
                (metric, self._sli.source) not in cache
                for metric in (self._sli.sli_kind, "qps")
            )
            predicted_queries += source_queries
            if predicted_queries > self._max_queries:
                raise PermanentProviderError("the entrypoint SLI exceeds the query budget")
            self._query(self._sli.sli_kind, self._sli.source, request, deadline, cache)
            self._query("qps", self._sli.source, request, deadline, cache)
        history = (
            self.read_seasonal_history(self._sli, request, deadline, predicted_queries)
            if self._sli is not None and self._sli.source.service in allowed_services
            else None
        )
        # Every series is read by now, so each can be told from a delay of them all.
        for edge in selected:
            draft, edge_partial = self._edge_draft(
                edge, observations[edge.edge_id], request
            )
            if self._sli is not None:
                facts = self._sli_facts(self._sli, edge, request, deadline, cache, history)
                draft = replace(
                    draft,
                    facts={**draft.facts, "sli_assessment": facts},
                    summary=draft.summary + _unobserved_summary(edge.child, facts),
                )
            drafts.append(draft)
            partial_reasons.extend(edge_partial)
        return self._batch(drafts, partial_reasons, cache)

    def read_api(
        self, api: APIRef, request: CollectionRequest
    ) -> Dict[str, _SeriesObservation]:
        """Read the SLIs and the traffic of one API, checked like any other series."""

        if api.service not in request.scope.resource_names:
            raise PermanentProviderError("the API is outside the requested scope")
        deadline = time.monotonic() + request.timeout_seconds
        cache: Dict[Tuple[str, APIRef], _SeriesObservation] = {}
        return {
            metric: self._query(metric, api, request, deadline, cache)
            for metric in (*SLI_KINDS, "qps")
        }

    def read_recent_traffic(
        self, api: APIRef, request: CollectionRequest
    ) -> Optional[_SeriesObservation]:
        """Read the last traffic at the end of the window, or None without a query."""

        if api.service not in request.scope.resource_names:
            raise PermanentProviderError("the API is outside the requested scope")
        template = self._query_spec.recent_traffic_query()
        if template is None:
            return None
        # A single evaluation at the end: it can neither reach past it nor before
        # the range of the query.
        at_end = replace(request, window=replace(request.window, start=request.window.end))
        expression = self._query_spec.scoped_expression(
            template, request.scope.namespace, api
        )
        result = self._client.query_range(
            expression,
            start=at_end.window.start,
            end=at_end.window.end,
            step_seconds=self._query_spec.step_seconds,
            timeout_seconds=request.timeout_seconds,
        )
        return self._read_series(result, expression, "recent_traffic", api, at_end)

    def read_seasonal_history(
        self,
        sli: SLIAssessmentRequest,
        request: CollectionRequest,
        deadline: float,
        reserved_queries: int,
    ) -> Optional[Dict[int, float]]:
        """Read equal UTC slots from prior weeks within the remaining query budget."""
        policy = sli.policy
        if not policy.seasonal_weeks:
            return None
        medians: Dict[int, float] = {}
        if sli.source.service not in request.scope.resource_names:
            return medians
        metrics = tuple(dict.fromkeys(("qps", "failure_rate", sli.sli_kind)))
        weeks = min(
            policy.seasonal_weeks, (self._max_queries - reserved_queries) // len(metrics)
        )
        if weeks < MINIMUM_SEASONAL_WEEKS:
            return medians
        boundary = parse_time(sli.incident_start, "SLI incident_start") - timedelta(
            seconds=policy.onset_lead_seconds
        )
        step = self._query_spec.step_seconds
        expected = (policy.baseline_seconds + step - 1) // step
        for week in range(1, weeks + 1):
            if time.monotonic() >= deadline:
                break
            start = boundary - timedelta(seconds=week * SEASONAL_WEEK_SECONDS)
            end = start + timedelta(seconds=(expected - 1) * step)
            historical = replace(
                request,
                window=replace(
                    request.window, start=format_time(start), end=format_time(end)
                ),
            )
            observations: Dict[Tuple[str, APIRef], _SeriesObservation] = {}
            try:
                series = {
                    metric: self._query(metric, sli.source, historical, deadline, observations)
                    for metric in metrics
                }
            except ProviderError:
                continue
            if any(item.truncated or item.warnings for item in series.values()):
                continue
            traffic = series["qps"].samples
            failures = series["failure_rate"].samples
            values = series[sli.sli_kind].samples
            eligible = [
                values[at]
                for at in sorted(values.keys() & failures.keys() & traffic.keys())
                if traffic[at] >= policy.minimum_request_rate
                and failures[at] < policy.failure_rate_minimum
            ]
            if (
                len(eligible) >= policy.minimum_baseline_samples
                and len(eligible) / expected >= policy.minimum_coverage
            ):
                medians[week] = median(eligible)
        return medians

    def _collect_entrypoint(
        self, sli: SLIAssessmentRequest, request: CollectionRequest
    ) -> ProviderBatch:
        """Compare the entrypoint with its own baseline when no call is declared."""

        if self._max_queries < 2:
            raise PermanentProviderError(
                "the entrypoint SLI and its traffic exceed the query budget"
            )
        deadline = time.monotonic() + request.timeout_seconds
        cache: Dict[Tuple[str, APIRef], _SeriesObservation] = {}
        self._query(sli.sli_kind, sli.source, request, deadline, cache)
        self._query("qps", sli.source, request, deadline, cache)
        history = self.read_seasonal_history(sli, request, deadline, reserved_queries=2)
        assessment = self._sli_facts(sli, None, request, deadline, cache, history)
        comparison = assessment["source"]["comparison"]
        usable = comparison["status"] != "INSUFFICIENT_DATA"
        draft = EvidenceDraft(
            source="prometheus",
            kind="metric-summary",
            observed_at=request.window.end,
            subject=self._service_subject(request, sli.source.service),
            summary=f"The user-facing SLI was compared for {sli.source.key}.",
            facts={
                "metric": "sli_entrypoint",
                "feature_set": SLI_ENTRYPOINT_FEATURE_SET,
                "result_status": "HAS_DATA" if usable else "INSUFFICIENT_DATA",
                "sli_assessment": assessment,
            },
            provider="prometheus-krca-api-feature-provider",
            query=" ; ".join(item.expression for item in cache.values()),
            locator=(
                f"prometheus://sli/entrypoint/{request.scope.namespace}/"
                f"{sli.source.service}"
            ),
            completeness=1.0 if usable else 0.0,
            confidence=1.0,
        )
        reasons = (
            []
            if usable
            else [
                f"{sli.source.key}: {code.lower()}"
                for code in comparison["reason_codes"]
            ]
        )
        return self._batch([draft], reasons, cache)

    @staticmethod
    def _batch(
        drafts: Sequence[EvidenceDraft],
        reasons: Sequence[str],
        cache: Mapping[Tuple[str, APIRef], _SeriesObservation],
    ) -> ProviderBatch:
        partial_reasons = list(reasons)
        for observation in cache.values():
            if observation.warnings:
                partial_reasons.append(
                    f"Prometheus returned {len(observation.warnings)} warning(s)"
                )
            if observation.truncated:
                partial_reasons.append("Prometheus samples exceeded per-query limit")
        unique_reasons = tuple(dict.fromkeys(partial_reasons))
        if unique_reasons:
            return ProviderBatch(
                items=tuple(drafts),
                status="PARTIAL",
                error="; ".join(unique_reasons),
            )
        return ProviderBatch(items=tuple(drafts))

    def _sli_facts(
        self,
        sli: SLIAssessmentRequest,
        edge: Optional[APIDependencySpec],
        request: CollectionRequest,
        deadline: float,
        cache: Dict[Tuple[str, APIRef], _SeriesObservation],
        history: Optional[Mapping[int, float]],
    ) -> Dict[str, Any]:
        """Compare entrypoint and child SLIs; all series are already budgeted."""

        # The baseline query reads an earlier time and would hide a delay.
        available_until = (
            max(
                (
                    max(item.samples)
                    for (metric, _), item in cache.items()
                    if metric != "latency_baseline" and item.samples
                ),
                default=None,
            )
            if edge is not None
            else None
        )

        def compare(
            api: APIRef, kind: str, seasonal: Optional[Mapping[int, float]] = None
        ) -> Tuple[_SeriesObservation, Dict[str, Any]]:
            series = self._query(kind, api, request, deadline, cache)
            traffic = self._query("qps", api, request, deadline, cache)
            return series, compare_sli(
                kind,
                series.samples,
                traffic.samples,
                start=_timestamp(request.window.start),
                incident_start=_timestamp(sli.incident_start),
                end=_timestamp(request.window.end),
                step_seconds=self._query_spec.step_seconds,
                policy=sli.policy,
                truncated=series.truncated or traffic.truncated,
                available_until=available_until,
                seasonal_medians=seasonal,
            )

        source_series, source = compare(sli.source, sli.sli_kind, history)
        child = {}
        associations = {}
        for kind in SLI_KINDS if edge is not None else ():
            child_series, child[kind] = compare(edge.child, kind)
            associations[kind] = _associate_with_entrypoint(
                source_series.samples,
                child_series.samples,
                source,
                child[kind],
                policy=sli.policy,
                maximum_lag=self._query_spec.maximum_time_lag,
                minimum_samples=self._query_spec.minimum_aligned_samples,
                step_seconds=self._query_spec.step_seconds,
            )
        return {
            "version": SLI_ASSESSMENT_VERSION,
            "alert_name": sli.alert_name,
            "sli_kind": sli.sli_kind,
            "incident_start": sli.incident_start,
            "source": {
                "service": sli.source.service,
                "operation": sli.source.operation,
                "comparison": source,
            },
            "child": child,
            "associations": associations,
            "policy": sli.policy.snapshot(),
        }

    @staticmethod
    def _predicted_query_count(edges: Sequence[APIDependencySpec]) -> int:
        apis = {edge.parent for edge in edges} | {edge.child for edge in edges}
        baseline_apis = {edge.child for edge in edges}
        return len(apis) * 3 + len(baseline_apis)

    def _query(
        self,
        metric: str,
        api: APIRef,
        request: CollectionRequest,
        deadline: float,
        cache: Dict[Tuple[str, APIRef], _SeriesObservation],
    ) -> _SeriesObservation:
        key = (metric, api)
        existing = cache.get(key)
        if existing is not None:
            return existing
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RetryableProviderError("KRCA feature collection deadline exhausted")
        template = self._query_spec.template_for(metric)
        expression = self._query_spec.scoped_expression(
            template, request.scope.namespace, api
        )
        result = self._client.query_range(
            expression,
            start=request.window.start,
            end=request.window.end,
            step_seconds=self._query_spec.step_seconds,
            timeout_seconds=remaining,
        )
        observation = self._read_series(result, expression, metric, api, request)
        cache[key] = observation
        return observation

    def _read_series(
        self,
        result: PrometheusRangeResult,
        expression: str,
        metric: str,
        api: APIRef,
        request: CollectionRequest,
    ) -> _SeriesObservation:
        if len(result.series) > 1:
            raise PermanentProviderError(
                "KRCA Prometheus query returned ambiguous duplicate API series"
            )
        if not result.series:
            return _SeriesObservation({}, expression, result.warnings, False)
        item = result.series[0]
        labels = item.get("metric")
        values = item.get("values")
        if not isinstance(labels, Mapping) or not isinstance(values, list):
            raise PermanentProviderError("KRCA Prometheus series is malformed")
        expected_labels = self._query_spec.expected_labels(
            request.scope.namespace, api
        )
        if any(labels.get(key) != value for key, value in expected_labels.items()):
            raise PermanentProviderError(
                "Prometheus returned an API series outside the requested scope"
            )
        start = _timestamp(request.window.start)
        end = _timestamp(request.window.end)
        samples: Dict[float, float] = {}
        truncated = len(values) > self._query_spec.max_samples_per_query
        for raw_sample in values[: self._query_spec.max_samples_per_query]:
            if not isinstance(raw_sample, list) or len(raw_sample) != 2:
                raise PermanentProviderError("KRCA Prometheus sample is malformed")
            try:
                timestamp = float(raw_sample[0])
                value = float(raw_sample[1])
            except (TypeError, ValueError) as error:
                raise PermanentProviderError(
                    "KRCA Prometheus float sample is malformed"
                ) from error
            if not math.isfinite(timestamp) or not math.isfinite(value):
                raise PermanentProviderError(
                    "KRCA Prometheus sample contains a non-finite value"
                )
            if value < 0 or (metric == "failure_rate" and value > 1):
                raise PermanentProviderError(
                    f"KRCA Prometheus {metric} sample is outside its valid range"
                )
            if timestamp < start or timestamp > end:
                raise PermanentProviderError(
                    "Prometheus returned an API sample outside the requested time window"
                )
            if timestamp in samples:
                raise PermanentProviderError(
                    "KRCA Prometheus series contains a duplicate timestamp"
                )
            samples[timestamp] = value
        return _SeriesObservation(samples, expression, result.warnings, truncated)

    def _edge_draft(
        self,
        edge: APIDependencySpec,
        observations: Mapping[str, _SeriesObservation],
        request: CollectionRequest,
    ) -> Tuple[EvidenceDraft, Tuple[str, ...]]:
        expressions = [item.expression for item in observations.values()]
        missing = sorted(
            key for key, item in observations.items() if not item.samples
        )
        truncated = sorted(
            key for key, item in observations.items() if item.truncated
        )
        if missing or truncated:
            reason_codes = [f"MISSING_{key.upper()}" for key in missing]
            reason_codes.extend(f"TRUNCATED_{key.upper()}" for key in truncated)
            facts = self._base_facts(edge)
            facts.update(
                {
                    "result_status": "INSUFFICIENT_DATA",
                    "reason_codes": reason_codes,
                }
            )
            draft = self._draft(
                edge,
                request,
                facts,
                expressions,
                observed_at=request.window.end,
                completeness=0.0,
            )
            return draft, tuple(
                f"{edge.edge_id}: {reason.lower()}" for reason in reason_codes
            )

        timestamps = sorted(
            set.intersection(
                *(set(item.samples) for item in observations.values())
            )
        )
        if len(timestamps) < self._query_spec.minimum_aligned_samples:
            facts = self._base_facts(edge)
            facts.update(
                {
                    "result_status": "INSUFFICIENT_DATA",
                    "reason_codes": ["TOO_FEW_ALIGNED_SAMPLES"],
                    "aligned_sample_count": len(timestamps),
                }
            )
            return (
                self._draft(
                    edge,
                    request,
                    facts,
                    expressions,
                    observed_at=request.window.end,
                    completeness=0.0,
                ),
                (f"{edge.edge_id}: too few aligned samples",),
            )

        values = {
            key: [item.samples[timestamp] for timestamp in timestamps]
            for key, item in observations.items()
        }
        start_index = _dynamic_window_start(values["parent_failure"])
        reason_codes = []
        if len(timestamps) - start_index < self._query_spec.minimum_aligned_samples:
            start_index = 0
            reason_codes.append("DYNAMIC_WINDOW_TOO_SHORT_FALLBACK_FULL")
        timestamps = timestamps[start_index:]
        values = {key: item[start_index:] for key, item in values.items()}

        failure_correlation, failure_p_value, failure_lag, failure_reason = (
            _maximum_lagged_correlation(
                values["parent_failure"],
                values["child_failure"],
                maximum_lag=self._query_spec.maximum_time_lag,
                minimum_samples=self._query_spec.minimum_aligned_samples,
                with_p_value=True,
            )
        )
        latency_correlation, _, latency_lag, latency_reason = (
            _maximum_lagged_correlation(
                values["parent_latency"],
                values["child_latency"],
                maximum_lag=self._query_spec.maximum_time_lag,
                minimum_samples=self._query_spec.minimum_aligned_samples,
                with_p_value=False,
            )
        )
        reason_codes.extend(failure_reason)
        reason_codes.extend(latency_reason)
        anomaly = _latency_anomaly(
            values["child_latency"],
            values["child_baseline"],
            self._query_spec.epsilon,
        )
        fluctuation, fluctuation_reason = _latency_fluctuation_contribution(
            values["parent_latency"],
            values["child_latency"],
            values["parent_qps"],
            values["child_qps"],
            self._query_spec.epsilon,
        )
        reason_codes.extend(fluctuation_reason)
        reason_codes = list(dict.fromkeys(reason_codes))
        facts = self._base_facts(edge)
        facts.update(
            {
                "result_status": "HAS_DATA",
                "failure_rate_correlation": failure_correlation,
                "failure_rate_p_value": failure_p_value,
                "latency_anomaly": anomaly,
                "latency_fluctuation_contribution": fluctuation,
                "latency_correlation": latency_correlation,
                "computation": {
                    "dynamic_window_start": _format_timestamp(timestamps[0]),
                    "dynamic_window_end": _format_timestamp(timestamps[-1]),
                    "aligned_sample_count": len(timestamps),
                    "maximum_time_lag": self._query_spec.maximum_time_lag,
                    "selected_failure_lag": failure_lag,
                    "selected_latency_lag": latency_lag,
                    "component_range": "0_to_1_except_signed_correlations",
                    "reason_codes": reason_codes,
                },
            }
        )
        completeness = 0.8 if reason_codes else 1.0
        return (
            self._draft(
                edge,
                request,
                facts,
                expressions,
                observed_at=_format_timestamp(timestamps[-1]),
                completeness=completeness,
            ),
            tuple(),
        )

    def _base_facts(self, edge: APIDependencySpec) -> Dict[str, Any]:
        return {
            "metric": "krca_api_edge_features",
            "feature_set": self.feature_set,
            "edge_id": edge.edge_id,
            "parent": {
                "service": edge.parent.service,
                "operation": edge.parent.operation,
            },
            "child": {
                "service": edge.child.service,
                "operation": edge.child.operation,
            },
        }

    def _draft(
        self,
        edge: APIDependencySpec,
        request: CollectionRequest,
        facts: Mapping[str, Any],
        expressions: Sequence[str],
        *,
        observed_at: str,
        completeness: float,
    ) -> EvidenceDraft:
        return EvidenceDraft(
            source="prometheus",
            kind="metric-summary",
            observed_at=observed_at,
            subject=self._service_subject(request, edge.parent.service),
            summary=(
                f"KRCA API edge features were computed for "
                f"{edge.parent.key} -> {edge.child.key}."
            ),
            facts=facts,
            provider="prometheus-krca-api-feature-provider",
            query=" ; ".join(expressions),
            locator=f"prometheus://krca/edge/{edge.edge_id}",
            completeness=completeness,
            confidence=1.0,
        )

    def _service_subject(
        self, request: CollectionRequest, service: str
    ) -> Dict[str, Any]:
        subject = {
            "api_version": "v1",
            "kind": "Service",
            "namespace": request.scope.namespace,
            "name": service,
            "uid": None,
            "exists": True,
        }
        if self._cluster_id is not None:
            subject["cluster_id"] = self._cluster_id
        return subject

    def _no_dependency_draft(self, request: CollectionRequest) -> EvidenceDraft:
        service = request.scope.resource_names[0]
        return EvidenceDraft(
            source="prometheus",
            kind="metric-summary",
            observed_at=request.window.end,
            subject=self._service_subject(request, service),
            summary="No configured API dependency edge matched the bounded scope.",
            facts={
                "metric": "krca_api_edge_features",
                "feature_set": self.feature_set,
                "result_status": "NO_CONFIGURED_EDGE",
                "reason_codes": ["NO_CONFIGURED_EDGE"],
            },
            provider="prometheus-krca-api-feature-provider",
            query="configured API dependency lookup",
            locator=f"prometheus://krca/scope/{request.scope.namespace}/{service}",
            completeness=0.0,
            confidence=1.0,
        )


def _unobserved_summary(child: APIRef, assessment: Mapping[str, Any]) -> str:
    """Warn whoever reads only the summary that a quiet child was not normal."""

    reasons = [
        f"{kind}: {text}"
        for kind, comparison in assessment["child"].items()
        for code, text in UNOBSERVED_REASONS.items()
        if code in comparison["reason_codes"]
    ]
    if not reasons:
        return ""
    return (
        f" {child.key} cannot be judged normal or faulty ({'; '.join(reasons)}); "
        "the loss itself does not prove a cause."
    )


def _timestamp(value: str) -> float:
    return _parse_timestamp(value)


def _dynamic_window_start(values: Sequence[float]) -> int:
    previous_sign: Optional[int] = None
    last_change = 0
    for index in range(1, len(values)):
        difference = values[index] - values[index - 1]
        sign = 1 if difference > 0 else -1 if difference < 0 else 0
        if sign == 0:
            continue
        if previous_sign is not None and sign != previous_sign:
            last_change = index
        previous_sign = sign
    return last_change


def _associate_with_entrypoint(
    source_samples: Mapping[float, float],
    child_samples: Mapping[float, float],
    source: Mapping[str, Any],
    child: Mapping[str, Any],
    *,
    policy: SLIAssessmentPolicy,
    maximum_lag: int,
    minimum_samples: int,
    step_seconds: int,
) -> Dict[str, Any]:
    """Associate a regressed child with a regressed entrypoint, never prove cause.

    Both sides must have regressed on their own. The child must then move with the
    entrypoint and must not start later than it.
    """

    result: Dict[str, Any] = {
        "status": "NOT_EVALUATED",
        "correlation": None,
        "p_value": None,
        "lag_samples": None,
        "onset_offset_seconds": None,
        "reason_codes": [],
    }
    reasons = result["reason_codes"]
    if source["status"] != "DEGRADED":
        reasons.append("ENTRYPOINT_NOT_DEGRADED")
    if child["status"] != "DEGRADED":
        reasons.append("CHILD_NOT_DEGRADED")
    if reasons:
        return result
    # Samples after the entrypoint's last breach describe recovery, not onset.
    cutoff = _timestamp(source["last_breach_at"])
    timestamps = sorted(item for item in source_samples if item <= cutoff)
    aligned = False
    best: Optional[Tuple[float, float, int]] = None
    for lag in range(maximum_lag + 1):
        # Pair by real time, so a missing sample never shifts the tested lag.
        pairs = [
            (source_samples[item], child_samples[item - lag * step_seconds])
            for item in timestamps
            if item - lag * step_seconds in child_samples
        ]
        if len(pairs) < minimum_samples:
            continue
        aligned = True
        value = _pearson([pair[0] for pair in pairs], [pair[1] for pair in pairs])
        if value is not None and (best is None or value > best[0]):
            best = (value, _pearson_two_sided_p_value(value, len(pairs)), lag)
    if not aligned:
        reasons.append("TOO_FEW_ALIGNED_SAMPLES")
        return result
    if best is None:
        reasons.append("CONSTANT_SERIES_CORRELATION_ZEROED")
    correlation, p_value, lag = best or (0.0, 1.0, 0)
    offset = _timestamp(child["onset_at"]) - _timestamp(source["onset_at"])
    result.update(
        correlation=round(correlation, 6),
        p_value=p_value,
        lag_samples=lag,
        onset_offset_seconds=offset,
    )
    if (
        result["correlation"] < policy.association_minimum_correlation
        or p_value > policy.association_significance_alpha
    ):
        reasons.append("CORRELATION_TOO_WEAK")
    if offset > policy.association_onset_tolerance_seconds:
        reasons.append("CHILD_ONSET_AFTER_ENTRYPOINT")
    result["status"] = "NOT_ASSOCIATED" if reasons else "ASSOCIATED"
    return result


def _maximum_lagged_correlation(
    parent: Sequence[float],
    child: Sequence[float],
    *,
    maximum_lag: int,
    minimum_samples: int,
    with_p_value: bool,
) -> Tuple[float, float, int, Tuple[str, ...]]:
    best: Optional[Tuple[float, float, int]] = None
    maximum = min(maximum_lag, len(parent) - minimum_samples)
    for lag in range(maximum + 1):
        parent_values = parent[lag:] if lag else parent
        child_values = child[:-lag] if lag else child
        correlation = _pearson(parent_values, child_values)
        if correlation is None:
            continue
        p_value = (
            _pearson_two_sided_p_value(correlation, len(parent_values))
            if with_p_value
            else 1.0
        )
        candidate = (correlation, p_value, lag)
        if best is None or correlation > best[0]:
            best = candidate
    if best is None:
        return 0.0, 1.0, 0, ("CONSTANT_SERIES_CORRELATION_ZEROED",)
    return best[0], best[1], best[2], tuple()


def _pearson(left: Sequence[float], right: Sequence[float]) -> Optional[float]:
    if len(left) != len(right) or len(left) < 2:
        return None
    left_mean = sum(left) / len(left)
    right_mean = sum(right) / len(right)
    left_delta = [value - left_mean for value in left]
    right_delta = [value - right_mean for value in right]
    denominator = math.sqrt(
        sum(value * value for value in left_delta)
        * sum(value * value for value in right_delta)
    )
    if denominator == 0:
        return None
    result = sum(
        left_value * right_value
        for left_value, right_value in zip(left_delta, right_delta)
    ) / denominator
    return max(-1.0, min(1.0, result))


def _pearson_two_sided_p_value(correlation: float, sample_count: int) -> float:
    if sample_count < 3:
        return 1.0
    absolute = abs(correlation)
    if absolute >= 1.0:
        return 0.0
    degrees = sample_count - 2
    t_squared = absolute * absolute * degrees / max(1e-300, 1 - absolute * absolute)
    x = degrees / (degrees + t_squared)
    return max(0.0, min(1.0, _regularized_beta(x, degrees / 2.0, 0.5)))


def _regularized_beta(x: float, a: float, b: float) -> float:
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    front = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    if x < (a + 1) / (a + b + 2):
        return front * _beta_continued_fraction(a, b, x) / a
    return 1 - front * _beta_continued_fraction(b, a, 1 - x) / b


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    maximum_iterations = 200
    epsilon = 3e-14
    minimum = 1e-300
    qab = a + b
    qap = a + 1
    qam = a - 1
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < minimum:
        d = minimum
    d = 1.0 / d
    result = d
    for iteration in range(1, maximum_iterations + 1):
        even = 2 * iteration
        coefficient = iteration * (b - iteration) * x / (
            (qam + even) * (a + even)
        )
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        result *= d * c
        coefficient = -(a + iteration) * (qab + iteration) * x / (
            (a + even) * (qap + even)
        )
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        delta = d * c
        result *= delta
        if abs(delta - 1.0) < epsilon:
            break
    return result


def _latency_anomaly(
    current: Sequence[float], baseline: Sequence[float], epsilon: float
) -> float:
    values = [
        abs(current_value - baseline_value) / max(abs(current_value), epsilon)
        for current_value, baseline_value in zip(current, baseline)
    ]
    return min(1.0, max(0.0, sum(values) / len(values)))


def _latency_fluctuation_contribution(
    parent_latency: Sequence[float],
    child_latency: Sequence[float],
    parent_qps: Sequence[float],
    child_qps: Sequence[float],
    epsilon: float,
) -> Tuple[float, Tuple[str, ...]]:
    parent_qps_average = sum(parent_qps) / len(parent_qps)
    if parent_qps_average <= epsilon:
        return 0.0, ("ZERO_PARENT_QPS_FLUCTUATION_ZEROED",)
    parent_variation = sum(
        abs(parent_latency[index] - parent_latency[index - 1])
        for index in range(1, len(parent_latency))
    )
    if parent_variation <= epsilon:
        return 0.0, ("ZERO_PARENT_LATENCY_VARIATION_FLUCTUATION_ZEROED",)
    child_variation = sum(
        abs(child_latency[index] - child_latency[index - 1])
        for index in range(1, len(child_latency))
    )
    child_qps_average = max(0.0, sum(child_qps) / len(child_qps))
    contribution = (
        child_qps_average / max(parent_qps_average, epsilon)
    ) * (child_variation / parent_variation)
    return min(1.0, max(0.0, contribution)), tuple()
