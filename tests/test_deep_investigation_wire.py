"""Run with PYTHONPATH=src and POSTGRES_TEST_DSN for a disposable database."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from wsgiref.simple_server import make_server

from incident_platform.deployment_changes import PostgreSQLDeploymentChangeRepository
from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_runtime import investigation_from_environment
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from tests import test_sli_rca_pipeline as sli
from tools.run_incident_viewer import ViewerRuntimeConfig, build_application


SCOPE = {"cluster_id": "bookstore-prod", "namespace": "bookstore", "environment": "wire"}
SERVICES = {"storefront": (1, 80), "orders": (2, 160)}
END = sli.FIRED_AT + timedelta(minutes=2)
START_SECONDS = int(sli.FIRED_AT.timestamp())
NS = 10**9
TENANT = "deep-wire-tenant"
RAW_PATH = "/private-order/{id}"
RAW_SPAN = "PrivateOrderHandler"
PRIVATE = "private-payload-sentinel"
ROUTE = "order-route:deep_path_error_count"
SPAN = "order-span:deep_span_p95_ms_increase"


def tempo_batch(service, trace_id, began, duration, **overrides):
    attributes = {
        "k8s.cluster.name": SCOPE["cluster_id"],
        "k8s.namespace.name": SCOPE["namespace"],
        "deployment.environment.name": SCOPE["environment"],
        "service.name": service,
        **overrides,
    }
    return {
        "resource": {"attributes": [
            {"key": key, "value": {"stringValue": value}} for key, value in attributes.items()
        ]},
        "scopeSpans": [{"spans": [{
            "traceId": trace_id, "name": RAW_SPAN,
            "startTimeUnixNano": str(began), "endTimeUnixNano": str(began + duration * 10**6),
            "attributes": [{"key": "request.body", "value": {"stringValue": PRIVATE}}],
        }]}],
    }


class TelemetryHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        target = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(target.query).items()}
        self.server.requests.append((target.path, query, self.headers.get("X-Scope-OrgID")))
        payload = self.fixture(target.path, query)
        if payload is None:
            self.send_error(404)
            return
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def fixture(self, path, query):
        first = int(query.get("start", 0))
        if path == "/loki/api/v1/query_range":
            for service, (count, _) in SERVICES.items():
                labels = dict(SCOPE, service=service)
                selector = "{" + ",".join(f'{key}="{value}"' for key, value in labels.items()) + "}"
                if query.get("query") == selector:
                    current = first == START_SECONDS * NS
                    lines = [
                        {"path": RAW_PATH, "outcome": "ok", "request.body": PRIVATE},
                        {"path": "/unlisted", "outcome": "error", "request.body": PRIVATE},
                    ]
                    if current:
                        lines.extend([{"path": RAW_PATH, "outcome": "error"}] * count)
                    return {"status": "success", "data": {"resultType": "streams", "result": [{
                        "stream": labels,
                        "values": [[str(first + i), json.dumps(line)] for i, line in enumerate(lines)],
                    }]}}
        if path == "/api/search":
            for index, service in enumerate(SERVICES, 1):
                if f'resource.service.name = "{service}"' in query.get("q", ""):
                    trace_id = f"{index}{int(first == START_SECONDS)}".ljust(32, "a")
                    return {"traces": [{"traceID": trace_id}]}
        if path.startswith("/api/traces/"):
            trace_id = path.rsplit("/", 1)[-1]
            service = tuple(SERVICES)[int(trace_id[0]) - 1]
            duration = SERVICES[service][1] if first == START_SECONDS else 10
            return {"batches": [
                tempo_batch(service, trace_id, first * NS, duration),
                tempo_batch(service, trace_id, first * NS, 999, **{"k8s.namespace.name": "foreign"}),
                tempo_batch(service, trace_id, first * NS - 1, 999),
            ]}
        return None


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires disposable PostgreSQL")
class DeepInvestigationWireTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"deep_wire_{uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        self.connect = lambda: psycopg.connect(dsn, options=f"-c search_path={schema}")
        apply_migrations(self.connect)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="agent-rca-deep-wire-")))

    def start_server(self, server):
        self.enterContext(server)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def deployments(self):
        repo = self.root / "orders"
        repo.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(repo), *args], env=env, text=True, timeout=10,
            ).strip()

        git("init", "-q")
        git("config", "user.name", "Wire Fixture")
        git("config", "user.email", "wire@example.invalid")
        changes = PostgreSQLDeploymentChangeRepository(self.connect)
        commits = []
        for change_id, deployed_at, value in (
            ("previous", sli.FIRED_AT - timedelta(minutes=10), "old"),
            ("current", sli.FIRED_AT + timedelta(seconds=15), PRIVATE),
        ):
            (repo / "orders.py").write_text(
                f"def place_order():\n    return {value!r}\n\ndef unchanged():\n    return 0\n",
                encoding="utf-8",
            )
            git("add", "orders.py")
            git("commit", "-qm", change_id)
            sha = git("rev-parse", "HEAD")
            commits.append(sha)
            changes.register(
                change_id=change_id, cluster_id=SCOPE["cluster_id"], namespace=SCOPE["namespace"],
                service="orders", deployed_at=deployed_at.isoformat(), version=change_id, git_commit=sha,
            )
        with self.connect() as connection:
            connection.execute(
                "UPDATE deployment_changes SET recorded_at = %s", (sli.FIRED_AT,)
            )
        return repo, commits

    def investigate(self):
        repo, commits = self.deployments()
        telemetry = ThreadingHTTPServer(("127.0.0.1", 0), TelemetryHandler)
        telemetry.requests = []
        url = self.start_server(telemetry)
        config_path = self.root / "investigation.json"
        config_path.write_text(json.dumps({
            **SCOPE,
            "services": {service: [] for service in SERVICES},
            "prefer_ranked_service": True,
            "multi_service": {"enabled": True},
            "investigation": {"priority": {
                "enabled": True, "max_total_cost": 6, "default_cost": 3,
                "costs": {ROUTE: 1, SPAN: 2},
            }},
            "deep_probes": {"enabled": True, "tenant": TENANT, "services": {
                service: {"path": {RAW_PATH: "order-route"}, "span": {RAW_SPAN: "order-span"}}
                for service in SERVICES
            }},
            "code_correlation": {"enabled": True, "services": {
                service: {**SCOPE, "repository_env": "KRCA_DEEP_WIRE_REPO", "functions": [
                    {"file": "orders.py", "function": function, "subjects": ["order-span"]}
                    for function in ("place_order", "unchanged")
                ]} for service in SERVICES
            }},
        }), encoding="utf-8")
        pipeline = sli.SLIRCAPipelineTests()
        pipeline.setUp()
        report = pipeline.report_for(
            sli.failing(*SERVICES), sli.ERROR_ALERT, environment=SCOPE["environment"],
        )
        self.assertEqual(report["sli_assessment"]["leading_services"], ["orders"])
        incident = pipeline.incidents.get(pipeline.incident_id)
        incident["window"]["incident_end"] = END.isoformat()
        PostgreSQLIncidentRepository(self.connect).create_or_get_by_deduplication_key(incident)
        with patch.dict(os.environ, {
            "RCA_DEEP_LOKI_URL": url, "RCA_DEEP_TEMPO_URL": url, "KRCA_DEEP_WIRE_REPO": str(repo),
        }):
            follow_up = investigation_from_environment({
                "ACTIVE_INVESTIGATION_CONFIG": str(config_path), "PROMETHEUS_URL": url,
            }, self.connect)
            follow_up(incident, report)
            wrong_scope = {**incident, "incident_id": f"{incident['incident_id']}-foreign", "alert": {
                **incident["alert"], "labels": {**incident["alert"]["labels"], "namespace": "foreign"},
            }}
            requests = list(telemetry.requests)
            follow_up(wrong_scope, report)
            self.assertEqual(telemetry.requests, requests)

        incident_id = incident["incident_id"]
        history = InvestigationHistory(self.connect)
        self.assertIsNone(history.get(wrong_scope["incident_id"]))
        return incident_id, history.get(incident_id), commits, requests

    def viewer(self, incident_id):
        token = uuid4().hex
        config = ViewerRuntimeConfig(
            bearer_token=token, max_response_bytes=1024 * 1024,
            postgres_host="127.0.0.1", postgres_port=5432,
            postgres_database="wire", postgres_username="wire", postgres_password="fixture",
        )

        def connect_read_only():
            connection = self.connect()
            connection.read_only = True
            return connection

        with patch("tools.run_incident_viewer._postgres_connection_factory", return_value=connect_read_only):
            application = build_application(config)
        url = self.start_server(make_server("127.0.0.1", 0, application))
        request = Request(
            f"{url}/api/v1/incidents/{incident_id}/investigation",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            return json.load(response)

    def test_persists_and_projects_budgeted_scoped_deep_evidence_and_code_overlap(self):
        incident_id, stored, commits, requests = self.investigate()
        self.assertIsNotNone(stored)
        self.assertEqual(stored["selection"], {
            "service": "orders", "entrypoint": "storefront", "reason": "unique_leader",
        })
        self.assertEqual(stored["stop_reason"], "cost_budget")
        self.assertCountEqual(stored["probe_keys"], [ROUTE, SPAN])
        self.assertEqual(stored["rounds"], 2)
        self.assertEqual(len(requests), 12)
        self.assertTrue(all(tenant == TENANT for _, _, tenant in requests))
        for service in SERVICES:
            searches = [query for path, query, _ in requests if path == "/api/search"
                        and f'resource.service.name = "{service}"' in query["q"]]
            self.assertEqual(len(searches), 2)
            for query in searches:
                for attribute, key in (
                    ("k8s.cluster.name", "cluster_id"), ("k8s.namespace.name", "namespace"),
                    ("deployment.environment.name", "environment"),
                ):
                    self.assertIn(f'resource.{attribute} = "{SCOPE[key]}"', query["q"])

        payload = self.viewer(incident_id)
        self.assertEqual((payload["schema_version"], payload["incident_id"]), ("1.0.0", incident_id))
        public = payload["investigation"]
        self.assertEqual(public["selection"], stored["selection"])
        for private in (PRIVATE, RAW_PATH, RAW_SPAN, TENANT, str(self.root.name)):
            self.assertNotIn(private, json.dumps(stored))
            self.assertNotIn(private, json.dumps(payload))

        stored_by_service = {row["service"]: row for row in stored["cross_service"]["services"]}
        for result, is_public in ((stored, False), (public, True)):
            rows = {row["service"]: row for row in result["cross_service"]["services"]}
            self.assertEqual(set(rows), set(SERVICES))
            self.assertEqual(result["observations"], rows["orders"]["observations"])
            self.assertEqual(result["code_correlations"], rows["orders"]["code_correlations"])
            all_ids = set()
            for service, (count, latency) in SERVICES.items():
                row = rows[service]
                observations = row["observations"]
                self.assertEqual(len(observations), 2)
                self.assertEqual({item["service"] for item in observations}, {service})
                self.assertEqual({
                    (item["subject"], item["signal"], item["source"], item["value"], item["baseline"])
                    for item in observations
                }, {
                    ("order-route", "deep_path_error_count", "loki", count, 0),
                    ("order-span", "deep_span_p95_ms_increase", "tempo", latency, 10),
                })
                ids = {item["evidence_id"] for item in observations}
                self.assertEqual(len(ids), 2)
                self.assertTrue(all_ids.isdisjoint(ids))
                all_ids.update(ids)
                self.assertEqual(ids, {
                    item["evidence_id"] for item in stored_by_service[service]["observations"]
                })
                self.assertEqual(row["findings"], [])
            self.assertEqual(rows["storefront"]["code_correlations"], [])
            span_id, = (item["evidence_id"] for item in rows["orders"]["observations"]
                        if item["source"] == "tempo")
            overlap, = rows["orders"]["code_correlations"]
            expected = {
                "file": "orders.py", "function": "place_order",
                "before_sha": commits[0], "after_sha": commits[1],
                "changed_lines": [{"old": [2, 2], "new": [2, 2]}], "evidence_ids": [span_id],
            }
            if is_public:
                self.assertEqual(overlap, expected)
            else:
                self.assertEqual({key: overlap[key] for key in expected}, expected)
                self.assertEqual((overlap["previous_change_id"], overlap["change_id"]),
                                 ("previous", "current"))
