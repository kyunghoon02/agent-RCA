"""One service outside Kubernetes, from the shipped Compose file to a report."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import yaml

import tests.test_sli_rca_pipeline as pipeline
import tools.run_incident_worker as incident_runtime
from incident_platform.errors import ContractViolation
from incident_platform.incident_work import (
    InMemoryIncidentLocalizationWorkRepository,
    InMemoryIncidentWorkRepository,
)
from incident_platform.errors import PermanentProviderError
from incident_platform.evidence import format_time
from incident_platform.incidents import AlertmanagerIngestionService
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.providers.krca_metrics import PrometheusAPIFeatureProvider
from incident_platform.repository import InMemoryIncidentRepository
from incident_platform.stategraph import InMemoryStateGraphRepository
from tests.test_krca_runtime import CONFIG as BOUTIQUE_CONFIG
from tests.test_sli_rca_pipeline import (
    ADAPTER as BOOKSTORE,
    ERROR_ALERT,
    FIRED_AT,
    NOW,
    FakePrometheus,
    alert_payload,
    failing,
    step,
)
from tools.run_agent_worker import AgentWorkerRuntimeConfig
from tools.run_incident_receiver import ReceiverRuntimeConfig
from tools.run_incident_viewer import ViewerRuntimeConfig


ROOT = Path(__file__).resolve().parents[1]
STANDALONE = ROOT / "platform/standalone"
SINGLE = ROOT / "config/examples/standalone-adapter.yaml"
SINGLE_ALERTS = ROOT / "config/examples/standalone-alerts.yaml"


# Latency around an Incident that starts at FIRED_AT and ends a minute later.
RECOVERED = step(100.0, 500.0, until=FIRED_AT.timestamp())
LATER = step(100.0, 900.0, onset=(FIRED_AT + timedelta(minutes=3)).timestamp())


def compose():
    return yaml.safe_load((STANDALONE / "compose.yaml").read_text(encoding="utf-8"))


def example_settings():
    lines = (STANDALONE / ".env.example").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and line[0] != "#")


def service_environment(name):
    """Resolve one service's environment as Compose does with a filled .env."""

    settings = example_settings()

    def resolve(match):
        value = settings.get(match["name"], "")
        if not value and match["required"]:
            return "filled-with-a-long-value"
        return value or match["default"] or ""

    pattern = re.compile(
        r"\$\{(?P<name>\w+)(?::-(?P<default>[^}]*)|(?P<required>:\?)[^}]*)?\}"
    )
    return {
        key: pattern.sub(resolve, str(value))
        for key, value in compose()["services"][name]["environment"].items()
    }


def single_payload(**label_overrides):
    rule = yaml.safe_load(SINGLE_ALERTS.read_text(encoding="utf-8"))["groups"][0]["rules"][0]
    payload = alert_payload(ERROR_ALERT)
    labels = {**rule["labels"], "alertname": rule["alert"], **label_overrides}
    payload["alerts"][0].update(
        labels={key: value for key, value in labels.items() if value},
        annotations=rule["annotations"],
        fingerprint="app-server",
    )
    return payload


def single_telemetry(latency):
    return {
        ("app-server", "failure_rate"): step(0.0, 0.0),
        ("app-server", "latency"): latency,
        ("app-server", "qps"): step(20.0, 20.0),
        ("app-server", "latency_baseline"): step(100.0, 100.0),
    }


