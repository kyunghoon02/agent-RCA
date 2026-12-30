"""Run with PYTHONPATH=src, RUN_MCP_OPS_WIRE=1 and POSTGRES_TEST_DSN.

The DSN must have a host, user, database and password usable by the Viewer
runtime. Set MCP_TEST_BINARY to use an existing build instead of go build.
"""

import json
import os
import queue
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from wsgiref.simple_server import make_server

from incident_platform.discovery import DiscoveryRepository, DiscoveryScope, parse_batch
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.incidents import AlertmanagerIngestionService
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from incident_platform.postgresql_recovery import PostgreSQLRecoveryRepository
from tools.run_incident_viewer import LazyIncidentViewerApplication


ROOT = Path(__file__).resolve().parents[1]
SCOPE = DiscoveryScope("production", "wire-cluster", "wire-app")
SERVICE = "wire-storefront"
DEPENDENCY = "wire-payments"
ENTRYPOINT = "POST /wire-orders"
TARGET = "POST /wire-charge"
START = "2026-12-01T09:01:00Z"
END = "2026-12-01T09:10:00Z"
ALERT = "WireStorefrontLatency"
PAST_ID = "inc-wire-past-0001"
OTHER_ID = "inc-wire-past-0002"
QUERY = "wirepool"
TOKEN = "wire-viewer-token-" + "x" * 32


def example(name):
    return json.loads((ROOT / "contracts" / "examples" / name).read_text("utf-8"))


def read_lines(stream, responses):
    try:
        for line in stream:
            responses.put(line)
    finally:
        responses.put(None)


