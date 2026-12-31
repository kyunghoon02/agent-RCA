import json
import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from incident_platform.request_samples import MAX_HTTP_REQUESTS, collect_requests


class RequestSamplesTests(unittest.TestCase):
    start = datetime(2026, 6, 1, 12, 0, 0, 500000, tzinfo=timezone.utc)
    end = start + timedelta(minutes=1)
    begin = int(start.timestamp() * 1e9)
    failed = "a" * 32
    passed = "b" * 32

    def setUp(self):
        self.requests = []
        self.candidates = {"error": [self.failed], "ok": [self.passed]}
        self.config = {
            "cluster_id": "dev", "namespace": "shop", "environment": "test",
            "investigation": {"differential": {"enabled": True, "max_traces": 4}},
            "deep_probes": {"enabled": True, "tenant": "shop-tenant", "services": {
                "orders": {"path": {"/order/{id}": "order", "/health": "health"}},
            }},
        }
        self.traces = {trace_id: self.trace(trace_id) for trace_id in (self.failed, self.passed)}
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                case.requests.append((target.path, query, self.headers.get("X-Scope-OrgID")))
                if target.path == "/api/search":
                    cohort = "error" if "span:status = error" in query["q"][0] else "ok"
                    payload = {"traces": [{"traceID": key} for key in case.candidates[cohort]]}
                else:
                    payload = case.traces.get(target.path.rsplit("/", 1)[-1])
                if payload is None:
                    self.send_error(404)
                    return
                if payload == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/redirected")
                    self.end_headers()
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {
            "RCA_DEEP_TEMPO_URL": f"http://127.0.0.1:{server.server_port}",
        }))

    @staticmethod
    def attrs(values):
        return [{"key": key, "value": {"stringValue": value}}
                for key, value in values.items()]

    def batch(self, service, spans, environment="test"):
        return {"resource": {"attributes": self.attrs({
            "k8s.cluster.name": "dev", "k8s.namespace.name": "shop",
            "deployment.environment.name": environment, "service.name": service,
        })}, "scopeSpans": [{"spans": spans}]}

    def span(self, trace_id, key, start_ms, end_ms, **extra):
        return {
            "traceId": trace_id, "spanId": f"{key:016x}", "name": "private-operation",
            "startTimeUnixNano": str(self.begin + start_ms * 10**6),
            "endTimeUnixNano": str(self.begin + end_ms * 10**6),
            **extra,
        }

    def trace(self, trace_id):
        root = self.span(trace_id, 1, 0, 100, kind="SPAN_KIND_SERVER", attributes=[
            *self.attrs({"http.route": "/order/{id}", "user.email": "customer@example.org"}),
            {"key": "http.response.status_code",
             "value": {"intValue": "503" if trace_id == self.failed else "200"}},
        ])
        children = [self.span(trace_id, key, start, end, parentSpanId=root["spanId"])
                    for key, start, end in [(2, 10, 50), (3, 30, 60)]]
        return {"batches": [self.batch("orders", [root]), self.batch("db", children)]}

    def root(self, trace_id):
        return self.traces[trace_id]["batches"][0]["scopeSpans"][0]["spans"][0]

    def collect(self, **overrides):
        options = {"entrypoint": "orders", "services": ["orders", "db"],
                   "start": self.start, "end": self.end}
        return collect_requests(self.config, **{**options, **overrides})

    def test_scoped_cohorts_and_overlapping_children(self):
        result = self.collect()
        self.assertEqual(len(result), 2)
        for sample, outcome in zip(result, ["error", "ok"]):
            self.assertEqual(sample, {
                "outcome": outcome, "route": "order", "duration_ms": 100,
                "spans": [
                    {"service": "orders", "duration_ms": 100, "error": outcome == "error",
                     "self_ms": 50},
                    {"service": "db", "duration_ms": 40, "error": False, "self_ms": 40},
                    {"service": "db", "duration_ms": 30, "error": False, "self_ms": 30},
                ],
            })
        self.assertEqual(len(self.requests), 4)
        for path, query, tenant in self.requests:
            self.assertEqual(tenant, "shop-tenant")
            self.assertEqual(query["start"], [str(int(self.start.timestamp()))])
            self.assertEqual(query["end"], [str(int(self.end.timestamp()) + 1)])
            if path == "/api/search":
                self.assertEqual(query["limit"], ["2"])
                for expected in ('resource.service.name = "orders"', 'resource.k8s.cluster.name = "dev"',
                                 'resource.k8s.namespace.name = "shop"',
                                 'resource.deployment.environment.name = "test"',
                                 'span:kind = server', 'span.http.route = "/order/{id}"'):
                    self.assertIn(expected, query["q"][0])

    def test_excludes_out_of_scope_children_and_omits_self_time(self):
        trace = self.traces[self.failed]
        trace["batches"].append(self.batch("private", [
            self.span(self.failed, 4, 10, 99, parentSpanId=self.root(self.failed)["spanId"]),
        ]))
        failed, _ = self.collect()
        self.assertEqual([span["service"] for span in failed["spans"]], ["orders", "db", "db"])
        self.assertTrue(all("self_ms" not in span for span in failed["spans"]))

    def test_invalid_entry_and_unpaired_routes(self):
        for mutation in (
            {"startTimeUnixNano": str(self.begin - 1)},
            {"endTimeUnixNano": str(self.begin)},
            {"kind": 1},
            {"status": {"code": "UNKNOWN"}},
            {"attributes": self.attrs({"http.route": "/order/private"})},
            {"attributes": self.attrs({"http.route": "/health"}) + [
                {"key": "http.response.status_code", "value": {"intValue": 503}},
            ]},
            {"attributes": self.attrs({"http.route": "/order/{id}"})},
        ):
            with self.subTest(mutation=mutation):
                self.traces[self.failed] = self.trace(self.failed)
                self.root(self.failed).update(mutation)
                self.assertEqual(self.collect(), [])

    def test_duplicate_cross_cohort_and_missing_trace(self):
        self.candidates["ok"].append(self.failed)
        self.assertEqual(self.collect(), [])
        self.assertEqual(len(self.requests), 3)
        self.candidates["ok"].pop()
        del self.traces[self.failed]
        self.assertEqual(self.collect(), [])

    def test_rejects_search_over_quota_and_invalid_window(self):
        self.candidates["error"] *= 3
        self.assertEqual(self.collect(), [])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.collect(start=self.start.replace(tzinfo=None)), [])
        self.assertEqual(self.collect(end=self.start), [])
        self.assertEqual(len(self.requests), 1)

    def test_switch_scope_and_budget_validation(self):
        settings = self.config["investigation"]["differential"]
        settings["enabled"] = "true"
        self.assertEqual(self.collect(), [])
        settings["enabled"] = True
        settings["max_traces"] = MAX_HTTP_REQUESTS
        self.assertEqual(self.collect(), [])
        settings["max_traces"] = 4
        self.assertEqual(self.collect(services=["db"]), [])
        self.assertEqual(self.requests, [])

    def test_maximum_http_request_count(self):
        settings = self.config["investigation"]["differential"]
        settings["max_traces"] = MAX_HTTP_REQUESTS - 2
        for outcome, offset in (("error", 1), ("ok", 100)):
            self.candidates[outcome] = [
                f"{key:032x}" for key in range(offset, offset + settings["max_traces"] // 2)
            ]
        self.assertEqual(self.collect(), [])
        self.assertEqual(len(self.requests), MAX_HTTP_REQUESTS)

    def test_failed_provider_reads_return_no_partial_samples(self):
        for invalid in ("redirect", {"ignored": "x" * (512 * 1024)}):
            with self.subTest(invalid_type=type(invalid)):
                self.requests.clear()
                self.traces[self.passed] = invalid
                self.assertEqual(self.collect(), [])
                self.assertEqual(len(self.requests), 4)
