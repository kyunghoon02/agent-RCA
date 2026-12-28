from __future__ import annotations

import copy
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from incident_platform.collectors import (
    CollectionRun,
    CollectorOrchestrator,
    CollectorSpec,
    IncidentCollectionService,
)
from incident_platform.evidence import EvidenceDraft, ProviderBatch, ResourceScope
from incident_platform.incident_work import (
    InMemoryIncidentLocalizationWorkRepository,
    InMemoryIncidentWorkRepository,
)
from incident_platform.localization import IncidentLocalizationService
from incident_platform.krca import APIRef
from incident_platform.krca_pipeline import KRCAGuidedIncidentLocalizationService
from incident_platform.krca_runtime import (
    KRCARuntimeCollectionPolicy,
    KRCARuntimeConfig,
    KRCARuntimeProfile,
)
from incident_platform.projectors import (
    KRCAPIEdgeEvidenceProjector,
    KubernetesEvidenceProjector,
)
from incident_platform.providers.krca_metrics import (
    APIDependencySpec,
    PrometheusAPIFeatureQuerySpec,
)
from incident_platform.incidents import AlertmanagerIngestionService
from incident_platform.repository import InMemoryIncidentRepository
from incident_platform.resolution import (
    ResolvedIncidentLocalizationService,
    ServiceToEntityResolver,
)
from incident_platform.stategraph import InMemoryStateGraphRepository
from tools.run_incident_worker import (
    IncidentWorker,
    IncidentWorkerRuntimeConfig,
    ProfileAwareIncidentCollectionService,
    _prometheus_query_specs,
    _prometheus_workload_query_specs,
)


UTC = timezone.utc
NOW = datetime(2026, 8, 24, 9, 0, tzinfo=UTC)


def config() -> IncidentWorkerRuntimeConfig:
    return IncidentWorkerRuntimeConfig(
        worker_id="worker-runtime-test",
        cluster_id="agent-rca-dev",
        target_namespace="online-boutique",
        poll_interval_seconds=2,
        lease_seconds=120,
        max_attempts=3,
        provider_timeout_seconds=20,
        max_evidence_items=32,
        kubernetes_api_server="https://kubernetes.default.svc",
        kubernetes_token_file="/not-used/token",
        kubernetes_ca_file="/not-used/ca",
        prometheus_base_url="http://prometheus.observability.svc.cluster.local:9090",
        loki_base_url="http://loki-gateway.observability.svc.cluster.local",
        hubble_server="hubble-relay.kube-system.svc.cluster.local:80",
        krca_config_path="config/online-boutique-krca.yaml",
        neo4j_uri="bolt://neo4j:7687",
        neo4j_username="neo4j",
        neo4j_password="test-only",
        neo4j_database="neo4j",
        localization_max_candidates=10,
        localization_max_entities=40,
        localization_max_depth=4,
        postgres_host="postgresql",
        postgres_port=5432,
        postgres_database="agent_rca",
        postgres_username="agent_rca",
        postgres_password="test-only",
    )


def payload(*, source_label: str = "service", krca_profile: str | None = None) -> dict:
    labels = {
        "alertname": "IncidentWorkerRuntime",
        "namespace": "online-boutique",
        source_label: "frontend",
        "severity": "warning",
    }
    if krca_profile is not None:
        labels["krca_profile"] = krca_profile
    return {
        "alerts": [
            {
                "status": "firing",
                "labels": labels,
                "annotations": {},
                "startsAt": "2026-08-24T08:55:00Z",
                "endsAt": "2099-01-01T00:00:00Z",
                "fingerprint": f"worker-runtime-{source_label}",
            }
        ]
    }


def claimed_collection_fixture():
    incidents = InMemoryIncidentRepository()
    incident = AlertmanagerIngestionService(incidents).ingest(payload(), received_at=NOW)[0].incident
    work = InMemoryIncidentWorkRepository(incidents)
    work.enqueue(incident["incident_id"], available_at=NOW)
    claim = work.claim_next(worker_id="scope-test", now=NOW, lease_duration=timedelta(seconds=30), max_attempts=3)
    return incidents, work, claim


