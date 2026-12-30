#!/usr/bin/env python3
"""Claim durable Incidents and collect bounded Evidence, in-cluster or standalone."""

from __future__ import annotations

import atexit
import json
import os
import signal
import ssl
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol

from incident_platform.collectors import (
    CollectionRun,
    CollectorOrchestrator,
    CollectorSpec,
    IncidentCollectionService,
)
from incident_platform.discovery import DiscoveryRepository, DiscoveryScope
from incident_platform.discovery_krca import KRCADiscovery
from incident_platform.errors import WorkLeaseLost
from incident_platform.evidence import EvidenceWindow, ResourceScope, format_time, parse_time
from incident_platform.incident_work import (
    IncidentLocalizationWorkRepository,
    IncidentCollectionWorkRepository,
    IncidentWorkClaim,
    validate_claim_request,
)
from incident_platform.localization import IncidentLocalizationService
from incident_platform.krca_pipeline import (
    KRCAGuidedIncidentLocalizationService,
    KRCAGuidedLocalizationPlan,
)
from incident_platform.localization_collection import (
    LOCALIZATION_COLLECTORS,
    MAX_ADDITIONAL_SERVICES,
)
from incident_platform.krca_runtime import (
    KRCARuntimeConfig,
    KRCARuntimeProfile,
    load_krca_runtime_config,
)
from incident_platform.postgresql import (
    COLLECTION_WORK_CHANNEL,
    LOCALIZATION_WORK_CHANNEL,
    PostgreSQLIncidentLocalizationWorkRepository,
    PostgreSQLIncidentRepository,
    PostgreSQLIncidentWorkRepository,
    ReusableConnectionFactory,
    WorkNotificationListener,
    apply_migrations,
)
from incident_platform.postgresql_recovery import PostgreSQLRecoveryRepository
from incident_platform.postgresql_stategraph import PostgreSQLStateGraphRepository
from incident_platform.projectors import (
    DeploymentChangeEvidenceProjector,
    HubbleNetworkFlowEvidenceProjector,
    KRCAPIEdgeEvidenceProjector,
    KubernetesEvidenceProjector,
    LokiKernelOOMEvidenceProjector,
    NetworkPolicyPathEvidenceProjector,
    PrometheusMetricEvidenceProjector,
    PrometheusWorkloadMetricEvidenceProjector,
    ServiceChangeEvidenceProjector,
    SLIEntrypointEvidenceProjector,
)
from incident_platform.providers.change import DeploymentHistoryProvider
from incident_platform.providers.http import BoundedJSONTransport
from incident_platform.providers.hubble import HubbleCLIClient, HubbleNetworkFlowProvider
from incident_platform.providers.kubernetes import (
    KubernetesHTTPAPI,
    KubernetesIncidentProvider,
    KubernetesInventoryProvider,
    KubernetesResourceSpec,
    KubernetesStateProvider,
)
from incident_platform.providers.loki import LokiHTTPAPI, LokiKernelOOMProvider
from incident_platform.providers.network_policy import (
    NetworkEvidenceCollector, NetworkPolicyPathProvider, load_network_paths,
)
from incident_platform.providers.prometheus import (
    PrometheusHTTPAPI,
    PrometheusMetricProvider,
    PrometheusQuerySpec,
    PrometheusWorkloadMetricProvider,
)
from incident_platform.recovery import RecoveryPolicy, RecoveryVerifier
from incident_platform.repository import IncidentRepository
from incident_platform.resolution import (
    EntityResolutionRequest,
    ResolvedIncidentLocalizationService,
    ServiceToEntityResolver,
)
from incident_platform.sli import SLIAssessmentRequest


UTC = timezone.utc
# Collector statuses and Evidence are stored in this order.
_COLLECTOR_ORDER = (
    "kubernetes",
    "prometheus",
    "prometheus-workload",
    "loki-kernel-oom",
    "hubble",
    "deployment",
)


