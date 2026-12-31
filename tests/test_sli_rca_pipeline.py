"""User-facing SLI RCA through the production worker wiring, without Boutique."""

from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

import tools.run_agent_worker as agent_runtime
import tools.run_incident_worker as incident_runtime
from incident_platform.agent_rca import AgentModelRun
from incident_platform.errors import ContractViolation
from incident_platform.fault_localization import propagation_localization
from incident_platform.evidence import (
    CollectionRequest,
    EvidenceBuilder,
    EvidenceDraft,
    EvidenceWindow,
    ProviderBatch,
    ResourceScope,
    format_time,
)
from incident_platform.incident_work import (
    InMemoryIncidentAnalysisWorkRepository,
    InMemoryIncidentLocalizationWorkRepository,
    InMemoryIncidentWorkRepository,
)
from incident_platform.incidents import AlertmanagerIngestionService
from incident_platform.knowledge import BoundedKnowledgeRetriever
from incident_platform.krca import KRCADrilldownRun
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.projectors import KubernetesEvidenceProjector
from incident_platform.providers.krca_metrics import _associate_with_entrypoint
from incident_platform.providers.prometheus import PrometheusRangeResult
from incident_platform.reporting import render_markdown
from incident_platform.repository import (
    InMemoryIncidentRepository,
    report_evidence_ids,
)
from incident_platform.sli import (
    SLI_LIMITATION,
    SLIAssessmentPolicy,
    assess_sli,
    compare_sli,
)
from incident_platform.sli_reporting import SLIAwareRCAService
from incident_platform.stategraph import InMemoryStateGraphRepository
from tests.test_agent_rca import (
    FailingFakeRunner,
    StaticKnowledgeRepository,
    SuccessfulFakeRunner,
    prepared_repository,
)
from tests.test_agent_worker_runtime import config as agent_config
from tests.test_incident_worker_runtime import config as boutique_worker_config


UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "config/examples/bookstore-adapter.yaml"
ALERTS = ROOT / "config/examples/bookstore-alerts.yaml"
FIRED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
NOW = FIRED_AT + timedelta(seconds=5)
# The alert waits two minutes, so the regression starts before startsAt.
ONSET = FIRED_AT.timestamp() - 180
ERROR_ALERT = "BookstorePlaceOrderHighErrorRate"
LATENCY_ALERT = "BookstorePlaceOrderHighLatency"
SERVICES = ("storefront", "orders", "payments", "inventory")


