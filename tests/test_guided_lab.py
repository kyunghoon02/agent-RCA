"""Guided lab contract checks and an opt-in real Docker integration test."""

from datetime import UTC, datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evaluation.guided_lab.__main__ import MODES, inspect
from evaluation.guided_lab.dataset import HISTORY, generate, read_rows, write_rows
from evaluation.guided_lab.lab import docker
from tools.alert_grade import TRUTH_SCHEMA, read_rows as read_truth


class GuidedInspectionTests(unittest.TestCase):
    def test_modes_share_observations_and_respect_history_boundary(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "public").mkdir()
            (root / "operator").mkdir()
            at = datetime.now(UTC).isoformat()
            alert = {"case_id": "abc", "entry_sli": {"errors": 4, "p95_ms": 200}}
            case = {
                "case_id": "abc", "service": "entry", "start": at, "end": at,
                "catalog": {
                    "entry:error_rate": [],
                    "pool:wait_ms": [],
                    "profile:timeout_rate": [],
                    "postgres:lock_conflict": [],
                },
            }
            write_rows(root / "public" / "alerts.jsonl", [alert])
            write_rows(root / "public" / "batches.jsonl", [{"batch_id": "xyz", "case_ids": ["abc"]}])
            write_rows(root / "operator" / "observations.jsonl", [case])
            write_rows(root / "operator" / "history.jsonl", HISTORY)
            runs = {mode: inspect(root, "all", mode, 2, "xyz")[0] for mode in MODES}

        for result in runs.values():
            self.assertEqual(result["operator_evidence"], case)
            self.assertEqual(result["alert"], alert)
            self.assertNotIn("prediction", result)
        self.assertNotIn("investigation", runs["monitoring"])
        self.assertEqual(runs["rag"]["history"], [{"id": HISTORY[0]["id"], "text": HISTORY[0]["text"]}])
        self.assertEqual(runs["guided"]["check_hints"], [
            "pool:wait_ms", "profile:timeout_rate", "postgres:lock_conflict",
        ])
        self.assertNotIn("history", runs["guided"])
        self.assertNotIn("history", runs["existing"])
        self.assertEqual(runs["rag"]["investigation"]["steps"][0]["key"],
                         runs["existing"]["investigation"]["steps"][0]["key"])
        for mode in ("existing", "guided", "rag"):
            attempts = [event for event in runs[mode]["audit"] if event["operation"] == "probe"]
            self.assertEqual(len(attempts), 2)
            self.assertTrue(all(event["elapsed_ms"] >= 0 for event in attempts))


@unittest.skipUnless(os.getenv("RUN_GUIDED_DOCKER") == "1", "requires local Docker images")
class GuidedDockerTests(unittest.TestCase):
    def test_real_fault_signals_and_cleanup(self):
        def containers():
            return set(docker("ps", "-a", "--filter", "name=guided-lab-", "--format", "{{.Names}}").splitlines())

        before = containers()
        with TemporaryDirectory() as temp:
            root = Path(temp) / "sample"
            generate(root, seed=41)
            truth = read_truth(root / "private" / "truth.jsonl", TRUTH_SCHEMA, "case_id")
            alerts = read_rows(root / "public" / "alerts.jsonl")
            batches = read_rows(root / "public" / "batches.jsonl")
            observations = read_rows(root / "operator" / "observations.jsonl")
        self.assertEqual(containers(), before)
        self.assertEqual(len(truth), 9)
        self.assertEqual(len(batches), 4)
        self.assertCountEqual([case for batch in batches for case in batch["case_ids"]], truth)
        by_alert = {row["case_id"]: row["entry_sli"] for row in alerts}
        self.assertTrue(all(set(row) == {"case_id", "entry_sli"} for row in alerts))
        by_case = {row["case_id"]: row for row in observations}

        def value(case_id, key):
            return by_case[case_id]["catalog"][key][0]["value"]

        for case_id, row in truth.items():
            with self.subTest(mechanism=row["mechanism"]):
                match row["mechanism"]:
                    case "Pool exhaustion":
                        self.assertEqual(value(case_id, "pool:utilization"), 1)
                        self.assertGreaterEqual(value(case_id, "pool:wait_ms"), 100)
                    case "Downstream request timeout":
                        self.assertEqual(value(case_id, "profile:timeout_rate"), 1)
                        self.assertEqual(value(case_id, "postgres:lock_conflict"), 0)
                    case "Row lock contention":
                        self.assertEqual(value(case_id, "postgres:lock_conflict"), 1)
                        self.assertGreaterEqual(value(case_id, "postgres:duration_ms"), 140)
                    case "CPU throttling":
                        self.assertGreater(value(case_id, "worker:cpu_throttle"), 0)
                    case "Memory pressure":
                        memory = by_case[case_id]["catalog"]["worker-memory:anon_growth_bytes"][0]
                        self.assertGreaterEqual(memory["value"] - memory["baseline"], 36 * 1024 * 1024)
                    case "Pool exhaustion and downstream request timeout":
                        self.assertEqual(value(case_id, "pool:utilization"), 1)
                        self.assertEqual(value(case_id, "profile:timeout_rate"), 1)
                    case "DNS NXDOMAIN":
                        self.assertEqual(by_alert[case_id]["errors"], by_alert[case_id]["samples"])
                        self.assertEqual(by_case[case_id]["catalog"]["profile:timeout_rate"], [])
                    case "":
                        self.assertEqual(by_alert[case_id]["errors"], 0)
                        self.assertGreater(by_alert[case_id]["samples"], by_case[case_id]["baseline_entry_sli"]["samples"])
        dns_observations = [
            by_case[case_id]["catalog"]["resolver:unavailable"]
            for case_id, row in truth.items() if row["mechanism"] == "DNS NXDOMAIN"
        ]
        self.assertCountEqual([rows[0]["value"] if rows else None for rows in dns_observations], [1, None])