class StaticProvider:
    def collect(self, request):
        return ProviderBatch(
            items=(
                EvidenceDraft(
                    source="prometheus",
                    kind="metric-summary",
                    observed_at=request.window.end,
                    subject={
                        "api_version": "v1",
                        "kind": "Service",
                        "namespace": request.scope.namespace,
                        "name": "frontend",
                        "uid": None,
                        "exists": True,
                    },
                    summary="Worker runtime fixture Evidence.",
                    facts={"result_status": "HAS_DATA", "latest": 1.0},
                    provider="worker-runtime-fixture",
                    query="service=frontend",
                    locator="fixture://worker/frontend",
                ),
            )
        )


class KubernetesStaticProvider:
    def collect(self, request):
        return ProviderBatch(
            items=(
                EvidenceDraft(
                    source="kubernetes",
                    kind="resource-state",
                    observed_at=request.window.end,
                    subject={
                        "cluster_id": "agent-rca-dev",
                        "api_version": "v1",
                        "kind": "Service",
                        "namespace": request.scope.namespace,
                        "name": "frontend",
                        "uid": "frontend-service-runtime-test",
                        "exists": True,
                    },
                    summary="Frontend Kubernetes Service was collected.",
                    facts={"result_status": "FOUND", "service_type": "ClusterIP"},
                    provider="worker-runtime-kubernetes-fixture",
                    query="get v1/Service frontend",
                    locator="fixture://kubernetes/Service/frontend",
                ),
            )
        )


class IncidentLookupOnlyRepository:
    def get(self, incident_id):
        return {
            "alert": {"labels": {}},
            "source_entity": {
                "kind": "Service",
                "namespace": "online-boutique",
                "name": "frontend",
            },
        }


class KRCAInsufficientStaticProvider:
    def collect(self, request):
        return ProviderBatch(
            items=(
                EvidenceDraft(
                    source="prometheus",
                    kind="metric-summary",
                    observed_at=request.window.end,
                    subject={
                        "cluster_id": "agent-rca-dev",
                        "api_version": "v1",
                        "kind": "Service",
                        "namespace": request.scope.namespace,
                        "name": "frontend",
                        "uid": None,
                        "exists": True,
                    },
                    summary="KRCA feature data was insufficient.",
                    facts={
                        "metric": "krca_api_edge_features",
                        "feature_set": "krca-api-edge-v1",
                        "edge_id": "frontend-checkout",
                        "parent": {"service": "frontend", "operation": "POST"},
                        "child": {
                            "service": "checkoutservice",
                            "operation": "PlaceOrder",
                        },
                        "result_status": "INSUFFICIENT_DATA",
                        "reason_codes": ["TOO_FEW_ALIGNED_SAMPLES"],
                    },
                    provider="prometheus-krca-api-feature-provider",
                    query="allowlisted fixture query",
                    locator="prometheus://krca/edge/frontend-checkout",
                    completeness=0.0,
                ),
            ),
            status="PARTIAL",
            error="too few aligned samples",
        )


def krca_config() -> KRCARuntimeConfig:
    parent = APIRef("frontend", "POST")
    child = APIRef("checkoutservice", "PlaceOrder")
    return KRCARuntimeConfig(
        cluster_id="agent-rca-dev",
        namespace="online-boutique",
        query_spec=PrometheusAPIFeatureQuerySpec(
            failure_rate_template="failure{{scope}}",
            latency_template="latency{{scope}}",
            qps_template="qps{{scope}}",
            latency_baseline_template="baseline{{scope}}",
        ),
        collection=KRCARuntimeCollectionPolicy(
            window_seconds=900,
            timeout_seconds=30,
            max_evidence_items=4,
            max_edges=4,
            max_queries=16,
        ),
        profiles=(
            KRCARuntimeProfile(
                profile_id="checkout-fixture",
                alerting_api=parent,
                resource_names=("frontend", "checkoutservice"),
                dependencies=(
                    APIDependencySpec("frontend-checkout", parent, child),
                ),
            ),
        ),
    )


