from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from evaluation.live_lab import study


ALERT = {
    "service": "gateway", "operation": "checkout", "request_rate": 10,
    "error_rate": 0.2, "latency_ms": 900,
}
OBSERVATIONS = {
    "metrics": {"services": {
        "one": {"request_rate": 10, "error_rate": 0.2, "latency_ms": 700},
        "two": {"request_rate": 10, "error_rate": 0.1, "latency_ms": 80},
    }},
    "logs": {"services": {"one": {"error_count": 3}}},
    "traces": {"services": {"one": {"span_count": 10, "error_count": 3}}},
    "locks": {"waits": [{"wait_seconds": 2}]},
    "pods": {"pods": [{"name": "one-123", "ready": False}]},
}


class StudyTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        case = {"case_id": "opaque-id", "environment": "k8s", "observations": OBSERVATIONS,
                "alert": {**ALERT, "extra": "exclude from the alert"}, "internal": "exclude"}
        (self.root / "cases.jsonl").write_text(json.dumps(case) + "\n", encoding="utf-8")

    def cli(self, *arguments, check=True):
        env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
        return subprocess.run(
            [sys.executable, "-m", "evaluation.live_lab.study",
             "--root", str(self.root), *arguments],
            env=env, capture_output=True, text=True, check=check,
        )

    def test_alerts_are_allowlisted(self):
        response = self.cli("alerts")
        self.assertEqual(json.loads(response.stdout), {"case_id": "opaque-id", "alert": ALERT})
        self.assertFalse((self.root / "audit.sqlite3").exists())

    def test_mcp_calls_only_return_selected_payload_and_charge_per_mode(self):
        args = ("inspect", "--case", "opaque-id")
        for count in range(1, 5):
            result = json.loads(self.cli(*args, "--mode", "gpt", "--tool", "logs").stdout)
            self.assertEqual(result, {
                "case_id": "opaque-id", "mode": "gpt", "used": count,
                "tool": "logs", "observation": OBSERVATIONS["logs"],
            })
        error = self.cli(*args, "--mode", "gpt", "--tool", "traces", check=False)
        self.assertEqual(error.returncode, 2)
        self.assertIn("tool budget exhausted", error.stderr)
        result = json.loads(self.cli(*args, "--mode", "rca", "--tool", "metrics").stdout)
        self.assertEqual(result["used"], 1)
        self.assertEqual([row["service"] for row in result["ranking"]], ["one", "two"])
        with closing(sqlite3.connect(self.root / "audit.sqlite3")) as db:
            rows = db.execute("SELECT mode, tool FROM calls ORDER BY id").fetchall()
        self.assertEqual(rows, [("gpt", "logs")] * 4 + [("rca", "metrics")])

    def test_active_exposes_and_charges_only_engine_selected_tools(self):
        case = study._cases(self.root)["opaque-id"]
        with patch.object(study, "_lookup", return_value=[]) as lookup:
            result = study._inspect(self.root, "opaque-id", "active", case, None)
        lookup.assert_called_once_with(ALERT, "k8s")
        self.assertEqual(result["used"], 4)
        self.assertEqual(result["call_count"], 4)
        self.assertEqual(list(result["observations"]), result["calls"])
        self.assertEqual(result["calls"][0], "metrics")
        self.assertEqual(len(result["investigation"]["steps"]), 3)
        self.assertNotIn("missing", [row["outcome"] for row in result["investigation"]["steps"]])
        self.assertEqual(len(set(study.TOOLS) - result["observations"].keys()), 1)

    def test_live_active_without_snapshot(self):
        calls = []

        def fetch(name):
            calls.append(name)
            return OBSERVATIONS[name]

        with patch.object(study, "_lookup", return_value=[{"suggested_tools": ["locks"]}]):
            result = study.run_live_active(ALERT, "msa", fetch)
        self.assertEqual(calls, result["calls"])
        self.assertEqual(result["call_count"], 4)
        self.assertEqual(set(calls), {"metrics", "logs", "locks", "traces"})
        self.assertIsInstance(json.dumps(result), str)

    def test_missing_measurements_are_not_zero_filled(self):
        empty_traces = {"services": {"one": {"span_count": 0, "error_count": 0}}}
        self.assertIsNone(study._probe_value("traces", empty_traces, "one"))
        self.assertIsNone(study._probe_value("pods", {"pods": []}, "one"))
        self.assertIsNone(study._probe_value("locks", {"error": "unavailable"}, "one"))
        self.assertEqual(study._probe_value("locks", {"waits": []}, "one"), 0)
