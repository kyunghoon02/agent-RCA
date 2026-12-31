"""Run with PYTHONPATH=src, RUN_ACTIVE_INVESTIGATION_WIRE=1 and POSTGRES_TEST_DSN.

Use a disposable PostgreSQL database and a local Docker daemon. Prometheus
serves synthetic samples from a random loopback port and scrapes no targets.
"""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from wsgiref.simple_server import make_server

from incident_platform.evidence import format_time
from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_runtime import investigation_from_environment
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from tests import test_sli_rca_pipeline as sli
from tests.test_recovery_prometheus import START_SCRIPT, docker
from tools.run_incident_viewer import ViewerRuntimeConfig, build_application


SCOPE = {"cluster_id": "bookstore-prod", "namespace": "bookstore", "environment": "wire"}
SERVICE = "storefront"
SUBJECT = "orders-api"
SIGNALS = {"latency_ms": (20, 300), "timeout_rate": (0, 0.25)}
WINDOW_SECONDS = 120


def openmetrics():
    start = int(sli.FIRED_AT.timestamp())
    lines = []
    for signal, (baseline, elevated) in SIGNALS.items():
        metric = f"rca_investigation_{signal}"
        lines.append(f"# TYPE {metric} gauge")
        for namespace, value in ((SCOPE["namespace"], elevated), ("other", elevated * 2)):
            labels = dict(
                SCOPE, namespace=namespace, service=SERVICE, kind="dependency",
                subject=SUBJECT, signal=signal,
            )
            selectors = ",".join(f"{key}={json.dumps(label)}" for key, label in labels.items())
            for offset in range(-240, WINDOW_SECONDS + 1, 30):
                reading = baseline if offset < 0 else value
                lines.append(f"{metric}{{{selectors}}} {reading} {start + offset}")
    return "\n".join([*lines, "# EOF", ""])


