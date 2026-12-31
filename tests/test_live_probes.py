import json
import subprocess
import sys

from evaluation.live_lab import probes
from evaluation.live_lab.mcp_server import dispatch


def test_metrics_filters_services_and_bounds_error_fraction(monkeypatch):
    calls = []

    def get(tool, path, params):
        calls.append((tool, path, params))
        value = ["3", "1.5", "NaN"][len(calls) - 1]
        return {"data": {"result": [
            {"metric": {"service": "monolith"}, "value": [120, value]},
            {"metric": {"service": "unrelated"}, "value": [120, "123"]},
        ]}}

    monkeypatch.setattr(probes, "_get", get)
    assert probes.query("metrics", "mono", 100, 120) == {
        "services": {"monolith": {"request_rate": 3.0, "error_rate": 1.0, "latency_ms": 0.0}}
    }
    assert all(params["time"] == 120 and "[20s]" in params["query"] for _, _, params in calls)
    assert "histogram_quantile(0.95" in calls[-1][2]["query"]


def test_logs_excludes_raw_payload_and_unrelated_services(monkeypatch):
    monkeypatch.setattr(probes, "_get", lambda *args: {"data": {"result": [
        {"stream": {"service_name": "gateway"}, "values": [["1", "raw error message"]]},
        {"stream": {"service_name": "monolith"}, "values": [["1", "unrelated"]]},
    ]}})
    assert probes.query("logs", "msa", 100, 120) == {"services": {
        "gateway": {"error_count": 1}, "orders": {"error_count": 0}, "profile": {"error_count": 0},
    }}


def test_traces_reads_spans_and_ignores_invalid_trace_ids(monkeypatch):
    trace_id = "a" * 32
    paths = []

    def get(tool, path, params=None):
        paths.append(path)
        if path == "/api/search":
            return {"traces": [{"traceID": trace_id}, {"traceID": "../other"}, {"traceID": trace_id}]}
        return {"batches": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "monolith"}}]},
            "scopeSpans": [{"spans": [
                {"startTimeUnixNano": "101000000000", "endTimeUnixNano": "102250000000",
                 "status": {"code": "STATUS_CODE_ERROR", "message": "raw message"}},
                {"startTimeUnixNano": "90000000000", "endTimeUnixNano": "91000000000"},
            ]}],
        }]}

    monkeypatch.setattr(probes, "_get", get)
    assert probes.query("traces", "mono", 100, 120) == {"services": {
        "monolith": {"span_count": 1, "error_count": 1, "max_duration_ms": 1250.0},
    }}
    assert paths == ["/api/search", f"/api/traces/{trace_id}"]


def test_validation_and_backend_failure(monkeypatch):
    def fail(*args):
        raise RuntimeError("raw backend details")

    monkeypatch.setattr(probes, "_get", fail)
    assert probes.query("pods", "mono", 100, 120) == {"error": "pods requires k8s"}
    assert probes.query("logs", {}, 100, 120) == {"error": "invalid tool or environment"}
    assert probes.query("logs", "mono", False, 120) == {"error": "invalid time window"}
    assert probes.query("logs", "mono", 100, float("inf")) == {"error": "invalid time window"}
    assert probes.query("logs", "mono", 100, 120) == {
        "error": "logs backend unavailable or returned invalid data",
    }


def test_mcp_calls_fixed_probe(monkeypatch):
    monkeypatch.setattr("evaluation.live_lab.mcp_server.query", lambda *args, **kwargs: {"waits": []})
    response = dispatch({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "locks", "arguments": {"environment": "mono", "start": 100, "end": 120}},
    })
    assert not response["result"]["isError"]
    assert json.loads(response["result"]["content"][0]["text"]) == {"waits": []}


def test_mcp_stdio_wire():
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
