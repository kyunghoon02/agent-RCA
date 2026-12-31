import json
import os
import threading
import time
import unittest
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from incident_platform.deep_probes import build_deep_probes
from incident_platform.hypothesis_gate import _SIGNALS as GATE_SIGNALS


class DeepProbeTests(unittest.TestCase):
    start = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    end = start + timedelta(minutes=1)
    scope = {"cluster_id": "dev", "namespace": "shop", "environment": "test", "service": "orders"}
    tenant = "shop-tenant"

    def setUp(self):
        self.requests = []
        self.mode = None
        self.config = {
            **self.scope,
            "deep_probes": {
                "enabled": True,
                "tenant": self.tenant,
                "services": {
                    "orders": {
                        "path": {"/order/{id}": "order-route"},
                        "exception": {"orders.PaymentError": "payment-error", "orders.Old": "old"},
                        "frame": {"orders.place_order": "place-order"},
                        "span": {"PlaceOrder": "place-order"},
                    },
                },
            },
        }
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                case.requests.append((target.path, query, self.headers.get("X-Scope-OrgID")))
                if case.mode == "timeout":
                    time.sleep(0.2)
                payload = case.response(target.path, query)
                raw = json.dumps(payload).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except ConnectionError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.dict(os.environ, {
            "RCA_DEEP_LOKI_URL": address, "RCA_DEEP_TEMPO_URL": address,
        }))

    def response(self, path, query):
        incident_start = int(self.start.timestamp())
        first = int(query["start"][0])
        if path == "/loki/api/v1/query_range":
            current = first == incident_start * 10**9
            logs = [
                {"path": "/order/{id}", "outcome": "ok", "exception": "orders.Old"},
                {"path": "/order/secret", "outcome": "error", "exception": "customer@example.org"},
            ]
            if current:
                logs += [
                    {"path": "/order/{id}", "outcome": "error", "exception": "orders.PaymentError",
                     "frame": "orders.place_order", "request_args": "customer@example.org"},
                    {"path": "/order/{id}", "outcome": "error", "frame": "other.frame"},
                ]
            if self.mode == "cap":
                logs *= 128
            if self.mode == "size":
                logs[0]["message"] = "x" * (512 * 1024)
            labels = dict(self.scope)
            if self.mode == "foreign":
                labels["environment"] = "production"
            if self.mode == "time":
                first = int(query["end"][0])
            return {"status": "success", "data": {"resultType": "streams", "result": [
                {"stream": labels, "values": [
                    [str(first + offset), json.dumps(line)] for offset, line in enumerate(logs)
                ]},
            ]}}
        current = first == incident_start
        trace_id = ("a" if current else "b") * 32
        search_id = trace_id
        if self.mode == "abbreviated_trace":
            search_id = "a" if current else "b" * 31
            trace_id = search_id.zfill(32)
        if path == "/api/search":
            if isinstance(self.mode, tuple):
                return {"traces": [{"traceID": value} for value in self.mode]}
            return {"traces": [{"traceID": search_id}]}
        began = first * 10**9
        span = {
            "traceId": trace_id,
            "name": "PlaceOrder",
            "startTimeUnixNano": str(began),
            "endTimeUnixNano": str(began + (80 if current else 10) * 10**6),
            "attributes": [{"key": "request", "value": {"stringValue": "customer@example.org"}}],
        }
        attributes = {
            "k8s.cluster.name": "dev", "k8s.namespace.name": "shop",
            "deployment.environment.name": "test", "service.name": "orders",
        }

        def batch(resources, spans):
            return {
                "resource": {"attributes": [
                    {"key": key, "value": {"stringValue": value}} for key, value in resources.items()
                ]},
                "scopeSpans": [{"spans": spans}],
            }

        foreign = dict(attributes, **{"service.name": "other-service"})
        slow = dict(span, endTimeUnixNano=str(began + 10**9))
        outside = dict(slow, startTimeUnixNano=str(began - 1))
        if self.mode == "wrong_trace":
            span["traceId"] = "c" * 32
        if self.mode == "abbreviated_trace":
            span["traceId"] = b64encode(bytes.fromhex(trace_id)).decode("ascii")
        return {"batches": [batch(attributes, [span, outside]), batch(foreign, [slow])]}

    def build(self):
        return build_deep_probes(self.config, service="orders", start=self.start, end=self.end)

    def test_loki_scoped_counts_and_only_public_aliases_are_cached(self):
        probes = self.build()
        self.assertEqual([], self.requests)
        rows = {key: probe() for key, probe in probes.items() if "deep_span" not in key}
        expected = {
            "order-route:deep_path_ok_count": (1, 1),
            "order-route:deep_path_error_count": (2, 0),
            "payment-error:deep_new_exception_count": (1, 0),
            "place-order:deep_new_frame_count": (1, 0),
        }
        for key, values in expected.items():
            row, = rows[key]
            self.assertEqual(values, (row["value"], row["baseline"]))
            self.assertEqual(key, f"{row['subject']}:{row['signal']}")
            self.assertNotIn(row["signal"], GATE_SIGNALS)
            self.assertEqual("loki", row["source"])
            row["value"] = -1
            self.assertEqual(values[0], probes[key]()[0]["value"])
        self.assertEqual([], rows["old:deep_new_exception_count"])
        for secret in ("customer@example.org", "request_args", "/order/{id}", "orders.place_order"):
            self.assertNotIn(secret, json.dumps(rows))
        self.assertEqual(2, len(self.requests))
        for path, query, tenant in self.requests:
            self.assertEqual(("/loki/api/v1/query_range", self.tenant), (path, tenant))
            self.assertEqual(
                ['{cluster_id="dev",namespace="shop",environment="test",service="orders"}'],
                query["query"],
            )
        current, baseline = (request[1] for request in self.requests)
        self.assertEqual(current["start"], baseline["end"])
        self.assertEqual(int(current["end"][0]) - int(current["start"][0]),
                         int(baseline["end"][0]) - int(baseline["start"][0]))

    def test_tempo_validates_resource_scope_time_and_trace_identity(self):
        probes = self.build()
        key = "place-order:deep_span_p95_ms_increase"
        row, = probes[key]()
        self.assertEqual((80, 10), (row["value"], row["baseline"]))
        self.assertNotIn("customer@example.org", json.dumps(row))
        self.assertNotIn(row["signal"], GATE_SIGNALS)
        self.assertEqual([row], probes[key]())
        self.assertEqual(
            ["/api/search", "/api/traces/" + "a" * 32, "/api/search", "/api/traces/" + "b" * 32],
            [path for path, _, _ in self.requests],
        )
        for path, query, tenant in self.requests:
            self.assertEqual(self.tenant, tenant)
            if path == "/api/search":
                for matcher in (
                    'resource.k8s.cluster.name = "dev"', 'resource.k8s.namespace.name = "shop"',
                    'resource.deployment.environment.name = "test"', 'resource.service.name = "orders"',
                ):
                    self.assertIn(matcher, query["q"][0])
        self.mode = "wrong_trace"
        self.assertEqual([], self.build()[key]())

    def test_tempo_pads_abbreviated_search_ids_and_matches_base64_span_ids(self):
        self.mode = "abbreviated_trace"
        row, = self.build()["place-order:deep_span_p95_ms_increase"]()
        self.assertEqual((80, 10), (row["value"], row["baseline"]))
        self.assertEqual(
            ["/api/search", "/api/traces/" + "a".zfill(32),
             "/api/search", "/api/traces/0" + "b" * 31],
            [path for path, _, _ in self.requests],
        )

    def test_tempo_rejects_invalid_and_duplicate_search_ids(self):
        key = "place-order:deep_span_p95_ms_increase"
        for value in ("0", "0" * 32, "", "a" * 33, "A", "g", None, 1):
            with self.subTest(value=value):
                self.mode = (value,)
                self.requests.clear()
                self.assertEqual([], self.build()[key]())
                self.assertEqual(["/api/search"], [path for path, _, _ in self.requests])

        self.mode = ("a", "0a")
        self.requests.clear()
        self.assertEqual([], self.build()[key]())
        self.assertEqual(
            ["/api/search", "/api/traces/" + "a".zfill(32)],
            [path for path, _, _ in self.requests],
        )

    def test_malformed_foreign_and_truncated_loki_responses_are_cached_as_empty(self):
        for mode in ("foreign", "time", "cap", "size"):
            with self.subTest(mode=mode):
                self.mode = mode
                probes = self.build()
                requests = len(self.requests)
                self.assertEqual([], probes["order-route:deep_path_ok_count"]())
                self.assertEqual([], probes["order-route:deep_path_error_count"]())
                self.assertEqual(requests + 1, len(self.requests))

    def test_requires_opt_in_and_env_endpoint(self):
        self.config["deep_probes"]["enabled"] = False
        self.assertEqual({}, self.build())
        self.config["deep_probes"]["enabled"] = True
        with patch.dict(os.environ, {"RCA_DEEP_LOKI_URL": "", "RCA_DEEP_TEMPO_URL": ""}):
            self.assertEqual({}, self.build())
        self.assertEqual([], self.requests)
        self.config["deep_probes"]["tenant"] = "tenant-a|tenant-b"
        with self.assertRaises(ValueError):
            self.build()
        self.config["deep_probes"]["tenant"] = self.tenant
        self.config["deep_probes"]["loki_url"] = "https://example.org"
        with self.assertRaises(ValueError):
            self.build()

    def test_timeout_stops_collection_and_caches_the_failure(self):
        self.mode = "timeout"
        probes = self.build()
        with patch("incident_platform.deep_probes._REQUEST_TIMEOUT", 0.05):
            self.assertEqual([], probes["order-route:deep_path_ok_count"]())
        self.assertEqual([], probes["place-order:deep_new_frame_count"]())
        self.assertEqual(1, len(self.requests))


if __name__ == "__main__":
    unittest.main()
