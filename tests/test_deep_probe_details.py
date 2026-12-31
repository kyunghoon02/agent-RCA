import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from incident_platform.deep_probes import build_deep_probes


class DeepProbeDetailTests(unittest.TestCase):
    start = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    end = start + timedelta(minutes=1)
    first_ns = int(start.timestamp()) * 10**9
    scope = {"cluster_id": "dev", "namespace": "shop", "environment": "test", "service": "orders"}
    config = {
        **scope,
        "deep_probes": {
            "enabled": True, "tenant": "shop",
            "services": {"orders": {
                "path": {"/orders/{private}": "orders-route", "/other": "other-route"},
                "exception": {"private.Timeout": "orders-timeout"},
                "span": {"PrivateSpanName": "orders-span"},
            }},
        },
    }

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "RCA_DEEP_LOKI_URL": "http://loki", "RCA_DEEP_TEMPO_URL": "http://tempo",
        }))
        self.transport = self.enterContext(patch(
            "incident_platform.deep_probes.BoundedJSONTransport.get_json", side_effect=self.response,
        ))
        self.invalid_baseline = False
        self.sink = Mock()

    def build(self, sink=None):
        return build_deep_probes(
            self.config, service="orders", start=self.start, end=self.end, detail_sink=sink,
        )

    def response(self, url, **kwargs):
        target = urlsplit(url)
        first = int(parse_qs(target.query)["start"][0])
        if target.hostname == "loki":
            current = first == self.first_ns
            line = {
                "path": "/orders/{private}", "outcome": "error",
                "exception_type": "TimeoutError", "error_code": "connection_refused",
                "reason": "private@example.org", "trace_id": "a" * 32,
                "span_id": "0" * 16, "status_code": 503, "duration_ms": 12.5,
                "operation": "private-operation", "message": "private-message",
                "stack": "private-stack", "timestamp_ns": 123, "alias": "private-alias",
            }
            if current:
                rows = [
                    dict(line, exception="private.Timeout"),
                    dict(line, outcome="ok", status_code=200),
                    dict(line, path="/other", status_code=418),
                    dict(line, status_code=True, trace_id="private-id", error_code="private-code"),
                    line, line,
                ]
            else:
                rows = [dict(line, status_code=504), dict(line, path="/other", outcome="ok")]
            labels = self.scope if current or not self.invalid_baseline else dict(self.scope, service="foreign")
            return {"status": "success", "data": {"resultType": "streams", "result": [{
                "stream": labels,
                "values": [[str(first + offset), json.dumps(row)] for offset, row in enumerate(rows)],
            }]}}
        current = first * 10**9 == self.first_ns
        trace_id = ("a" if current else "b") * 32
        if target.path == "/api/search":
            return {"traces": [{"traceID": trace_id}]}
        began = first * 10**9
        span = {
            "traceId": trace_id, "spanId": "AQIDBAUGBwg=", "kind": "SPAN_KIND_CLIENT",
            "name": "PrivateSpanName", "startTimeUnixNano": str(began),
            "endTimeUnixNano": str(began + (80 if current else 10) * 10**6),
            "attributes": [{"key": "exception.message", "value": {"stringValue": "private-message"}}],
        }
        resources = {
            "k8s.cluster.name": "dev", "k8s.namespace.name": "shop",
            "deployment.environment.name": "test", "service.name": "orders",
        }

        def batch(service, spans):
            return {"resource": {"attributes": [
                {"key": key, "value": {"stringValue": value}}
                for key, value in dict(resources, **{"service.name": service}).items()
            ]}, "scopeSpans": [{"spans": spans}]}

        return {"resourceSpans": [
            batch("foreign", [span]),
            batch("orders", [
                dict(span, startTimeUnixNano=str(began - 1)), dict(span, name="UnmatchedSpan"), span,
            ]),
        ]}

    def test_no_projection_without_sink(self):
        with patch("incident_platform.deep_probes._log_sample") as projection:
            self.assertTrue(self.build()["orders-route:deep_path_error_count"]())
        projection.assert_not_called()

    def test_loki_projects_only_matching_incident_rows_and_preserves_counts(self):
        key = "orders-route:deep_path_error_count"
        expected = self.build()[key]()
        probes = self.build(self.sink)
        self.sink.assert_not_called()
        self.assertEqual(expected, probes[key]())
        self.sink.assert_called_once()
        observation, attributes, samples = self.sink.call_args.args
        self.assertEqual(expected, [observation])
        self.assertEqual((4, 1), (observation["value"], observation["baseline"]))
        self.assertEqual({
            "kind": "path", "alias": "orders-route", "aggregation": "count",
            "sample_count": 4, "baseline_count": 1, "truncated": True,
        }, attributes)
        self.assertEqual([self.first_ns + offset for offset in (0, 3, 4)],
                         [sample["timestamp_ns"] for sample in samples])
        self.assertEqual({
            "kind": "path", "alias": "orders-route", "timestamp_ns": self.first_ns,
            "exception_type": "timeout", "error_code": "connection_refused",
            "trace_id": "a" * 32, "status_code": 503, "duration_ms": 12.5,
        }, samples[0])
        self.assertTrue({"status_code", "trace_id", "error_code"}.isdisjoint(samples[1]))
        self.assertNotIn("private", json.dumps(self.sink.call_args.args))
        self.assertEqual(1, probes["orders-timeout:deep_new_exception_count"]()[0]["value"])
        self.assertEqual("orders-timeout", self.sink.call_args.args[2][0]["alias"])
        self.assertEqual(0, probes["other-route:deep_path_ok_count"]()[0]["value"])
        self.assertEqual([], self.sink.call_args.args[2])

    def test_tempo_projects_scoped_spans_and_keeps_cache_isolated_from_sink(self):
        key = "orders-span:deep_span_p95_ms_increase"
        probes = self.build(self.sink)
        expected = probes[key]()
        observation, attributes, samples = self.sink.call_args.args
        self.assertEqual((80, 10), (observation["value"], observation["baseline"]))
        self.assertEqual({
            "kind": "span", "alias": "orders-span", "aggregation": "p95",
            "sample_count": 1, "baseline_count": 1, "truncated": False,
        }, attributes)
        sample = {
            "kind": "span", "alias": "orders-span", "operation": "orders-span",
            "timestamp_ns": self.first_ns, "duration_ms": 80, "trace_id": "a" * 32,
            "span_id": "0102030405060708", "span_kind": "client",
        }
        self.assertEqual([sample], samples)
        observation.clear()
        attributes.clear()
        samples[0].clear()
        self.assertEqual(expected, probes[key]())
        self.assertEqual([sample], self.sink.call_args.args[2])
        self.assertEqual(4, self.transport.call_count)

    def test_failed_baseline_does_not_publish_incident_samples(self):
        self.invalid_baseline = True
        self.assertEqual([], self.build(self.sink)["orders-route:deep_path_error_count"]())
        self.sink.assert_not_called()
