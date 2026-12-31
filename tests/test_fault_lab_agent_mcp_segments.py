import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class FaultLabAgentMcpSegmentTests(unittest.TestCase):
    def test_analyze_case_reports_observed_cache_miss_association(self):
        requests = []
        for outcome, cache_hit in (("ok", True), ("error", False)):
            request = {"route": "/shop", "outcome": outcome, "duration_ms": 30, "spans": []}
            requests.extend([{**request, "cache_hit": cache_hit}] * 5)
            requests.append({**request, "cache_hit": int(cache_hit)})

        with tempfile.TemporaryDirectory() as directory:
            cases = Path(directory) / "cases.jsonl"
            cases.write_text(json.dumps({"case_id": "cache-case", "requests": requests}) + "\n",
                             encoding="utf-8")
            result = subprocess.run([
                sys.executable, str(ROOT / "tools/query_fault_lab.py"), "--cases", str(cases),
                "--latency-threshold-ms", "150", "--with-agent-rca", "--tool", "analyze_case",
                "--case-id", "case-000001",
            ], text=True, capture_output=True, timeout=15)

        self.assertEqual(result.returncode, 0, result.stderr)
        analysis = json.loads(result.stdout)
        miss, = [row for row in analysis["segments"] if row["category"] == "miss"]
        self.assertEqual((miss["dimension"], miss["cohort"], miss["status"]),
                         ("cache_hit", "error", "hypothesis"))
        self.assertEqual((miss["control_requests"], miss["affected_requests"]), (6, 6))
        self.assertEqual((miss["control_observed"], miss["affected_observed"]), (5, 5))
        self.assertEqual((miss["control_exposed"], miss["affected_exposed"]), (0, 5))
        self.assertEqual(miss["delta"], 1.0)
        self.assertLess(miss["adjusted_p_value"], 0.05)
        self.assertEqual(analysis["confirmed_services"], [])
