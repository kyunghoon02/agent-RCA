import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from tools.fault_lab_agent_mcp import analyze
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
                    "cache_hit": not affected,
                    "spans": [
                        {"service": "api", "span_id": "private-root", "parent_span_id": "",
                         "start_ms": 0, "duration_ms": 30, "self_ms": 10, "error": affected},
                        {"service": "db", "span_id": "private-child", "parent_span_id": "private-root",
                         "start_ms": 2, "duration_ms": 10, "self_ms": 10, "error": affected,
                         "cache_hit": not affected},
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
        for arm, extra in (
            ([], []),
            (["--with-monitoring"], ["service_metrics"]),
            (["--with-agent-rca"], ["service_metrics", "analyze_case", "inspect_service"]),
        ):
            with self.subTest(arm=arm):
                result = subprocess.run([
                    sys.executable, str(ROOT / "tools/fault_lab_agent_mcp.py"),
                    "--cases", str(self.cases), *arm,
                ], input="".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages),
                    text=True, capture_output=True, timeout=15, check=True)
                tools = json.loads(result.stdout.splitlines()[1])["result"]["tools"]
                self.assertEqual([tool["name"] for tool in tools], ["list_cases", "get_case", *extra])
                self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools))

    def test_monitoring_and_agent_rca_share_metrics_and_projection(self):
        expected_cases, _ = load_observations(self.cases)
        metrics = []
        for arm in ("--with-monitoring", "--with-agent-rca"):
            result = self.query(arm, "--tool", "get_case", "--all")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), expected_cases["case-000001"])
            result = self.query(arm, "--tool", "service_metrics", "--all")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("private-", result.stdout + result.stderr)
            self.assertEqual([json.loads(line) for line in result.stderr.splitlines()], [
                {"tool": "list_cases"}, {"tool": "service_metrics", "case_id": "case-000001"},
            ])
            metrics.append(json.loads(result.stdout))
        self.assertEqual(*metrics)
        summary = metrics[0]
        self.assertEqual(set(summary), {"case_id", "routes", "services"})
        route = summary["routes"]["/shop"]
        self.assertEqual(route["request_count"], 10)
        self.assertEqual(route["error_count"], 5)
        self.assertEqual(route["cache_hits"], 5)
        self.assertEqual(route["cache_misses"], 5)
        self.assertEqual(route["by_outcome"]["error"]["cache_misses"], 5)
        api = summary["services"]["api"]
        self.assertEqual(api["duration_ms"], {"samples": 10, "p50": 30, "p95": 30, "p99": 30})
        self.assertEqual(api["self_ms"], {"samples": 10, "p50": 10, "p95": 10, "p99": 10})
        self.assertEqual(api["cache_misses"], 0)
        db_errors = summary["services"]["db"]["by_outcome"]["error"]
        self.assertEqual(db_errors["cache_misses"], 5)
        self.assertEqual(db_errors["span_count"], 5)
        self.assertEqual(db_errors["error_count"], 5)

    def test_monitoring_omits_analysis_and_requires_explicit_arm(self):
        for arm, tool, case_id in (
            ([], "service_metrics", "case-000001"),
            (["--with-monitoring"], "analyze_case", "case-000001"),
            (["--with-monitoring"], "service_metrics", "private-case-id"),
        ):
            result = self.query(*arm, "--tool", tool, "--case-id", case_id)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn('"tool":', result.stderr)
            self.assertNotIn("private-", result.stderr)

    def test_analysis_passes_projected_requests_to_optional_segments(self):
        cases, _ = load_observations(self.cases)
        requests = cases["case-000001"]["requests"]
        module = ModuleType("incident_platform.request_segments")
        module.compare_segments = Mock(return_value={"segments": []})
        with patch.dict(sys.modules, {module.__name__: module}):
            result = analyze(requests, 150)
        self.assertEqual(result["segments"], {"segments": []})
        module.compare_segments.assert_called_once_with(
            [{**row, "segments": {"cache_hit": row["cache_hit"]}} for row in requests],
            latency_threshold_ms=150,
        )
        self.assertTrue(all("segments" not in row for row in requests))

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
