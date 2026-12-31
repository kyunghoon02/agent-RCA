import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.fault_lab_mcp import load_observations
from tools.score_fault_lab import load_answers, load_truth, score


ROOT = Path(__file__).resolve().parents[1]
LOCATION = {"path": "app/main.py", "line": 42, "function": "checkout"}


class ThreeWayScoringTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, *rows):
        path = self.root / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_three_public_arms_compare_identical_cases_and_real_measurements(self):
        truth = self.write(
            "truth.jsonl",
            {"case_id": "private-fault", "services": ["api"], "cause": "lock",
             "code_locations": [LOCATION], "recovery_outcome": "restored"},
            {"case_id": "private-control", "services": [], "cause": "normal"},
        )
        cases = self.write(
            "cases.jsonl",
            {"case_id": "private-fault", "requests": [
                {"route": "/checkout", "outcome": "error", "spans": []}]},
            {"case_id": "private-control", "requests": [
                {"route": "/health", "outcome": "ok", "spans": []}]},
        )
        _, aliases = load_observations(cases)
        ids = {private: public for public, private in aliases.items()}
        args = ["--cases", str(cases), "--truth", str(truth)]
        for method, diagnostics in (
            ("gpt_solo", {"detected": True, "elapsed_ms": 10, "input_tokens": 7}),
            ("generic_mcp", {
                "ranked_services": [["api"]], "predicted_cause": "lock", "confirmed_cause": "db",
                "code_locations": [{**LOCATION, "line": 41}], "recovery_outcome": "failed",
                "cost_usd": None, "external_calls": 2, "output_tokens": 3,
            }),
            ("agent_rca_mcp", {
                "ranked_services": [["api"]], "confirmed_services": ["api"],
                "predicted_cause": "lock", "confirmed_cause": "lock",
                "code_locations": [LOCATION], "recovery_outcome": "restored",
                "cost_usd": 0, "external_calls": 0,
            }),
        ):
            base = {"method": method, "ranked_services": [], "confirmed_services": []}
            control = {"detected": False} if method != "generic_mcp" else {"confirmed_cause": "lock"}
            answers = self.write(
                f"{method}.jsonl",
                {**base, "case_id": ids["private-fault"], **diagnostics},
                {**base, "case_id": ids["private-control"], **control},
            )
            args.extend(["--public-answers", str(answers)])
        process = subprocess.run(
            [sys.executable, str(ROOT / "tools/score_fault_lab.py"), *args],
            capture_output=True, text=True, timeout=10, check=True,
        )
        self.assertNotIn("private-", process.stdout)
        report = json.loads(process.stdout)
        solo, generic, agent = (report["methods"][method] for method in
                                ("gpt_solo", "generic_mcp", "agent_rca_mcp"))
        self.assertEqual(solo["detection"]["recall"]["value"], 1)
        self.assertEqual(solo["top1_exact"]["value"], 0)
        self.assertEqual(solo["cause"]["prediction"]["abstention_count"], 1)
        self.assertEqual(generic["detection"]["false_positive_rate"]["value"], 1)
        self.assertEqual(generic["cause"]["false_confirmation_rate"]["numerator"], 2)
        self.assertEqual(generic["code_location"]["path"]["exact"]["value"], 1)
        self.assertEqual(generic["code_location"]["line"]["exact"]["value"], 0)
        self.assertEqual(generic["code_location"]["function"]["exact"]["value"], 1)
        self.assertEqual(agent["recovery"]["exact"]["value"], 1)
        self.assertEqual(agent["cause"]["confirmation"]["exact"]["denominator"], 1)
        self.assertIsNone(generic["measurements"]["cost_usd"]["mean"])
        self.assertEqual(agent["measurements"]["cost_usd"]["mean"], 0)
        paired = report["paired_outcomes"]
        self.assertEqual(paired["common_case_count"], 2)
        self.assertEqual(len(paired["pairs"]), 3)
        self.assertEqual(paired["pairs"][0]["outcomes"]["code_line_exact"]["left_only"], 1)
        fault = next(row for row in paired["cases"] if row["case_id"] == ids["private-fault"])
        self.assertEqual(fault["methods"]["gpt_solo"]["measurements"], {
            "elapsed_ms": 10, "input_tokens": 7,
        })

    def test_missing_and_unlabeled_are_distinct_from_abstention_and_error(self):
        truth = load_truth(self.write(
            "truth.jsonl",
            {"case_id": "labeled", "services": ["api"], "cause": "lock"},
            {"case_id": "unknown-cause", "services": ["api"]},
        ))
        base = {"ranked_services": [], "confirmed_services": []}
        path = self.write(
            "answers.jsonl",
            {**base, "case_id": "labeled", "method": "solo"},
            {**base, "case_id": "unknown-cause", "method": "solo", "confirmed_cause": "guess"},
            {**base, "case_id": "labeled", "method": "agent", "detected": False},
        )
        report = score(truth, load_answers([path], truth), ["generic"], allow_missing=True)
        self.assertEqual(report["methods"]["agent"]["coverage"]["value"], 0.5)
        self.assertEqual(report["methods"]["agent"]["detection"]["abstention_count"], 0)
        self.assertEqual(report["methods"]["solo"]["detection"]["abstention_count"], 1)
        cause = report["methods"]["solo"]["cause"]
        self.assertEqual(cause["prediction"]["abstention_count"], 1)
        self.assertEqual(cause["confirmation_count"], 1)
        self.assertIsNone(cause["false_confirmation_rate"]["value"])
        self.assertEqual(report["paired_outcomes"]["common_case_count"], 0)
        self.assertEqual(report["paired_outcomes"]["pairs"][1]["case_ids"], ["labeled"])

    def test_rejects_malformed_optional_fields(self):
        base = {"case_id": "one", "method": "solo", "ranked_services": [], "confirmed_services": []}
        for extra, message in (
            ({"detected": 1}, "detected"),
            ({"confirmed_cause": {}}, "confirmed_cause"),
            ({"code_locations": [{**LOCATION, "line": 0}]}, "line"),
            ({"code_locations": [{"function": "checkout"}]}, "path"),
            ({"recovery_outcome": False}, "recovery_outcome"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                load_answers([self.write("bad.jsonl", {**base, **extra})], {"one": {"api"}})


if __name__ == "__main__":
    unittest.main()
