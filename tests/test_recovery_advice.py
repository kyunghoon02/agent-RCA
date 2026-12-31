"""Recovery advice regression tests against an isolated PostgreSQL schema."""

from __future__ import annotations

import io
import json
import os
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from incident_platform.errors import ContractViolation
from incident_platform.evidence import format_time
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.incidents import AlertmanagerIngestionService
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from incident_platform.postgresql_recovery import PostgreSQLRecoveryRepository
from incident_platform.recovery import INGESTION_DELAY, RecoveryVerifier
from incident_platform.recovery_advice import recommend_recovery
from tests.test_recovery import CONFIG, LEASE, outage
from tests.test_sli_rca_pipeline import ERROR_ALERT, FIRED_AT, FakePrometheus, alert_payload
from tools import recommend_recovery as cli
from tools.run_incident_worker import _selected_krca_profile


EXAMPLE = Path(__file__).resolve().parents[1] / "contracts/examples/incident-memory.example.json"
TARGET_FIRED_AT = FIRED_AT + timedelta(hours=4)


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "POSTGRES_TEST_DSN required")
class RecoveryAdviceTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"recovery_advice_{uuid.uuid4().hex}"
        admin = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.options = f"-c search_path={schema}"
        self.connect = lambda: psycopg.connect(self.dsn, options=self.options)
        apply_migrations(self.connect)
        self.ingest = AlertmanagerIngestionService(PostgreSQLIncidentRepository(self.connect))
        self.actions = PostgreSQLRecoveryRepository(self.connect)
        self.memory = PostgreSQLIncidentMemoryRepository(self.connect)

    def incident(self, fired=FIRED_AT, **labels):
        payload = alert_payload(ERROR_ALERT, cluster_id=CONFIG.cluster_id)
        alert = payload["alerts"][0]
        alert["labels"].update(labels)
        alert["fingerprint"] = uuid.uuid4().hex
        alert["startsAt"] = format_time(fired)
        return self.ingest.ingest(payload, received_at=fired)[0].incident["incident_id"]

    def approve(self, incident_id, **overrides):
        memory = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.memory.record({
            **memory,
            "incident_id": incident_id,
            "cluster_id": CONFIG.cluster_id,
            "namespace": CONFIG.namespace,
            "service": "storefront",
            "occurred_at": format_time(FIRED_AT),
            "reviewed_at": format_time(FIRED_AT + timedelta(hours=3)),
            **overrides,
        })

    def historical(self, description, *, approve=True, **labels):
        incident_id = self.incident(**labels)
        if approve:
            self.approve(incident_id)
        return incident_id, self.record(incident_id, description)

    def record(self, incident_id, description, *, minutes=20, recorded_at=None):
        performed = FIRED_AT + timedelta(minutes=minutes)
        return self.actions.record(
            incident_id,
            description=description,
            performed_at=format_time(performed),
            performed_by="internal-operator",
            detail="internal-action-detail",
            now=recorded_at or performed,
        )["action"]["action_id"]

    def verify(self, telemetry, *, now=None):
        now = now or FIRED_AT + timedelta(minutes=90) + INGESTION_DELAY
        verifier = RecoveryVerifier(
            self.actions,
            FakePrometheus(CONFIG, telemetry),
            CONFIG,
            _selected_krca_profile,
            worker_id="recovery-advice-test",
            lease_duration=LEASE,
            clock=lambda: now,
        )
        while result := verifier.process_one():
            self.assertNotEqual(result["status"], "FAILED", result)

    def target(self):
        # Place fixture revisions on the same historical timeline as the alerts.
        # The advice query caps the cutoff at its transaction timestamp.
        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_memory_revisions SET changed_at = %s",
                (TARGET_FIRED_AT - timedelta(minutes=1),),
            )
        return self.incident(fired=TARGET_FIRED_AT)

    def test_ranks_observed_outcomes_and_defers_thin_samples(self):
        historical = [self.historical("Restart storefront") for _ in range(2)]
        for _ in range(3):
            self.historical("Reload storefront")
        self.verify(outage(FIRED_AT + timedelta(minutes=20)))
        self.historical("Restart storefront")
        self.verify(outage())
        self.historical("Restart storefront")
        self.historical("Rare action")
        result = recommend_recovery(self.connect, self.target())
        reload, restart, rare = result["actions"]
        self.assertEqual(result["status"], "RECOMMENDATIONS_AVAILABLE")
        self.assertEqual((reload["description"], reload["rank"]), ("Reload storefront", 1))
        self.assertEqual((restart["description"], restart["rank"]), ("Restart storefront", 2))
        self.assertEqual(
            (restart["success"], restart["failure"], restart["unconfirmed"]),
            (2, 1, 1),
        )
        self.assertEqual(restart["observed_denominator"], 3)
        self.assertAlmostEqual(restart["observed_normalization_rate"], 2 / 3)
        self.assertIsNone(rare["rank"])
        success = next(item for item in restart["evidence"] if item["outcome"] == "success")
        self.assertIn((success["incident_id"], success["action_id"]), historical)
        self.assertIsInstance(success["check_id"], int)
        self.assertTrue(success["reference_document_id"])
        self.assertFalse(result["causality_verified"])
        self.assertNotIn("internal-", json.dumps(result))

    def test_scope_current_withdrawals_and_future_information_are_excluded(self):
        self.historical("different-cluster", cluster_id="different")
        self.historical("different-namespace", namespace="different")
        self.historical("different-service", service="different")
        self.historical("different-symptom", sli="latency")
        self.historical("different-operation", operation="different")
        self.historical("no-review", approve=False)
        retired, _ = self.historical("retired-review")
        self.memory.retract(retired, expected_revision=1, actor="operator", reason="retired")
        _, action = self.historical("retracted-action")
        future_review, _ = self.historical("future-review")
        future_record, visible_action = self.historical("visible")
        target = self.target()
        future = TARGET_FIRED_AT + timedelta(minutes=5)
        self.actions.retract(
            action, actor="operator", reason="incorrect", now=TARGET_FIRED_AT
        )
        self.record(future_record, "future-action", recorded_at=future)
        self.verify(outage(FIRED_AT + timedelta(minutes=20)))
        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_memory_revisions SET changed_at = %s WHERE incident_id = %s",
                (future, future_review),
            )
            connection.execute(
                "UPDATE recovery_verifications SET completed_at = %s "
                "WHERE action_id = %s",
                (future, visible_action),
            )
            connection.execute(
                "UPDATE recovery_checks SET checked_at = %s WHERE action_id = %s",
                (future, visible_action),
            )
        result = recommend_recovery(self.connect, target)
        self.assertEqual(result["status"], "DEFERRED")
        self.assertEqual(result["reason"], "INSUFFICIENT_OBSERVED_INCIDENTS")
        self.assertEqual([action["description"] for action in result["actions"]], ["visible"])
        visible = result["actions"][0]
        self.assertEqual((visible["observed_denominator"], visible["unconfirmed"]), (0, 1))
        self.assertIsNone(visible["evidence"][0]["check_id"])

    def test_overlap_and_follow_up_censoring(self):
        overlap, _ = self.historical("first simultaneous")
        self.record(overlap, "second simultaneous")
        sequential, _ = self.historical("first sequential")
        self.record(sequential, "second sequential", minutes=40)
        independent, _ = self.historical("first completed before follow-up")
        self.record(independent, "later action", minutes=40)
        self.verify(outage(FIRED_AT + timedelta(minutes=20)))
        # A separate case remains degraded until the follow-up.
        truncated, _ = self.historical("first truncated")
        self.record(truncated, "truncating action", minutes=40)
        self.verify(outage(FIRED_AT + timedelta(minutes=40)))
        result = recommend_recovery(self.connect, self.target())
        by_name = {action["description"]: action for action in result["actions"]}
        self.assertEqual(by_name["first completed before follow-up"]["success"], 1)
        self.assertEqual(by_name["first sequential"]["success"], 1)
        for description in (
            "first simultaneous", "second simultaneous", "later action", "second sequential",
        ):
            self.assertEqual(by_name[description]["unconfirmed"], 1)
            self.assertEqual(
                by_name[description]["evidence"][0]["reason"], "OVERLAPPING_ACTIONS"
            )
        self.assertEqual(
            by_name["first truncated"]["evidence"][0]["reason"], "FOLLOW_UP_ACTION"
        )

    def test_cli_operates_under_database_read_only_and_limits_output(self):
        self.historical("Visible")
        self.historical("Also visible")
        target = self.target()
        options = self.options + " -c default_transaction_read_only=on"
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"POSTGRES_DSN": self.dsn, "PGOPTIONS": options}),
            redirect_stdout(output),
        ):
            self.assertEqual(cli.main([target, "--limit", "1"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(len(result["actions"]), 1)
        self.assertTrue(result["actions_truncated"])
        with self.assertRaisesRegex(ContractViolation, "does not exist"):
            recommend_recovery(self.connect, "inc-missing")
        with self.assertRaisesRegex(ContractViolation, "limit"):
            recommend_recovery(self.connect, target, limit=21)

    def test_repeated_description_counts_once_per_incident(self):
        incident_id, _ = self.historical("Retry storefront")
        self.record(incident_id, "Retry   storefront", minutes=45)
        self.verify(outage(FIRED_AT + timedelta(minutes=20)))
        action, = recommend_recovery(self.connect, self.target())["actions"]
        self.assertEqual((action["observed_denominator"], action["unconfirmed"]), (0, 1))
        self.assertEqual(action["evidence"][0]["reason"], "REPEATED_ACTION")