class StandaloneWorkerCase(unittest.TestCase):
    """The real entrypoint with no cluster client, no reconciler and an empty graph."""

    analyze = pipeline.SLIRCAPipelineTests.analyze

    def run_incident(
        self,
        adapter_path,
        telemetry,
        payload,
        *,
        graph=None,
        now=NOW,
        collected=None,
        prometheus=None,
        loki=None,
        **settings,
    ):
        self.adapter = load_krca_runtime_config(adapter_path)
        self.incidents = InMemoryIncidentRepository()
        self.graph = graph or InMemoryStateGraphRepository()
        collection = InMemoryIncidentWorkRepository(self.incidents)
        localization = InMemoryIncidentLocalizationWorkRepository(self.incidents)
        self.localization_work = localization
        prometheus = self.prometheus = prometheus or FakePrometheus(
            self.adapter, telemetry
        )

        def forbidden(*_, **__):
            raise AssertionError("standalone runtime built a cluster client")

        replacements = {
            "_postgres_connection_factory": lambda config: None,
            "apply_migrations": lambda factory: None,
            "PostgreSQLIncidentRepository": lambda factory: self.incidents,
            "PostgreSQLIncidentWorkRepository": lambda factory: collection,
            "PostgreSQLIncidentLocalizationWorkRepository": lambda factory: localization,
            "PostgreSQLStateGraphRepository": lambda factory: self.graph,
            "PrometheusHTTPAPI": lambda url: prometheus,
            "KubernetesHTTPAPI": forbidden,
            "LokiHTTPAPI": (lambda url: loki) if loki is not None else forbidden,
            "HubbleCLIClient": forbidden,
        }
        environment = {
            **service_environment("incident-worker"),
            "INCIDENT_WORKER_KRCA_CONFIG": str(adapter_path),
            "INCIDENT_WORKER_CLUSTER_ID": self.adapter.cluster_id,
            "INCIDENT_WORKER_TARGET_NAMESPACE": self.adapter.namespace,
            **settings,
        }
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, environment, clear=True))
            for name, value in replacements.items():
                stack.enter_context(patch.object(incident_runtime, name, value))
            worker = incident_runtime.build_worker(
                incident_runtime.IncidentWorkerRuntimeConfig.from_environment()
            )
        worker._clock = lambda: now
        worker._collection._clock = lambda: now
        self.incident_id = (
            AlertmanagerIngestionService(self.incidents)
            .ingest(payload, received_at=NOW)[0]
            .incident["incident_id"]
        )
        collection.enqueue(self.incident_id, available_at=NOW)
        self.collected = worker.process_one()
        self.assertEqual(self.collected["status"], "PROCESSED", self.collected)
        localization.enqueue(self.incident_id, available_at=NOW)
        if collected is not None:
            collected(worker)
        return worker.process_one()