@unittest.skipUnless(
    os.environ.get("RUN_ACTIVE_INVESTIGATION_WIRE") == "1"
    and os.environ.get("POSTGRES_TEST_DSN"),
    "requires RUN_ACTIVE_INVESTIGATION_WIRE=1, POSTGRES_TEST_DSN and local Docker",
)
class ActiveInvestigationWireTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier(f"investigation_wire_{uuid4().hex}")
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        options = sql.SQL("-c search_path={}").format(schema).as_string()

        def connect():
            return psycopg.connect(dsn, options=options)

        apply_migrations(connect)
        self.history = InvestigationHistory(connect)
        self.connect = connect

    def configure_investigation(self):
        directory = self.enterContext(
            tempfile.TemporaryDirectory(prefix="agent-rca-investigation-")
        )
        root = Path(directory)
        config = root / "probes.json"
        config.write_text(json.dumps({
            **SCOPE,
            "services": {SERVICE: [
                {"kind": "dependency", "subject": SUBJECT, "signal": signal}
                for signal in SIGNALS
            ]},
        }), encoding="utf-8")
        return investigation_from_environment({
            "ACTIVE_INVESTIGATION_CONFIG": str(config),
            "PROMETHEUS_URL": self.start_prometheus(root),
        }, self.connect)

    def start_prometheus(self, root):
        container = docker(
            "create", "--publish", "127.0.0.1::9090", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--entrypoint", "/bin/sh",
            "prom/prometheus:v3.5.0", "-c", START_SCRIPT,
        )
        self.addCleanup(docker, "rm", "--force", "--volumes", container)
        for name, content in (("samples.om", openmetrics()), ("prometheus.yml", "global: {}\n")):
            path = root / name
            path.write_text(content, encoding="utf-8", newline="\n")
            path.chmod(0o644)
            docker("cp", str(path), f"{container}:/tmp/{name}")
        docker("start", container)
        address = docker("port", container, "9090/tcp").splitlines()[0]
        url = f"http://{address}"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if docker("inspect", "--format", "{{.State.Running}}", container) != "true":
                break
            try:
                with urlopen(f"{url}/-/ready", timeout=2):
                    return url
            except OSError:
                time.sleep(0.5)
        self.fail(f"Prometheus did not start: {docker('logs', container)[-2000:]}")

    def test_persists_scoped_observations_gate_findings_and_probe_history(self):
        follow_up = self.configure_investigation()
        pipeline = sli.SLIRCAPipelineTests()
        pipeline.setUp()
        telemetry = sli.healthy_telemetry()
        telemetry[SERVICE, "latency"] = sli.step(120.0, 1000.0)
        report = pipeline.report_for(
            telemetry, sli.LATENCY_ALERT, environment=SCOPE["environment"]
        )
        incident = pipeline.incidents.get(pipeline.incident_id)
        incident["window"]["incident_end"] = format_time(
            sli.FIRED_AT + timedelta(seconds=WINDOW_SECONDS)
        )
        PostgreSQLIncidentRepository(self.connect).create_or_get_by_deduplication_key(incident)
        self.assertIsNotNone(follow_up)
        follow_up(incident, report)
        result = self.history.get(incident["incident_id"])

        wrong_id = f'{incident["incident_id"]}-other'
        wrong_scope = {
            **incident, "incident_id": wrong_id,
            "alert": {
                **incident["alert"],
                "labels": {**incident["alert"]["labels"], "namespace": "other"},
            },
        }
        follow_up(wrong_scope, report)
        self.assertIsNone(self.history.get(wrong_id))

        self.assertIsNotNone(result)
        observations = {row["signal"]: row for row in result["observations"]}
        self.assertEqual(len(result["observations"]), len(SIGNALS))
        self.assertEqual(set(observations), set(SIGNALS))
        for signal, (baseline, elevated) in SIGNALS.items():
            row = observations[signal]
            self.assertEqual((row["baseline"], row["value"]), (baseline, elevated))
            self.assertEqual(
                (row["service"], row["subject"], row["source"]),
                (SERVICE, SUBJECT, "prometheus"),
            )
        evidence_ids = {row["evidence_id"] for row in observations.values()}
        self.assertEqual(len(evidence_ids), len(SIGNALS))
        (finding,) = [
            item for item in result["findings"]
            if item["family"] == "dependency" and item["subject"] == SUBJECT
        ]
        self.assertEqual(finding["level"], "suspected")
        self.assertEqual(set(finding["support_ids"]), evidence_ids)
        keys = [f"{SUBJECT}:{signal}" for signal in SIGNALS]
        self.assertEqual(result["probe_keys"], keys)
        self.assertEqual(result["rounds"], len(keys))
        self.assertEqual(
            [(step["key"], step["outcome"]) for step in result["steps"]],
            [(key, "success") for key in keys],
        )
        self.assertEqual(result["stop_reason"], "probes_exhausted")
        self.assert_viewer_investigation(incident["incident_id"], result)

    def test_incident_detail_updates_after_the_initial_report_is_stored(self):
        pipeline = sli.SLIRCAPipelineTests()
        pipeline.setUp()
        telemetry = sli.healthy_telemetry()
        telemetry[SERVICE, "latency"] = sli.step(120.0, 1000.0)
        report = pipeline.report_for(
            telemetry, sli.LATENCY_ALERT, environment=SCOPE["environment"]
        )
        incident_id = pipeline.incident_id
        report_id = report["report_id"]
        context = pipeline.incidents.get_context(report["context_id"])
        markdown = pipeline.incidents.get_report_markdown(report_id)
        incident = pipeline.incidents.get(incident_id)
        incident["window"]["incident_end"] = format_time(
            sli.FIRED_AT + timedelta(seconds=WINDOW_SECONDS)
        )

        repository = PostgreSQLIncidentRepository(self.connect)
        repository.create_or_get_by_deduplication_key(incident)
        repository.store_evidence(incident_id, pipeline.incidents.list_evidence(incident_id))
        repository.store_context(context)
        repository.store_report(report, markdown)

        base_url, token = self.start_viewer()
        url = f"{base_url}/api/v1/incidents/{incident_id}"
        before = self.get_viewer_json(url, token)
        self.assertNotIn("analysis_update", before)
        self.assertEqual(before["contexts"], [context])
        (initial_report,) = before["reports"]
        self.assertEqual(initial_report["report"], report)
        self.assertEqual(initial_report["markdown"], markdown)

        follow_up = self.configure_investigation()
        self.assertIsNotNone(follow_up)
        follow_up(repository.get(incident_id), repository.get_report(report_id))
        raw = self.history.get(incident_id)
        self.assertIsNotNone(raw)
        (dependency,) = [
            finding for finding in raw["findings"]
            if finding["family"] == "dependency" and finding["subject"] == SUBJECT
        ]
        self.assertEqual(dependency["role"], "upstream")
        self.assertEqual(dependency["level"], "suspected")
        (performance,) = [
            finding for finding in raw["findings"]
            if finding["family"] == "performance" and finding["role"] == "direct"
        ]
        self.assertEqual(performance["subject"], SUBJECT)
        self.assertEqual(performance["level"], "suspected")
        support_ids = performance["support_ids"]
        observation_ids = {row["evidence_id"] for row in raw["observations"]}
        self.assertEqual(len(observation_ids), 2)
        self.assertCountEqual(dependency["support_ids"], observation_ids)
        self.assertCountEqual(support_ids, observation_ids)

        after = self.get_viewer_json(url, token)
        self.assertEqual(after["reports"], before["reports"])
        self.assertEqual(after["contexts"], before["contexts"])
        self.assertEqual(repository.get_report(report_id), report)
        self.assertEqual(repository.get_report_markdown(report_id), markdown)
        with self.subTest("raw investigation references the initial report"):
            self.assertIn("source_report_id", raw.keys())
            self.assertEqual(raw["source_report_id"], report_id)
        with self.subTest("detail exposes the latest assessment"):
            self.assertIn("analysis_update", after.keys())
            self.assertEqual(after["analysis_update"], {
                "report_id": report_id,
                "status": "suspected",
                "cause_candidates": [{
                    "resource": SUBJECT,
                    "family": "performance",
                    "level": "suspected",
                    "support_ids": support_ids,
                }],
                "stop_reason": "probes_exhausted",
            })

    def start_viewer(self):
        token = f"wire-viewer-{uuid4().hex}"
        config = ViewerRuntimeConfig(
            bearer_token=token, max_response_bytes=1024 * 1024,
            postgres_host="127.0.0.1", postgres_port=5432,
            postgres_database="wire", postgres_username="wire", postgres_password="fixture",
        )

        def connect_read_only():
            connection = self.connect()
            connection.read_only = True
            return connection

        # Route production repositories to this test's isolated PostgreSQL schema.
        with patch(
            "tools.run_incident_viewer._postgres_connection_factory",
            return_value=connect_read_only,
        ):
            application = build_application(config)

        server = self.enterContext(make_server("127.0.0.1", 0, application))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", token

    def get_viewer_json(self, url, token):
        request = Request(url, headers={"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, HTTPStatus.OK)
            return json.load(response)

    def assert_viewer_investigation(self, incident_id, result):
        base_url, token = self.start_viewer()
        url = f"{base_url}/api/v1/incidents/{incident_id}/investigation"

        with self.assertRaises(HTTPError) as denied:
            urlopen(url, timeout=5)
        with denied.exception as response:
            self.assertEqual(response.code, HTTPStatus.UNAUTHORIZED)
            self.assertEqual(json.load(response)["error"]["code"], "UNAUTHORIZED")

        payload = self.get_viewer_json(url, token)
        expected_investigation = {
            "findings": result["findings"],
            "observations": result["observations"],
            "attribution": result["attribution"],
            "stop_reason": result["stop_reason"],
        }
        if "selection" in result:
            expected_investigation["selection"] = {
                field: result["selection"][field] for field in ("service", "entrypoint", "reason")
            }
        self.assertEqual(payload, {
            "schema_version": "1.0.0",
            "incident_id": incident_id,
            "investigation": expected_investigation,
            "status": {
                "execution": "completed",
                "assessment": "anomaly_observed",
                "queries": {"success": 2, "failure": 0, "missing": 0},
                "reasons": [],
            },
        })
