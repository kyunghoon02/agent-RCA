import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.fault_lab_agent_mcp import analyze


CLI = Path(__file__).resolve().parents[1] / "tools" / "alert_investigate.py"


class AlertInvestigateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "public").mkdir()
        requests = [
            {
                "route": "/checkout", "outcome": outcome, "duration_ms": 40,
                "spans": [
                    {"service": "api", "duration_ms": 40, "self_ms": 10, "error": False},
                    {"service": "db", "duration_ms": 30, "self_ms": 30, "error": outcome == "error"},
                ],
            }
            for outcome in ("error", "ok") for _ in range(5)
        ]
        self.requests = requests
        self.case_ids = ("case-000009", "case-000002")
        self.write_rows("public/cases.jsonl", [
            {"case_id": case_id, "requests": requests, "truth": "private-marker"}
            for case_id in self.case_ids
        ])
        self.write_rows("public/alerts.jsonl", [
            {"case_id": case_id, "alert": "checkout error rate", "truth": "private-marker"}
            for case_id in self.case_ids
        ])
        self.write_rows("public/observations.jsonl", [
            {"case_id": case_id, **{
                tool: [{"service": service, "value": tool} for service in ("api", "db")]
                for tool in ("metrics", "logs", "changes")
            }}
            for case_id in self.case_ids
        ])
        (self.root / "truth.jsonl").write_text("private-marker", encoding="utf-8")

    def write_rows(self, name, rows):
        (self.root / name).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8",
        )

    def run_cli(self, mode, tool, *args, case=None):
        return subprocess.run(
            [sys.executable, str(CLI), "--root", str(self.root), "--mode", mode,
             "--tool", tool, "--case", case or self.case_ids[0], *args],
            capture_output=True, text=True, timeout=15,
        )

    def result(self, mode, tool, *args, case=None):
        process = self.run_cli(mode, tool, *args, case=case)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("private-marker", process.stdout + process.stderr)
        return json.loads(process.stdout)

    def test_monitoring_filters_raw_tools_and_samples_traces(self):
        for tool in ("metrics", "logs", "changes"):
            with self.subTest(tool=tool):
                result = self.result("monitoring", tool, "--service", "db")
                self.assertEqual(result["alert"], "checkout error rate")
                self.assertEqual(result[tool], [{"service": "db", "value": tool}])
        traces = self.result("monitoring", "traces", "--service", "db")["traces"]
        self.assertEqual(traces["request_count"], 10)
        self.assertEqual(len(traces["samples"]), 3)
        self.assertEqual([span["service"] for span in traces["samples"][0]["spans"]], ["api", "db"])
        metrics = self.result("monitoring", "service_metrics", "--service", "db")["service_metrics"]
        self.assertEqual(list(metrics["services"]), ["db"])
        self.assertEqual(metrics["services"]["db"]["error_count"], 5)

    def test_rca_uses_actual_analysis_and_batch_preserves_public_ids(self):
        expected = analyze(self.requests, 150)
        result = self.result("rca", "analyze")
        self.assertEqual(result["analyze"], expected)
        inspection = self.result("rca", "analyze", "--service", "db")
        self.assertEqual(inspection["analyze"], analyze(self.requests, 150, "db"))
        batch = self.result("rca", "analyze", case="all")
        self.assertEqual([row["case_id"] for row in batch], list(self.case_ids))
        self.assertEqual([row["analyze"]["ranked_services"] for row in batch], [expected["ranked_services"]] * 2)

    def test_memory_is_scoped_to_mode_and_case(self):
        modes = ("keyword", "vector", "hybrid")
        self.write_rows("retrieval.jsonl", [
            {"case_id": case_id, "method": mode, "hits": [{"id": mode, "text": case_id}]}
            for case_id in self.case_ids
            for mode in modes
        ])
        for mode in modes:
            with self.subTest(mode=mode):
                result = self.result(mode, "memory", case=self.case_ids[1])
                self.assertEqual(result["memory"], [{"id": mode, "text": self.case_ids[1]}])
        for mode, tool in (("rca", "memory"), ("monitoring", "memory"), ("monitoring", "analyze")):
            with self.subTest(mode=mode, tool=tool):
                process = self.run_cli(mode, tool)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")

    def test_audit_only_contains_invocation_metadata(self):
        success = self.run_cli("monitoring", "logs", case="all")
        failure = self.run_cli("monitoring", "logs", case="private-marker")
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(failure.returncode, 2, failure.stderr)
        audit = (self.root / "monitoring.audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("private-marker", audit + failure.stderr)
        first, second = [json.loads(row) for row in audit.splitlines()]
        self.assertEqual(set(first), {"case_ids", "tool", "duration_ms", "output_chars"})
        self.assertEqual(first["case_ids"], list(self.case_ids))
        self.assertEqual(first["tool"], "logs")
        self.assertGreaterEqual(first["duration_ms"], 0)
        self.assertEqual(first["output_chars"], len(success.stdout.rstrip("\n")))
        self.assertEqual(second["case_ids"], [])
        self.assertEqual(second["output_chars"], 0)
