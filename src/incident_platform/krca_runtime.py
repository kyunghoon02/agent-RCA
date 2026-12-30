"""Strict runtime wiring for versioned KRCA dependency and PromQL profiles."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

import yaml

from .contracts import validate_contract
from .errors import ContractViolation
from .evidence import EvidenceWindow, format_time, parse_time
from .krca import APIRef
from .providers.krca_metrics import (
    APIDependencySpec,
    PrometheusAPIFeatureProvider,
    PrometheusAPIFeatureQuerySpec,
)
from .providers.prometheus import PrometheusQuerySpec, PrometheusRangeClient
from .providers.service_changes import (
    LogCountClient,
    LogCountProvider,
    LogQuerySpec,
    PrometheusSignalProvider,
    SignalSpec,
)
from .service_changes import LogPattern, LogPolicy, SignalPolicy
from .sli import SLIAssessmentPolicy, SLIAssessmentRequest


# Raw counters need the scope in a numerator, a zero-error fallback and a
# denominator; v1.0 profiles keep their single-slot recording-rule templates.
MAXIMUM_ADAPTER_SCOPE_SLOTS = 6
OPERATION_ALERT_LABEL = "operation"
CLUSTER_ALERT_LABEL = "cluster_id"


@dataclass(frozen=True)
class KRCAAlertBinding:
    """One alert name allowed to select a profile, and the SLI it reports."""

    alertname: str
    sli_kind: str


@dataclass(frozen=True)
class KRCAWorkloadQueries:
    memory_working_set_ratio: str
    restart_count_delta: str


@dataclass(frozen=True)
class KRCARuntimeCollectionPolicy:
    window_seconds: int
    timeout_seconds: float
    max_evidence_items: int
    max_edges: int
    max_queries: int


@dataclass(frozen=True)
class KRCARuntimeProfile:
    profile_id: str
    alerting_api: APIRef
    resource_names: Tuple[str, ...]
    dependencies: Tuple[APIDependencySpec, ...]
    alert_bindings: Tuple[KRCAAlertBinding, ...] = ()


@dataclass(frozen=True)
class KRCARuntimeConfig:
    cluster_id: str
    namespace: str
    query_spec: PrometheusAPIFeatureQuerySpec
    collection: KRCARuntimeCollectionPolicy
    profiles: Tuple[KRCARuntimeProfile, ...]
    sli_policy: Optional[SLIAssessmentPolicy] = None
    workload_queries: Optional[KRCAWorkloadQueries] = None
    signals: Tuple[SignalSpec, ...] = ()
    logs: Optional[LogQuerySpec] = None

    @property
    def service_names(self) -> Tuple[str, ...]:
        """Every Service this configuration declares."""

        return tuple(
            sorted({name for item in self.profiles for name in item.resource_names})
        )

    @property
    def is_service_adapter(self) -> bool:
        """Whether this is an opt-in v1.1 adapter with SLI assessment."""

        return self.sli_policy is not None

    def profile(self, profile_id: str) -> KRCARuntimeProfile:
        for profile in self.profiles:
            if profile.profile_id == profile_id:
                return profile
        raise ContractViolation(f"unknown KRCA runtime profile: {profile_id}")

    def provider(
        self,
        client: PrometheusRangeClient,
        profile: KRCARuntimeProfile,
        sli: Optional[SLIAssessmentRequest] = None,
    ) -> PrometheusAPIFeatureProvider:
        return PrometheusAPIFeatureProvider(
            client,
            profile.dependencies,
            self.query_spec,
            cluster_id=self.cluster_id,
            max_edges=self.collection.max_edges,
            max_queries=self.collection.max_queries,
            sli=sli,
        )

    def signal_provider(
        self, client: PrometheusRangeClient, sli: SLIAssessmentRequest
    ) -> PrometheusSignalProvider:
        return PrometheusSignalProvider(
            client, self.signals, sli, cluster_id=self.cluster_id
        )

    def log_provider(
        self, client: LogCountClient, sli: SLIAssessmentRequest
    ) -> LogCountProvider:
        if self.logs is None:
            raise ContractViolation("the adapter declares no logs")
        return LogCountProvider(
            client,
            self.logs,
            sli,
            cluster_id=self.cluster_id,
            step_seconds=self.query_spec.step_seconds,
            max_samples=self.query_spec.max_samples_per_query,
        )

    def sli_request(
        self, profile: KRCARuntimeProfile, incident: Mapping[str, Any]
    ) -> Optional[SLIAssessmentRequest]:
        """Bind an Incident to one SLI, rejecting any alert/profile mismatch."""

        if self.sli_policy is None:
            return None
        labels = incident["alert"]["labels"]
        alert_name = incident["alert"]["name"]
        binding = next(
            (item for item in profile.alert_bindings if item.alertname == alert_name),
            None,
        )
        if binding is None:
            raise ContractViolation("alert is not bound to the selected KRCA profile")
        if labels.get(OPERATION_ALERT_LABEL) != profile.alerting_api.operation:
            raise ContractViolation(
                "alert operation does not match the selected KRCA profile"
            )
        if labels.get(CLUSTER_ALERT_LABEL, self.cluster_id) != self.cluster_id:
            raise ContractViolation(
                "alert cluster does not match the selected KRCA profile"
            )
        return SLIAssessmentRequest(
            alert_name=alert_name,
            sli_kind=binding.sli_kind,
            source=profile.alerting_api,
            incident_start=incident["window"]["incident_start"],
            policy=self.sli_policy,
        )

    def sli_window(self, sli: SLIAssessmentRequest) -> EvidenceWindow:
        """Anchor a bounded window at the alert so late work keeps its baseline."""

        start = parse_time(sli.incident_start, "incident_start") - timedelta(
            seconds=sli.policy.baseline_seconds + sli.policy.onset_lead_seconds
        )
        return EvidenceWindow(
            start=format_time(start),
            end=format_time(start + timedelta(seconds=self.collection.window_seconds)),
        )


def load_krca_runtime_config(
    path: Path, *, allow_empty_propagation: bool = False,
) -> KRCARuntimeConfig:
    """Load schema-valid profiles without accepting endpoint or credential data."""

    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    validate_contract("krca-runtime-config.schema.json", raw)
    if not isinstance(raw, Mapping):
        raise ContractViolation("KRCA runtime configuration must be an object")

    prometheus = _mapping(raw["prometheus"], "prometheus")
    labels = _mapping(prometheus["labels"], "prometheus.labels")
    queries = _mapping(prometheus["queries"], "prometheus.queries")
    is_adapter = raw["schema_version"] == "1.1.0"
    query_spec = PrometheusAPIFeatureQuerySpec(
        failure_rate_template=str(queries["failure_rate"]),
        latency_template=str(queries["latency"]),
        qps_template=str(queries["qps"]),
        latency_baseline_template=str(queries["latency_baseline"]),
        namespace_label=str(labels["namespace"]),
        service_label=str(labels["service"]),
        operation_label=str(labels["operation"]),
        step_seconds=int(prometheus["step_seconds"]),
        max_samples_per_query=int(prometheus["max_samples_per_query"]),
        minimum_aligned_samples=int(prometheus["minimum_aligned_samples"]),
        maximum_time_lag=int(prometheus["maximum_time_lag"]),
        maximum_scope_slots=MAXIMUM_ADAPTER_SCOPE_SLOTS if is_adapter else 1,
        cluster_label=labels.get("cluster"),
        cluster_id=str(raw["cluster_id"]) if labels.get("cluster") else None,
        recent_traffic_template=queries.get("recent_traffic"),
    )

    collection_raw = _mapping(raw["collection"], "collection")
    collection = KRCARuntimeCollectionPolicy(
        window_seconds=int(collection_raw["window_seconds"]),
        timeout_seconds=float(collection_raw["timeout_seconds"]),
        max_evidence_items=int(collection_raw["max_evidence_items"]),
        max_edges=int(collection_raw["max_edges"]),
        max_queries=int(collection_raw["max_queries"]),
    )
    profiles = tuple(_profile(item) for item in raw["profiles"])
    profile_ids = [item.profile_id for item in profiles]
    if len(profile_ids) != len(set(profile_ids)):
        raise ContractViolation("KRCA runtime profile_id values must be unique")
    for profile in profiles:
        if not is_adapter and not allow_empty_propagation and not profile.dependencies:
            raise ContractViolation(
                f"KRCA propagation profile {profile.profile_id} requires dependencies"
            )
        _validate_profile(profile, collection)
    sli_policy = _sli_policy(raw, collection, query_spec) if is_adapter else None
    workload_raw = prometheus.get("workload_queries")

    return KRCARuntimeConfig(
        cluster_id=str(raw["cluster_id"]),
        namespace=str(raw["namespace"]),
        query_spec=query_spec,
        collection=collection,
        profiles=profiles,
        sli_policy=sli_policy,
        workload_queries=(
            KRCAWorkloadQueries(**workload_raw) if workload_raw is not None else None
        ),
        signals=_signals(prometheus.get("signals", ()), query_spec),
        logs=_logs(raw["logs"], raw["cluster_id"]) if "logs" in raw else None,
    )


def _signals(
    raw: Sequence[Mapping[str, Any]], query_spec: PrometheusAPIFeatureQuerySpec
) -> Tuple[SignalSpec, ...]:
    signal_ids = [str(item["signal_id"]) for item in raw]
    if len(signal_ids) != len(set(signal_ids)):
        raise ContractViolation("service signal_id values must be unique")
    try:
        return tuple(
            SignalSpec(
                policy=SignalPolicy(
                    **{key: value for key, value in item.items() if key != "query"}
                ),
                query=PrometheusQuerySpec(
                    query_id=str(item["signal_id"]),
                    expression_template=str(item["query"]),
                    namespace_label=query_spec.namespace_label,
                    resource_label=query_spec.service_label,
                    step_seconds=query_spec.step_seconds,
                    max_samples=query_spec.max_samples_per_query,
                    maximum_scope_slots=query_spec.maximum_scope_slots,
                    cluster_label=query_spec.cluster_label,
                    cluster_id=query_spec.cluster_id,
                ),
            )
            for item in raw
        )
    except ValueError as error:
        raise ContractViolation(f"service signal is invalid: {error}") from error


def _logs(raw: Mapping[str, Any], cluster_id: str) -> LogQuerySpec:
    labels = raw["labels"]
    limits = {
        key: raw[key] for key in ("minimum_matches", "minimum_rate_ratio") if key in raw
    }
    try:
        return LogQuerySpec(
            namespace_label=str(labels["namespace"]),
            service_label=str(labels["service"]),
            patterns=tuple(LogPattern(**item) for item in raw["patterns"]),
            policy=LogPolicy(**limits),
            cluster_label=labels.get("cluster"),
            cluster_id=str(cluster_id) if labels.get("cluster") else None,
        )
    except ValueError as error:
        raise ContractViolation(f"log configuration is invalid: {error}") from error


def _sli_policy(
    raw: Mapping[str, Any],
    collection: KRCARuntimeCollectionPolicy,
    query_spec: PrometheusAPIFeatureQuerySpec,
) -> SLIAssessmentPolicy:
    try:
        values = dict(_mapping(raw["sli"], "sli"))
        if "seasonal_weeks" in values:
            # JSON Schema accepts integral numbers such as 3.0 for an integer field.
            values["seasonal_weeks"] = int(values["seasonal_weeks"])
        policy = SLIAssessmentPolicy(**values)
    except ValueError as error:
        raise ContractViolation(f"KRCA SLI policy is invalid: {error}") from error
    lookback = policy.baseline_seconds + policy.onset_lead_seconds
    if collection.window_seconds <= lookback:
        raise ContractViolation(
            "KRCA collection window must exceed the SLI baseline and onset lead"
        )
    if (
        policy.baseline_seconds
        < policy.minimum_baseline_samples * query_spec.step_seconds
    ):
        raise ContractViolation(
            "KRCA SLI baseline cannot hold its minimum sample count"
        )
    # Seasonal reads use at most one baseline window per query. The stricter
    # collection-window check therefore covers those reads too.
    if (
        collection.window_seconds // query_spec.step_seconds + 1
        > query_spec.max_samples_per_query
    ):
        raise ContractViolation(
            "KRCA collection window exceeds the per-query sample budget"
        )
    return policy


def _profile(raw: Any) -> KRCARuntimeProfile:
    value = _mapping(raw, "profiles[]")
    return KRCARuntimeProfile(
        profile_id=str(value["profile_id"]),
        alerting_api=_api_ref(value["alerting_api"], "alerting_api"),
        resource_names=tuple(str(item) for item in value["resource_names"]),
        dependencies=tuple(
            APIDependencySpec(
                edge_id=str(_mapping(item, "dependencies[]")["edge_id"]),
                parent=_api_ref(
                    _mapping(item, "dependencies[]")["parent"],
                    "dependencies[].parent",
                ),
                child=_api_ref(
                    _mapping(item, "dependencies[]")["child"],
                    "dependencies[].child",
                ),
            )
            for item in value["dependencies"]
        ),
        alert_bindings=tuple(
            KRCAAlertBinding(str(item["alertname"]), str(item["sli"]))
            for item in value.get("alert_bindings", ())
        ),
    )


def _api_ref(raw: Any, field: str) -> APIRef:
    value = _mapping(raw, field)
    return APIRef(str(value["service"]), str(value["operation"]))


def _mapping(raw: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise ContractViolation(f"{field} must be an object")
    return raw


def _validate_profile(
    profile: KRCARuntimeProfile,
    collection: KRCARuntimeCollectionPolicy,
) -> None:
    alert_names = [item.alertname for item in profile.alert_bindings]
    if len(alert_names) != len(set(alert_names)):
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} binds an alert name more than once"
        )
    allowed_services = set(profile.resource_names)
    apis = {
        api
        for edge in profile.dependencies
        for api in (edge.parent, edge.child)
    } or {profile.alerting_api}
    if profile.alerting_api not in apis:
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} alerting API is not in its dependency graph"
        )
    if any(api.service not in allowed_services for api in apis):
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} dependency escapes resource scope"
        )
    if len(profile.dependencies) > collection.max_edges:
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} exceeds the edge budget"
        )
    predicted_queries = PrometheusAPIFeatureProvider._predicted_query_count(
        profile.dependencies
    )
    if predicted_queries > collection.max_queries:
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} exceeds the query budget"
        )
    if len(profile.dependencies) > collection.max_evidence_items:
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} exceeds the Evidence item budget"
        )

    reachable = {profile.alerting_api}
    pending: Sequence[APIDependencySpec] = profile.dependencies
    while pending:
        next_pending = tuple(edge for edge in pending if edge.parent not in reachable)
        for edge in pending:
            if edge.parent in reachable:
                reachable.add(edge.child)
        if len(next_pending) == len(pending):
            break
        pending = next_pending
    if pending:
        raise ContractViolation(
            f"KRCA profile {profile.profile_id} contains a disconnected dependency edge"
        )