def _required_environment(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _required_secret_environment(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise ValueError(f"{name} is required")
    return value


def _boolean_environment(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return normalized == "true"


@dataclass(frozen=True)
class IncidentWorkerRuntimeConfig:
    worker_id: str
    cluster_id: str
    target_namespace: str
    poll_interval_seconds: float
    lease_seconds: int
    max_attempts: int
    provider_timeout_seconds: float
    max_evidence_items: int
    kubernetes_api_server: str
    kubernetes_token_file: str
    kubernetes_ca_file: str
    prometheus_base_url: str
    loki_base_url: str
    hubble_server: str
    krca_config_path: str
    localization_max_candidates: int
    localization_max_entities: int
    localization_max_depth: int
    postgres_host: str
    postgres_port: int
    postgres_database: str
    postgres_username: str
    postgres_password: str
    network_paths_config_path: str = ""
    idle_poll_interval_seconds: float = 30.0
    # False runs without a cluster: Kubernetes, deployment, kernel OOM and Hubble
    # collection all need its API, and the adapter's Services replace its inventory.
    kubernetes_enabled: bool = True
    # Reads the SLIs again after an operator recorded a recovery action.
    recovery_verification_enabled: bool = False
    recovery_policy: RecoveryPolicy = RecoveryPolicy()
    discovery_environment: str = ""

    def __post_init__(self) -> None:
        validate_claim_request(
            self.worker_id,
            datetime(2000, 1, 1, tzinfo=UTC),
            timedelta(seconds=self.lease_seconds),
            self.max_attempts,
        )
        if not 0.5 <= self.poll_interval_seconds <= 60:
            raise ValueError("worker poll interval must be between 0.5 and 60 seconds")
        if not self.poll_interval_seconds <= self.idle_poll_interval_seconds <= 300:
            raise ValueError(
                "worker idle poll interval must be between the poll interval "
                "and 300 seconds"
            )
        if not 30 <= self.lease_seconds <= 1800:
            raise ValueError("worker lease must be between 30 and 1800 seconds")
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("worker max attempts must be between 1 and 10")
        if not 1 <= self.provider_timeout_seconds <= self.lease_seconds / 2:
            raise ValueError("provider timeout must fit safely inside the work lease")
        if not 8 <= self.max_evidence_items <= 100:
            raise ValueError("worker Evidence budget must be between 8 and 100")
        if not 2 <= self.localization_max_candidates <= 99:
            raise ValueError("localization candidates must be between 2 and 99")
        if not 1 <= self.localization_max_entities <= 1000:
            raise ValueError("localization entities must be between 1 and 1000")
        if not 0 <= self.localization_max_depth <= 16:
            raise ValueError("localization depth must be between 0 and 16")
        if not 1 <= self.postgres_port <= 65535:
            raise ValueError("PostgreSQL port is invalid")
        if not self.krca_config_path.strip():
            raise ValueError("KRCA config path is required")
        if not self.kubernetes_enabled and self.network_paths_config_path.strip():
            raise ValueError("network path collection requires Kubernetes collection")

    @classmethod
    def from_environment(cls) -> "IncidentWorkerRuntimeConfig":
        # An explicit switch, so a cluster deployment that loses an endpoint
        # setting still fails to start instead of silently collecting less.
        kubernetes_enabled = _boolean_environment(
            "INCIDENT_WORKER_KUBERNETES_ENABLED", True
        )
        return cls(
            kubernetes_enabled=kubernetes_enabled,
            discovery_environment=(
                _required_environment("DISCOVERY_ENVIRONMENT")
                if _boolean_environment("INCIDENT_WORKER_DISCOVERY_ENABLED", False)
                else ""
            ),
            recovery_verification_enabled=_boolean_environment(
                "INCIDENT_WORKER_RECOVERY_VERIFICATION_ENABLED", False
            ),
            recovery_policy=RecoveryPolicy(
                stable_seconds=int(
                    os.environ.get("INCIDENT_WORKER_RECOVERY_STABLE_SECONDS", "600")
                ),
                maximum_seconds=int(
                    os.environ.get("INCIDENT_WORKER_RECOVERY_MAX_SECONDS", "3600")
                ),
            ),
            worker_id=os.environ.get("INCIDENT_WORKER_ID", os.environ.get("HOSTNAME", "")),
            cluster_id=_required_environment("INCIDENT_WORKER_CLUSTER_ID"),
            target_namespace=_required_environment("INCIDENT_WORKER_TARGET_NAMESPACE"),
            poll_interval_seconds=float(
                os.environ.get("INCIDENT_WORKER_POLL_INTERVAL_SECONDS", "2")
            ),
            idle_poll_interval_seconds=float(
                os.environ.get("INCIDENT_WORKER_IDLE_POLL_INTERVAL_SECONDS", "30")
            ),
            lease_seconds=int(os.environ.get("INCIDENT_WORKER_LEASE_SECONDS", "120")),
            max_attempts=int(os.environ.get("INCIDENT_WORKER_MAX_ATTEMPTS", "3")),
            provider_timeout_seconds=float(
                os.environ.get("INCIDENT_WORKER_PROVIDER_TIMEOUT_SECONDS", "20")
            ),
            max_evidence_items=int(
                os.environ.get("INCIDENT_WORKER_MAX_EVIDENCE_ITEMS", "32")
            ),
            kubernetes_api_server=os.environ.get(
                "KUBERNETES_API_SERVER", "https://kubernetes.default.svc"
            ),
            kubernetes_token_file=os.environ.get(
                "KUBERNETES_TOKEN_FILE",
                "/var/run/secrets/kubernetes.io/serviceaccount/token",
            ),
            kubernetes_ca_file=os.environ.get(
                "KUBERNETES_CA_FILE",
                "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
            ),
            prometheus_base_url=_required_environment("PROMETHEUS_BASE_URL"),
            loki_base_url=(
                _required_environment("LOKI_BASE_URL")
                if kubernetes_enabled
                else os.environ.get("LOKI_BASE_URL", "").strip()
            ),
            hubble_server=(
                _required_environment("HUBBLE_SERVER") if kubernetes_enabled else ""
            ),
            krca_config_path=_required_environment("INCIDENT_WORKER_KRCA_CONFIG"),
            localization_max_candidates=int(
                os.environ.get("INCIDENT_WORKER_LOCALIZATION_MAX_CANDIDATES", "10")
            ),
            localization_max_entities=int(
                os.environ.get("INCIDENT_WORKER_LOCALIZATION_MAX_ENTITIES", "40")
            ),
            localization_max_depth=int(
                os.environ.get("INCIDENT_WORKER_LOCALIZATION_MAX_DEPTH", "4")
            ),
            postgres_host=_required_environment("POSTGRES_HOST"),
            postgres_port=int(os.environ.get("POSTGRES_PORT", "5432")),
            postgres_database=_required_environment("POSTGRES_DATABASE"),
            postgres_username=_required_environment("POSTGRES_USERNAME"),
            postgres_password=_required_secret_environment("POSTGRES_PASSWORD"),
            network_paths_config_path=os.environ.get("INCIDENT_WORKER_NETWORK_PATHS_CONFIG", ""),
        )


def _postgres_connection_factory(
    config: IncidentWorkerRuntimeConfig,
) -> Callable[[], object]:
    def connect() -> object:
        import psycopg

        return psycopg.connect(
            host=config.postgres_host,
            port=config.postgres_port,
            dbname=config.postgres_database,
            user=config.postgres_username,
            password=config.postgres_password,
            connect_timeout=5,
            application_name="incident-worker",
        )

    return connect


def _prometheus_query_specs(
    krca_config: KRCARuntimeConfig | None = None,
) -> tuple[PrometheusQuerySpec, ...]:
    if krca_config is not None and krca_config.is_service_adapter:
        # A service adapter owns every service-metric name; no built-in rule applies.
        query_spec = krca_config.query_spec
        return tuple(
            PrometheusQuerySpec(
                query_id=query_id,
                expression_template=template,
                namespace_label=query_spec.namespace_label,
                resource_label=query_spec.service_label,
                step_seconds=query_spec.step_seconds,
                max_samples=query_spec.max_samples_per_query,
                peak_fact=peak_fact,
                maximum_scope_slots=query_spec.maximum_scope_slots,
                cluster_label=query_spec.cluster_label,
                cluster_id=query_spec.cluster_id,
            )
            for query_id, template, peak_fact in (
                ("api.request-rate", query_spec.qps_template, "peak_request_rate"),
                (
                    "api.failure-rate",
                    query_spec.failure_rate_template,
                    "peak_failure_rate",
                ),
                (
                    "api.latency-p95-milliseconds",
                    query_spec.latency_template,
                    "peak_latency_milliseconds",
                ),
                (
                    "api.latency-baseline-p95-milliseconds",
                    query_spec.latency_baseline_template,
                    "peak_baseline_latency_milliseconds",
                ),
            )
        )
    common = {
        "namespace_label": "namespace",
        "resource_label": "service_name",
        "step_seconds": 15,
        "max_samples": 4000,
    }
    return (
        PrometheusQuerySpec(
            query_id="api.request-rate",
            expression_template="agent_rca_api_request_rate{{scope}}",
            peak_fact="peak_request_rate",
            **common,
        ),
        PrometheusQuerySpec(
            query_id="api.failure-rate",
            expression_template="agent_rca_api_failure_rate{{scope}}",
            peak_fact="peak_failure_rate",
            **common,
        ),
        PrometheusQuerySpec(
            query_id="api.latency-p95-milliseconds",
            expression_template=(
                "agent_rca_api_latency_p95_milliseconds{{scope}} >= 0"
            ),
            peak_fact="peak_latency_milliseconds",
            **common,
        ),
        PrometheusQuerySpec(
            query_id="api.latency-baseline-p95-milliseconds",
            expression_template=(
                "agent_rca_api_latency_baseline_p95_milliseconds{{scope}} >= 0"
            ),
            peak_fact="peak_baseline_latency_milliseconds",
            **common,
        ),
    )


def _prometheus_workload_query_specs(
    krca_config: KRCARuntimeConfig | None = None,
) -> tuple[PrometheusQuerySpec, ...]:
    if krca_config is not None and krca_config.is_service_adapter:
        queries = krca_config.workload_queries
        if queries is None:
            return ()
        query_spec = krca_config.query_spec
        return tuple(
            PrometheusQuerySpec(
                query_id=query_id,
                expression_template=template,
                namespace_label="namespace",
                resource_label="pod",
                subject_kind="Pod",
                uid_label="uid",
                step_seconds=query_spec.step_seconds,
                max_samples=query_spec.max_samples_per_query,
                peak_fact=peak_fact,
                maximum_scope_slots=query_spec.maximum_scope_slots,
                cluster_label=query_spec.cluster_label,
                cluster_id=query_spec.cluster_id,
            )
            for query_id, template, peak_fact in (
                (
                    "memory_working_set_ratio",
                    queries.memory_working_set_ratio,
                    "peak_ratio",
                ),
                ("restart_count_delta", queries.restart_count_delta, "peak_delta"),
            )
        )
    return (
        PrometheusQuerySpec(
            query_id="memory_working_set_ratio",
            expression_template="agent_rca_pod_memory_working_set_ratio{{scope}}",
            namespace_label="namespace",
            resource_label="pod",
            subject_kind="Pod",
            uid_label="uid",
            step_seconds=15,
            max_samples=4000,
            peak_fact="peak_ratio",
        ),
        PrometheusQuerySpec(
            query_id="restart_count_delta",
            expression_template="agent_rca_pod_restart_count_delta{{scope}}",
            namespace_label="namespace",
            resource_label="pod",
            subject_kind="Pod",
            uid_label="uid",
            step_seconds=15,
            max_samples=4000,
            peak_fact="peak_delta",
        ),
    )


class ClaimedIncidentCollectionService(Protocol):
    def collect_claimed_incident(
        self,
        claim: IncidentWorkClaim,
        *,
        work_repository: IncidentCollectionWorkRepository,
        scope: ResourceScope,
        observed_at: Optional[datetime] = None,
    ) -> CollectionRun:
        ...

    def collect_localization_candidates(
        self,
        request: EntityResolutionRequest,
        *,
        profile_id: str,
        service_names: tuple[str, ...],
        max_items: int,
        observed_at: datetime,
    ) -> CollectionRun:
        ...


def _selected_krca_profile(
    incident: Mapping[str, Any],
    config: KRCARuntimeConfig,
) -> Optional[KRCARuntimeProfile]:
    profile_id = incident["alert"]["labels"].get("krca_profile", "").strip()
    if not profile_id:
        return None
    profile = config.profile(profile_id)
    source = incident["source_entity"]
    if source["namespace"] != config.namespace:
        raise ValueError("KRCA profile namespace does not match the Incident")
    if source["kind"] != "Service" or source["name"] != profile.alerting_api.service:
        raise ValueError("KRCA profile alerting Service does not match the Incident")
    config.sli_request(profile, incident)
    return profile


class ProfileAwareIncidentCollectionService:
    """Profile features first; selected downstream workloads before Context freeze."""

    def __init__(
        self,
        repository: IncidentRepository,
        base_specs: tuple[CollectorSpec, ...],
        prometheus_client: PrometheusHTTPAPI,
        krca_config: KRCARuntimeConfig,
        *,
        loki_client: LokiHTTPAPI | None = None,
        provider_timeout_seconds: float = 20.0,
        discovery: KRCADiscovery | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if krca_config.logs is not None and loki_client is None:
            raise ValueError("the adapter declares logs, so LOKI_BASE_URL is required")
        self._loki_client = loki_client
        self._provider_timeout_seconds = provider_timeout_seconds
        self._clock = clock
        self._repository = repository
        self._base_specs = base_specs
        self._prometheus_client = prometheus_client
        self._krca_config = krca_config
        self._discovery = discovery

    def collect_claimed_incident(
        self,
        claim: IncidentWorkClaim,
        *,
        work_repository: IncidentCollectionWorkRepository,
        scope: ResourceScope,
        observed_at: Optional[datetime] = None,
    ) -> CollectionRun:
        incident = self._repository.get(claim.incident_id)
        profile = _selected_krca_profile(incident, self._krca_config)
        specs = list(self._rooted_specs(scope))
        if profile is not None and self._discovery is not None:
            profile = self._discovery.profile(
                incident, profile, cutoff=observed_at or self._clock()
            )
        if profile is not None and (
            profile.dependencies or self._krca_config.is_service_adapter
        ):
            sli = self._krca_config.sli_request(profile, incident)
            specs.append(
                CollectorSpec(
                    "prometheus-api",
                    self._krca_config.provider(self._prometheus_client, profile, sli),
                    timeout_seconds=self._krca_config.collection.timeout_seconds,
                    max_attempts=2,
                    request_scope=ResourceScope(
                        namespace=self._krca_config.namespace,
                        resource_names=profile.resource_names,
                        max_items=self._krca_config.collection.max_evidence_items,
                    ),
                    lookback_seconds=(
                        self._krca_config.collection.window_seconds
                        if sli is None
                        else None
                    ),
                    request_window=(
                        self._krca_config.sli_window(sli) if sli is not None else None
                    ),
                )
            )
            specs.extend(self._change_specs(sli))
        service = IncidentCollectionService(
            self._repository,
            CollectorOrchestrator(tuple(specs)),
            clock=self._clock,
        )
        return service.collect_claimed_incident(
            claim,
            work_repository=work_repository,
            scope=scope,
            observed_at=observed_at,
        )

    def _change_specs(
        self, sli: SLIAssessmentRequest | None
    ) -> tuple[CollectorSpec, ...]:
        """Compare declared metrics and logs over the same interval as the SLI."""

        if sli is None:
            return ()
        providers: dict[str, Any] = {}
        if self._krca_config.signals:
            providers["prometheus-signals"] = self._krca_config.signal_provider(
                self._prometheus_client, sli
            )
        if self._krca_config.logs is not None:
            assert self._loki_client is not None
            providers["logs"] = self._krca_config.log_provider(self._loki_client, sli)
        return tuple(
            CollectorSpec(
                name,
                provider,
                timeout_seconds=self._provider_timeout_seconds,
                max_attempts=1,  # These providers retry each query themselves.
                request_window=self._krca_config.sli_window(sli),
            )
            for name, provider in providers.items()
        )

    def _rooted_specs(self, scope: ResourceScope) -> tuple[CollectorSpec, ...]:
        specs = []
        for spec in self._base_specs:
            if spec.name not in {
                "kubernetes",
                "prometheus-workload",
                "loki-kernel-oom",
                "hubble",
            }:
                specs.append(replace(spec, request_scope=scope))
                continue
            rooted_scope = ResourceScope(
                namespace=scope.namespace,
                resource_names=scope.resource_names,
                resource_name_prefixes=tuple(
                    f"{name}-" for name in scope.resource_names
                ),
                related_resource_kinds=(
                    ("ConfigMap",) if spec.name == "kubernetes" else ()
                ),
                max_items=scope.max_items,
            )
            specs.append(replace(spec, request_scope=rooted_scope))
        return tuple(specs)

    def collect_localization_candidates(
        self,
        request: EntityResolutionRequest,
        *,
        profile_id: str,
        service_names: tuple[str, ...],
        max_items: int,
        observed_at: datetime,
    ) -> CollectionRun:
        incident = self._repository.get(request.incident_id)
        profile = _selected_krca_profile(incident, self._krca_config)
        if profile is not None and self._discovery is not None:
            profile = self._discovery.profile(incident, profile)
        if (
            incident["status"] != "LOCALIZING"
            or profile is None
            or profile.profile_id != profile_id
            or request.service_name != incident["source_entity"]["name"]
            or request.namespace != self._krca_config.namespace
            or request.cluster_id != self._krca_config.cluster_id
            or not 1 <= len(service_names) <= MAX_ADDITIONAL_SERVICES
            or len(set(service_names)) != len(service_names)
            or request.service_name in service_names
            or not set(service_names) <= set(profile.resource_names)
        ):
            raise ValueError(
                "downstream collection is outside the resolved KRCA profile"
            )
        scope = ResourceScope(
            namespace=request.namespace,
            resource_names=service_names,
            max_items=max_items,
        )
        specs = tuple(
            spec
            for spec in (
                *self._rooted_specs(scope),
                *self._change_specs(self._krca_config.sli_request(profile, incident)),
            )
            if spec.name in LOCALIZATION_COLLECTORS
        )
        return CollectorOrchestrator(specs).collect(
            incident_id=request.incident_id,
            window=request.window,
            scope=scope,
            observed_at=observed_at,
        )


def _kubernetes_collector_specs(
    config: IncidentWorkerRuntimeConfig,
    prometheus_client: PrometheusHTTPAPI,
) -> dict[str, CollectorSpec]:
    """Build every collector that reads the cluster or needs its Pod identities."""

    with open(config.kubernetes_token_file, encoding="utf-8") as token_file:
        bearer_token = token_file.read().strip()
    ssl_context = ssl.create_default_context(cafile=config.kubernetes_ca_file)
    kubernetes_client = KubernetesHTTPAPI(
        config.kubernetes_api_server,
        bearer_token=bearer_token,
        transport=BoundedJSONTransport(
            max_response_bytes=4 * 1024 * 1024,
            ssl_context=ssl_context,
        ),
    )
    kubernetes_inventory = KubernetesInventoryProvider(
        kubernetes_client,
        cluster_id=config.cluster_id,
        page_size=100,
        max_raw_resources=500,
    )
    service_events = KubernetesStateProvider(
        kubernetes_client,
        KubernetesResourceSpec("v1", "Service", required=True),
        cluster_id=config.cluster_id,
        include_events=True,
        event_page_size=20,
        max_events=4,
        max_raw_events=100,
    )
    pod_events = KubernetesStateProvider(
        kubernetes_client,
        KubernetesResourceSpec("v1", "Pod", required=True),
        cluster_id=config.cluster_id,
        include_events=True,
        event_page_size=20,
        max_events=8,
        max_raw_events=100,
    )
    required_configmaps = KubernetesStateProvider(
        kubernetes_client,
        KubernetesResourceSpec("v1", "ConfigMap", required=True),
        cluster_id=config.cluster_id,
        include_events=False,
    )
    kubernetes_provider = KubernetesIncidentProvider(
        kubernetes_inventory,
        service_events,
        pod_events,
        required_configmaps,
        max_required_configmaps=16,
    )
    deployment_provider = DeploymentHistoryProvider(
        kubernetes_client,
        cluster_id=config.cluster_id,
        page_size=100,
        max_replica_sets=500,
    )
    loki_kernel_oom_provider = LokiKernelOOMProvider(
        LokiHTTPAPI(config.loki_base_url),
        kubernetes_client,
        cluster_id=config.cluster_id,
        pod_page_size=100,
        max_raw_pods=500,
        max_matches=50,
    )
    hubble_provider = HubbleNetworkFlowProvider(
        HubbleCLIClient(config.hubble_server),
        cluster_id=config.cluster_id,
        max_scoped_resources=8,
        max_raw_flows=500,
    )
    if config.network_paths_config_path:
        hubble_provider = NetworkEvidenceCollector(
            hubble_provider,
            NetworkPolicyPathProvider(HubbleCLIClient(config.hubble_server), prometheus_client,
                load_network_paths(config.network_paths_config_path), cluster_id=config.cluster_id),
        )
    specs = (
        CollectorSpec(
            "kubernetes",
            kubernetes_provider,
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
        ),
        CollectorSpec(
            "loki-kernel-oom",
            loki_kernel_oom_provider,
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
        ),
        CollectorSpec(
            "hubble",
            hubble_provider,
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
            lookback_seconds=900,
        ),
        CollectorSpec(
            "deployment",
            deployment_provider,
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
        ),
    )
    return {spec.name: spec for spec in specs}


def build_collection_service(
    config: IncidentWorkerRuntimeConfig,
    incident_repository: PostgreSQLIncidentRepository,
    krca_config: KRCARuntimeConfig,
    *,
    discovery: KRCADiscovery | None = None,
) -> ProfileAwareIncidentCollectionService:
    prometheus_client = PrometheusHTTPAPI(config.prometheus_base_url)
    specs = {
        "prometheus": CollectorSpec(
            "prometheus",
            PrometheusMetricProvider(
                prometheus_client,
                _prometheus_query_specs(krca_config),
                cluster_id=config.cluster_id,
            ),
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
        )
    }
    workload_specs = _prometheus_workload_query_specs(krca_config)
    if workload_specs:
        specs["prometheus-workload"] = CollectorSpec(
            "prometheus-workload",
            PrometheusWorkloadMetricProvider(
                prometheus_client,
                workload_specs,
                cluster_id=config.cluster_id,
            ),
            timeout_seconds=config.provider_timeout_seconds,
            max_attempts=2,
        )
    if config.kubernetes_enabled:
        specs.update(_kubernetes_collector_specs(config, prometheus_client))
    return ProfileAwareIncidentCollectionService(
        incident_repository,
        tuple(specs[name] for name in _COLLECTOR_ORDER if name in specs),
        prometheus_client,
        krca_config,
        loki_client=(
            LokiHTTPAPI(config.loki_base_url)
            if krca_config.logs is not None and config.loki_base_url
            else None
        ),
        provider_timeout_seconds=config.provider_timeout_seconds,
        discovery=discovery,
    )


class IncidentWorker:
    def __init__(
        self,
        config: IncidentWorkerRuntimeConfig,
        incident_repository: IncidentRepository,
        work_repository: IncidentCollectionWorkRepository,
        collection_service: ClaimedIncidentCollectionService,
        localization_work_repository: IncidentLocalizationWorkRepository | None = None,
        localization_service: ResolvedIncidentLocalizationService | None = None,
        krca_config: KRCARuntimeConfig | None = None,
        krca_localization_service: KRCAGuidedIncidentLocalizationService | None = None,
        *,
        register_services: Callable[..., None] | None = None,
        recovery_verifier: RecoveryVerifier | None = None,
        discovery: KRCADiscovery | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._incidents = incident_repository
        self._work = work_repository
        self._collection = collection_service
        if (localization_work_repository is None) != (localization_service is None):
            raise ValueError(
                "localization work repository and service must be configured together"
            )
        self._localization_work = localization_work_repository
        self._localization = localization_service
        if (krca_config is None) != (krca_localization_service is None):
            raise ValueError(
                "KRCA runtime config and localization service must be configured together"
            )
        self._krca_config = krca_config
        self._krca_localization = krca_localization_service
        self._register_services = register_services
        self._recovery = recovery_verifier
        self._discovery = discovery
        self._clock = clock

    def process_one(self) -> Mapping[str, Any]:
        now = self._clock()
        collection_reaped = self._work.reap_exhausted(
            now=now,
            max_attempts=self._config.max_attempts,
        )
        localization_reaped = 0
        if self._localization_work is not None:
            localization_reaped = self._localization_work.reap_exhausted(
                now=now,
                max_attempts=self._config.max_attempts,
            )
            localization_claim = self._localization_work.claim_next(
                worker_id=self._config.worker_id,
                now=now,
                lease_duration=timedelta(seconds=self._config.lease_seconds),
                max_attempts=self._config.max_attempts,
            )
            if localization_claim is not None:
                return self._process_localization(
                    localization_claim,
                    reaped=collection_reaped + localization_reaped,
                )
        claim = self._work.claim_next(
            worker_id=self._config.worker_id,
            now=now,
            lease_duration=timedelta(seconds=self._config.lease_seconds),
            max_attempts=self._config.max_attempts,
        )
        if claim is None:
            reaped = collection_reaped + localization_reaped
            # Its periods are fixed, so new Incidents can always go first.
            checked = self._recovery.process_one() if self._recovery else None
            return {**(checked or {"status": "IDLE"}), "reaped": reaped}

        incident = claim.incident
        source = incident["source_entity"]
        try:
            if source["namespace"] != self._config.target_namespace:
                raise ValueError("Incident namespace is outside worker scope")
            if source["kind"] != "Service":
                raise ValueError("initial worker supports only Service-scoped Incidents")
            scope = ResourceScope(
                namespace=source["namespace"],
                resource_names=(source["name"],),
                max_items=self._config.max_evidence_items,
            )
            run = self._collection.collect_claimed_incident(
                claim,
                work_repository=self._work,
                scope=scope,
                observed_at=now,
            )
            self._work.complete(
                claim,
                now=self._clock(),
                outcome=run.status,
            )
            return {
                "status": "PROCESSED",
                "stage": "COLLECTION",
                "incident_id": claim.incident_id,
                "attempt": claim.attempt_count,
                "collection_status": run.status,
                "evidence_count": len(run.evidence),
                "collector_statuses": {
                    execution.name: execution.status for execution in run.executions
                },
                "reaped": collection_reaped + localization_reaped,
            }
        except Exception as error:
            error_code = type(error).__name__.upper()
            try:
                self._work.fail(
                    claim,
                    now=self._clock(),
                    error_code=error_code,
                )
            except WorkLeaseLost:
                return self._lease_lost(
                    "COLLECTION", claim, reaped=collection_reaped + localization_reaped
                )
            except Exception:
                return {
                    "status": "FAILURE_PERSISTENCE_FAILED",
                    "stage": "COLLECTION",
                    "incident_id": claim.incident_id,
                    "attempt": claim.attempt_count,
                    "error_code": error_code,
                    "reaped": collection_reaped + localization_reaped,
                }
            return {
                "status": "FAILED",
                "stage": "COLLECTION",
                "incident_id": claim.incident_id,
                "attempt": claim.attempt_count,
                "error_code": error_code,
                "reaped": collection_reaped + localization_reaped,
            }

    @staticmethod
    def _lease_lost(stage: str, claim: Any, *, reaped: int) -> Mapping[str, Any]:
        # Recording a failure needs a live lease too, so every error after the
        # lease is gone ends here and the Incident is left alone: the next claim
        # retries the work, or the reaper fails it once its attempts are exhausted.
        return {
            "status": "LEASE_LOST",
            "stage": stage,
            "incident_id": claim.incident_id,
            "attempt": claim.attempt_count,
            "reaped": reaped,
        }

    def _process_localization(
        self,
        claim: Any,
        *,
        reaped: int,
    ) -> Mapping[str, Any]:
        assert self._localization_work is not None
        assert self._localization is not None
        incident = claim.incident
        source = incident["source_entity"]
        try:
            if source["namespace"] != self._config.target_namespace:
                raise ValueError("Incident namespace is outside worker scope")
            if source["kind"] != "Service":
                raise ValueError("initial worker supports only Service-scoped Incidents")
            frozen_at = self._clock()
            known_end = (
                incident["window"]["recovery_end"]
                or incident["window"]["incident_end"]
            )
            if known_end is not None and parse_time(
                known_end, "Incident.window.end"
            ) <= frozen_at:
                window_end = known_end
            else:
                window_end = format_time(frozen_at)
            resolution_request = EntityResolutionRequest(
                incident_id=claim.incident_id,
                cluster_id=self._config.cluster_id,
                namespace=source["namespace"],
                service_name=source["name"],
                window=EvidenceWindow(
                    start=incident["window"]["baseline_start"],
                    end=window_end,
                ),
                max_candidates=self._config.localization_max_candidates,
            )
            profile = (
                _selected_krca_profile(incident, self._krca_config)
                if self._krca_config is not None
                else None
            )
            if profile is not None and self._discovery is not None:
                profile = self._discovery.profile(incident, profile)
            if self._register_services is not None:
                if profile is not None and self._discovery is not None:
                    services = sorted(set(self._krca_config.service_names) | set(profile.resource_names))
                    self._register_services(claim.incident_id, service_names=services)
                else:
                    self._register_services(claim.incident_id)
            krca_run = None
            if profile is not None and (
                profile.dependencies or self._krca_config.is_service_adapter
            ):
                assert self._krca_localization is not None
                plan = self._krca_localization.plan(
                    resolution_request,
                    profile_id=profile.profile_id,
                    alerting_api=profile.alerting_api,
                    expected_edges={
                        edge.edge_id: (edge.parent, edge.child)
                        for edge in profile.dependencies
                    },
                    evidence=self._incidents.list_evidence(claim.incident_id),
                    max_entities=self._config.localization_max_entities,
                    max_depth=self._config.localization_max_depth,
                )
                self._collect_krca_candidates(claim, plan, profile)
                # Query cutoff precedes collection; Context freeze follows its
                # durable Evidence and completeness checkpoint.
                krca_run = self._krca_localization.freeze(plan, frozen_at=self._clock())
                localization = krca_run.localization
                resolution = (
                    krca_run.source_resolution
                    if krca_run.source_resolution is not None
                    else None
                )
                if resolution is None and krca_run.top_resolution is not None:
                    candidate_count = len(krca_run.top_resolution.resolutions)
                    resolution_status = (
                        "RESOLVED" if krca_run.top_resolution.complete else "NOT_FOUND"
                    )
                else:
                    candidate_count = len(resolution.candidates) if resolution else 0
                    resolution_status = resolution.status if resolution else "NOT_FOUND"
            else:
                run = self._localization.localize_service(
                    resolution_request,
                    frozen_at=frozen_at,
                    max_entities=self._config.localization_max_entities,
                    max_depth=self._config.localization_max_depth,
                )
                localization = run.localization
                candidate_count = len(run.resolution.candidates)
                resolution_status = run.resolution.status
            if localization is None:
                error_code = f"ENTITY_{resolution_status}"
                self._localization_work.fail(
                    claim,
                    now=self._clock(),
                    error_code=error_code,
                )
                return {
                    "status": "FAILED",
                    "stage": "LOCALIZATION",
                    "incident_id": claim.incident_id,
                    "attempt": claim.attempt_count,
                    "error_code": error_code,
                    "candidate_count": candidate_count,
                    "reaped": reaped,
                }
            self._localization_work.complete(
                claim,
                now=self._clock(),
                outcome="SUCCEEDED",
            )
            return {
                "status": "PROCESSED",
                "stage": "LOCALIZATION",
                "incident_id": claim.incident_id,
                "attempt": claim.attempt_count,
                "resolution_method": (
                    krca_run.seed_source
                    if krca_run is not None
                    else run.resolution.method
                ),
                "krca_profile": profile.profile_id if profile is not None else None,
                "krca_stop_reason": (
                    krca_run.feature_run.drilldown.stop_reason
                    if krca_run is not None
                    else None
                ),
                "context_id": localization.context["context_id"],
                "entity_count": localization.context["localization"][
                    "candidate_entities_after"
                ],
                "path_count": len(localization.context["state_paths"]),
                "evidence_count": len(localization.context["evidence_ids"]),
                "reaped": reaped,
            }
        except Exception as error:
            error_code = type(error).__name__.upper()
            try:
                self._localization_work.fail(
                    claim,
                    now=self._clock(),
                    error_code=error_code,
                )
            except WorkLeaseLost:
                return self._lease_lost("LOCALIZATION", claim, reaped=reaped)
            except Exception:
                return {
                    "status": "FAILURE_PERSISTENCE_FAILED",
                    "stage": "LOCALIZATION",
                    "incident_id": claim.incident_id,
                    "attempt": claim.attempt_count,
                    "error_code": error_code,
                    "reaped": reaped,
                }
            return {
                "status": "FAILED",
                "stage": "LOCALIZATION",
                "incident_id": claim.incident_id,
                "attempt": claim.attempt_count,
                "error_code": error_code,
                "reaped": reaped,
            }

    def _collect_krca_candidates(
        self,
        claim: Any,
        plan: KRCAGuidedLocalizationPlan,
        profile: KRCARuntimeProfile,
    ) -> None:
        if not plan.additional_services:
            return
        assert self._localization_work is not None
        selection = {
            "profile_id": profile.profile_id,
            "cluster_id": plan.request.cluster_id,
            "namespace": plan.request.namespace,
            "services": list(plan.additional_services),
            "feature_evidence_ids": sorted(
                (
                    *plan.feature_run.consumed_evidence_ids,
                    *plan.feature_run.unavailable_feature_evidence_ids,
                )
            ),
        }
        checkpoint = self._incidents.get_localization_collection(claim.incident_id)
        if checkpoint is not None:
            # The same Evidence may have been ranked by an earlier release. What was
            # collected then is kept, and the report names the services it lacks.
            if {**checkpoint["selection"], "services": None} != {
                **selection,
                "services": None,
            }:
                raise ValueError("downstream collection checkpoint selection changed")
        else:
            run = self._collection.collect_localization_candidates(
                plan.request,
                profile_id=profile.profile_id,
                service_names=plan.additional_services,
                max_items=self._config.max_evidence_items,
                observed_at=self._clock(),
            )
            self._localization_work.store_collection(
                claim,
                selection=selection,
                window=plan.request.window,
                collector_statuses=run.collector_statuses,
                evidence_items=run.evidence,
                now=self._clock(),
            )
        now = self._clock()
        if now >= claim.lease_expires_at:
            raise WorkLeaseLost("localization work lease expired before Context freeze")
        self._localization_work.renew(
            claim,
            now=now,
            lease_duration=timedelta(seconds=self._config.lease_seconds),
        )


def build_worker(config: IncidentWorkerRuntimeConfig) -> IncidentWorker:
    connect = _postgres_connection_factory(config)
    apply_migrations(connect)
    # The worker polls every few seconds; keep one connection across polls.
    connection_factory = ReusableConnectionFactory(connect)
    atexit.register(connection_factory.close)
    incident_repository = PostgreSQLIncidentRepository(connection_factory)
    work_repository = PostgreSQLIncidentWorkRepository(connection_factory)
    localization_work_repository = PostgreSQLIncidentLocalizationWorkRepository(
        connection_factory
    )
    krca_config = load_krca_runtime_config(
        Path(config.krca_config_path),
        allow_empty_propagation=bool(config.discovery_environment),
    )
    if krca_config.cluster_id != config.cluster_id:
        raise ValueError("KRCA config cluster_id does not match the worker")
    if krca_config.namespace != config.target_namespace:
        raise ValueError("KRCA config namespace does not match the worker")
    if krca_config.collection.timeout_seconds > config.lease_seconds / 2:
        raise ValueError("KRCA collection timeout does not fit inside the work lease")
    discovery = None
    if config.discovery_environment:
        discovery = KRCADiscovery(
            DiscoveryRepository(connection_factory),
            DiscoveryScope(
                config.discovery_environment, config.cluster_id, config.target_namespace
            ),
            krca_config,
            max_depth=config.localization_max_depth,
            max_services=config.localization_max_candidates,
        )
    collection_service = build_collection_service(
        config,
        incident_repository,
        krca_config,
        discovery=discovery,
    )
    graph_repository = PostgreSQLStateGraphRepository(connection_factory)
    resolver = ServiceToEntityResolver(
        graph_repository,
        declared_services=(
            None if config.kubernetes_enabled else krca_config.service_names
        ),
    )
    incident_localization_service = IncidentLocalizationService(
        incident_repository,
        graph_repository,
        (
            DeploymentChangeEvidenceProjector(),
            HubbleNetworkFlowEvidenceProjector(),
            KubernetesEvidenceProjector(),
            LokiKernelOOMEvidenceProjector(),
            NetworkPolicyPathEvidenceProjector(),
            PrometheusMetricEvidenceProjector(),
            PrometheusWorkloadMetricEvidenceProjector(),
            KRCAPIEdgeEvidenceProjector(),
            ServiceChangeEvidenceProjector(),
            SLIEntrypointEvidenceProjector(),
        ),
        own_incident_relations=not config.kubernetes_enabled,
    )
    localization_service = ResolvedIncidentLocalizationService(
        resolver,
        incident_localization_service,
    )
    krca_localization_service = KRCAGuidedIncidentLocalizationService(
        # Discovery candidates can seed KRCA only through validated feature evidence.
        ServiceToEntityResolver(graph_repository) if discovery is not None else resolver,
        incident_localization_service,
    )
    return IncidentWorker(
        config,
        incident_repository,
        work_repository,
        collection_service,
        localization_work_repository,
        localization_service,
        krca_config,
        krca_localization_service,
        register_services=(
            None
            if config.kubernetes_enabled
            else partial(
                incident_localization_service.register_declared_services,
                cluster_id=krca_config.cluster_id,
                namespace=krca_config.namespace,
                service_names=krca_config.service_names,
            )
        ),
        discovery=discovery,
        recovery_verifier=(
            RecoveryVerifier(
                PostgreSQLRecoveryRepository(connection_factory),
                PrometheusHTTPAPI(config.prometheus_base_url),
                krca_config,
                _selected_krca_profile,
                worker_id=config.worker_id,
                lease_duration=timedelta(seconds=config.lease_seconds),
                policy=config.recovery_policy,
            )
            if config.recovery_verification_enabled
            else None
        ),
    )


def build_work_listener(
    config: IncidentWorkerRuntimeConfig,
) -> WorkNotificationListener:
    # LISTEN is session state, so the listener owns a connection of its own.
    return WorkNotificationListener(
        _postgres_connection_factory(config),
        (COLLECTION_WORK_CHANNEL, LOCALIZATION_WORK_CHANNEL),
        on_state_change=_report_listener_state,
    )


def _report_listener_state(unavailable_reason: Optional[str]) -> None:
    if unavailable_reason is None:
        record = {"status": "WORK_LISTENER_READY"}
    else:
        record = {
            "status": "WORK_LISTENER_UNAVAILABLE",
            "error_code": unavailable_reason,
        }
    print(json.dumps(record, sort_keys=True), flush=True)


def main() -> int:
    stop = threading.Event()

    def request_stop(*_: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        config = IncidentWorkerRuntimeConfig.from_environment()
        worker = build_worker(config)
        listener = build_work_listener(config)
    except Exception as error:
        print(
            json.dumps(
                {"status": "STARTUP_FAILED", "error_code": type(error).__name__.upper()},
                sort_keys=True,
            ),
            flush=True,
        )
        return 1

    try:
        while not stop.is_set():
            result = worker.process_one()
            if result["status"] != "IDLE" or result.get("reaped"):
                print(json.dumps(result, sort_keys=True), flush=True)
            if result["status"] == "IDLE":
                # Nothing to do: sleep until work is announced. The idle
                # interval bounds how late expired leases are picked up.
                listener.wait(
                    stop,
                    idle_seconds=config.idle_poll_interval_seconds,
                    retry_seconds=config.poll_interval_seconds,
                )
            else:
                stop.wait(config.poll_interval_seconds)
    finally:
        listener.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
