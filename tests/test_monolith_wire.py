"""Run with PYTHONPATH=src, RUN_MONOLITH_WIRE=1, POSTGRES_TEST_DSN,
and DISCOVERY_TEST_BINARY pointing to a locally executable Go collector.
"""

import http.client
import io
import json
import os
import queue
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, make_server

from incident_platform.discovery import EDGE_FIELDS, DiscoveryRepository, DiscoveryScope
from incident_platform.discovery_krca import KRCADiscovery
from incident_platform.krca import APIRef
from incident_platform.krca_runtime import (
    KRCARuntimeCollectionPolicy,
    KRCARuntimeConfig,
    KRCARuntimeProfile,
)
from incident_platform.postgresql import apply_migrations
from incident_platform.providers.krca_metrics import PrometheusAPIFeatureQuerySpec
from tools.run_discovery import DiscoveryApplication


SCOPE = DiscoveryScope("test", "monolith-wire", "default")
SERVICE = "orders"
ROUTE = "/orders/{id}"
OPERATIONS = (f"GET {ROUTE}", "func.orders.load", "db.orders.select", "func.orders.audit")
RAW_PATH = "/orders/private-order-841"
RAW_URL = f"https://private-orders.example{RAW_PATH}?secret=wire-url-secret"
RAW_SQL = "SELECT * FROM orders WHERE customer_id = 'wire-sql-secret'"


def otlp_trace(second):
    trace_id = uuid4().hex
    spans = []
    # Millisecond offsets from the same second. Audit finishes after load,
    # so it owns their shared interval from 6 to 8 ms.
    for index, (parent, start_ms, end_ms, kind, name, attributes) in enumerate((
        (None, 1, 11, 2, f"GET {RAW_PATH}", {
            "http.request.method": "GET", "http.route": ROUTE,
            "url.full": RAW_URL, "url.path": RAW_PATH,
        }),
        (1, 2, 8, 1, "load order", {"discovery.operation": OPERATIONS[1]}),
        (2, 3, 5, 3, RAW_SQL, {
            "discovery.operation": OPERATIONS[2], "db.query.text": RAW_SQL,
            "db.statement": RAW_SQL,
        }),
        (1, 6, 9, 1, "audit order", {"discovery.operation": OPERATIONS[3]}),
    ), start=1):
        span = {
            "traceId": trace_id, "spanId": f"{index:016x}", "kind": kind, "name": name,
            "startTimeUnixNano": str(second * 1_000_000_000 + start_ms * 1_000_000),
            "endTimeUnixNano": str(second * 1_000_000_000 + end_ms * 1_000_000),
            "attributes": [
                {"key": key, "value": {"stringValue": value}}
                for key, value in attributes.items()
            ],
        }
        if parent is not None:
            span["parentSpanId"] = f"{parent:016x}"
        spans.append(span)
    return json.dumps({"resourceSpans": [{
        "resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": SERVICE}},
        ]},
        "scopeSpans": [{"spans": spans}],
    }]}).encode()


