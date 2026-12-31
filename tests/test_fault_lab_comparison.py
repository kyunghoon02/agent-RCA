"""Ordering, isolation, and end-to-end checks for the fault-lab comparison."""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from tools import run_fault_lab_comparison as runner


def dump_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.cases = root / "cases.jsonl"
        self.truth = root / "truth.jsonl"
        self.output = root / "comparison"

    def test_analysis_finishes_and_database_closes_before_scoring(self):
        steps = []

        @contextmanager
        def history(profile):
            self.assertEqual(profile, "irrelevant")
            steps.append("freeze")
            yield "ephemeral-reader-dsn"
            steps.append("cleanup")

        def run_tool(script, args, artifact, env):
            if script == "analyze_fault_lab.py":
                self.assertEqual(steps, ["freeze"])
                self.assertFalse(self.truth.exists())
                self.assertNotIn(self.truth, args)
                self.assertEqual(env["FAULT_LAB_HISTORY_DSN"], "ephemeral-reader-dsn")
                self.assertNotIn("PGSERVICE", env)
                dump_rows(artifact, [
                    {"method": "agent_rca_memory", "external_calls": 1,
                     "history_retrieved_services": ["db", "app"], "history_matched_services": ["db"]},
                    {"method": "agent_rca_memory", "external_calls": 1,
                     "history_retrieved_services": ["db"], "history_matched_services": []},
                    {"method": "agent_rca_memory", "external_calls": 0,
                     "history_retrieved_services": [], "history_matched_services": []},
                ])
                steps.append("predict")
                return

            self.assertEqual(script, "score_fault_lab.py")
            self.assertEqual(steps, ["freeze", "predict", "cleanup"])
            self.assertTrue((self.output / "predictions.jsonl").is_file())
            self.assertEqual(args[args.index("--truth") + 1], self.truth)
            self.assertNotIn("FAULT_LAB_HISTORY_DSN", env)
            artifact.write_text('{"case_count": 1}', encoding="utf-8")
            steps.append("score")

        with (
            patch.dict(os.environ, {"FAULT_LAB_HISTORY_DSN": "external", "PGSERVICE": "external"}),
            patch.object(runner, "frozen_history", history),
            patch.object(runner, "run_tool", side_effect=run_tool),
        ):
            runner.compare(self.cases, self.truth, self.output, 150)

        self.assertEqual(steps, ["freeze", "predict", "cleanup", "score"])
        score = json.loads((self.output / "scores.json").read_text(encoding="utf-8"))
        self.assertEqual(score["case_count"], 1)
        self.assertEqual(score["comparison"]["history"]["record_count"], len(runner.HISTORY))
        self.assertEqual(score["comparison"]["history"]["lookup_count"], 2)
        self.assertEqual(score["comparison"]["history"]["retrieved_cases_by_service"], {"db": 2, "app": 1})
        self.assertEqual(score["comparison"]["history"]["matched_cases_by_service"], {"db": 1})

    def test_failed_analysis_skips_scoring_and_discards_partial_predictions(self):
        @contextmanager
        def history(_profile):
            yield "ephemeral-reader-dsn"

        def fail(script, args, artifact, env):
            self.assertEqual(script, "analyze_fault_lab.py")
            artifact.write_text("incomplete", encoding="utf-8")
            raise RuntimeError("analysis failed")

        with (
            patch.object(runner, "frozen_history", history),
            patch.object(runner, "run_tool", side_effect=fail) as tool,
            self.assertRaisesRegex(RuntimeError, "analysis failed"),
        ):
            runner.compare(self.cases, self.truth, self.output, 150)
        tool.assert_called_once()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_refuses_to_overwrite_predictions(self):
        self.output.mkdir()
        artifact = self.output / "predictions.jsonl"
        artifact.write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "already contains"):
            runner.compare(self.cases, self.truth, self.output, 150)
        self.assertEqual(artifact.read_text(encoding="utf-8"), "existing")


@unittest.skipUnless(os.environ.get("FAULT_LAB_COMPARISON_DOCKER") == "1",
                     "set FAULT_LAB_COMPARISON_DOCKER=1 to run with disposable local pgvector")
class DockerComparisonTest(unittest.TestCase):
    def test_cli_compares_both_profiles_using_real_frozen_history(self):
        def request(outcome):
            return {
                "outcome": outcome, "duration_ms": 50, "route": "/fixture",
                "spans": [
                    {"service": service, "duration_ms": 20, "self_ms": 10,
                     "error": outcome == "error"}
                    for service in ("app", "db")
                ],
            }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases, truth = root / "cases.jsonl", root / "truth.jsonl"
            dump_rows(cases, [
                {"case_id": "fixture-control", "requests": [request("ok")] * 5},
                {"case_id": "fixture-affected",
                 "requests": [request("ok")] * 5 + [request("error")] * 5},
            ])
            dump_rows(truth, [
                {"case_id": "fixture-control", "services": []},
                {"case_id": "fixture-affected", "services": ["app"]},
            ])
            for profile, matches in (("irrelevant", {}), ("related", {"app": 1, "db": 1})):
                with self.subTest(profile=profile):
                    output = root / profile
                    self.assertEqual(runner.main([
                        "--cases", str(cases), "--truth", str(truth), "--output-dir", str(output),
                        "--latency-threshold-ms", "150", "--history-profile", profile,
                    ]), 0)
                    predictions = [json.loads(line) for line in
                                   (output / "predictions.jsonl").read_text(encoding="utf-8").splitlines()]
                    report = json.loads((output / "scores.json").read_text(encoding="utf-8"))
                    self.assertEqual(len(predictions), 6)
                    for row in predictions:
                        affected = row["case_id"] == "fixture-affected"
                        self.assertEqual(row["ranked_services"], [["app", "db"]] if affected else [])
                        self.assertEqual(row["external_calls"], int(affected and row["method"] == "agent_rca_memory"))
                        self.assertGreaterEqual(row["elapsed_ms"], 0)
                    history = report["comparison"]["history"]
                    self.assertEqual(history["profile"], profile)
                    self.assertEqual(history["lookup_count"], 1)
                    self.assertEqual(history["retrieved_cases_by_service"], matches)
                    self.assertEqual(history["matched_cases_by_service"], matches)
                    self.assertEqual(report["latency_threshold_ms"], 150)
                    self.assertEqual(report["case_count"], 2)
                    memory_score = report["methods"]["agent_rca_memory"]
                    self.assertEqual(memory_score["measurements"]["external_calls"],
                                     {"mean": 0.5, "measured": 2, "denominator": 2})
