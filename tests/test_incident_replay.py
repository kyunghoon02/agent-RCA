from __future__ import annotations

import json
import os
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

from incident_platform.deterministic import DeterministicRCAEngine
from incident_platform.evidence import parse_time
from incident_platform.fault_localization import incident_symptom, propagation_localization
from incident_platform.feedback import PostgreSQLFeedbackRepository
from incident_platform.incident_replay import ReplayScope, _measure, replay_incidents
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from incident_platform.reporting import FastPathReportBuilder

from tests.test_fault_localization import KRCAContextFixture
from tests.test_downstream_collection import NOW
from tools.replay_incidents import main


class ReplayMetricTests(unittest.TestCase):
    def test_unique_top1_tied_top3_and_denominators(self):
        metrics = _measure([
            ({"correct": 1}, "correct"),
            ({"correct": 2, "wrong": 1}, "correct"),
            ({"correct": 1, "wrong": 1}, "correct"),
            ({}, "correct"),
        ])
        self.assertEqual(metrics["sample_size"], 4)
        self.assertEqual(metrics["top1"]["rate"], 0.25)
        self.assertEqual(metrics["top3"]["rate"], 0.75)
        self.assertEqual(metrics["misjudgment_rate"]["denominator"], 2)
        self.assertEqual(metrics["misjudgment_rate"]["rate"], 0.5)
        self.assertEqual(metrics["abstention_rate"]["rate"], 0.5)
        self.assertIsNone(_measure([])["top1"]["rate"])


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires disposable PostgreSQL")
class PostgreSQLReplayTests(KRCAContextFixture):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql

        cls.dsn = os.environ["POSTGRES_TEST_DSN"]
        cls.connect_driver = psycopg.connect
        cls.identifier = sql.Identifier
        cls.schema = f"replay_fixture_{uuid.uuid4().hex}"
        cls.admin = psycopg.connect(cls.dsn, autocommit=True)
        cls.addClassCleanup(cls.admin.close)
        cls.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.addClassCleanup(
            cls.admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema))
        )
        apply_migrations(cls.connect)

    @classmethod
    def connect(cls):
        return cls.connect_driver(cls.dsn, options=f"-c search_path={cls.schema},public")

    def setUp(self):
        class CollectionClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (NOW + timedelta(seconds=2)).astimezone(tz)

        with patch("incident_platform.collectors.datetime", CollectionClock):
            super().setUp()
        with self.connect() as connection:
            connection.execute("DELETE FROM incident_feedback_revisions")
            connection.execute("DELETE FROM incidents")
        repository = PostgreSQLIncidentRepository(self.connect)
        repository.create_or_get_by_deduplication_key(self.incident)
        repository.store_evidence(self.incident_id, self.evidence)
        self.original_frozen_at = self.context["frozen_at"]
        frozen = max(
            parse_time(self.original_frozen_at, "frozen_at"),
            *(parse_time(item["provenance"]["collected_at"], "collected_at")
              for item in self.evidence),
        )
        self.context["frozen_at"] = frozen.isoformat()
        repository.store_context(self.context)
        decision = DeterministicRCAEngine().evaluate(self.evidence)
        self.report, markdown = FastPathReportBuilder().build_for_context(
            incident=self.incident, context=self.context, evidence=self.evidence,
            decision=decision, generated_at=frozen + timedelta(seconds=1),
            minimum_context_completeness=0, symptom=incident_symptom(self.incident),
            fault_localization=propagation_localization(self.incident, self.context, self.evidence),
        )
        repository.store_report(self.report, markdown)
        self.feedback = PostgreSQLFeedbackRepository(self.connect)
        trigger = parse_time(self.incident["triggered_at"], "triggered_at")
        scope = self.context["source_entity"]["scope"]
        self.scope = ReplayScope(
            scope["cluster_id"], scope["namespace"], trigger,
            trigger + timedelta(days=1), "experiment", service="frontend",
        )

    def review(self, service, revision=0):
        self.feedback.review(
            self.report["report_id"], confirmed_service=service, actor="fixture",
            reason="operator evidence reviewed", expected_revision=revision,
        )

    def test_replays_current_logic_paired_with_published_rank_then_retracts(self):
        self.review("other-service")
        report = replay_incidents(self.connect, self.scope)
        self.assertEqual(report["services"]["frontend"]["replay"]["misjudgment_rate"]["rate"], 1, report)
        self.review("checkoutservice", revision=1)
        report = replay_incidents(self.connect, self.scope)
        self.assertEqual(report["examined"], 1)
        case, = report["cases"]
        self.assertEqual(case["historical_ranks"], {"checkoutservice": 1})
        self.assertEqual(case["replay_ranks"], case["historical_ranks"])
        self.assertEqual(report["services"]["frontend"]["replay"]["top1"]["rate"], 1)
        self.feedback.retract(
            self.report["report_id"], actor="fixture", reason="withdrawn", expected_revision=2,
        )
        report = replay_incidents(self.connect, self.scope)
        self.assertEqual(report["services"]["frontend"]["excluded"], {"withdrawn_review": 1})
        self.assertEqual(report["services"]["frontend"]["replay"]["sample_size"], 0)

    def test_missing_frozen_evidence_is_an_exclusion(self):
        self.review("checkoutservice")
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM evidence_items WHERE evidence_id = %s",
                (self.features()[0]["evidence_id"],),
            )
        report = replay_incidents(self.connect, self.scope)
        self.assertEqual(
            report["services"]["frontend"]["excluded"], {"missing_frozen_evidence": 1},
        )

    def test_rejects_evidence_collected_after_freeze(self):
        self.review("checkoutservice")
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE context_packages SET frozen_at = %s::timestamptz,
                    document = jsonb_set(document, '{frozen_at}', to_jsonb(%s::text))
                WHERE context_id = %s
                """,
                (self.original_frozen_at, self.original_frozen_at, self.context["context_id"]),
            )
        report = replay_incidents(self.connect, self.scope)
        self.assertEqual(
            report["services"]["frontend"]["excluded"], {"evidence_after_context_freeze": 1},
        )

    def test_read_only_snapshot_and_cli_scope(self):
        self.review("checkoutservice")
        from incident_platform import incident_replay

        original = incident_replay._frozen_evidence

        def checked(cursor, *args):
            cursor.execute("SHOW transaction_read_only")
            self.assertEqual(cursor.fetchone(), ("on",))
            cursor.execute("SHOW transaction_isolation")
            self.assertEqual(cursor.fetchone(), ("repeatable read",))
            return original(cursor, *args)

        with (
            patch.object(incident_replay, "_frozen_evidence", side_effect=checked) as check,
            patch("tools.replay_incidents.connection_factory_from_environment", return_value=self.connect),
            patch("builtins.print") as output,
        ):
            self.assertEqual(main([
                "--cluster", self.scope.cluster, "--namespace", self.scope.namespace,
                "--since", self.scope.since.isoformat(), "--until", self.scope.until.isoformat(),
                "--cohort", "experiment", "--source-service", "frontend", "--limit", "1",
            ]), 0)
        check.assert_called_once()
        self.assertEqual(json.loads(output.call_args.args[0])["examined"], 1)
        self.assertEqual(replay_incidents(self.connect, replace(self.scope, service="other"))["examined"], 0)
        self.assertEqual(replay_incidents(
            self.connect, replace(self.scope, since=self.scope.since + timedelta(seconds=1)),
        )["examined"], 0)

    def test_marked_experiment_is_excluded_from_real_cohort(self):
        self.review("checkoutservice")
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE incidents SET document = jsonb_set(
                    document, '{alert,labels,verification_id}', '"fixture-run"'::jsonb
                ) WHERE incident_id = %s
                """,
                (self.incident_id,),
            )
        report = replay_incidents(self.connect, replace(self.scope, cohort="real"))
        self.assertEqual(
            report["services"]["frontend"]["excluded"], {"experiment_marker_in_real_scope": 1},
        )