class IncidentWorkerRuntimeTests(unittest.TestCase):
    def test_environment_preserves_postgresql_secret_bytes(self) -> None:
        environment = {
            "HOSTNAME": "incident-worker-abc",
            "INCIDENT_WORKER_CLUSTER_ID": "agent-rca-dev",
            "INCIDENT_WORKER_TARGET_NAMESPACE": "online-boutique",
            "PROMETHEUS_BASE_URL": "http://prometheus:9090",
            "LOKI_BASE_URL": "http://loki-gateway",
            "HUBBLE_SERVER": "hubble-relay.kube-system.svc.cluster.local:80",
            "INCIDENT_WORKER_KRCA_CONFIG": "config/online-boutique-krca.yaml",
            "NEO4J_URI": "bolt://neo4j:7687",
            "NEO4J_USERNAME": "neo4j",
            "NEO4J_PASSWORD": "neo4j-password-with-newline\n",
            "POSTGRES_HOST": "postgresql",
            "POSTGRES_DATABASE": "agent_rca",
            "POSTGRES_USERNAME": "agent_rca",
            "POSTGRES_PASSWORD": "password-with-newline\n",
        }
        with patch.dict("os.environ", environment, clear=True):
            runtime = IncidentWorkerRuntimeConfig.from_environment()
        self.assertEqual(runtime.postgres_password, "password-with-newline\n")
        self.assertEqual(
            runtime.neo4j_password, "neo4j-password-with-newline\n"
        )

    def test_idle_poll_interval_defaults_above_the_poll_interval(self) -> None:
        self.assertEqual(config().idle_poll_interval_seconds, 30)
        self.assertEqual(
            replace(config(), idle_poll_interval_seconds=2).idle_poll_interval_seconds,
            2,
        )
        for invalid in (1, 301):
            with self.subTest(idle_poll_interval_seconds=invalid):
                with self.assertRaisesRegex(ValueError, "idle poll interval"):
                    replace(config(), idle_poll_interval_seconds=invalid)

    def test_prometheus_queries_are_fixed_and_service_scoped(self) -> None:
        specs = _prometheus_query_specs()
        self.assertEqual(len(specs), 4)
        self.assertEqual({spec.resource_label for spec in specs}, {"service_name"})
        self.assertTrue(all(spec.expression_template.count("{scope}") == 1 for spec in specs))

    def test_workload_query_is_fixed_uid_backed_and_pod_scoped(self) -> None:
        specs = _prometheus_workload_query_specs()

        self.assertEqual(len(specs), 2)
        self.assertEqual(
            {spec.query_id for spec in specs},
            {"memory_working_set_ratio", "restart_count_delta"},
        )
        self.assertTrue(all(spec.resource_label == "pod" for spec in specs))
        self.assertTrue(all(spec.uid_label == "uid" for spec in specs))
        self.assertTrue(all(spec.subject_kind == "Pod" for spec in specs))
        self.assertEqual(
            {spec.query_id: spec.peak_fact for spec in specs},
            {
                "memory_working_set_ratio": "peak_ratio",
                "restart_count_delta": "peak_delta",
            },
        )

    def test_kubernetes_incident_scope_adds_only_root_derived_prefixes(self) -> None:
        incidents, work, claim = claimed_collection_fixture()
        service = ProfileAwareIncidentCollectionService(
            incidents,
            (CollectorSpec("kubernetes", KubernetesStaticProvider()),),
            object(),
            krca_config(),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        scope = ResourceScope(
            namespace="online-boutique",
            resource_names=("frontend",),
            max_items=32,
        )
        with patch(
            "tools.run_incident_worker.IncidentCollectionService"
        ) as service_factory:
            service_factory.return_value.collect_claimed_incident.return_value = (
                CollectionRun(status="SUCCEEDED", executions=tuple())
            )

            service.collect_claimed_incident(
                claim,
                work_repository=work,
                scope=scope,
                observed_at=NOW,
            )

        forwarded = service_factory.return_value.collect_claimed_incident.call_args
        self.assertIs(forwarded.args[0], claim)
        self.assertIs(forwarded.kwargs["work_repository"], work)
        self.assertEqual(service_factory.call_args.kwargs["clock"](), NOW + timedelta(seconds=1))
        orchestrator = service_factory.call_args.args[1]
        rooted_scope = orchestrator._specs[0].request_scope
        self.assertEqual(rooted_scope.resource_names, ("frontend",))
        self.assertEqual(rooted_scope.resource_name_prefixes, ("frontend-",))
        self.assertEqual(rooted_scope.related_resource_kinds, ("ConfigMap",))
        self.assertEqual(rooted_scope.max_items, 32)

    def test_workload_metric_scope_adds_only_root_derived_prefixes(self) -> None:
        incidents, work, claim = claimed_collection_fixture()
        service = ProfileAwareIncidentCollectionService(
            incidents,
            (CollectorSpec("prometheus-workload", StaticProvider()),),
            object(),
            krca_config(),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        scope = ResourceScope(
            namespace="online-boutique",
            resource_names=("frontend",),
            max_items=32,
        )
        with patch(
            "tools.run_incident_worker.IncidentCollectionService"
        ) as service_factory:
            service_factory.return_value.collect_claimed_incident.return_value = (
                CollectionRun(status="SUCCEEDED", executions=tuple())
            )

            service.collect_claimed_incident(
                claim,
                work_repository=work,
                scope=scope,
                observed_at=NOW,
            )

        forwarded = service_factory.return_value.collect_claimed_incident.call_args
        self.assertIs(forwarded.args[0], claim)
        self.assertIs(forwarded.kwargs["work_repository"], work)
        self.assertEqual(service_factory.call_args.kwargs["clock"](), NOW + timedelta(seconds=1))
        orchestrator = service_factory.call_args.args[1]
        rooted_scope = orchestrator._specs[0].request_scope
        self.assertEqual(rooted_scope.resource_names, ("frontend",))
        self.assertEqual(rooted_scope.resource_name_prefixes, ("frontend-",))
        self.assertEqual(rooted_scope.related_resource_kinds, ())
        self.assertEqual(rooted_scope.max_items, 32)

    def test_kernel_oom_scope_adds_only_root_derived_prefixes(self) -> None:
        incidents, work, claim = claimed_collection_fixture()
        service = ProfileAwareIncidentCollectionService(
            incidents,
            (CollectorSpec("loki-kernel-oom", StaticProvider()),),
            object(),
            krca_config(),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        scope = ResourceScope(
            namespace="online-boutique",
            resource_names=("frontend",),
            max_items=32,
        )
        with patch(
            "tools.run_incident_worker.IncidentCollectionService"
        ) as service_factory:
            service_factory.return_value.collect_claimed_incident.return_value = (
                CollectionRun(status="SUCCEEDED", executions=tuple())
            )

            service.collect_claimed_incident(
                claim,
                work_repository=work,
                scope=scope,
                observed_at=NOW,
            )

        forwarded = service_factory.return_value.collect_claimed_incident.call_args
        self.assertIs(forwarded.args[0], claim)
        self.assertIs(forwarded.kwargs["work_repository"], work)
        self.assertEqual(service_factory.call_args.kwargs["clock"](), NOW + timedelta(seconds=1))
        orchestrator = service_factory.call_args.args[1]
        rooted_scope = orchestrator._specs[0].request_scope
        self.assertEqual(rooted_scope.resource_names, ("frontend",))
        self.assertEqual(rooted_scope.resource_name_prefixes, ("frontend-",))
        self.assertEqual(rooted_scope.related_resource_kinds, ())
        self.assertEqual(rooted_scope.max_items, 32)

    def test_hubble_scope_adds_only_root_derived_prefixes(self) -> None:
        incidents, work, claim = claimed_collection_fixture()
        service = ProfileAwareIncidentCollectionService(
            incidents,
            (CollectorSpec("hubble", StaticProvider()),),
            object(),
            krca_config(),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        scope = ResourceScope(
            namespace="online-boutique",
            resource_names=("frontend",),
            max_items=32,
        )
        with patch(
            "tools.run_incident_worker.IncidentCollectionService"
        ) as service_factory:
            service_factory.return_value.collect_claimed_incident.return_value = (
                CollectionRun(status="SUCCEEDED", executions=tuple())
            )

            service.collect_claimed_incident(
                claim,
                work_repository=work,
                scope=scope,
                observed_at=NOW,
            )

        forwarded = service_factory.return_value.collect_claimed_incident.call_args
        self.assertIs(forwarded.args[0], claim)
        self.assertIs(forwarded.kwargs["work_repository"], work)
        self.assertEqual(service_factory.call_args.kwargs["clock"](), NOW + timedelta(seconds=1))
        orchestrator = service_factory.call_args.args[1]
        rooted_scope = orchestrator._specs[0].request_scope
        self.assertEqual(rooted_scope.resource_names, ("frontend",))
        self.assertEqual(rooted_scope.resource_name_prefixes, ("frontend-",))
        self.assertEqual(rooted_scope.related_resource_kinds, ())
        self.assertEqual(rooted_scope.max_items, 32)

    def test_worker_claims_collects_and_completes_one_service_incident(self) -> None:
        incidents = InMemoryIncidentRepository()
        work = InMemoryIncidentWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(
            payload(), received_at=NOW
        )[0].incident
        work.enqueue(incident["incident_id"], available_at=NOW)
        collection = IncidentCollectionService(
            incidents,
            CollectorOrchestrator(
                [CollectorSpec("prometheus", StaticProvider())]
            ),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        worker = IncidentWorker(
            config(),
            incidents,
            work,
            collection,
            clock=lambda: NOW + timedelta(seconds=1),
        )

        result = worker.process_one()

        self.assertEqual(result["status"], "PROCESSED")
        self.assertEqual(result["collection_status"], "SUCCEEDED")
        self.assertEqual(incidents.get(incident["incident_id"])["status"], "LOCALIZING")
        self.assertEqual(len(incidents.list_evidence(incident["incident_id"])), 1)

    def test_stale_worker_cannot_commit_or_fail_replacement_work(self) -> None:
        incidents = InMemoryIncidentRepository()
        work = InMemoryIncidentWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(payload(), received_at=NOW)[0].incident
        incident_id = incident["incident_id"]
        work.enqueue(incident_id, available_at=NOW)
        clock_value = [NOW]
        snapshots = []
        def snapshot():
            return (incidents.get(incident_id), incidents.list_evidence(incident_id),
                    incidents.list_audit_events(incident_id), copy.deepcopy(work._items[incident_id]))
        class PausingProvider(StaticProvider):
            def collect(provider, request):
                work.claim_next(worker_id="replacement-worker", now=NOW + timedelta(seconds=121),
                                lease_duration=timedelta(seconds=120), max_attempts=3)
                snapshots.append(snapshot())
                clock_value[0] = NOW + timedelta(seconds=122)
                return super().collect(request)
        clock = lambda: clock_value[0]
        collection = IncidentCollectionService(
            incidents, CollectorOrchestrator([CollectorSpec("prometheus", PausingProvider())]), clock=clock,
        )
        worker = IncidentWorker(config(), incidents, work, collection, clock=clock)

        result = worker.process_one()

        self.assertEqual((result["status"], result["stage"]), ("LEASE_LOST", "COLLECTION"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshot(), snapshots[0])
        self.assertEqual(work._items[incident_id]["worker_id"], "replacement-worker")

    def test_collection_that_outlives_its_lease_is_retried_not_failed(self) -> None:
        incidents = InMemoryIncidentRepository()
        work = InMemoryIncidentWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(payload(), received_at=NOW)[0].incident
        incident_id = incident["incident_id"]
        work.enqueue(incident_id, available_at=NOW)
        clock_value = [NOW]
        durations = [timedelta(seconds=121), timedelta(seconds=1)]
        class SlowThenFastProvider(StaticProvider):
            def collect(provider, request):
                clock_value[0] += durations.pop(0)
                return super().collect(request)
        clock = lambda: clock_value[0]
        collection = IncidentCollectionService(
            incidents, CollectorOrchestrator([CollectorSpec("prometheus", SlowThenFastProvider())]), clock=clock,
        )
        worker = IncidentWorker(config(), incidents, work, collection, clock=clock)

        late = worker.process_one()

        self.assertEqual((late["status"], late["attempt"]), ("LEASE_LOST", 1))
        self.assertEqual(incidents.get(incident_id)["status"], "COLLECTING")
        self.assertEqual(incidents.list_evidence(incident_id), [])

        retried = worker.process_one()

        self.assertEqual((retried["status"], retried["attempt"]), ("PROCESSED", 2))
        self.assertEqual(incidents.get(incident_id)["status"], "LOCALIZING")
        self.assertEqual(len(incidents.list_evidence(incident_id)), 1)

    def test_collection_that_always_outlives_its_lease_ends_as_exhausted(self) -> None:
        incidents = InMemoryIncidentRepository()
        work = InMemoryIncidentWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(payload(), received_at=NOW)[0].incident
        incident_id = incident["incident_id"]
        work.enqueue(incident_id, available_at=NOW)
        clock_value = [NOW]
        class AlwaysSlowProvider(StaticProvider):
            def collect(provider, request):
                clock_value[0] += timedelta(seconds=121)
                return super().collect(request)
        clock = lambda: clock_value[0]
        collection = IncidentCollectionService(
            incidents, CollectorOrchestrator([CollectorSpec("prometheus", AlwaysSlowProvider())]), clock=clock,
        )
        worker = IncidentWorker(config(), incidents, work, collection, clock=clock)

        attempts = [worker.process_one() for _ in range(config().max_attempts)]
        final = worker.process_one()

        self.assertEqual({item["status"] for item in attempts}, {"LEASE_LOST"})
        self.assertEqual((final["status"], final["reaped"]), ("IDLE", 1))
        self.assertEqual(incidents.get(incident_id)["status"], "FAILED")
        self.assertEqual(work._items[incident_id]["error_code"], "LEASE_ATTEMPTS_EXHAUSTED")

    def test_worker_finishes_localization_before_claiming_more_collection(self) -> None:
        incidents = InMemoryIncidentRepository()
        collection_work = InMemoryIncidentWorkRepository(incidents)
        localization_work = InMemoryIncidentLocalizationWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(
            payload(), received_at=NOW
        )[0].incident
        collection_work.enqueue(incident["incident_id"], available_at=NOW)
        collection = IncidentCollectionService(
            incidents,
            CollectorOrchestrator(
                [CollectorSpec("kubernetes", KubernetesStaticProvider())]
            ),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        graph = InMemoryStateGraphRepository()
        localization = ResolvedIncidentLocalizationService(
            ServiceToEntityResolver(graph),
            IncidentLocalizationService(
                incidents,
                graph,
                (KubernetesEvidenceProjector(),),
            ),
        )
        worker = IncidentWorker(
            config(),
            incidents,
            collection_work,
            collection,
            localization_work,
            localization,
            clock=lambda: NOW + timedelta(seconds=1),
        )

        collected = worker.process_one()
        evidence = incidents.list_evidence(incident["incident_id"])
        graph.ingest(KubernetesEvidenceProjector().project(evidence[0]).records)
        localization_work.enqueue(
            incident["incident_id"],
            available_at=NOW + timedelta(seconds=1),
        )
        localized = worker.process_one()

        self.assertEqual(collected["stage"], "COLLECTION")
        self.assertEqual(localized["stage"], "LOCALIZATION")
        self.assertEqual(localized["status"], "PROCESSED")
        self.assertEqual(
            incidents.get(incident["incident_id"])["status"], "ANALYZING"
        )
        self.assertEqual(localized["evidence_count"], 1)

    def test_profiled_worker_runs_krca_then_uses_safe_source_fallback(self) -> None:
        incidents = InMemoryIncidentRepository()
        collection_work = InMemoryIncidentWorkRepository(incidents)
        localization_work = InMemoryIncidentLocalizationWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(
            payload(krca_profile="checkout-fixture"), received_at=NOW
        )[0].incident
        collection_work.enqueue(incident["incident_id"], available_at=NOW)
        collection = IncidentCollectionService(
            incidents,
            CollectorOrchestrator(
                [
                    CollectorSpec("kubernetes", KubernetesStaticProvider()),
                    CollectorSpec(
                        "prometheus-api",
                        KRCAInsufficientStaticProvider(),
                        request_scope=ResourceScope(
                            namespace="online-boutique",
                            resource_names=("frontend", "checkoutservice"),
                        ),
                        lookback_seconds=900,
                    ),
                ]
            ),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        graph = InMemoryStateGraphRepository()
        resolver = ServiceToEntityResolver(graph)
        core_localization = IncidentLocalizationService(
            incidents,
            graph,
            (KubernetesEvidenceProjector(), KRCAPIEdgeEvidenceProjector()),
        )
        worker = IncidentWorker(
            config(),
            incidents,
            collection_work,
            collection,
            localization_work,
            ResolvedIncidentLocalizationService(resolver, core_localization),
            krca_config(),
            KRCAGuidedIncidentLocalizationService(resolver, core_localization),
            clock=lambda: NOW + timedelta(seconds=1),
        )

        collected = worker.process_one()
        evidence = incidents.list_evidence(incident["incident_id"])
        kubernetes_evidence = next(item for item in evidence if item["source"] == "kubernetes")
        graph.ingest(KubernetesEvidenceProjector().project(kubernetes_evidence).records)
        localization_work.enqueue(
            incident["incident_id"],
            available_at=NOW + timedelta(seconds=1),
        )
        localized = worker.process_one()

        self.assertEqual(collected["collection_status"], "PARTIAL")
        self.assertEqual(localized["status"], "PROCESSED")
        self.assertEqual(localized["resolution_method"], "source-entity-krca-fallback")
        self.assertEqual(localized["krca_profile"], "checkout-fixture")
        self.assertEqual(localized["krca_stop_reason"], "NO_SUSPICIOUS_DOWNSTREAM")
        context = incidents.get_context(localized["context_id"])
        self.assertEqual(len(context["evidence_ids"]), 2)
        self.assertEqual(
            context["scope"]["correlation_keys"]["seed_source"],
            "source-entity-krca-fallback",
        )

    def test_worker_fails_closed_for_an_unsupported_source_kind(self) -> None:
        incidents = InMemoryIncidentRepository()
        work = InMemoryIncidentWorkRepository(incidents)
        incident = AlertmanagerIngestionService(incidents).ingest(
            payload(source_label="pod"), received_at=NOW
        )[0].incident
        work.enqueue(incident["incident_id"], available_at=NOW)
        collection = IncidentCollectionService(
            incidents,
            CollectorOrchestrator(
                [CollectorSpec("prometheus", StaticProvider())]
            ),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        worker = IncidentWorker(
            config(),
            incidents,
            work,
            collection,
            clock=lambda: NOW + timedelta(seconds=1),
        )

        result = worker.process_one()

        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["error_code"], "VALUEERROR")
        self.assertEqual(incidents.get(incident["incident_id"])["status"], "FAILED")


if __name__ == "__main__":
    unittest.main()
