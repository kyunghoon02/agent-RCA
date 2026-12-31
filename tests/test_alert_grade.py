import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools import alert_grade


class AlertGradeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "private").mkdir()
        (self.root / "pred").mkdir()
        self.cases = [
            dict(case_id="positive", services=["주문"], cause="cause",
                 function="handler", mechanism="timeout", recovery="restart"),
            dict(case_id="control", services=[], cause="", function="",
                 mechanism="", recovery=""),
        ]
        self.write("private/truth.jsonl", self.cases)
        self.predictions = [
            dict(case_id="positive", service="주문", cause="cause",
                 function="handler", mechanism="timeout", recovery="restart",
                 confidence="confirmed", evidence="logs"),
            dict(case_id="control", service="", cause="", function="",
                 mechanism="", recovery="", confidence="abstain", evidence=""),
        ]
        for mode in alert_grade.MODES:
            self.write(f"pred/{mode}.jsonl", self.predictions)
        self.write("pred/monitoring.jsonl", [
            self.predictions[0], dict(self.predictions[1], service="주문", confidence="confirmed"),
        ])

    def write(self, name, rows):
        (self.root / name).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8",
        )

    def read(self, name):
        return [json.loads(line) for line in
                (self.root / name).read_text(encoding="utf-8").splitlines()]

    def run_cli(self, command, *flags):
        return subprocess.run(
            [sys.executable, str(Path(alert_grade.__file__).resolve()), command,
             "--root", str(self.root), *flags],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def test_prepare_and_summarize_cli(self):
        prepared = self.run_cli("prepare")
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        groups = self.read("grading.jsonl")
        self.assertEqual([group["truth"] for group in groups], self.cases)
        self.assertTrue(all(len(group["answers"]) == 5 for group in groups))
        answers = [answer for group in groups for answer in group["answers"]]
        self.assertTrue(all(answer.keys() == set(self.predictions[0]) | {"id"} for answer in answers))
        self.assertEqual(len({answer["id"] for answer in answers}), 10)
        mapping = {row["id"]: row for row in self.read("private/grading-map.jsonl")}
        grades = []
        for answer in reversed(answers):
            row = mapping[answer["id"]]
            grade = dict.fromkeys(alert_grade.FIELDS, row["positive"])
            if row["mode"] == "monitoring":
                grade["cause"] = False
            grades.append({"id": answer["id"], **grade})
        self.write("grades.jsonl", grades)

        summarized = self.run_cli("summarize")
        self.assertEqual(summarized.returncode, 0, summarized.stderr)
        summary = json.loads(summarized.stdout)
        self.assertEqual(set(summary), set(alert_grade.MODES))
        self.assertEqual(summary["hybrid"], {
            "positive_cases": 1, "control_cases": 1,
            "correct": dict.fromkeys(alert_grade.FIELDS, 1),
            "abstentions": 1, "wrong_confirmed_causes": 0, "control_false_positives": 0,
        })
        self.assertEqual(summary["monitoring"], {
            "positive_cases": 1, "control_cases": 1,
            "correct": dict.fromkeys(alert_grade.FIELDS, 1) | {"cause": 0},
            "abstentions": 0, "wrong_confirmed_causes": 2, "control_false_positives": 1,
        })

    def write_guided_predictions(self):
        for mode in ("existing", "rag"):
            self.write(f"pred/{mode}.jsonl", self.predictions)
        self.write("pred/guided.jsonl", [
            dict(self.predictions[0], confidence="abstain"), self.predictions[1],
        ])

    def test_guided_roundtrip(self):
        self.write_guided_predictions()
        prepared = self.run_cli("prepare", "--guided")
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        groups = self.read("grading.jsonl")
        self.assertEqual([group["truth"] for group in groups], self.cases)
        self.assertEqual([len(group["answers"]) for group in groups], [4, 4])
        self.write("grades.jsonl", [
            {"id": answer["id"], **dict.fromkeys(alert_grade.FIELDS, False)}
            for group in groups for answer in group["answers"]
        ])
        summarized = self.run_cli("summarize", "--guided")
        self.assertEqual(summarized.returncode, 0, summarized.stderr)
        summary = json.loads(summarized.stdout)
        self.assertEqual(set(summary), {"monitoring", "existing", "rag", "guided"})
        self.assertEqual(summary["guided"]["abstentions"], 2)
        self.assertEqual(summary["guided"]["positive_abstentions"], 1)
        self.assertEqual(summary["existing"]["positive_abstentions"], 0)
        self.assertEqual(summary["guided"]["confirmed"], 0)
        self.assertEqual(summary["monitoring"]["confirmed"], 2)
        self.assertEqual(summary["monitoring"]["wrong_confirmed_causes"], 2)
        self.assertEqual(self.run_cli("summarize").returncode, 2)

    def test_guided_rejects_incomplete_predictions_and_incomplete_or_mixed_map(self):
        self.write_guided_predictions()
        self.write("pred/guided.jsonl", self.predictions[:1])
        prepared = self.run_cli("prepare", "--guided")
        self.assertEqual(prepared.returncode, 2)
        self.assertIn("missing IDs", prepared.stderr)
        self.assertFalse((self.root / "grading.jsonl").exists())

        self.write_guided_predictions()
        alert_grade.prepare(self.root, guided=True)
        path = "private/grading-map.jsonl"
        mapping = self.read(path)
        for rows, message in (
            (mapping[:-1], "missing IDs"),
            ([*mapping, dict(mapping[-1], id="legacy", mode="rca")], "invalid 'mode'"),
        ):
            with self.subTest(message=message):
                self.write(path, rows)
                result = self.run_cli("summarize", "--guided")
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)

    def test_prepare_rejects_invalid_predictions_before_writing(self):
        for rows, message in (
            (self.predictions[:1], "missing IDs"),
            (self.predictions + self.predictions[:1], "duplicate case_id"),
            ([self.predictions[0], dict(self.predictions[1], case_id="other")], "unexpected IDs"),
            ([dict(self.predictions[0], confidence="maybe"), self.predictions[1]], "invalid 'confidence'"),
            ([dict(self.predictions[0], mode="hybrid"), self.predictions[1]], "expected exactly"),
        ):
            with self.subTest(message=message):
                self.write("pred/hybrid.jsonl", rows)
                with self.assertRaisesRegex(ValueError, message):
                    alert_grade.prepare(self.root)
                self.assertFalse((self.root / "grading.jsonl").exists())
                self.assertFalse((self.root / "private/grading-map.jsonl").exists())

    def test_summarize_rejects_missing_duplicate_extra_and_nonboolean_grades(self):
        alert_grade.prepare(self.root)
        grades = [
            {"id": row["id"], **dict.fromkeys(alert_grade.FIELDS, False)}
            for row in self.read("private/grading-map.jsonl")
        ]
        for rows, message in (
            (grades[:-1], "missing IDs"),
            (grades + grades[:1], "duplicate id"),
            (grades + [dict(grades[0], id="unknown")], "unexpected IDs"),
            ([dict(grades[0], cause=1), *grades[1:]], "invalid 'cause'"),
        ):
            with self.subTest(message=message):
                self.write("grades.jsonl", rows)
                with self.assertRaisesRegex(ValueError, message):
                    alert_grade.summarize(self.root)


if __name__ == "__main__":
    unittest.main()