class StandaloneWorkerTests(StandaloneWorkerCase):
    def test_single_service_regression_is_reported_against_its_baseline(self):
        localized = self.run_incident(
            SINGLE, single_telemetry(step(100.0, 900.0)), single_payload()
        )

        self.assertEqual(localized["status"], "PROCESSED", localized)
        self.assertEqual(
            self.collected["collector_statuses"],
            {
                "prometheus": "SUCCEEDED",
                "prometheus-api": "SUCCEEDED",
                "prometheus-signals": "SUCCEEDED",
            },
        )
        report = self.analyze(localized)[1]
        assessment = report["sli_assessment"]
        self.assertEqual(assessment["outcome"], "NO_ASSOCIATED_HOP")
        self.assertEqual(assessment["hops"], [])
        self.assertEqual(assessment["impact"]["status"], "DEGRADED")
        self.assertAlmostEqual(assessment["impact"]["baseline_value"], 100.0, delta=3)
        self.assertAlmostEqual(assessment["impact"]["incident_value"], 900.0, delta=20)
        self.assertIsNone(report["root_cause"])
        self.assertEqual(report["hypotheses"][0]["entity"]["name"], "app-server")
        self.assertIn("app-server handle-request p95 latency", report["hypotheses"][0]["summary"])
        self.assertEqual(report["symptom"], {"sli": "latency"})
        self.assertEqual(
            report["fault_localization"]["status"], "NO_SUSPICIOUS_DOWNSTREAM"
        )
        # Nothing was skipped silently: no collector is listed as incomplete.
        self.assertFalse([item for item in report["limitations"] if "Collector" in item])

    def test_single_service_outcomes_without_a_confirmed_regression(self):
        for latency, outcome in (
            (step(100.0, 100.0), "NO_SLI_REGRESSION"),
            (None, "INSUFFICIENT_TELEMETRY"),
        ):
            with self.subTest(outcome=outcome):
                localized = self.run_incident(
                    SINGLE, single_telemetry(latency), single_payload()
                )
                report = self.analyze(localized)[1]
                self.assertEqual(report["sli_assessment"]["outcome"], outcome)

    def test_declared_call_path_is_ranked_without_a_cluster(self):
        localized = self.run_incident(
            BOOKSTORE, failing("payments", "orders", "storefront"), alert_payload(ERROR_ALERT)
        )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        report = self.analyze(localized)[1]
        self.assertEqual(report["sli_assessment"]["leading_services"], ["payments"])

    def test_only_declared_services_become_resolvable(self):
        for name, status in (("app-server", "PROCESSED"), ("undeclared", "FAILED")):
            with self.subTest(service=name):
                localized = self.run_incident(
                    SINGLE,
                    single_telemetry(step(100.0, 900.0)),
                    single_payload(krca_profile="", service=name),
                )
                self.assertEqual(localized["status"], status, localized)
        self.assertEqual(localized["error_code"], "ENTITY_NOT_FOUND")


    def test_a_removed_service_is_not_resolved_from_an_older_graph(self):
        payload = single_payload(krca_profile="")
        first = self.run_incident(
            SINGLE, single_telemetry(step(100.0, 900.0)), payload
        )
        self.assertEqual(first["status"], "PROCESSED", first)
        raw = yaml.safe_load(SINGLE.read_text(encoding="utf-8").replace("app-server", "renamed"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            second = self.run_incident(path, {}, payload, graph=self.graph)
        self.assertEqual(second["error_code"], "ENTITY_NOT_FOUND")

    def run_with_latency(self, latency, *, collected=None):
        self.ending = single_payload()
        return self.run_incident(
            SINGLE,
            single_telemetry(latency),
            single_payload(),
            now=NOW + timedelta(minutes=10),
            collected=collected,
        )

    def resolve(self, _=None):
        """The alert ended one minute after it fired, but the notice comes late."""

        self.ending["alerts"][0].update(
            status="resolved", endsAt=format_time(FIRED_AT + timedelta(minutes=1))
        )
        AlertmanagerIngestionService(self.incidents).ingest(
            self.ending, received_at=NOW + timedelta(minutes=10)
        )

    def assert_withdrawn(self, comparison):
        self.assertEqual(comparison["status"], "INSUFFICIENT_DATA")
        self.assertIn("BREACH_AFTER_INCIDENT_END", comparison["reason_codes"])
        self.assertEqual(comparison["incident_samples"], 0)
        for name in (
            "incident_value",
            "incident_request_rate",
            "onset_at",
            "last_breach_at",
        ):
            self.assertIsNone(comparison[name], name)

    def test_an_end_known_at_localization_rejects_later_telemetry(self):
        localized = self.run_with_latency(LATER, collected=self.resolve)
        self.assertEqual(localized["status"], "FAILED", localized)
        self.assertEqual(self.incidents.get(self.incident_id)["status"], "FAILED")

    def test_an_end_known_after_the_context_excludes_later_breaches(self):
        def twice(timestamp):
            return max(RECOVERED(timestamp), LATER(timestamp))

        for name, latency in (("later", LATER), ("before and later", twice)):
            with self.subTest(breaches=name):
                localized = self.run_with_latency(latency)
                self.assertEqual(localized["status"], "PROCESSED", localized)
                self.resolve()
                report = self.analyze(localized)[1]
                assessment = report["sli_assessment"]
                self.assertEqual(assessment["outcome"], "INSUFFICIENT_TELEMETRY")
                self.assert_withdrawn(assessment["impact"])
                self.assertIn(
                    "incident unavailable", report["hypotheses"][0]["summary"]
                )
                markdown = self.incidents.get_report_markdown(report["report_id"])
                self.assertIn("incident unavailable", markdown)
                for value in ("900.0 ms", "882.0 ms"):
                    self.assertNotIn(value, markdown)

    def test_a_regression_that_recovered_before_the_end_is_kept(self):
        localized = self.run_with_latency(RECOVERED)
        self.resolve()
        assessment = self.analyze(localized)[1]["sli_assessment"]
        self.assertEqual(assessment["impact"]["status"], "DEGRADED")
        self.assertAlmostEqual(assessment["impact"]["incident_value"], 500.0, delta=15)

    def test_a_hop_that_breached_after_the_end_is_not_ranked(self):
        end = FIRED_AT + timedelta(minutes=1)
        telemetry = pipeline.healthy_telemetry()
        for service in ("storefront", "orders"):
            telemetry[(service, "failure_rate")] = step(0.001, 0.4, until=end.timestamp())
        telemetry[("payments", "failure_rate")] = step(0.001, 0.9)
        payload = alert_payload(ERROR_ALERT)
        localized = self.run_incident(
            BOOKSTORE, telemetry, payload, now=NOW + timedelta(minutes=5)
        )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        payload["alerts"][0].update(status="resolved", endsAt=format_time(end))
        AlertmanagerIngestionService(self.incidents).ingest(
            payload, received_at=NOW + timedelta(minutes=5)
        )
        report = self.analyze(localized)[1]
        assessment = report["sli_assessment"]
        self.assertEqual(assessment["leading_services"], ["orders"])
        self.assertNotIn(
            "90.00%", self.incidents.get_report_markdown(report["report_id"])
        )
        payments = next(h for h in assessment["hops"] if h["service"] == "payments")
        self.assertEqual(payments["status"], "INSUFFICIENT_DATA")
        self.assert_withdrawn(payments["signal"])

    def test_calls_of_an_earlier_incident_do_not_use_up_the_entity_budget(self):
        raw = yaml.safe_load(
            BOOKSTORE.read_text(encoding="utf-8").replace("payments", "archive")
        )
        telemetry = failing("payments", "orders", "storefront")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            earlier = self.run_incident(path, telemetry, alert_payload(ERROR_ALERT))
        self.assertEqual(earlier["status"], "PROCESSED", earlier)

        payload = alert_payload(ERROR_ALERT)
        payload["alerts"][0].update(
            fingerprint="second", startsAt=format_time(FIRED_AT + timedelta(seconds=1))
        )
        localized = self.run_incident(
            BOOKSTORE,
            telemetry,
            payload,
            graph=self.graph,
            INCIDENT_WORKER_LOCALIZATION_MAX_ENTITIES="4",
        )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        report = self.analyze(localized)[1]
        self.assertEqual(report["sli_assessment"]["leading_services"], ["payments"])
        context = self.incidents.get_context(report["context_id"])
        self.assertTrue(context["scope"]["own_incident_relations"])
        self.assertEqual(
            {
                entity["name"]
                for path in context["state_paths"]
                for entity in path["entities"]
            },
            {"storefront", "orders", "payments", "inventory"},
        )

    def test_a_failed_sli_query_is_not_reported_as_an_ordinary_result(self):
        class FailingRate(FakePrometheus):
            def query_range(self, expression, **window):
                if "histogram_quantile" in expression and 'operation="' in expression:
                    raise PermanentProviderError("rejected")
                return super().query_range(expression, **window)

        with patch(f"{__name__}.FakePrometheus", FailingRate):
            localized = self.run_incident(
                SINGLE, single_telemetry(step(100.0, 900.0)), single_payload()
            )
        self.assertEqual(self.collected["collector_statuses"]["prometheus-api"], "FAILED")
        self.assertEqual(localized["status"], "FAILED", localized)

    def test_an_interrupted_localization_can_be_retried(self):
        raw = yaml.safe_load(SINGLE.read_text(encoding="utf-8"))
        raw["profiles"][0]["dependencies"] = [
            {
                "edge_id": "request-write-file",
                "parent": {"service": "app-server", "operation": "handle-request"},
                "child": {"service": "app-server", "operation": "write-file"},
            }
        ]

        def stored_before_the_worker_stopped(worker):
            service = worker._krca_localization._localization_service
            records, _ = service._project(self.incidents.list_evidence(self.incident_id))
            self.assertIn("relation_interval", {item["record_type"] for item in records})
            self.graph.ingest(records)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            localized = self.run_incident(
                path,
                single_telemetry(step(100.0, 900.0)),
                single_payload(),
                collected=stored_before_the_worker_stopped,
            )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        assessment = self.analyze(localized)[1]["sli_assessment"]
        self.assertEqual(assessment["hops"][0]["operation"], "write-file")


class RuntimeSwitchTests(unittest.TestCase):
    def load(self, **overrides):
        environment = {**service_environment("incident-worker"), **overrides}
        environment = {key: value for key, value in environment.items() if value}
        with patch.dict(os.environ, environment, clear=True):
            return incident_runtime.IncidentWorkerRuntimeConfig.from_environment()

    def test_cluster_endpoints_stay_required_unless_switched_off(self):
        self.assertFalse(self.load().kubernetes_enabled)
        for value in ("true", ""):
            with self.assertRaisesRegex(ValueError, "LOKI_BASE_URL"):
                self.load(INCIDENT_WORKER_KUBERNETES_ENABLED=value)
        with self.assertRaisesRegex(ValueError, "HUBBLE_SERVER"):
            self.load(
                INCIDENT_WORKER_KUBERNETES_ENABLED="true", LOKI_BASE_URL="http://loki"
            )
        with self.assertRaisesRegex(ValueError, "must be true or false"):
            self.load(INCIDENT_WORKER_KUBERNETES_ENABLED="no")

    def test_cluster_only_collection_cannot_be_combined_with_the_switch(self):
        with self.assertRaisesRegex(ValueError, "requires Kubernetes"):
            self.load(INCIDENT_WORKER_NETWORK_PATHS_CONFIG="/app/config/paths.json")


class SingleServiceAdapterTests(unittest.TestCase):
    def load(self, raw, **options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            return load_krca_runtime_config(path, **options)

    def test_example_declares_one_service_and_no_call(self):
        adapter = load_krca_runtime_config(SINGLE)
        self.assertEqual(adapter.service_names, ("app-server",))
        self.assertEqual(adapter.profiles[0].dependencies, ())

    def test_propagation_profile_still_needs_a_call_path(self):
        raw = yaml.safe_load(BOUTIQUE_CONFIG.read_text(encoding="utf-8"))
        raw["profiles"][0]["dependencies"] = []
        with self.assertRaisesRegex(ContractViolation, "dependencies"):
            self.load(raw)
        self.assertEqual(
            self.load(raw, allow_empty_propagation=True).profiles[0].dependencies, ()
        )

    def test_provider_without_calls_needs_an_sli_source(self):
        adapter = load_krca_runtime_config(SINGLE)
        with self.assertRaisesRegex(ValueError, "without an SLI source"):
            PrometheusAPIFeatureProvider(object(), (), adapter.query_spec)

    def test_alerting_service_must_be_declared(self):
        raw = yaml.safe_load(SINGLE.read_text(encoding="utf-8"))
        raw["profiles"][0]["resource_names"] = ["another-service"]
        with self.assertRaisesRegex(ContractViolation, "escapes resource scope"):
            self.load(raw)


class ComposeTests(unittest.TestCase):
    def test_agent_model_flags_are_off_by_default_and_independently_opt_in(self):
        flags = ("AGENT_RCA_COMPACT_EVIDENCE_BATCH", "AGENT_RCA_LOG_TOKEN_USAGE")
        settings = example_settings()
        for flag in flags:
            self.assertEqual(settings.pop(flag), "0")
        for enabled in (None, *flags):
            overrides = {enabled: "1"} if enabled else {}
            with self.subTest(enabled=enabled), patch(
                f"{__name__}.example_settings", return_value={**settings, **overrides}
            ):
                environment = service_environment("agent-worker")
                for flag in flags:
                    self.assertEqual(environment[flag], "1" if flag == enabled else "0")

    def test_every_process_starts_from_the_example_settings(self):
        for service, config in (
            ("incident-worker", incident_runtime.IncidentWorkerRuntimeConfig),
            ("agent-worker", AgentWorkerRuntimeConfig),
            ("incident-webhook", ReceiverRuntimeConfig),
            ("viewer-api", ViewerRuntimeConfig),
        ):
            with self.subTest(service=service), patch.dict(
                os.environ, service_environment(service), clear=True
            ):
                config.from_environment()

    def test_viewer_api_does_not_use_the_owner_of_the_database(self):
        viewer = service_environment("viewer-api")
        owner = compose()["services"]["postgresql"]["environment"]["POSTGRES_USER"]
        self.assertNotEqual(viewer["POSTGRES_USERNAME"], owner)
        role = (STANDALONE / "initdb/viewer-role.sql").read_text(encoding="utf-8")
        self.assertIn(f"CREATE ROLE {viewer['POSTGRES_USERNAME']} LOGIN", role)

    def test_example_settings_name_the_example_adapter(self):
        settings = example_settings()
        path = (STANDALONE / settings["ADAPTER_FILE"]).resolve()
        adapter = load_krca_runtime_config(path)
        self.assertEqual(settings["ADAPTER_CLUSTER_ID"], adapter.cluster_id)
        self.assertEqual(settings["ADAPTER_NAMESPACE"], adapter.namespace)

    def test_database_image_matches_the_cluster_pin(self):
        versions = yaml.safe_load((ROOT / "platform/versions.yaml").read_text())
        digest = versions["incident_platform"]["postgresql"]["image_digest"]
        image = compose()["services"]["postgresql"]["image"]
        self.assertTrue(image.endswith(f"@{digest}"), image)

    def test_only_the_webhook_can_be_published_beyond_this_machine(self):
        self.assertEqual(example_settings()["WEBHOOK_BIND_ADDRESS"], "127.0.0.1")
        published = {
            name: service["ports"]
            for name, service in compose()["services"].items()
            if "ports" in service
        }
        self.assertEqual(
            published,
            {
                "incident-webhook": [
                    "${WEBHOOK_BIND_ADDRESS:-127.0.0.1}:${WEBHOOK_PORT:-8080}:8080"
                ],
                "viewer": ["127.0.0.1:${VIEWER_PORT:-3100}:3100"],
            },
        )


if __name__ == "__main__":
    unittest.main()
