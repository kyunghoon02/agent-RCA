import json
import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from incident_platform.request_differential import compare_requests
from incident_platform.request_samples import MAX_HTTP_REQUESTS, collect_request_batch, collect_requests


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
                    traceql = query["q"][0]
                    if "span:duration >=" in traceql:
                        cohort = "slow"
                    elif "span:duration <" in traceql:
                        cohort = "fast"
                    else:
                        cohort = "error" if "span:status = error" in traceql else "ok"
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

    def collect(self, collector=collect_requests, **overrides):
        options = {"entrypoint": "orders", "services": ["orders", "db"],
                   "start": self.start, "end": self.end}
        return collector(self.config, **{**options, **overrides})

    def populate_cohorts(self, cohorts):
        settings = self.config["investigation"]["differential"]
        del settings["max_traces"]
        for offset, (cohort, ms, code) in enumerate(cohorts):
            self.candidates[cohort] = []
            for index in range(1, 9):
                trace_id = f"{offset * 8 + index:032x}"
                self.candidates[cohort].append(trace_id.lstrip("0"))
                self.traces[trace_id] = self.trace(trace_id)
                self.root(trace_id)["endTimeUnixNano"] = str(self.begin + ms * 10**6)
                self.root(trace_id)["attributes"][-1]["value"]["intValue"] = code

    def test_default_error_cohorts_feed_comparison(self):
        self.populate_cohorts((("error", 100, 503), ("ok", 100, 200)))
        result = self.collect(collect_request_batch)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["http_requests"], MAX_HTTP_REQUESTS)
        self.assertEqual(len(self.requests), MAX_HTTP_REQUESTS)
        self.assertEqual([query["limit"] for _, query, _ in self.requests[:2]], [["8"], ["8"]])
        comparison = compare_requests(result["requests"], services=["orders", "db"])
        self.assertEqual(comparison["orders"]["error"]["status"], "positive")
        self.assertEqual(comparison["db"]["error"]["status"], "insufficient")

    def test_latency_cohorts_feed_comparison_without_failed_requests(self):
        self.populate_cohorts((("fast", 100, 200), ("slow", 250, 200)))
        self.config["investigation"]["differential"]["latency_threshold_ms"] = 250
        result = self.collect(collect_request_batch)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["http_requests"], MAX_HTTP_REQUESTS)
        self.assertEqual(len(self.requests), MAX_HTTP_REQUESTS)
        self.assertEqual({sample["outcome"] for sample in result["requests"]}, {"ok"})
        for (_, query, _), operator in zip(self.requests[:2], ("<", ">=")):
            self.assertEqual(query["limit"], ["8"])
            self.assertIn(f"span:duration {operator} 250000000ns", query["q"][0])
            self.assertIn('span.http.route = "/order/{id}"', query["q"][0])
            self.assertIn("span:status != error", query["q"][0])
        comparison = compare_requests(result["requests"], services=["orders"], latency_threshold_ms=250)
        self.assertEqual(comparison["orders"]["latency"]["status"], "positive")
        self.assertEqual(comparison["orders"]["error"]["status"], "insufficient")

    def test_latency_revalidates_route_outcome_duration_and_duplicates(self):
        self.populate_cohorts((("fast", 100, 200), ("slow", 250, 200)))
        self.config["investigation"]["differential"]["latency_threshold_ms"] = 250
        wrong_duration, wrong_status, wrong_route = (
            key.zfill(32) for key in self.candidates["slow"][:3]
        )
        self.root(wrong_duration)["endTimeUnixNano"] = str(self.begin + 249_999_999)
        self.root(wrong_status)["attributes"][-1]["value"]["intValue"] = 503
        self.root(wrong_route)["attributes"][0]["value"]["stringValue"] = "/health"
        self.candidates["fast"][-1] = self.candidates["slow"][-1].zfill(32)
        result = self.collect(collect_request_batch)
        self.assertEqual(result["status"], "insufficient")
        self.assertEqual(result["http_requests"], 16)
        self.assertEqual(len(self.requests), 16)
        self.assertEqual([row["duration_ms"] for row in result["requests"]], [100] * 7 + [250] * 4)

    def test_latency_provider_failure_discards_fast_cohort(self):
        self.populate_cohorts((("fast", 100, 200), ("slow", 250, 200)))
        self.config["investigation"]["differential"]["latency_threshold_ms"] = 250
        self.traces[self.candidates["slow"][0].zfill(32)] = "redirect"
        self.assertEqual(self.collect(collect_request_batch),
                         {"requests": [], "status": "failed", "http_requests": 11})
        self.assertEqual(len(self.requests), 11)

    def test_scoped_cohorts_and_overlapping_children(self):
        result = self.collect()
        self.assertEqual(len(result), 2)
        for sample, outcome in zip(result, ["error", "ok"]):
            self.assertEqual(sample, {
                "outcome": outcome, "route": "order", "duration_ms": 100, "topology_complete": True,
                "spans": [
                    {"service": "orders", "duration_ms": 100, "error": outcome == "error",
                     "self_ms": 50, "span_id": "s1", "parent_span_id": "", "start_ms": 0},
                    {"service": "db", "duration_ms": 40, "error": None, "self_ms": 40,
                     "span_id": "s2", "parent_span_id": "s1", "start_ms": 10},
                    {"service": "db", "duration_ms": 30, "error": None, "self_ms": 30,
                     "span_id": "s3", "parent_span_id": "s1", "start_ms": 30},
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
        self.assertIs(failed["topology_complete"], False)
        self.assertEqual([span["service"] for span in failed["spans"]], ["orders", "db", "db"])
        self.assertTrue(all("self_ms" not in span for span in failed["spans"]))

    def test_missing_parent_marks_topology_incomplete(self):
        children = self.traces[self.failed]["batches"][1]["scopeSpans"][0]["spans"]
        children[0]["parentSpanId"] = f"{99:016x}"
        failed, _ = self.collect()
        self.assertIs(failed["topology_complete"], False)
        self.assertEqual([span["span_id"] for span in failed["spans"]], ["s1", "s2"])

    def test_explicit_cache_hit_requires_a_bool(self):
        batches = self.traces[self.failed]["batches"]
        children = batches[1]["scopeSpans"][0]["spans"]
        children[0]["attributes"] = [{"key": "cache.hit", "value": {"boolValue": False}}]
        children[1]["attributes"] = [{"key": "cache.hit", "value": {"stringValue": "true"}}]
        failed, _ = self.collect()
        _, miss, untyped = failed["spans"]
        self.assertIs(miss["cache_hit"], False)
        self.assertNotIn("cache_hit", untyped)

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
        self.assertEqual(self.collect(collect_request_batch),
                         {"requests": [], "status": "failed", "http_requests": 1})
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.collect(start=self.start.replace(tzinfo=None)), [])
        self.assertEqual(self.collect(end=self.start), [])
        self.assertEqual(len(self.requests), 1)

    def test_rejects_all_zero_search_identity(self):
        for raw_id in ("0", "0" * 32):
            with self.subTest(raw_id=raw_id):
                self.requests.clear()
                self.candidates["error"] = [raw_id]
                self.assertEqual(self.collect(collect_request_batch),
                                 {"requests": [], "status": "failed", "http_requests": 1})
                self.assertEqual(len(self.requests), 1)

    def test_switch_scope_and_budget_validation(self):
        settings = self.config["investigation"]["differential"]
        settings["enabled"] = "true"
        self.assertEqual(self.collect(collect_request_batch),
                         {"requests": [], "status": "unavailable", "http_requests": 0})
        settings["enabled"] = True
        settings["max_traces"] = MAX_HTTP_REQUESTS
        self.assertEqual(self.collect(collect_request_batch),
                         {"requests": [], "status": "invalid_config", "http_requests": 0})
        settings["max_traces"] = 4
        self.assertEqual(self.collect(services=["db"]), [])
        self.assertEqual(self.requests, [])

    def test_missing_endpoint_and_invalid_latency_threshold(self):
        with patch.dict(os.environ, {"RCA_DEEP_TEMPO_URL": ""}):
            self.assertEqual(self.collect(collect_request_batch),
                             {"requests": [], "status": "unavailable", "http_requests": 0})
        for value in (True, -1, "250", float("nan"), float("inf")):
            with self.subTest(threshold=value):
                self.config["investigation"]["differential"]["latency_threshold_ms"] = value
                self.assertEqual(self.collect(collect_request_batch),
                                 {"requests": [], "status": "invalid_config", "http_requests": 0})
        self.assertEqual(self.requests, [])

    def test_maximum_http_request_count(self):
        settings = self.config["investigation"]["differential"]
        settings["max_traces"] = MAX_HTTP_REQUESTS - 2
        for outcome, offset in (("error", 1), ("ok", 100)):
            self.candidates[outcome] = [
                f"{key:032x}" for key in range(offset, offset + settings["max_traces"] // 2)
            ]
        self.assertEqual(self.collect(collect_request_batch),
                         {"requests": [], "status": "insufficient", "http_requests": MAX_HTTP_REQUESTS})
        self.assertEqual(len(self.requests), MAX_HTTP_REQUESTS)

    def test_failed_provider_reads_return_no_partial_samples(self):
        for invalid in ("redirect", {"ignored": "x" * (512 * 1024)}):
            with self.subTest(invalid_type=type(invalid)):
                self.requests.clear()
                self.traces[self.passed] = invalid
                self.assertEqual(self.collect(collect_request_batch),
                                 {"requests": [], "status": "failed", "http_requests": 4})
                self.assertEqual(len(self.requests), 4)
