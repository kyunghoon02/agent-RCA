"""Integration tests for the optional recovery ranking policy."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from datetime import timedelta
from unittest.mock import patch

from incident_platform.errors import ContractViolation
from incident_platform.evidence import format_time
from incident_platform.recovery_advice import recommend_recovery
from tests import test_recovery_advice as fixtures
from tools import recommend_recovery as cli


class RecoveryRankingTests(fixtures.RecoveryAdviceTests):
    def test_recent_failures_demote_and_keep_historical_statistics(self):
        for _ in range(5):
            self.historical("Flaky")
        for _ in range(2):
            self.historical("Steady")
        self.verify(fixtures.outage(fixtures.FIRED_AT + timedelta(minutes=20)))
        for description in ("Flaky", "Flaky", "Steady"):
            self.historical(description)
        self.verify(fixtures.outage())
        self.historical("Steady")
        target = self.target()

        historical = recommend_recovery(self.connect, target)
        self.assertEqual(historical["actions"][0]["description"], "Flaky")
        self.assertNotIn("ranking_policy", historical)
        ranked = recommend_recovery(self.connect, target, recent_days=1)
        steady, flaky = ranked["actions"]
        self.assertEqual((steady["description"], steady["rank"]), ("Steady", 1))
        self.assertEqual((flaky["description"], flaky["rank"]), ("Flaky", 2))
        self.assertEqual(flaky["ranking"]["reason"], "REPEATED_RECENT_FAILURES")
        self.assertEqual(steady["ranking"]["unconfirmed"], 1)
        self.assertEqual(steady["ranking"]["failure"], 1)
        self.assertEqual(flaky["observed_normalization_rate"], 5 / 7)
        self.assertFalse(ranked["causality_verified"])

    def test_old_cases_cannot_supply_relevant_sample_and_cli_exposes_policy(self):
        old = fixtures.FIRED_AT - timedelta(days=2)
        for _ in range(3):
            incident_id = self.incident(fired=old)
            self.approve(incident_id, occurred_at=format_time(old))
            self.record(incident_id, "Thin")
        self.historical("Thin")
        self.verify(fixtures.outage(fixtures.FIRED_AT + timedelta(minutes=20)))
        target = self.target()
        self.assertEqual(recommend_recovery(self.connect, target)["actions"][0]["rank"], 1)
        recent = recommend_recovery(self.connect, target, recent_days=1)
        self.assertEqual(recent["actions"][0]["ranking"]["observed_denominator"], 1)
        changed = format_time(fixtures.FIRED_AT)
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"POSTGRES_DSN": self.dsn, "PGOPTIONS": self.options}),
            redirect_stdout(output),
        ):
            self.assertEqual(
                cli.main([target, "--recent-days", "3", "--architecture-changed-at", changed]), 0
            )
        result = json.loads(output.getvalue())
        action, = result["actions"]
        self.assertEqual(result["ranking_policy"]["cohort_start"], changed)
        self.assertEqual(result["status"], "DEFERRED")
        self.assertIsNone(action["rank"])
        self.assertEqual(action["success"], 4)
        self.assertEqual(action["ranking"]["excluded_incidents"], 3)
        self.assertTrue(action["evidence"][0]["in_ranking_cohort"])
        self.assertEqual(action["evidence"][0]["triggered_at"], changed)
        with self.assertRaisesRegex(ContractViolation, "evidence cutoff"):
            recommend_recovery(
                self.connect, target,
                architecture_changed_at=format_time(fixtures.TARGET_FIRED_AT + timedelta(seconds=1)),
            )
        with self.assertRaisesRegex(ContractViolation, "recent_days"):
            recommend_recovery(self.connect, target, recent_days=0)

    def test_marked_experiments_and_other_environments_do_not_enter_sample(self):
        self.historical("Visible")
        self.historical("Other environment", environment="staging")
        self.historical("Replay experiment", replay_cohort="experiment")
        for label in ("verification_id", "controlled_fault_id", "experiment_id", "synthetic"):
            self.historical(label, **{label: "test"})

        target = self.target()
        result = recommend_recovery(self.connect, target, recent_days=1)
        self.assertEqual([action["description"] for action in result["actions"]], ["Visible"])
        experiment = self.incident(fired=fixtures.TARGET_FIRED_AT, experiment_id="test")
        result = recommend_recovery(self.connect, experiment, recent_days=1)
        self.assertEqual(result["reason"], "EXPERIMENT_INCIDENT")
        self.assertEqual(result["actions"], [])
