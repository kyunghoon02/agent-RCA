import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.fault_lab_mcp import load_observations


ROOT = Path(__file__).resolve().parents[1]


class FaultLabAgentMcpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cases = Path(directory.name) / "cases.jsonl"
        requests = []
        for affected in (False, True):
            for _ in range(5):
                requests.append({
                    "route": "/shop", "outcome": "error" if affected else "ok",
                    "duration_ms": 30, "label": "private-request-label",
                    "spans": [
                        {"service": "api", "span_id": "private-root", "parent_span_id": "",
                         "start_ms": 0, "duration_ms": 30, "self_ms": 10, "error": affected},
                        {"service": "db", "span_id": "private-child", "parent_span_id": "private-root",
                         "start_ms": 2, "duration_ms": 10, "self_ms": 10, "error": affected},
                        {"service": "other", "span_id": "private-other", "parent_span_id": "private-root",
                         "start_ms": 15, "duration_ms": 1, "self_ms": 1, "error": not affected},
                    ],
                })
        self.cases.write_text(json.dumps({
            "case_id": "private-case-id", "truth": "private-case-label", "requests": requests,
        }) + "\n", encoding="utf-8")
        self.truth = self.cases.with_name("truth.jsonl")
        self.truth.write_text("private-sibling-file", encoding="utf-8")

    def query(self, *args, cases=None):
        return subprocess.run([
            sys.executable, str(ROOT / "tools/query_fault_lab.py"),
            "--cases", str(cases or self.cases), "--latency-threshold-ms", "150", *args,
        ], text=True, capture_output=True, timeout=15)

    def test_tool_discovery_gates_analysis(self):
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                result = subprocess.run([
                    sys.executable, str(ROOT / "tools/fault_lab_agent_mcp.py"),
                    "--cases", str(self.cases), *(["--with-agent-rca"] if enabled else []),
                ], input="".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages),
                    text=True, capture_output=True, timeout=15, check=True)
                tools = json.loads(result.stdout.splitlines()[1])["result"]["tools"]
                expected = ["list_cases", "get_case"]
                if enabled:
                    expected += ["analyze_case", "inspect_service"]
                self.assertEqual([tool["name"] for tool in tools], expected)

    def test_real_analysis_and_inspection(self):
        result = self.query("--with-agent-rca", "--tool", "analyze_case", "--all")
        self.assertEqual(result.returncode, 0, result.stderr)
        analysis = json.loads(result.stdout)
        self.assertEqual(analysis["ranked_services"], [["db"], ["api"]])
        self.assertEqual(analysis["confirmed_services"], [])
        services = {row["service"]: row for row in analysis["services"]}
        self.assertEqual(services["db"]["propagation"]["error"]["status"], "possible_origin")
        self.assertEqual(services["api"]["propagation"]["error"]["downstream"], "db")
        self.assertEqual([json.loads(line) for line in result.stderr.splitlines()], [
            {"tool": "list_cases"}, {"tool": "analyze_case", "case_id": "case-000001"},
        ])
        result = self.query("--with-agent-rca", "--tool", "inspect_service",
                            "--case-id", "case-000001", "--service", "other")
        self.assertEqual(result.returncode, 0, result.stderr)
        inspection = json.loads(result.stdout)
        self.assertEqual(inspection["ranking"]["status"], "counterevidence")
        route, = inspection["error"]["routes"]
        self.assertEqual(route["route"], "/shop")
        self.assertEqual(route["error_rate"]["control_samples"], 5)
        self.assertEqual(route["error_rate"]["affected_samples"], 5)
        self.assertEqual(route["error_rate"]["delta"], -1)

    def test_projected_observations_and_rejected_private_inputs(self):
        result = self.query("--tool", "get_case", "--all")
        self.assertEqual(result.returncode, 0, result.stderr)
        cases, _ = load_observations(self.cases)
        self.assertEqual(json.loads(result.stdout), cases["case-000001"])
        for result in (
            result,
            self.query("--with-agent-rca", "--tool", "analyze_case", "--all"),
            self.query("--with-agent-rca", "--tool", "inspect_service",
                       "--case-id", "case-000001", "--service", "api"),
        ):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("private-", result.stdout + result.stderr)
        for rejected in (
            self.query("--tool", "analyze_case", "--case-id", "case-000001"),
            self.query("--with-agent-rca", "--tool", "analyze_case", "--case-id", "private-case-id"),
            self.query("--with-agent-rca", "--tool", "inspect_service",
                       "--case-id", "case-000001", "--service", "private-sibling-file"),
            self.query("--tool", "list_cases", cases=self.truth),
        ):
            self.assertNotEqual(rejected.returncode, 0)
            self.assertNotIn("private-", rejected.stdout + rejected.stderr)
            self.assertNotIn('"tool":', rejected.stderr)