def step(before, after, *, onset=ONSET, until=None):
    """A regression with small deterministic jitter on both levels."""

    def value(timestamp):
        active = timestamp >= onset and (until is None or timestamp < until)
        jitter = 1 + 0.02 * ((int(timestamp) // 15) % 3 - 1)
        return (after if active else before) * jitter

    return value


def healthy_telemetry():
    values = {}
    for service in SERVICES:
        values[(service, "failure_rate")] = step(0.001, 0.001)
        values[(service, "latency")] = step(100.0, 100.0)
        values[(service, "qps")] = step(20.0, 20.0)
        values[(service, "latency_baseline")] = step(100.0, 100.0)
    return values


def failing(*services):
    telemetry = healthy_telemetry()
    for service in services:
        telemetry[(service, "failure_rate")] = step(0.001, 0.4)
    return telemetry


END = FIRED_AT.timestamp()  # The last step both collections can see.


def until(function, last):
    """The same series, without any sample after ``last``."""

    return lambda timestamp: function(timestamp) if timestamp <= last else None


def cut_traffic(rate, stopped):
    """What rate(...[1m]) shows once no request arrives any more."""

    return lambda timestamp: rate * min(1.0, max(0.0, 1 - (timestamp - stopped) / 60))


def scrape_lost(telemetry, service, *, last, stopped=None):
    for metric in ("failure_rate", "latency", "qps", "latency_baseline"):
        telemetry[(service, metric)] = until(telemetry[(service, metric)], last)
    if stopped is not None:
        telemetry[(service, "qps")] = until(cut_traffic(20.0, stopped), last)
    return telemetry


class FakePrometheus:
    """Answers only expressions rendered from the mounted adapter."""

    def __init__(self, adapter, telemetry, oom_service=None):
        self.expressions = []
        self.windows = []
        self.oom_service = oom_service
        self._series = {}
        spec = adapter.query_spec
        apis = {
            api
            for profile in adapter.profiles
            for edge in profile.dependencies
            for api in (edge.parent, edge.child)
        } | {profile.alerting_api for profile in adapter.profiles}
        for api in apis:
            for metric in ("failure_rate", "latency", "qps", "latency_baseline"):
                expression = spec.scoped_expression(
                    spec.template_for(metric), adapter.namespace, api
                )
                self._series[expression] = (
                    spec.expected_labels(adapter.namespace, api),
                    telemetry.get((api.service, metric)),
                )
            recent = spec.recent_traffic_query()
            if recent is not None:
                self._series[spec.scoped_expression(recent, adapter.namespace, api)] = (
                    spec.expected_labels(adapter.namespace, api),
                    telemetry.get(
                        (api.service, "recent_traffic"), telemetry.get((api.service, "qps"))
                    ),
                )

    def query_range(self, expression, *, start, end, step_seconds, timeout_seconds):
        self.expressions.append(expression)
        labels, function = self._series.get(expression, ({}, None))
        if function is not None:
            self.windows.append((start, end))
        elif (
            self.oom_service is not None
            and "restarts_total" in expression
            and self.oom_service in expression
        ):
            pod = pod_subject(self.oom_service)
            labels = {key: pod[key] for key in ("namespace", "uid")}
            labels["pod"] = pod["name"]
            function = step(1.0, 1.0)
        else:
            return PrometheusRangeResult(())
        timestamp = datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp()
        last = datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp()
        values = []
        while timestamp <= last:
            value = function(timestamp)
            if value is not None:
                values.append([timestamp, str(value)])
            timestamp += step_seconds
        return PrometheusRangeResult(({"metric": labels, "values": values},))


def service_subject(service):
    return {
        "cluster_id": "bookstore-prod",
        "api_version": "v1",
        "kind": "Service",
        "namespace": "bookstore",
        "name": service,
        "uid": f"{service}-service-uid",
        "exists": True,
    }


def pod_subject(service):
    return {
        **service_subject(service),
        "kind": "Pod",
        "name": f"{service}-abc",
        "uid": f"{service}-pod-uid",
    }


def kubernetes_draft(request, subject, facts):
    return EvidenceDraft(
        source="kubernetes",
        kind="resource-state",
        observed_at=request.window.end,
        subject=subject,
        summary=f"{subject['kind']} {subject['name']} was collected.",
        facts={"result_status": "FOUND", **facts},
        provider="kubernetes-http-api",
        query=f"get v1/{subject['kind']} {subject['name']}",
        locator=f"fixture://kubernetes/{subject['kind']}/{subject['name']}",
    )


class KubernetesProvider:
    """Service state, plus an optional OOMKilled Pod behind one Service."""

    def __init__(self, oom_service=None):
        self.oom_service = oom_service

    def collect(self, request):
        drafts = []
        for service in request.scope.resource_names:
            facts = {}
            if service == self.oom_service:
                facts["relationships"] = [
                    {
                        **pod_subject(service),
                        "relation_type": "ROUTES_TO",
                        "reference_key": "endpoints",
                    }
                ]
                drafts.append(
                    kubernetes_draft(
                        request,
                        pod_subject(service),
                        {"last_termination_reason": "OOMKilled", "restart_count": 1},
                    )
                )
            drafts.append(kubernetes_draft(request, service_subject(service), facts))
        return ProviderBatch(tuple(drafts))


class EmptyProvider:
    def __init__(self, *_, **__):
        pass

    def collect(self, request):
        return ProviderBatch()


def alert_payload(alertname, **label_overrides):
    rules = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["spec"]["groups"][0][
        "rules"
    ]
    rule = next(item for item in rules if item["alert"] == alertname)
    labels = {**rule["labels"], "alertname": alertname, **label_overrides}
    return {
        "alerts": [
            {
                "status": "firing",
                "labels": {key: value for key, value in labels.items() if value},
                "annotations": rule["annotations"],
                "startsAt": format_time(FIRED_AT),
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": f"bookstore-{alertname}",
            }
        ]
    }


class AssociationClaimingRunner:
    """A model that calls the strongest association a supported explanation."""

    model_name = "fake-agent-model"

    def __init__(self, *, root_cause=False):
        self.root_cause = root_cause

    @staticmethod
    def cites(facts):
        return "sli_assessment" in facts

    def run(self, invocation):
        evidence_id = next(
            item["evidence_id"]
            for item in invocation.evidence
            if self.cites(item["facts"])
            and item["evidence_id"] in invocation.tool_runtime.context_evidence_ids
        )
        invocation.tool_runtime.inspect_evidence(evidence_id)
        catalog = invocation.investigation_view.package["entity_catalog"]
        claim = {
            "cause_id": "kubernetes.container-oomkilled" if self.root_cause else None,
            "summary": "payments caused the regression.",
            "entity_id": catalog[0]["entity_id"],
            "supporting_evidence_ids": [evidence_id],
            "contradicting_evidence_ids": [],
            "reference_document_ids": [],
        }
        draft = {
            "schema_version": "1.1.0",
            "incident_id": invocation.context["incident_id"],
            "context_id": invocation.context["context_id"],
            "decision": "PARTIAL" if self.root_cause else "INCONCLUSIVE",
            "root_cause": claim if self.root_cause else None,
            "hypotheses": [
                {
                    **claim,
                    "rank": 1,
                    "confidence": 0.9,
                    "status": "supported",
                    "missing_evidence": [],
                }
            ],
            "remediation": {
                "suggestions": [],
                "verification_conditions": ["Inspect payments."],
            },
            "limitations": [],
            "read_only": True,
        }
        return AgentModelRun(draft, 1, 100, 50, 150)


class KoreanAssociationClaimingRunner(AssociationClaimingRunner):
    """The same claim written with the Korean renderings of draft contract 1.3."""

    def run(self, invocation):
        model_run = super().run(invocation)
        draft = deepcopy(dict(model_run.draft))
        draft["schema_version"] = "1.3.0"
        draft["limitations"] = ["Only one window was inspected."]
        draft["limitations_ko"] = ["한 구간만 확인했습니다."]
        draft["remediation"]["suggestions_ko"] = []
        draft["remediation"]["verification_conditions_ko"] = ["payments를 점검합니다."]
        for hypothesis in draft["hypotheses"]:
            hypothesis["summary_ko"] = "payments가 회귀를 일으켰습니다."
            hypothesis["missing_evidence_ko"] = []
        return replace(model_run, draft=draft)


class LocalizationRecordingRunner(KoreanAssociationClaimingRunner):
    """Keep what the model was told about the symptom and where to look."""

    def run(self, invocation):
        self.symptom = invocation.symptom
        self.fault_localization = invocation.fault_localization
        return super().run(invocation)


def ranked_services(localization):
    return [
        (candidate["rank"], candidate["api"]["service"])
        for candidate in localization["candidates"]
    ]


class SLIRCAPipelineTests(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.adapter = load_krca_runtime_config(ADAPTER)
        self.incidents = InMemoryIncidentRepository()
        self.graph = InMemoryStateGraphRepository()
        self.collection_work = InMemoryIncidentWorkRepository(self.incidents)
        self.localization_work = InMemoryIncidentLocalizationWorkRepository(
            self.incidents
        )
        # The StateGraph reconciler supplies this inventory in a deployment.
        request = CollectionRequest(
            request_id="req-bookstore-inventory",
            incident_id="inc-bookstore-inventory",
            window=EvidenceWindow(
                format_time(FIRED_AT - timedelta(minutes=30)), format_time(NOW)
            ),
            scope=ResourceScope("bookstore", SERVICES),
            timeout_seconds=1,
        )
        for service in SERVICES:
            item = EvidenceBuilder().build(
                kubernetes_draft(request, service_subject(service), {}),
                request,
                collected_at=NOW,
            )
            self.graph.ingest(KubernetesEvidenceProjector().project(item).records)

    def build_worker(self, telemetry, *, now, oom_service):
        """Call the real entrypoint; replace only external clients and storage."""

        self.prometheus = FakePrometheus(self.adapter, telemetry, oom_service)
        replacements = {
            "_postgres_connection_factory": lambda config: None,
            "apply_migrations": lambda factory: None,
            "PostgreSQLIncidentRepository": lambda factory: self.incidents,
            "PostgreSQLIncidentWorkRepository": lambda factory: self.collection_work,
            "PostgreSQLIncidentLocalizationWorkRepository": (
                lambda factory: self.localization_work
            ),
            "PostgreSQLStateGraphRepository": lambda factory: self.graph,
            "PrometheusHTTPAPI": lambda url: self.prometheus,
            "KubernetesIncidentProvider": (
                lambda *args, **kwargs: KubernetesProvider(oom_service)
            ),
            "DeploymentHistoryProvider": EmptyProvider,
            "LokiKernelOOMProvider": EmptyProvider,
            "HubbleNetworkFlowProvider": EmptyProvider,
        }
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            token = Path(directory) / "token"
            token.write_text("test-only", encoding="utf-8")
            for name, value in replacements.items():
                stack.enter_context(patch.object(incident_runtime, name, value))
            stack.enter_context(
                patch.object(incident_runtime.ssl, "create_default_context")
            )
            worker = incident_runtime.build_worker(
                replace(
                    boutique_worker_config(),
                    cluster_id="bookstore-prod",
                    target_namespace="bookstore",
                    krca_config_path=str(ADAPTER),
                    kubernetes_token_file=str(token),
                )
            )
        worker._clock = lambda: now
        # Collection commits are fenced by the lease, so share the fixed clock.
        worker._collection._clock = lambda: now
        return worker

    def localize(self, telemetry, alertname, *, now=NOW, oom_service=None, **labels):
        incident = (
            AlertmanagerIngestionService(self.incidents)
            .ingest(alert_payload(alertname, **labels), received_at=NOW)[0]
            .incident
        )
        self.incident_id = incident["incident_id"]
        worker = self.build_worker(telemetry, now=now, oom_service=oom_service)
        self.collection_work.enqueue(self.incident_id, available_at=NOW)
        collected = worker.process_one()
        if collected["status"] != "PROCESSED":
            return collected
        self.localization_work.enqueue(self.incident_id, available_at=NOW)
        localized = worker.process_one()
        self.assertEqual(localized["status"], "PROCESSED", localized)
        return localized

    def analyze(self, localized, runner=None):
        work = InMemoryIncidentAnalysisWorkRepository(self.incidents)
        work.enqueue(
            self.incident_id, context_id=localized["context_id"], available_at=NOW
        )
        worker = agent_runtime.AgentWorker(
            agent_config(),
            work,
            SLIAwareRCAService(
                self.incidents,
                BoundedKnowledgeRetriever(
                    StaticKnowledgeRepository(), utc_now=lambda: NOW
                ),
                runner,
            ),
            clock=lambda: NOW + timedelta(seconds=1),
        )
        result = worker.process_one()
        self.assertEqual(result["status"], "PROCESSED", result)
        report = self.incidents.get_report(result["report_id"])
        # Every citation must resolve inside the persisted, frozen Context.
        cited = report_evidence_ids(report)
        context = self.incidents.get_context(report["context_id"])
        stored = {
            item["evidence_id"]
            for item in self.incidents.list_evidence(self.incident_id)
        }
        self.assertTrue(cited)
        self.assertLessEqual(cited, stored & set(context["evidence_ids"]))
        return result, report

    def report_for(self, telemetry, alertname, **options):
        return self.analyze(self.localize(telemetry, alertname, **options))[1]

    def assert_no_proof(self, report):
        self.assertIsNone(report["root_cause"])
        self.assertNotEqual(report["status"], "conclusive")
        self.assertEqual(report["remediation"]["suggestions"], [])
        self.assertFalse(report["sli_assessment"]["causality_verified"])
        self.assertNotIn(
            "supported", {item["status"] for item in report["hypotheses"]}
        )

    def test_error_only_regression_names_the_deepest_associated_hop(self):
        telemetry = healthy_telemetry()
        telemetry[("payments", "failure_rate")] = step(0.001, 0.4, onset=ONSET - 15)
        telemetry[("orders", "failure_rate")] = step(0.001, 0.38)
        telemetry[("storefront", "failure_rate")] = step(0.001, 0.35)

        report = self.report_for(telemetry, ERROR_ALERT)

        self.assert_no_proof(report)
        assessment = report["sli_assessment"]
        self.assertEqual(assessment["outcome"], "ASSOCIATED_HOP")
        self.assertEqual(assessment["leading_services"], ["payments"])
        self.assertEqual(
            assessment["entrypoint"],
            {"service": "storefront", "operation": "POST /orders"},
        )
        impact = assessment["impact"]
        self.assertEqual((impact["kind"], impact["unit"]), ("failure_rate", "ratio"))
        self.assertAlmostEqual(impact["baseline_value"], 0.001, places=4)
        self.assertAlmostEqual(impact["incident_value"], 0.35, delta=0.01)
        self.assertAlmostEqual(impact["incident_request_rate"], 20.0, delta=0.5)
        self.assertEqual(impact["coverage"], 1.0)
        self.assertEqual(
            impact["onset_at"], format_time(datetime.fromtimestamp(ONSET, UTC))
        )
        self.assertEqual(
            [(hop["service"], hop["status"]) for hop in assessment["hops"]],
            [
                ("payments", "ASSOCIATED"),
                ("orders", "PROPAGATING"),
                ("inventory", "NOT_DEGRADED"),
            ],
        )
        self.assertEqual(len(assessment["hops"][0]["evidence_ids"]), 2)
        leading = report["hypotheses"][0]
        self.assertEqual(leading["entity"]["name"], "payments")
        self.assertIsNone(leading["cause_id"])
        self.assertIn("baseline 0.10%", leading["summary"])
        self.assertTrue(leading["missing_evidence"])
        markdown = self.incidents.get_report_markdown(report["report_id"])
        self.assertIn("## User-facing impact", markdown)
        self.assertIn("payments POST /charges", markdown)

    def test_latency_only_regression_reports_milliseconds(self):
        telemetry = healthy_telemetry()
        telemetry[("inventory", "latency")] = step(40.0, 900.0)
        telemetry[("orders", "latency")] = step(80.0, 950.0)
        telemetry[("storefront", "latency")] = step(120.0, 1000.0)

        report = self.report_for(telemetry, LATENCY_ALERT)

        self.assert_no_proof(report)
        assessment = report["sli_assessment"]
        self.assertEqual(assessment["leading_services"], ["inventory"])
        self.assertEqual(assessment["impact"]["unit"], "milliseconds")
        self.assertAlmostEqual(assessment["impact"]["baseline_value"], 120, delta=3)
        self.assertAlmostEqual(assessment["impact"]["incident_value"], 1000, delta=20)
        self.assertEqual(assessment["hops"][0]["signal"]["kind"], "latency")

    def test_downstream_latency_can_explain_entrypoint_errors(self):
        telemetry = failing("storefront", "orders")
        telemetry[("payments", "latency")] = step(50.0, 5000.0)

        report = self.report_for(telemetry, ERROR_ALERT)

        hop = report["sli_assessment"]["hops"][0]
        self.assertEqual(
            (hop["service"], hop["signal"]["kind"]), ("payments", "latency")
        )
        self.assert_no_proof(report)

    def test_report_holds_one_ranking_and_it_is_the_sli_ranking(self):
        # Here the propagation score misses payments and ranks healthy inventory.
        telemetry = failing("storefront", "orders")
        telemetry[("payments", "latency")] = step(50.0, 5000.0)
        for runner in (LocalizationRecordingRunner(), None):
            with self.subTest("model" if runner else "deterministic"):
                self.reset()
                localized = self.localize(telemetry, ERROR_ALERT)
                propagation = propagation_localization(
                    self.incidents.get(self.incident_id),
                    self.incidents.get_context(localized["context_id"]),
                    self.incidents.list_evidence(self.incident_id),
                )
                self.assertEqual(
                    ranked_services(propagation), [(1, "orders"), (2, "inventory")]
                )

                _, report = self.analyze(localized, runner)

                self.assertEqual(report["schema_version"], "1.3.0")
                # The adapter alert carries no ``sli`` label; its binding decides.
                self.assertEqual(report["symptom"], {"sli": "error-rate"})
                localization = report["fault_localization"]
                self.assertEqual(localization["method"], "sli-association")
                self.assertEqual(localization["status"], "TOP_N_READY")
                self.assertEqual(
                    localization["alerting_api"],
                    report["sli_assessment"]["entrypoint"],
                )
                self.assertEqual(
                    ranked_services(localization), [(1, "payments"), (2, "orders")]
                )
                leading, hop = (
                    localization["candidates"][0],
                    report["sli_assessment"]["hops"][0],
                )
                self.assertEqual(leading["entity"]["name"], "payments")
                self.assertEqual(leading["score"], hop["correlation"])
                self.assertEqual(leading["evidence_ids"], hop["evidence_ids"])
                self.assertEqual(
                    leading["path"],
                    [
                        "storefront::POST /orders",
                        "orders::POST /internal/orders",
                        "payments::POST /charges",
                    ],
                )
                if runner is not None:
                    self.assertEqual(runner.symptom, report["symptom"])
                    self.assertEqual(runner.fault_localization, localization)
                markdown = self.incidents.get_report_markdown(report["report_id"])
                self.assertIn("### Candidate 1: `payments`", markdown)
                self.assertIn("- Correlation with the alerting API:", markdown)
                self.assertNotIn("Propagation score", markdown)
                self.assertIn(
                    "- 알림이 발생한 API와의 상관계수:",
                    render_markdown(report, language="ko"),
                )

    def test_equal_siblings_stay_tied(self):
        report = self.report_for(failing(*SERVICES), ERROR_ALERT)

        assessment = report["sli_assessment"]
        self.assertEqual(assessment["outcome"], "TIED_HOPS")
        self.assertEqual(assessment["leading_services"], ["inventory", "payments"])
        self.assertEqual(assessment["propagation"]["independent_origin_candidates"], [])
        self.assertFalse(assessment["propagation"]["causality_verified"])
        self.assertIn(
            "WITHIN_ONSET_TOLERANCE",
            {link["relation"] for link in assessment["propagation"]["links"]},
        )
        self.assertEqual(
            [item["status"] for item in report["hypotheses"][:3]],
            ["competing", "competing", "unresolved"],
        )
        self.assertEqual(
            ranked_services(report["fault_localization"]),
            [(1, "inventory"), (1, "payments"), (3, "orders")],
        )
        markdown = self.incidents.get_report_markdown(report["report_id"])
        self.assertIn("### Candidate 1 (tied): `payments`", markdown)
        self.assertIn("### Candidate 3: `orders`", markdown)
        self.assert_no_proof(report)

    def test_cycle_between_direct_candidates_stays_tied(self):
        localized = self.localize(
            failing("storefront", "orders", "payments"), ERROR_ALERT
        )
        context = self.incidents.get_context(localized["context_id"])
        edges = {
            item["facts"]["edge_id"]: item
            for item in self.incidents.list_evidence(self.incident_id)
            if "sli_assessment" in item["facts"]
        }
        to_orders, to_payments = edges["storefront-orders"], edges["orders-payments"]

        def edge(template, parent, name):
            item = deepcopy(template)
            item["facts"].update(parent=deepcopy(parent), edge_id=name)
            item["evidence_id"] = f"ev-cycle-{name}"
            return item

        storefront = to_orders["facts"]["parent"]
        orders = to_orders["facts"]["child"]
        payments = to_payments["facts"]["child"]
        cycle = [
            edge(to_orders, storefront, "storefront-orders"),
            edge(to_payments, storefront, "storefront-payments"),
            edge(to_payments, orders, "orders-payments"),
            edge(to_orders, payments, "payments-orders"),
        ]
        context["evidence_ids"] = [item["evidence_id"] for item in cycle]

        assessment = assess_sli(self.incidents.get(self.incident_id), context, cycle)

        self.assertEqual(assessment["outcome"], "TIED_HOPS")
        self.assertEqual(assessment["leading_services"], ["orders", "payments"])
        self.assertIn(
            "CYCLIC_OR_SAME_SERVICE",
            {link["relation"] for link in assessment["propagation"]["links"]},
        )
        self.assertEqual(
            [hop["status"] for hop in assessment["hops"]], ["ASSOCIATED"] * 2
        )

    def test_later_or_disconnected_child_is_not_ranked(self):
        telemetry = failing("storefront", "payments")
        telemetry[("orders", "failure_rate")] = step(0.001, 0.4, onset=ONSET + 90)

        report = self.report_for(telemetry, ERROR_ALERT)

        assessment = report["sli_assessment"]
        self.assertEqual(assessment["outcome"], "NO_ASSOCIATED_HOP")
        self.assertEqual(report["hypotheses"][0]["entity"]["name"], "storefront")
        reasons = {hop["service"]: hop["reason_codes"] for hop in assessment["hops"]}
        self.assertIn("CHILD_ONSET_AFTER_ENTRYPOINT", reasons["orders"])
        self.assertIn("CALL_PATH_NOT_CONTIGUOUS", reasons["payments"])
        self.assertEqual(
            report["fault_localization"]["status"], "NO_SUSPICIOUS_DOWNSTREAM"
        )
        self.assertEqual(report["fault_localization"]["candidates"], [])

    def test_healthy_entrypoint_never_ranks_an_abnormal_child(self):
        report = self.report_for(failing("orders"), ERROR_ALERT)

        self.assertEqual(report["sli_assessment"]["outcome"], "NO_SLI_REGRESSION")
        self.assertEqual(report["sli_assessment"]["leading_services"], [])
        self.assertIn("not confirmed", report["hypotheses"][0]["summary"])
        self.assertEqual(report["fault_localization"]["status"], "NO_SLI_REGRESSION")
        self.assertEqual(report["fault_localization"]["candidates"], [])
        self.assert_no_proof(report)

    def test_unusable_entrypoint_telemetry_is_reported_as_missing(self):
        def absent(timestamp):
            return None

        def without_baseline(timestamp):
            return 0.4 if timestamp >= ONSET else None

        cases = {
            "MISSING_SLI_SERIES": ("failure_rate", absent),
            "MISSING_TRAFFIC_SERIES": ("qps", absent),
            "NO_USABLE_BASELINE": ("failure_rate", without_baseline),
            "LOW_TRAFFIC": ("qps", step(0.01, 0.01)),
        }
        for reason, (metric, series) in cases.items():
            with self.subTest(reason):
                self.reset()
                telemetry = failing(*SERVICES)
                telemetry[("storefront", metric)] = series

                report = self.report_for(telemetry, ERROR_ALERT)

                assessment = report["sli_assessment"]
                self.assertEqual(assessment["outcome"], "INSUFFICIENT_TELEMETRY")
                self.assertIn(reason, assessment["impact"]["reason_codes"])
                self.assertEqual(assessment["leading_services"], [])
                self.assertIn(reason, assessment["missing_evidence"][0])
                self.assertEqual(
                    report["fault_localization"]["status"], "INSUFFICIENT_TELEMETRY"
                )
                self.assertEqual(report["fault_localization"]["candidates"], [])
                self.assert_no_proof(report)

    def test_unobserved_sibling_is_listed_as_missing_evidence(self):
        telemetry = failing("storefront", "orders", "payments")
        telemetry[("inventory", "failure_rate")] = None
        telemetry[("inventory", "latency")] = None

        report = self.report_for(telemetry, ERROR_ALERT)

        assessment = report["sli_assessment"]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(assessment["leading_services"], ["payments"])
        self.assertTrue(
            any("inventory" in item for item in assessment["missing_evidence"])
        )

    def hop(self, report, service):
        return next(
            item
            for item in report["sli_assessment"]["hops"]
            if item["service"] == service
        )

    def test_a_dependency_that_stops_reporting_is_not_called_normal(self):
        # As when its Pods are killed: only samples from before the loss remain.
        cases = {
            "gone for two steps": (
                dict(last=END - 30), {"SERIES_LOST_BEFORE_END"}),
            # The alert fires so early that a rate query still covers all but one step.
            "gone for one step, traffic falling": (
                dict(last=END - 15, stopped=END - 60), {"TRAFFIC_LOST_BEFORE_END"}),
        }
        for name, (loss, reasons) in cases.items():
            for alert, metric in (
                (ERROR_ALERT, "failure_rate"), (LATENCY_ALERT, "latency")
            ):
                with self.subTest(name, alert=alert):
                    self.reset()
                    telemetry = healthy_telemetry()
                    for service in ("storefront", "orders"):
                        telemetry[(service, "failure_rate")] = step(0.001, 0.4)
                        telemetry[(service, "latency")] = step(100.0, 4800.0)
                    scrape_lost(telemetry, "inventory", **loss)

                    report = self.report_for(telemetry, alert)

                    hop = self.hop(report, "inventory")
                    self.assertEqual(hop["status"], "INSUFFICIENT_DATA")
                    self.assertEqual(set(hop["signal"]["reason_codes"]), reasons)
                    self.assertIsNone(hop["signal"]["incident_value"])
                    self.assertIsNotNone(hop["signal"]["baseline_value"])
                    # The dependency that was seen to the end keeps its verdict.
                    self.assertEqual(
                        self.hop(report, "payments")["status"], "NOT_DEGRADED"
                    )
                    # A loss neither ranks a hop nor proves anything.
                    assessment = report["sli_assessment"]
                    self.assertEqual(assessment["leading_services"], ["orders"])
                    self.assertEqual(
                        ranked_services(report["fault_localization"]), [(1, "orders")]
                    )
                    self.assert_no_proof(report)
                    missing = " ".join(assessment["missing_evidence"])
                    self.assertIn("inventory POST /reservations", missing)
                    self.assertIn("neither normal nor faulty", missing)
                    markdown = self.incidents.get_report_markdown(report["report_id"])
                    self.assertIn(next(iter(reasons)), markdown.replace("\\", ""))
                    self.assertIn("neither normal nor faulty", markdown)
                    evidence = next(
                        item
                        for item in self.incidents.list_evidence(self.incident_id)
                        if item["facts"].get("edge_id") == "orders-inventory"
                    )
                    self.assertEqual(
                        evidence["facts"]["sli_assessment"]["child"][metric]["status"],
                        "INSUFFICIENT_DATA",
                    )
                    self.assertIn("cannot be judged", evidence["summary"])

    def test_a_dependency_that_is_no_longer_called_is_not_called_normal(self):
        # It is scraped to the end, but the calls before it fail first.
        telemetry = failing("storefront", "orders")
        for metric in ("failure_rate", "latency"):
            telemetry[("payments", metric)] = until(
                telemetry[("payments", metric)], END - 15
            )
        telemetry[("payments", "qps")] = cut_traffic(20.0, END - 75)

        hop = self.hop(self.report_for(telemetry, ERROR_ALERT), "payments")

        self.assertEqual(hop["status"], "INSUFFICIENT_DATA")
        self.assertIn("TRAFFIC_LOST_BEFORE_END", hop["signal"]["reason_codes"])

    def test_a_lost_dependency_is_not_ruled_out_when_no_hop_is_associated(self):
        telemetry = scrape_lost(failing("storefront"), "orders", last=END - 45)

        report = self.report_for(telemetry, ERROR_ALERT)

        self.assertEqual(report["sli_assessment"]["outcome"], "NO_ASSOCIATED_HOP")
        self.assertIn(
            "orders POST /internal/orders could not be judged",
            report["hypotheses"][0]["summary"],
        )

    def test_a_lost_entrypoint_is_not_reported_as_healthy(self):
        report = self.report_for(
            scrape_lost(healthy_telemetry(), "storefront", last=END - 45), ERROR_ALERT
        )

        self.assertEqual(report["sli_assessment"]["outcome"], "INSUFFICIENT_TELEMETRY")
        self.assertIn(
            "SERIES_LOST_BEFORE_END", report["sli_assessment"]["missing_evidence"][0]
        )
        self.assert_no_proof(report)

    def test_ordinary_scrape_timing_and_shared_delay_stay_normal(self):
        for name, services, last in (
            ("one step late", ("inventory",), END - 15),
            ("all series arrive late", SERVICES, END - 45),
        ):
            for source, outcome in (
                (healthy_telemetry, "NO_SLI_REGRESSION"),
                (lambda: failing("storefront", "orders"), "ASSOCIATED_HOP"),
            ):
                with self.subTest(name, outcome=outcome):
                    self.reset()
                    telemetry = source()
                    for service in services:
                        scrape_lost(telemetry, service, last=last)
                    report = self.report_for(telemetry, ERROR_ALERT)
                    self.assertEqual(report["sli_assessment"]["outcome"], outcome)
                    for service in ("inventory", "payments"):
                        self.assertEqual(
                            self.hop(report, service)["status"], "NOT_DEGRADED"
                        )

    def test_the_services_the_report_ranks_are_collected_first(self):
        # The propagation score misses payments, which the report ranks first.
        telemetry = failing("storefront", "orders")
        telemetry[("payments", "latency")] = step(50.0, 5000.0)

        localized = self.localize(telemetry, ERROR_ALERT)

        checkpoint = self.incidents.get_localization_collection(self.incident_id)
        self.assertEqual(
            checkpoint["selection"]["services"], ["payments", "orders", "inventory"]
        )
        context = self.incidents.get_context(localized["context_id"])
        frozen = {
            item["subject"]["name"]
            for item in self.incidents.list_evidence(self.incident_id)
            if item["evidence_id"] in context["evidence_ids"]
            and item["source"] == "kubernetes"
        }
        self.assertIn("payments", frozen)
        _, report = self.analyze(localized)
        self.assertEqual(
            ranked_services(report["fault_localization"]),
            [(1, "payments"), (2, "orders")],
        )

    def test_a_service_only_the_report_ranks_is_collected_without_propagation(self):
        with patch.object(
            KRCADrilldownRun, "requires_fallback", property(lambda run: True)
        ):
            localized = self.localize(
                failing("storefront", "orders", "payments"), ERROR_ALERT
            )
        self.assertEqual(localized["resolution_method"], "sli-associated-services")
        checkpoint = self.incidents.get_localization_collection(self.incident_id)
        self.assertEqual(checkpoint["selection"]["services"], ["payments", "orders"])

    def test_late_processing_keeps_the_baseline_and_ignores_recovery(self):
        recovered = FIRED_AT.timestamp() + 300
        telemetry = healthy_telemetry()
        for service in ("storefront", "orders", "payments"):
            telemetry[(service, "failure_rate")] = step(0.001, 0.4, until=recovered)

        report = self.report_for(
            telemetry, ERROR_ALERT, now=NOW + timedelta(minutes=50)
        )

        impact = report["sli_assessment"]["impact"]
        self.assertAlmostEqual(impact["baseline_value"], 0.001, places=4)
        self.assertAlmostEqual(impact["incident_value"], 0.4, delta=0.01)
        self.assertLess(
            impact["last_breach_at"],
            format_time(datetime.fromtimestamp(recovered, UTC)),
        )
        self.assertEqual(
            set(self.prometheus.windows),
            {("2026-12-01T08:35:00Z", "2026-12-01T09:15:00Z")},
        )

    def test_mismatched_alert_fails_before_any_query(self):
        for labels in (
            {"operation": "GET /books"},
            {"operation": None},
            {"cluster_id": "another-cluster"},
            {"service": "orders"},
            {"krca_profile": "unknown-profile"},
            {"namespace": "another-namespace"},
        ):
            with self.subTest(labels):
                self.reset()
                result = self.localize(healthy_telemetry(), ERROR_ALERT, **labels)
                self.assertEqual(result["status"], "FAILED")
                self.assertEqual(self.prometheus.expressions, [])
                self.assertEqual(
                    self.incidents.get(self.incident_id)["status"], "FAILED"
                )

    def test_unbound_alert_name_is_rejected(self):
        incident = (
            AlertmanagerIngestionService(self.incidents)
            .ingest(alert_payload(ERROR_ALERT), received_at=NOW)[0]
            .incident
        )
        incident["alert"]["name"] = "SomeOtherAlert"

        with self.assertRaisesRegex(ContractViolation, "not bound"):
            incident_runtime._selected_krca_profile(incident, self.adapter)

    def test_adapter_worker_uses_no_built_in_metric_or_scope(self):
        self.localize(healthy_telemetry(), ERROR_ALERT)

        self.assertTrue(self.prometheus.expressions)
        for expression in self.prometheus.expressions:
            self.assertNotIn("agent_rca_", expression)
            self.assertNotIn("boutique", expression)
            self.assertIn('namespace="bookstore"', expression)

    def test_registered_proof_still_sets_the_root_cause(self):
        report = self.report_for(
            failing("storefront", "orders", "payments"),
            ERROR_ALERT,
            oom_service="payments",
        )

        self.assertEqual(
            report["root_cause"]["cause_id"], "kubernetes.container-oomkilled"
        )
        self.assertEqual(report["root_cause"]["entity"]["name"], "payments-abc")
        self.assertEqual(report["hypotheses"][0]["status"], "supported")
        self.assertFalse(report["sli_assessment"]["causality_verified"])
        self.assertEqual(report["sli_assessment"]["leading_services"], ["payments"])

    def test_report_without_a_model_needs_the_proof_to_bind_to_the_context(self):
        localized = self.localize(
            failing("storefront", "orders", "payments"), ERROR_ALERT, oom_service="payments"
        )
        context = self.incidents.get_context(localized["context_id"])
        # The OOM Evidence stays frozen, but no Entity of the Context is its Pod.
        for path in context["state_paths"]:
            path["entities"] = [
                item for item in path["entities"] if item["entity_type"] != "Pod"
            ]
        with patch.object(self.incidents, "get_context", lambda context_id: deepcopy(context)):
            _, report = self.analyze(localized)

        self.assert_no_proof(report)
        unproven = next(
            item
            for item in report["hypotheses"]
            if item["cause_id"] == "kubernetes.container-oomkilled"
        )
        self.assertEqual(unproven["status"], "unresolved")
        self.assertIn("frozen Context", unproven["missing_evidence"][0])

    def test_model_cannot_turn_an_association_into_proof(self):
        localized = self.localize(
            failing("storefront", "orders", "payments"), ERROR_ALERT
        )

        result, report = self.analyze(localized, AssociationClaimingRunner())

        self.assertEqual(result["analysis_mode"], "agent")
        self.assertEqual(report["path"], "deep")
        self.assertEqual(report["hypotheses"][0]["entity"]["name"], "payments")
        self.assertEqual(
            report["hypotheses"][-1]["summary"], "payments caused the regression."
        )
        self.assert_no_proof(report)

    def test_korean_renderings_stay_aligned_with_the_sli_additions(self):
        localized = self.localize(
            failing("storefront", "orders", "payments"), ERROR_ALERT
        )

        _, report = self.analyze(localized, KoreanAssociationClaimingRunner())

        self.assertEqual(report["schema_version"], "1.3.0")
        self.assertIn("sli_assessment", report)
        remediation = report["remediation"]
        for owner, name in (
            (report, "limitations"),
            (remediation, "verification_conditions"),
        ):
            self.assertEqual(len(owner[f"{name}_ko"]), len(owner[name]), name)
        self.assertIn("한 구간만 확인했습니다.", report["limitations_ko"])
        self.assertIn(SLI_LIMITATION, report["limitations_ko"])
        self.assertEqual(
            remediation["verification_conditions_ko"][-1], "payments를 점검합니다."
        )
        korean = render_markdown(report, language="ko")
        self.assertIn("## 사용자 영향", korean)
        self.assertIn("payments POST /charges", korean)
        self.assertIn(SLI_LIMITATION, korean)
        self.assertIn("원문 그대로 표시합니다", korean)
        self.assertIn("## User-facing impact", render_markdown(report))

    def test_rejected_or_failed_model_still_yields_the_deterministic_report(self):
        for runner, reason in (
            (AssociationClaimingRunner(root_cause=True), "GATE_PROOF_INSUFFICIENT"),
            (FailingFakeRunner(), "MODEL_EXECUTION_FAILED"),
        ):
            with self.subTest(reason):
                self.reset()
                localized = self.localize(
                    failing("storefront", "orders", "payments"), ERROR_ALERT
                )

                result, report = self.analyze(localized, runner)

                self.assertEqual(result["analysis_mode"], "deterministic")
                self.assertEqual(report["path"], "fast")
                self.assertTrue(any(reason in item for item in report["limitations"]))
                self.assertEqual(
                    self.incidents.get_agent_run(result["agent_run_id"])[
                        "reason_code"
                    ],
                    reason,
                )
                self.assert_no_proof(report)


class UnprofiledIncidentTests(unittest.TestCase):
    """The production service keeps legacy behaviour without SLI Evidence."""

    def service(self, repository, runner):
        return SLIAwareRCAService(
            repository,
            BoundedKnowledgeRetriever(StaticKnowledgeRepository(), utc_now=lambda: NOW),
            runner,
        )

    def test_accepted_model_report_is_unchanged(self):
        repository, incident_id, context_id = prepared_repository()

        run = self.service(repository, SuccessfulFakeRunner()).run(
            incident_id, context_id=context_id
        )

        self.assertEqual(run.report["status"], "conclusive")
        self.assertNotIn("sli_assessment", run.report)

    def test_model_failure_still_fails_closed(self):
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(RuntimeError, "model unavailable"):
            self.service(repository, FailingFakeRunner()).run(
                incident_id, context_id=context_id
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_disabled_model_reports_the_registered_proof(self):
        repository, incident_id, context_id = prepared_repository()

        run = self.service(repository, None).run(incident_id, context_id=context_id)

        self.assertIsNone(run.audit)
        self.assertEqual(run.report["path"], "fast")
        self.assertEqual(
            run.report["root_cause"]["cause_id"], "kubernetes.container-oomkilled"
        )
        # Nothing to say about the symptom or where to look, so no newer contract.
        self.assertEqual(run.report["schema_version"], "1.1.0")
        self.assertEqual(repository.get(incident_id)["status"], "REPORTED")


class AgentWorkerModelSwitchTests(unittest.TestCase):
    def test_api_key_is_required_only_when_the_model_is_enabled(self):
        root = str(ROOT / "knowledge")
        paths = {
            "knowledge_root": root,
            "knowledge_index_path": str(ROOT / "knowledge/index.yaml"),
        }
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(agent_runtime, "apply_migrations"),
        ):
            with self.assertRaisesRegex(ValueError, "ANTHROPIC_API_KEY"):
                agent_runtime.build_worker(agent_config(**paths))
            worker, _ = agent_runtime.build_worker(
                agent_config(**paths, model_enabled=False)
            )
        self.assertIsInstance(worker._agent, SLIAwareRCAService)


class SLIAdapterConfigTests(unittest.TestCase):
    def load(self, mutate):
        raw = yaml.safe_load(ADAPTER.read_text(encoding="utf-8"))
        mutate(raw)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            return load_krca_runtime_config(path)

    def test_v1_rejects_adapter_only_fields_and_stays_unchanged(self):
        with self.assertRaises(ContractViolation):
            self.load(lambda raw: raw.update(schema_version="1.0.0"))
        boutique = load_krca_runtime_config(ROOT / "config/online-boutique-krca.yaml")
        self.assertFalse(boutique.is_service_adapter)
        self.assertEqual(
            incident_runtime._prometheus_query_specs(boutique),
            incident_runtime._prometheus_query_specs(),
        )
        self.assertEqual(
            incident_runtime._prometheus_workload_query_specs(boutique),
            incident_runtime._prometheus_workload_query_specs(),
        )

    def test_adapter_requires_bindings_and_a_window_that_fits(self):
        with self.assertRaises(ContractViolation):
            self.load(lambda raw: raw["profiles"][0].pop("alert_bindings"))
        with self.assertRaisesRegex(ContractViolation, "window must exceed"):
            self.load(lambda raw: raw["collection"].update(window_seconds=1500))
        with self.assertRaisesRegex(ContractViolation, "policy is invalid"):
            self.load(lambda raw: raw["sli"].update(baseline_seconds=1700))

    def test_cluster_label_is_an_exact_matcher_on_every_query(self):
        adapter = self.load(
            lambda raw: raw["prometheus"]["labels"].update(cluster="cluster")
        )
        for spec in (
            *incident_runtime._prometheus_query_specs(adapter),
            *incident_runtime._prometheus_workload_query_specs(adapter),
        ):
            expression = spec.scoped_expression("bookstore", ("storefront",))
            self.assertIn('cluster="bookstore-prod"', expression)
            self.assertFalse(
                spec.matches_scope({"namespace": "bookstore"}, "bookstore")
            )
        self.assertIn(
            'cluster="bookstore-prod"',
            adapter.query_spec.scoped_expression(
                adapter.query_spec.qps_template,
                "bookstore",
                adapter.profiles[0].alerting_api,
            ),
        )

    def test_overlapping_scope_labels_are_rejected(self):
        for overlap in ({"operation": "service"}, {"cluster": "namespace"}):
            with self.subTest(overlap), self.assertRaisesRegex(
                ValueError, "must be distinct"
            ):
                self.load(lambda raw: raw["prometheus"]["labels"].update(overlap))

    def test_missing_steps_do_not_join_short_spikes(self):
        times = [float(item) for item in range(0, 1801, 15)]

        def compare(breached, absent=()):
            present = [item for item in times if item not in absent]
            return compare_sli(
                "failure_rate",
                {item: 0.5 if item in breached else 0.0 for item in present},
                {item: 10.0 for item in present},
                start=0,
                incident_start=1500,
                end=1800,
                step_seconds=15,
                policy=SLIAssessmentPolicy(),
            )

        spikes = {1500.0, 1515.0, 1560.0, 1575.0}
        split = compare(spikes, absent={1530.0, 1545.0})
        self.assertGreater(split["coverage"], 0.7)
        self.assertEqual(split["status"], "NOT_DEGRADED")
        run = {1590.0, 1605.0, 1620.0, 1635.0}
        sustained = compare(spikes | run, absent={1530.0, 1545.0, 1650.0})
        self.assertEqual(sustained["status"], "DEGRADED")
        self.assertEqual(sustained["incident_samples"], 6)
        self.assertEqual(sustained["onset_at"], "1970-01-01T00:26:00Z")

    def test_only_a_series_seen_to_the_end_is_normal(self):
        times = [float(item) for item in range(0, 1801, 15)]

        def compare(value=lambda _: 0.0, rate=lambda _: 10.0, absent=(), **options):
            present = [item for item in times if item not in absent]
            return compare_sli(
                "failure_rate",
                {item: value(item) for item in present},
                {item: rate(item) for item in present},
                start=0,
                incident_start=1500,
                end=1800,
                step_seconds=15,
                policy=SLIAssessmentPolicy(),
                **options,
            )

        def steps(first, last):
            return {float(item) for item in range(first, last + 1, 15)}

        lost = steps(1770, 1800)
        gappy = steps(300, 330)
        cases = (
            ({}, []),
            ({"absent": {1800.0}}, []),
            ({"absent": lost}, ["SERIES_LOST_BEFORE_END"]),
            # A series with such gaps in its baseline is no worse off than usual.
            ({"absent": lost | gappy}, []),
            # Yet no baseline excuses a loss that could hide a sustained breach.
            (
                {"absent": steps(1755, 1800) | steps(300, 375)},
                ["SERIES_LOST_BEFORE_END"],
            ),
            ({"absent": lost, "available_until": 1755.0}, []),
            (
                {"absent": steps(1740, 1800), "available_until": 1725.0},
                ["SERIES_LOST_BEFORE_END"],
            ),
            ({"absent": steps(1500, 1530)}, []),
            ({"absent": steps(1500, 1545)}, ["SERIES_INTERRUPTED"]),
            (
                {"rate": lambda item: 10.0 if item < 1770 else 3.0},
                ["TRAFFIC_LOST_BEFORE_END"],
            ),
            ({"rate": lambda item: 10.0 if item < 1770 else 7.0}, []),
            # Traffic that is as low at times in the baseline was not cut.
            ({"rate": lambda item: 3.0 if item % 300 == 0 else 10.0}, []),
        )
        for options, reasons in cases:
            with self.subTest(options=options):
                result = compare(**options)
                if reasons:
                    self.assertEqual(result["status"], "INSUFFICIENT_DATA")
                    self.assertEqual(result["reason_codes"], reasons)
                    self.assertIsNone(result["incident_value"])
                else:
                    self.assertEqual(result["status"], "NOT_DEGRADED")

        # What was seen to regress did regress, whatever became of it.
        broken = compare(lambda item: 0.5 if 1500 <= item else 0.0, absent=lost)
        self.assertEqual(broken["status"], "DEGRADED")
        self.assertEqual(broken["reason_codes"], [])

    def test_association_lag_uses_real_time_across_gaps(self):
        # A pseudo-random signal correlates only at its true lag.
        signal = [((index * index * 7 + index * 3) % 31) / 31 for index in range(40)]
        absent = {9, 17, 26}

        def associate(real_lag, maximum_lag):
            degraded = {
                "status": "DEGRADED",
                "onset_at": "1970-01-01T00:05:00Z",
                "last_breach_at": "1970-01-01T00:09:45Z",
            }
            return _associate_with_entrypoint(
                {
                    index * 15.0: signal[index - real_lag]
                    for index in range(real_lag, 40)
                    if index not in absent
                },
                {index * 15.0: signal[index] for index in range(40)},
                degraded,
                degraded,
                policy=SLIAssessmentPolicy(),
                maximum_lag=maximum_lag,
                minimum_samples=8,
                step_seconds=15,
            )

        matched = associate(real_lag=2, maximum_lag=5)
        self.assertEqual(matched["status"], "ASSOCIATED")
        self.assertEqual((matched["lag_samples"], matched["correlation"]), (2, 1.0))
        outside = associate(real_lag=4, maximum_lag=2)
        self.assertEqual(outside["status"], "NOT_ASSOCIATED")
        self.assertIn("CORRELATION_TOO_WEAK", outside["reason_codes"])

    def test_short_spike_and_elevated_baseline_are_not_regressions(self):
        times = [float(item) for item in range(0, 1801, 15)]

        def compare(function):
            return compare_sli(
                "failure_rate",
                {item: function(item) for item in times},
                {item: 10.0 for item in times},
                start=0,
                incident_start=1500,
                end=1800,
                step_seconds=15,
                policy=SLIAssessmentPolicy(),
            )

        spike = compare(lambda item: 0.5 if 1400 <= item < 1430 else 0.0)
        self.assertEqual(spike["status"], "NOT_DEGRADED")
        elevated = compare(lambda item: 0.3)
        self.assertEqual(elevated["status"], "NOT_DEGRADED")
        self.assertIn("BASELINE_ALREADY_ELEVATED", elevated["reason_codes"])


if __name__ == "__main__":
    unittest.main()
