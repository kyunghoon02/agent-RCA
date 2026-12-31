import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from evaluation.fault_lab.run import run, split_records


class FaultLabTests(unittest.TestCase):
    def test_observations_and_truth_stay_separate(self):
        observation = {"case_id": "example", "requests": []}
        answer = {"case_id": "example", "services": ["db"], "cause": "db_delay"}
        record = {"observation": observation, "truth": answer, "verified_recovery_requests": 3}
        self.assertEqual(split_records([record]), ([observation], [answer]))
        with self.assertRaisesRegex(ValueError, "inconsistent case ID"):
            split_records([record, record])
        with self.assertRaisesRegex(ValueError, "inconsistent case ID"):
            split_records([{**record, "truth": {**answer, "case_id": "other"}}])

    @unittest.skipUnless(
        os.environ.get("RUN_FAULT_LAB_DOCKER") == "1",
        "opt-in Docker Compose integration test with cached images",
    )
    def test_docker_lab_exports_all_verified_cases(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "lab"
            with redirect_stdout(stdout):
                run(output, offline=True)
            cases, truth = [
                [json.loads(line) for line in (output / name).read_text(encoding="utf-8").splitlines()]
                for name in ("cases.jsonl", "truth.jsonl")
            ]
        summary = json.loads(stdout.getvalue())

        self.assertEqual(summary["case_count"], 15)
        self.assertEqual(len(cases), 15)
        self.assertEqual(len(truth), 15)
        self.assertEqual(summary["request_count"], 540)
        self.assertEqual(summary["verified_recovery_requests"], 45)
        self.assertEqual([case["case_id"] for case in cases], [label["case_id"] for label in truth])
        self.assertTrue({tuple(label["services"]) for label in truth} >= {
            (), ("app",), ("db",), ("network",), ("cache",), ("cache", "db")
        })

        slow_causes = {"db_delay", "network_delay", "cache_delay", "cache_miss", "compound"}
        error_counts = {
            "db_lock": 24, "pool": 24, "network_loss": 12, "dns": 24,
            "exception": 24, "memory": 16, "threads": 24, "version_v2": 12,
        }
        for case, label in zip(cases, truth, strict=True):
            with self.subTest(cause=label["cause"]):
                self.assertEqual(set(case), {"case_id", "requests"})
                self.assertRegex(case["case_id"], r"^[0-9a-f]{32}$")
                requests = case["requests"]
                self.assertEqual(len(requests), 36)
                self.assertEqual(sum(row["outcome"] == "error" for row in requests),
                                 error_counts.get(label["cause"], 0))
                healthy = [row for row in requests
                           if row["outcome"] == "ok" and row["duration_ms"] < 150]
                self.assertGreaterEqual(len(healthy), 12)
                if label["cause"] in slow_causes:
                    self.assertEqual(len(healthy), 12)
                if not label["services"]:
                    self.assertEqual(len(healthy), 36)
                for request in requests:
                    self.check_request(request)

    def check_request(self, request):
        self.assertLessEqual(set(request), {
            "route", "outcome", "duration_ms", "spans", "cache_hit", "topology_complete",
        })
        self.assertIs(request["topology_complete"], True)
        self.assertEqual(request["route"], "/checkout")
        self.assertIn(request["outcome"], {"ok", "error"})
        self.assertGreaterEqual(request["duration_ms"], 0)
        self.assertTrue(request["spans"])
        *children, app = request["spans"]
        self.assertEqual({span["span_id"] for span in request["spans"]},
                         {f"s{index}" for index in range(1, len(request["spans"]) + 1)})
        for span in request["spans"]:
            expected = {"service", "duration_ms", "self_ms", "error",
                        "span_id", "parent_span_id", "start_ms"}
            if span["service"] == "cache" and not span["error"]:
                expected.add("cache_hit")
                self.assertIsInstance(span["cache_hit"], bool)
                if "cache_hit" in request:
                    self.assertIs(span["cache_hit"], request["cache_hit"])
            self.assertEqual(set(span), expected)
            self.assertGreaterEqual(span["self_ms"], 0)
            self.assertLessEqual(span["self_ms"], span["duration_ms"])
            self.assertIsInstance(span["error"], bool)
            if span["service"] != "app":
                self.assertEqual(span["self_ms"], span["duration_ms"])
                self.assertEqual(span["parent_span_id"], app["span_id"])
                self.assertGreaterEqual(span["start_ms"], 0)
                self.assertLessEqual(span["start_ms"] + span["duration_ms"], app["duration_ms"] + 0.002)
        self.assertEqual(app["service"], "app")
        self.assertEqual(app["parent_span_id"], "")
        self.assertEqual(app["start_ms"], 0)
        self.assertAlmostEqual(
            app["duration_ms"], app["self_ms"] + sum(span["duration_ms"] for span in children),
            delta=0.003,
        )