class WireRequestHandler(WSGIRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()


@unittest.skipUnless(
    os.getenv("RUN_MONOLITH_WIRE") == "1"
    and os.getenv("POSTGRES_TEST_DSN") and os.getenv("DISCOVERY_TEST_BINARY"),
    "requires RUN_MONOLITH_WIRE=1, POSTGRES_TEST_DSN and DISCOVERY_TEST_BINARY",
)
class MonolithWireTest(unittest.TestCase):
    def test_same_service_dependencies_survive_the_wire(self):
        import psycopg
        from psycopg import sql

        binary = Path(os.environ["DISCOVERY_TEST_BINARY"]).resolve(strict=True)
        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier("monolith_wire_" + uuid4().hex)
        timeouts = "-c statement_timeout=5000 -c lock_timeout=3000"
        admin = psycopg.connect(dsn, autocommit=True, connect_timeout=5, options=timeouts)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def connect():
            return psycopg.connect(
                dsn, connect_timeout=5, options=f"{timeouts} -c search_path={schema.as_string()}",
            )

        apply_migrations(connect)
        repository = DiscoveryRepository(connect)
        token = "monolith-wire-" + uuid4().hex
        app = DiscoveryApplication(repository, SCOPE, token)
        deliveries = queue.Queue()

        def capture(environ, start_response):
            body = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"]))
            environ["wsgi.input"] = io.BytesIO(body)

            def respond(status, headers, exc_info=None):
                deliveries.put((environ["PATH_INFO"], status, body))
                return start_response(status, headers, exc_info)

            return app(environ, respond)

        backend = make_server("127.0.0.1", 0, capture, handler_class=WireRequestHandler)
        self.addCleanup(backend.server_close)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(backend.shutdown)

        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        env = {
            **os.environ, "NO_PROXY": "127.0.0.1",
            "DISCOVERY_ENVIRONMENT": SCOPE.environment, "DISCOVERY_CLUSTER_ID": SCOPE.cluster_id,
            "DISCOVERY_NAMESPACE": SCOPE.namespace, "DISCOVERY_TOKEN": token,
            "DISCOVERY_LISTEN": f"127.0.0.1:{port}",
            "DISCOVERY_BACKEND_URL": f"http://127.0.0.1:{backend.server_port}",
            "DISCOVERY_FLUSH_SECONDS": "1",
            "DISCOVERY_CRITICAL_PATH_ENABLED": "1",
        }
        log = tempfile.TemporaryFile(mode="w+b")
        self.addCleanup(log.close)
        process = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop_collector, process)
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("Discovery listener did not start\n" + self.collector_log(log))

        second = int(time.time())
        payload = otlp_trace(second)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        for _ in range(2):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("POST", "/v1/traces", payload, headers)
                response = connection.getresponse()
                body = response.read()
                self.assertEqual(response.status, 200, body)
                self.assertEqual(int(json.loads(body).get("partialSuccess", {}).get("rejectedSpans", 0)), 0)
            finally:
                connection.close()

        try:
            path, status, wire_batch = deliveries.get(timeout=12)
        except queue.Empty:
            self.fail("No discovery batch reached WSGI\n" + self.collector_log(log))
        self.assertEqual(path, "/v1/discovery/batches")
        self.assert_no_raw_telemetry(wire_batch.decode())
        batch = json.loads(wire_batch)
        self.assertEqual(len(batch["critical_paths"]), 1)
        critical_path, = batch["critical_paths"]
        self.assertEqual(critical_path["root_service"], SERVICE)
        self.assertEqual(critical_path["root_operation"], OPERATIONS[0])
        self.assertIs(critical_path["error"], False)
        self.assertIs(critical_path["incomplete"], False)
        self.assertEqual(critical_path["duration_us"], 10_000)
        segments = critical_path["segments"]
        self.assertEqual(sum(segment["duration_us"] for segment in segments), critical_path["duration_us"])
        self.assertCountEqual(
            [(segment["service"], segment["operation"], segment["duration_us"]) for segment in segments],
            [(SERVICE, operation, duration) for operation, duration in zip(
                OPERATIONS, (3_000, 2_000, 2_000, 3_000),
            )],
        )
        self.assertEqual(status, "201 Created")
        with self.assertRaises(queue.Empty):
            deliveries.get(timeout=2)

        with connect() as connection:
            rows = connection.execute("SELECT body FROM discovery_batches").fetchall()
        self.assertEqual(len(rows), 1)
        (persisted,), = rows
        self.assertEqual(persisted["critical_paths"], batch["critical_paths"])
        as_of = datetime.now(timezone.utc)
        graph = repository.graph(SCOPE, as_of)
        for output in (json.dumps(persisted), json.dumps(graph, default=str)):
            self.assert_no_raw_telemetry(output)
        self.assertCountEqual(
            [(api["service"], api["operation"], api["count"]) for api in graph["apis"]],
            [(SERVICE, operation, 1) for operation in OPERATIONS],
        )
        expected = [
            (OPERATIONS[0], OPERATIONS[1]),
            (OPERATIONS[1], OPERATIONS[2]),
            (OPERATIONS[0], OPERATIONS[3]),
        ]
        self.assertCountEqual(
            [tuple(edge[field] for field in (*EDGE_FIELDS, "count", "trace_count"))
             for edge in graph["edges"]],
            [(SERVICE, source, SERVICE, target, 1, 1) for source, target in expected],
        )

        incident_id = "monolith-wire"
        with connect() as connection:
            connection.execute(
                "INSERT INTO incidents VALUES (%s, %s, 'COLLECTING', %s, %s, %s, '{}')",
                (incident_id, incident_id, as_of, as_of, as_of),
            )
        profile = KRCARuntimeProfile("orders", APIRef(SERVICE, OPERATIONS[0]), (SERVICE,), ())
        config = KRCARuntimeConfig(
            SCOPE.cluster_id, SCOPE.namespace,
            PrometheusAPIFeatureQuerySpec(
                "wire_errors{{scope}}", "wire_latency{{scope}}",
                "wire_requests{{scope}}", "wire_latency{{scope}}",
            ),
            KRCARuntimeCollectionPolicy(60, 5, 8, 8, 100), (profile,),
        )
        discovery = KRCADiscovery(repository, SCOPE, config, max_depth=2, max_services=1)
        selected = discovery.profile({
            "incident_id": incident_id,
            "alert": {"labels": {}},
            "source_entity": {"namespace": SCOPE.namespace},
            "window": {
                "baseline_start": (datetime.fromtimestamp(second, timezone.utc) - timedelta(seconds=1)).isoformat(),
                "incident_start": as_of.isoformat(), "incident_end": None, "recovery_end": None,
            },
        }, profile, cutoff=as_of)
        self.assertCountEqual(
            [(edge.parent, edge.child) for edge in selected.dependencies],
            [(APIRef(SERVICE, source), APIRef(SERVICE, target)) for source, target in expected],
        )
        self.assertEqual(selected.resource_names, (SERVICE,))

    def assert_no_raw_telemetry(self, output):
        for private in (RAW_URL, RAW_PATH, RAW_SQL, "wire-url-secret", "wire-sql-secret"):
            self.assertFalse(private in output, "Discovery leaked raw telemetry")

    @staticmethod
    def collector_log(log):
        end = log.seek(0, os.SEEK_END)
        log.seek(max(0, end - 4096))
        return log.read().decode(errors="replace")

    @staticmethod
    def stop_collector(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
