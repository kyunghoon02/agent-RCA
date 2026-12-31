import json
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from evaluation.live_lab import probes
from evaluation.live_lab.mcp_server import dispatch


class LiveProbeTests(unittest.TestCase):
    def patch(self, *args):
        patcher = patch.object(*args) if len(args) == 3 else patch(*args)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_metrics_filters_services_and_bounds_error_fraction(self):
        calls = []

        def get(tool, path, params):
            calls.append((tool, path, params))
            value = ["3", "1.5", "NaN"][len(calls) - 1]
            return {"data": {"result": [
                {"metric": {"service": "monolith"}, "value": [120, value]},
                {"metric": {"service": "gateway"}, "value": [120, "0"]},
                {"metric": {"service": "unrelated"}, "value": [120, "123"]},
            ]}}

        self.patch(probes, "_get", get)
        assert probes.query("metrics", "mono", 100, 120) == {
            "services": {"monolith": {
                "request_rate": 3.0, "error_rate": 1.0, "latency_ms": None,
                "missing": ["latency_ms"],
            }}
        }
        assert all(params["time"] == 120 and "[20s]" in params["query"] for _, _, params in calls)
        assert "histogram_quantile(0.95" in calls[-1][2]["query"]

    def test_metrics_distinguishes_zero_from_missing_series(self):
        self.patch(probes, "_container_states", lambda: {})
        self.patch(probes, "_get", lambda *args: {"data": {"result": [
            {"metric": {"service": "gateway"}, "value": [120, "0"]},
        ]}})
        services = probes.query("metrics", "msa", 100, 120)["services"]
        self.assertEqual(services["gateway"], {
            "request_rate": 0.0, "error_rate": 0.0, "latency_ms": 0.0, "missing": [],
        })
        self.assertEqual(services["orders"], {
            "request_rate": None, "error_rate": None, "latency_ms": None,
            "missing": ["request_rate", "error_rate", "latency_ms"],
        })

    def test_msa_metrics_include_only_normalized_fixed_container_states(self):
        self.patch(probes, "_get", lambda *args: {"data": {"result": []}})
        with patch.object(probes.subprocess, "run", return_value=Mock(stdout=(
            "gateway\trunning\nprofile\texited\norders\tpaused\ncache\trunning\n"
            "cache\texited\nsecret-service\trunning\n"
        ))) as docker:
            states = probes.query("metrics", "msa", 100, 120)["container_states"]
        self.assertIn("label=com.docker.compose.project=rca-live", docker.call_args.args[0])
        self.assertEqual(states, {
            "gateway": "running", "profile": "stopped", "orders": "unknown",
            "db": "unknown", "cache": "unknown", "prometheus": "unknown",
            "loki": "unknown", "tempo": "unknown",
        })
        with patch.object(probes.subprocess, "run", side_effect=OSError("private error")):
            self.assertEqual(
                probes.query("metrics", "msa", 100, 120)["container_states"],
                dict.fromkeys(states, "unknown"),
            )


    def test_logs_excludes_raw_payload_and_unrelated_services(self):
        lines = [
            {"status": 200, "error": None, "message": "error"},
            {"status": 503, "dependency": "db", "error": "LockNotAvailable",
             "sqlstate": "55P03", "route": "/checkout", "message": "secret",
             "failures": [{"dependency": "db", "sqlstate": "55P03"},
                          {"dependency": "profile", "error": "timeout"},
                          {"dependency": "http://secret", "error": "secret"}]},
            {"status": 200, "level": "ERROR", "operation": "http://secret"},
        ]
        self.patch(probes, "_get", lambda *args: {"data": {"result": [
            {"stream": {"service_name": "gateway"},
             "values": [["1", json.dumps(line)] for line in lines] + [["1", "raw error"]]},
            {"stream": {"service_name": "monolith"}, "values": [["1", '{"status":503}']]},
        ]}})
        assert probes.query("logs", "msa", 100, 120) == {"services": {
            "gateway": {"error_count": 2, "errors": [
                {"status": 503, "dependency": "db", "error": "LockNotAvailable",
                 "sqlstate": "55P03", "operation": "/checkout",
                 "failures": [{"dependency": "db", "sqlstate": "55P03"},
                              {"dependency": "profile", "error": "timeout"}]},
                {"status": 200, "level": "error"},
            ]},
            "orders": {"error_count": 0, "errors": []}, "profile": {"error_count": 0, "errors": []},
        }}


    def test_traces_reads_spans_and_ignores_invalid_trace_ids(self):
        trace_id = "a" * 32
        paths = []

        def get(tool, path, params=None):
            paths.append(path)
            if path == "/api/search":
                return {"traces": [{"traceID": trace_id}, {"traceID": "../other"}, {"traceID": trace_id}]}
            return {"batches": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "monolith"}}]},
                "scopeSpans": [{"spans": [
                    {"name": "GET orders/checkout", "attributes": [{"key": "url", "value": "secret"}],
                     "startTimeUnixNano": "101000000000", "endTimeUnixNano": "102250000000",
                     "status": {"code": "STATUS_CODE_ERROR", "message": "raw message"}},
                    {"name": "GET http://secret", "startTimeUnixNano": "102250000000",
                     "endTimeUnixNano": "102500000000"},
                    {"startTimeUnixNano": "90000000000", "endTimeUnixNano": "100500000000"},
                    {"startTimeUnixNano": "119000000000", "endTimeUnixNano": "121000000000"},
                ]}],
            }]}

        self.patch(probes, "_get", get)
        assert probes.query("traces", "mono", 100, 120) == {"services": {
            "monolith": {"span_count": 2, "error_count": 1, "max_duration_ms": 1250.0,
                         "operations": {
                             "GET orders/checkout": {
                                 "span_count": 1, "error_count": 1, "max_duration_ms": 1250.0},
                             "other": {"span_count": 1, "error_count": 0, "max_duration_ms": 250.0},
                         }},
        }}
        assert paths == ["/api/search", f"/api/traces/{trace_id}"]

    def test_locks_classifies_activity_without_returning_query_text(self):
        connection = Mock()
        connection.execute.return_value.fetchall.return_value = [
            (11, 12, "Lock", "transactionid", 0.125,
             "SELECT id FROM items WHERE id = $1 FOR KEY SHARE",
             "/* secret */ SELECT id FROM items WHERE name = 'private' FOR UPDATE",
             "active", "idle in transaction", True, True),
        ]
        driver = MagicMock()
        driver.connect.return_value.__enter__.return_value = connection
        with patch.dict(sys.modules, {"psycopg": driver}):
            result = probes.query("locks", "mono", 100, 120)
        self.assertEqual(result, {"waits": [
            {"waiter_pid": 11, "holder_pid": 12, "wait_event_type": "Lock",
             "wait_event": "transactionid", "wait_seconds": 0.125,
             "waiter_query_kind": "SELECT FOR KEY SHARE", "holder_query_kind": "SELECT FOR UPDATE",
             "waiter_state": "active", "holder_state": "idle in transaction",
             "waiter_in_transaction": True, "holder_in_transaction": True},
        ]})
        self.assertTrue(connection.read_only)
        self.assertEqual(probes._query_kind("SELECT 'FOR UPDATE'"), "SELECT")


    def test_validation_and_backend_failure(self):
        def fail(*args):
            raise RuntimeError("raw backend details")

        self.patch(probes, "_get", fail)
        assert probes.query("pods", "mono", 100, 120) == {"error": "pods requires k8s"}
        assert probes.query("logs", {}, 100, 120) == {"error": "invalid tool or environment"}
        assert probes.query("logs", "mono", False, 120) == {"error": "invalid time window"}
        assert probes.query("logs", "mono", 100, float("inf")) == {"error": "invalid time window"}
        assert probes.query("logs", "mono", 100, 120) == {
            "error": "logs backend unavailable or returned invalid data",
        }


    def test_mcp_calls_fixed_probe(self):
        self.patch("evaluation.live_lab.mcp_server.query", lambda *args, **kwargs: {"waits": []})
        response = dispatch({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "locks", "arguments": {"environment": "mono", "start": 100, "end": 120}},
        })
        assert not response["result"]["isError"]
        assert json.loads(response["result"]["content"][0]["text"]) == {"waits": []}


    def test_mcp_stdio_wire(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "pods", "arguments": {"environment": "mono", "start": 100, "end": 120}}},
        ]
        process = subprocess.run(
            [sys.executable, "-m", "evaluation.live_lab.mcp_server"],
            input="".join(json.dumps(message) + "\n" for message in messages),
            capture_output=True, text=True, timeout=10, check=True,
        )
        initialized, listed, called = map(json.loads, process.stdout.splitlines())
        assert initialized["result"]["protocolVersion"] == "2025-06-18"
        assert [tool["name"] for tool in listed["result"]["tools"]] == list(probes.TOOLS)
        assert called["result"]["isError"]
