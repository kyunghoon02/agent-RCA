import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
from pathlib import Path

from incident_platform.evaluate_review_priority import evaluate, main
from tests.test_learned_priority import DAY, GOOD, IDENTITY, SETTINGS, START, WRONG, reviewed


def row(number, age=2):
    return json.loads(json.dumps(asdict(reviewed(number, age=age)), default=lambda dt: dt.isoformat()))


def document():
    scope = {key: value for key, value in IDENTITY.items() if key != "incident_id"}
    return {
        "scope": scope,
        "learning": SETTINGS,
        "training": [row(i) for i in range(3)],
        "holdout": [{**row(4, age=-2), "catalog": [GOOD, WRONG]}],
    }


class ReviewPriorityHoldoutTests(unittest.TestCase):
    def test_cli_compares_rankings_without_fitting_on_holdout(self):
        data = document()
        end = START + 4 * DAY
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cases.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with redirect_stdout(StringIO()) as stdout:
                status = main([str(path), "--cutoff", START.isoformat(), "--as-of", end.isoformat()])
        self.assertEqual(status, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["scored_cases"], 1)
        self.assertEqual(report["baseline"]["mean_reciprocal_rank"], 0.5)
        self.assertEqual(report["learned"]["mean_reciprocal_rank"], 1)
        data["training"][0]["cause_reviewed_at"] = START.isoformat()
        self.assertEqual(evaluate(data, START, end)["tied"], 1)

    def test_rejects_incident_overlap_and_holdout_incidents_that_began_before_cutoff(self):
        data = document()
        end = START + 4 * DAY
        target = data["holdout"][0]
        target["incident_id"] = data["training"][0]["incident_id"]
        with self.assertRaisesRegex(ValueError, "disjoint"):
            evaluate(data, START, end)
        target["incident_id"] = "holdout"
        target["result"]["measurement"]["incident_started_at"] = (START - DAY).isoformat()
        with self.assertRaisesRegex(ValueError, "incident_started_at"):
            evaluate(data, START, end)

    def test_does_not_score_reviews_at_as_of(self):
        data = document()
        report = evaluate(data, START, START + 3 * DAY)
        self.assertEqual(report["unscored_cases"], 1)
        self.assertIsNone(report["learned"]["mean_reciprocal_rank"])
