"""Shadow history, blind export, and grading contracts."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evaluation.guided_lab.__main__ import inspect_case, main
from evaluation.guided_lab.dataset import read_rows, write_rows
from tools.alert_grade import FIELDS, SHADOW_STUDY_MODES, prepare, summarize


AT = "2026-01-01T00:00:00+00:00"
HISTORY = [{
    "id": "secret-history", "symptom": "slow_errors",
    "checks": ["pool:wait_ms", "absent:signal"], "text": "Historical answer",
}]


def make_case(case_id):
    alert = {"case_id": case_id, "entry_sli": {"p95_ms": 200, "errors": 4}}
    evidence = {
        "case_id": case_id, "service": "entry", "start": AT, "end": AT,
        "baseline_entry_sli": {"p95_ms": 20, "errors": 0},
        "catalog": {
            "entry:error_rate": [],
            "pool:wait_ms": [{
                "evidence_id": f"{case_id}-01", "service": "entry", "subject": "pool",
                "signal": "wait_ms", "source": "pool", "at": AT, "value": 200, "baseline": 0,
            }],
        },
    }
    return alert, evidence


class ShadowStudyTests(unittest.TestCase):
    def test_expanded_generation_flag(self):
        with patch("evaluation.guided_lab.__main__.generate") as generate:
            main(["generate", "--output", "sample", "--expanded"])
            generate.assert_called_once_with(Path("sample"), 41, expanded=True)

    def test_shadow_recommends_without_using_history(self):
        alert, evidence = make_case("case")
        existing = inspect_case(alert, evidence, "existing", 1, HISTORY)
        shadow = inspect_case(alert, evidence, "shadow", 1, HISTORY)
        guided = inspect_case(alert, evidence, "guided", 1, HISTORY)
        self.assertEqual(existing["investigation"], shadow["investigation"])
        self.assertNotIn("history", shadow)
        self.assertNotIn("check_hints", shadow)
        self.assertEqual(shadow["audit"][0]["operation"], "history_lookup")
        recommendation = shadow["audit"][1]
        self.assertEqual(recommendation["record_id"], "secret-history")
        self.assertEqual(recommendation["recommended_keys"], ["pool:wait_ms"])
        self.assertFalse(recommendation["passed_to_investigation"])
        self.assertTrue(guided["audit"][1]["passed_to_investigation"])

    def test_cli_exports_36_cases_per_mode_with_private_id_map(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "public").mkdir()
            (root / "operator").mkdir()
            cases = [make_case(f"case-{index}") for index in range(36)]
            alerts, observations = zip(*cases)
            write_rows(root / "public" / "alerts.jsonl", alerts)
            write_rows(root / "operator" / "observations.jsonl", observations)
            write_rows(root / "operator" / "history.jsonl", HISTORY)
            output = root / "blind.jsonl"
            main(["export-shadow-study", "--root", str(root), "--output", str(output)])
            packet = {row.pop("id"): row for row in read_rows(output)}
            audit = read_rows(root / "private" / "shadow-study-audit.jsonl")

        self.assertEqual(len(packet), 108)
        self.assertCountEqual(packet, [row["id"] for row in audit])
        for mode in SHADOW_STUDY_MODES:
            self.assertEqual(sum(row["mode"] == mode for row in audit), 36)
        grouped = {}
        for row in audit:
            grouped.setdefault(row["case_id"], {})[row["mode"]] = packet[row["id"]]
            if row["mode"] == "shadow":
                self.assertTrue(row["matches_existing_input"])
                self.assertEqual(row["used_keys"], [])
        for case_id, modes in grouped.items():
            self.assertEqual(modes["existing"], modes["shadow"])
            for row in modes.values():
                self.assertEqual(set(row), {"entry_sli", "baseline_entry_sli", "catalog", "investigation"})
                self.assertEqual(row["catalog"], modes["existing"]["catalog"])
                self.assertEqual(row["catalog"]["entry:error_rate"], [])
                self.assertEqual(row["catalog"]["pool:wait_ms"], [
                    {"evidence_id": f"{case_id}-01", "value": 200, "baseline": 0},
                ])
                self.assertEqual(set(row["investigation"]), {"steps", "findings", "stop_reason"})

    def test_grading_requires_only_the_three_study_modes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private").mkdir()
            (root / "pred").mkdir()
            truth = {"case_id": "case", "services": ["pool"], **dict.fromkeys(FIELDS[1:], "")}
            write_rows(root / "private" / "truth.jsonl", [truth])
            prediction = {
                "case_id": "case", **dict.fromkeys(FIELDS, ""),
                "confidence": "abstain", "evidence": "",
            }
            for mode in SHADOW_STUDY_MODES:
                write_rows(root / "pred" / f"{mode}.jsonl", [prediction])
            prepare(root, shadow_study=True)
            mapping = read_rows(root / "private" / "grading-map.jsonl")
            write_rows(root / "grades.jsonl", [
                {"id": row["id"], **dict.fromkeys(FIELDS, False)} for row in mapping
            ])
            summary = summarize(root, shadow_study=True)

        self.assertEqual(tuple(summary), SHADOW_STUDY_MODES)
        self.assertEqual(summary["shadow"]["positive_abstentions"], 1)
        self.assertEqual(summary["shadow"]["confirmed"], 0)