@unittest.skipUnless(
    os.getenv("RUN_MCP_OPS_WIRE") == "1" and os.getenv("POSTGRES_TEST_DSN"),
    "requires RUN_MCP_OPS_WIRE=1 and POSTGRES_TEST_DSN",
)
class MCPOpsWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier(f"mcp_ops_wire_{uuid4().hex}")
        options = f"-c search_path={schema.as_string()} -c statement_timeout=10000"
        settings = conninfo_to_dict(dsn)
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            endpoint = connection.info.get_parameters()
        password = settings.get("password") or os.getenv("PGPASSWORD")
        if not password:
            raise ValueError("POSTGRES_TEST_DSN or PGPASSWORD must supply the Viewer password")

        admin = psycopg.connect(dsn, autocommit=True, connect_timeout=5,
                                options="-c statement_timeout=10000")
        cls.addClassCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        cls.addClassCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def connect():
            return psycopg.connect(dsn, connect_timeout=5, options=options)

        cls.viewer_environment = {
            "POSTGRES_HOST": endpoint.get("host", "localhost"),
            "POSTGRES_PORT": endpoint.get("port", "5432"),
            "POSTGRES_DATABASE": endpoint["dbname"],
            "POSTGRES_USERNAME": endpoint["user"],
            "POSTGRES_PASSWORD": password,
            "PGOPTIONS": options,
            "VIEWER_BEARER_TOKEN": TOKEN,
        }
        apply_migrations(connect)
        cls.seed_fixtures(connect)

    @classmethod
    def seed_fixtures(cls, connect):
        incidents = AlertmanagerIngestionService(PostgreSQLIncidentRepository(connect))
        incident = incidents.ingest({
            "alerts": [{
                "status": "firing",
                "labels": {
                    "alertname": ALERT, "namespace": SCOPE.namespace,
                    "service": SERVICE, "severity": "warning",
                },
                "startsAt": "2026-12-01T09:00:00Z",
                "fingerprint": "mcp-ops-wire-fixture",
            }],
        }, received_at=datetime.fromisoformat(START))[0].incident
        cls.incident_id = incident["incident_id"]

        memory = PostgreSQLIncidentMemoryRepository(connect)
        approved = {
            **example("incident-memory.example.json"),
            "incident_id": PAST_ID, "cluster_id": SCOPE.cluster_id,
            "namespace": SCOPE.namespace, "service": SERVICE,
            "title": f"Request latency rose after {QUERY} was exhausted",
        }
        memory.record(approved)
        memory.record({**approved, "incident_id": OTHER_ID, "namespace": "wire-other"})

        recovery = PostgreSQLRecoveryRepository(connect)
        verification = example("recovery-verification.example.json")
        performed = datetime.fromisoformat(verification["performed_at"])
        checked = datetime.fromisoformat(verification["observed_period"]["end"])
        action = recovery.record(
            cls.incident_id, performed_at=verification["performed_at"],
            performed_by="wire-operator", description="Rolled back wire storefront",
            now=performed,
        )["action"]
        cls.action_id = action["action_id"]
        claim = recovery.claim_next(
            namespace=SCOPE.namespace, worker_id="wire-fixture", now=checked,
            lease_duration=timedelta(minutes=1),
        )
        if claim is None or claim.action_id != cls.action_id:
            raise AssertionError("The fixture recovery action could not be claimed")
        recovery.finish(
            claim, {
                **verification, "incident_id": cls.incident_id, "action_id": cls.action_id,
                "entrypoint": {
                    "cluster_id": SCOPE.cluster_id, "namespace": SCOPE.namespace,
                    "service": SERVICE, "operation": ENTRYPOINT,
                },
            },
            window_end=checked, next_end=None, next_available_at=None, now=checked,
        )
        cls.recovery = recovery

        discovery = DiscoveryRepository(connect)
        source = {"service": SERVICE, "operation": ENTRYPOINT, "count": 3}
        target = {"service": DEPENDENCY, "operation": TARGET, "count": 2}
        discovery.ingest(parse_batch({
            **vars(SCOPE), "batch_id": str(uuid4()), "observed_at": START,
            "apis": [source], "edges": [],
        }))
        discovery.ingest(parse_batch({
            **vars(SCOPE), "batch_id": str(uuid4()), "observed_at": END,
            "apis": [source, target],
            "edges": [{
                "source_service": SERVICE, "source_operation": ENTRYPOINT,
                "target_service": DEPENDENCY, "target_operation": TARGET,
                "count": 2, "trace_count": 1,
            }],
        }))
        cls.discovery = discovery
        cls.memory = memory

    def test_postgres_fixtures(self):
        self.assertEqual(self.memory.get(PAST_ID)["review_status"], "approved")
        self.assertEqual(self.memory.get(OTHER_ID)["document"]["namespace"], "wire-other")
        history, = self.recovery.history(self.incident_id)
        self.assertEqual(history["action"]["action_id"], self.action_id)
        self.assertEqual(history["verification"]["verdict"], "RECOVERED")
        self.assertEqual(self.discovery.graph(SCOPE, datetime.fromisoformat(START))["edges"], [])
        changes = self.discovery.diff(
            SCOPE, datetime.fromisoformat(START), datetime.fromisoformat(END),
        )
        edge, = changes["edges"]["new"]
        self.assertEqual(edge["target_operation"], TARGET)

    def test_mcp_stdio_tools_read_postgres_through_viewer(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binary = self.build_binary(directory)
        self.enterContext(patch.dict(os.environ, self.viewer_environment))
        viewer = self.enterContext(make_server("127.0.0.1", 0, LazyIncidentViewerApplication()))
        viewer.timeout = 0.1
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                viewer.handle_request()

        server_thread = threading.Thread(target=serve, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 15)
        self.addCleanup(stop.set)

        log_path = directory / "mcp-stderr.log"
        with log_path.open("wb") as stderr:
            process = subprocess.Popen(
                [str(binary)], env={
                    **os.environ,
                    "VIEWER_API_ORIGIN": f"http://127.0.0.1:{viewer.server_port}",
                },
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                text=True, encoding="utf-8",
            )
        self.addCleanup(self.stop_process, process)
        responses = queue.Queue()
        reader = threading.Thread(target=read_lines, args=(process.stdout, responses), daemon=True)
        reader.start()

        def send(method, params=None, *, request_id=None):
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = params
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def request(request_id, method, params=None):
            send(method, params, request_id=request_id)
            try:
                line = responses.get(timeout=15)
            except queue.Empty:
                self.fail(f"{method} timed out")
            self.assertIsNotNone(line, log_path.read_text("utf-8", errors="replace"))
            response = json.loads(line)
            self.assertEqual(response["jsonrpc"], "2.0")
            self.assertEqual(response["id"], request_id)
            self.assertNotIn("error", response, response)
            return response["result"]

        initialized = request(1, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "mcp-ops-wire-test", "version": "1"},
        })
        self.assertIn("tools", initialized["capabilities"])
        send("notifications/initialized")
        tools = {tool["name"] for tool in request(2, "tools/list")["tools"]}

        incident = {"incident_id": self.incident_id}
        scope = vars(SCOPE)
        cases = [
            ("list_incidents", {"namespace": SCOPE.namespace, "search": ALERT, "limit": 1},
             (self.incident_id,), ()),
            ("get_incident", incident, (self.incident_id, ALERT), ()),
            ("get_incident_work", incident, (self.incident_id, "collection"), ()),
            ("search_incident_memory", {
                "cluster_id": SCOPE.cluster_id, "namespace": SCOPE.namespace,
                "service": SERVICE, "query": QUERY, "limit": 5,
            }, (PAST_ID,), (OTHER_ID,)),
            ("get_discovery_graph", {**scope, "as_of": START}, (ENTRYPOINT,), (TARGET,)),
            ("get_discovery_graph", {**scope, "as_of": END, "service": SERVICE},
             (ENTRYPOINT, TARGET), ()),
            ("diff_discovery_graph", {**scope, "start": START, "end": END, "service": SERVICE},
             (TARGET,), ()),
            ("diff_discovery_graph", {**scope, "start": START, "end": END},
             (TARGET,), ()),
            ("get_recovery_verification", incident, (self.action_id, "RECOVERED"), ()),
        ]
        with self.subTest(method="tools/list"):
            self.assertTrue({name for name, *_ in cases} <= tools, tools)
        for request_id, (name, arguments, present, absent) in enumerate(cases, start=3):
            with self.subTest(tool=name, arguments=arguments):
                result = request(request_id, "tools/call", {"name": name, "arguments": arguments})
                self.assertFalse(result.get("isError"), result)
                content, = result["content"]
                self.assertEqual(content["type"], "text")
                document = json.loads(content["text"])
                self.assertIsInstance(document, dict)
                encoded = json.dumps(document)
                for value in present:
                    self.assertIn(json.dumps(value), encoded)
                for value in absent:
                    self.assertNotIn(json.dumps(value), encoded)

    def build_binary(self, directory):
        supplied = os.getenv("MCP_TEST_BINARY")
        if supplied:
            return Path(supplied).resolve(strict=True)
        binary = directory / ("agent-rca-mcp.exe" if os.name == "nt" else "agent-rca-mcp")
        build = subprocess.run(
            ["go", "build", "-o", str(binary), "."], cwd=ROOT / "mcp",
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        return binary

    @staticmethod
    def stop_process(process):
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            process.stdin.close()
            process.stdout.close()
