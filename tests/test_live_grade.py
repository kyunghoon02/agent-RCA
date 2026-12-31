import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from evaluation.live_lab import grade
from tools import alert_grade


class LiveGradeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "private").mkdir()
        (self.root / "pred").mkdir()
        self.cases = [
            dict(case_id=case_id, environment="mono", alert="latency", observations=["logs"])
            for case_id in ("incident", "control")
        ]
        self.write("cases.jsonl", self.cases)
        self.write("private/truth.jsonl", [
            dict(case_id="incident", services=["api"], cause="one and two",
                 function="test", mechanism="test", recovery="test"),
            dict(case_id="control", services=[], cause="", function="", mechanism="", recovery=""),
        ])
        self.predictions = [
            dict(case_id="incident", service="api", cause="one", confidence="confirmed",
                 function="test", mechanism="test", recovery="test", evidence="logs"),
            dict(case_id="control", service="", cause="", confidence="abstain",
                 function="", mechanism="", recovery="", evidence=""),
        ]
        for mode in grade.MODES:
            self.write(f"pred/{mode}.jsonl", self.predictions)
        self.write("pred/gpt.jsonl", [
            self.predictions[0], dict(self.predictions[1], service="api", confidence="confirmed"),
        ])

    def write(self, path, rows):
        alert_grade.write_rows(self.root / path, rows)

    def read(self, path):
        return [json.loads(line) for line in (self.root / path).read_text(encoding="utf-8").splitlines()]

    def cli(self, command):
        return subprocess.run(
            [sys.executable, "-m", "evaluation.live_lab.grade", command, "--root", str(self.root)],
            capture_output=True, text=True,
        )

    def make_grades(self):
        rows = []
        for entry in self.read("private/grading-map.jsonl"):
            positive = entry["positive"]
            exact = entry["mode"] == "rca" or (not positive and entry["mode"] != "gpt")
            rows.append({
                "id": entry["id"],
                **dict.fromkeys(alert_grade.FIELDS, exact),
                "cause_hits": (2 if exact else 1) if positive else 0,
                "cause_total": 2 if positive else 0,
                "unobservable": int(positive),
            })
        return rows

    def test_cli_blinds_and_summarizes_single_environment(self):
        prepared = self.cli("prepare")
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        groups = self.read("grading.jsonl")
        self.assertEqual(groups[0]["observations"], ["logs"])
        answers = [answer for group in groups for answer in group["answers"]]
        self.assertEqual(len({answer["id"] for answer in answers}), 8)
        for answer in answers:
            self.assertEqual(answer.keys(), {"id", *alert_grade.PREDICTION_SCHEMA})
        self.write("grades.jsonl", self.make_grades())
        result = self.cli("summarize")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(set(summary), set(grade.MODES))
        self.assertEqual(set(summary["gpt"]), {"mono"})
        gpt = summary["gpt"]["mono"]
        self.assertEqual(gpt["partial_cause_accuracy"], 0.5)
        self.assertEqual(gpt["full_cause_accuracy"], 0)
        self.assertEqual(gpt["wrong_confirmed_causes"], 2)
        self.assertEqual(gpt["control_false_positives"], 1)
        self.assertEqual(gpt["unobservable"], 1)
        self.assertEqual(summary["rca"]["mono"]["full_cause_accuracy"], 1)
        self.assertEqual(summary["rca"]["mono"]["abstentions"], 1)

    def test_prepare_rejects_missing_and_duplicate_predictions(self):
        for rows, message in [
            (self.predictions[:1], "missing IDs"),
            ([*self.predictions, self.predictions[0]], "duplicate case_id"),
        ]:
            with self.subTest(message=message):
                self.write("pred/active.jsonl", rows)
                with self.assertRaisesRegex(ValueError, message):
                    grade.prepare(self.root)
                self.assertFalse((self.root / "grading.jsonl").exists())

    def test_summarize_rejects_invalid_grade_rows(self):
        grade.prepare(self.root)
        rows = self.make_grades()
        for invalid, message in [
            (rows[1:], "missing IDs"),
            ([*rows, rows[0]], "duplicate id"),
            ([dict(rows[0], cause_hits=True), *rows[1:]], "invalid 'cause_hits'"),
            ([dict(rows[0], cause_hits=3), *rows[1:]], "exceeds cause_total"),
            ([dict(rows[0], unobservable=0), *rows[1:]], "inconsistent cause totals"),
        ]:
            with self.subTest(message=message):
                self.write("grades.jsonl", invalid)
                with self.assertRaisesRegex(ValueError, message):
                    grade.summarize(self.root)

    def test_summarize_rejects_incomplete_or_duplicate_case_modes(self):
        grade.prepare(self.root)
        mapping = self.read("private/grading-map.jsonl")
        rows = self.make_grades()
        for entries, grades, message in [
            (mapping[4:], rows[4:], "missing IDs"),
            (mapping[1:], rows[1:], "missing IDs"),
            ([dict(mapping[0], mode=mapping[1]["mode"]), *mapping[1:]], rows, "duplicate mode"),
        ]:
            with self.subTest(message=message):
                self.write("private/grading-map.jsonl", entries)
                self.write("grades.jsonl", grades)
                with self.assertRaisesRegex(ValueError, message):
                    grade.summarize(self.root)
