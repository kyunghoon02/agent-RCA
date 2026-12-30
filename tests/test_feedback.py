"""Feedback ordering and PostgreSQL review lifecycle."""

import json
import os
import unittest
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from incident_platform.errors import ContractViolation
from incident_platform.feedback import PostgreSQLFeedbackRepository, baseline_ranks, calibrate
from incident_platform.postgresql import apply_migrations
from incident_platform.knowledge import BoundedKnowledgeRetriever
from incident_platform.sli_reporting import SLIAwareRCAService
from tests.test_agent_rca import StaticKnowledgeRepository
from tests.test_fault_localization import (
    KRCAContextFixture, LocalizedAbstainingRunner, propagation_localization,
)


def localization():
    return {
        "method": "sli-association",
        "candidates": [
            {"api": {"service": "api"}, "rank": 1, "score": 0.9},
            {"api": {"service": "db"}, "rank": 2, "score": 0.8},
            {"api": {"service": "cache"}, "rank": 3, "score": 0.7},
        ],
    }


class CalibrationTests(unittest.TestCase):
    def test_requires_five_comparable_reviews_and_eighty_percent_support(self):
        original = localization()
        ranks = baseline_ranks(original)
        positives = [("db", ranks)] * 4
        self.assertIs(calibrate(original, positives), original)
        self.assertIs(calibrate(original, positives + [("other", ranks)]), original)
        self.assertIs(calibrate(original, positives + [("api", ranks)] * 2), original)
        adjusted = calibrate(original, positives + [("api", ranks)])
        self.assertEqual(
            [(row["api"]["service"], row["rank"], row["score"]) for row in adjusted["candidates"]],
            [("db", 1, 0.8), ("api", 2, 0.9), ("cache", 3, 0.7)],
        )
        self.assertEqual(baseline_ranks(adjusted), ranks)

    def test_preserves_ties(self):
        original = localization()
        original["candidates"][1]["rank"] = 1
        self.assertIs(calibrate(original, [("db", {"api": 1, "db": 2})] * 5), original)


class FeedbackReportTests(KRCAContextFixture):
    def test_feedback_changes_persisted_order_only(self):
        runner = LocalizedAbstainingRunner()
        baseline = propagation_localization(self.incident, self.context, self.evidence)
        first = baseline["candidates"][0]
        second = dict(first, api=dict(first["api"], service="dependency"), rank=2, entity=None)
        baseline["candidates"].append(second)
        ranks = baseline_ranks(baseline)

        class ReviewedCases:
            def adjust(self, incident, context, report):
                report["fault_localization"] = calibrate(
                    report["fault_localization"], [("dependency", ranks)] * 5,
                )

        service = SLIAwareRCAService(
            self.incidents, BoundedKnowledgeRetriever(StaticKnowledgeRepository()), runner,
            feedback=ReviewedCases(),
        )
        with patch("incident_platform.agent_rca.propagation_localization", return_value=baseline):
            run = service.run(self.incident_id, context_id=self.context["context_id"])
        stored = self.incidents.get_report(run.report["report_id"])
        self.assertEqual(stored["fault_localization"]["candidates"][0]["api"]["service"], "dependency")
        self.assertEqual(runner.invocation.fault_localization["candidates"][0]["api"]["service"], "checkoutservice")
        self.assertIsNone(stored["root_cause"])
        self.assertEqual(stored["status"], "inconclusive")
        self.assertIn("Operator feedback promoted `dependency`", run.markdown)


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "POSTGRES_TEST_DSN is required")
class FeedbackPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = "feedback_" + uuid.uuid4().hex
        with psycopg.connect(dsn) as connection:
            connection.execute(f"CREATE SCHEMA {schema}")

        def cleanup():
            with psycopg.connect(dsn) as connection:
                connection.execute(f"DROP SCHEMA {schema} CASCADE")

        self.addCleanup(cleanup)

        def connect():
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

        self.connect = connect
        apply_migrations(connect)
        self.repository = PostgreSQLFeedbackRepository(connect)
        self.now = datetime.now(timezone.utc)

    def seed(self, identifier, *, cluster="a", namespace="test", alert="Latency",
             source="api", symptom="latency", method="sli-association", age=2):
        triggered = self.now - timedelta(days=age)
        report_id = identifier + "-report"
        incident = {
            "incident_id": identifier, "triggered_at": triggered.isoformat(),
            "source_entity": {"kind": "Service", "namespace": namespace, "name": source},
            "alert": {"name": alert},
        }
        context = {
            "frozen_at": self.now.isoformat(),
            "source_entity": {"scope": {"cluster_id": cluster, "namespace": namespace}},
        }
        report = {"symptom": {"sli": symptom}, "fault_localization": dict(localization(), method=method)}
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO incidents VALUES (%s, %s, 'REPORTED', %s, %s, %s, %s::jsonb)",
                (identifier, identifier, triggered, triggered, triggered, json.dumps(incident)),
            )
            connection.execute(
                "INSERT INTO context_packages VALUES (%s, %s, %s, %s::jsonb)",
                (identifier, identifier, triggered, json.dumps(context)),
            )
            connection.execute(
                "INSERT INTO rca_reports VALUES (%s, %s, %s, 'inconclusive', %s, %s::jsonb, 'report')",
                (report_id, identifier, identifier, triggered, json.dumps(report)),
            )
        return report_id, incident, context, report

    def test_scope_cutoff_duplicates_corrections_and_retraction(self):
        reports = [self.seed(str(index))[0] for index in range(5)]
        review = dict(actor="operator", reason="confirmed from change records")
        for identifier, scope in enumerate((
            {"cluster": "b"}, {"namespace": "other"}, {"source": "other"},
            {"alert": "Errors"}, {"symptom": "error-rate"},
            {"method": "krca-api-propagation"}, {"age": 120},
        )):
            foreign = self.seed("foreign" + str(identifier), **scope)[0]
            self.repository.review(foreign, confirmed_service="db", **review)
        for report_id in reports:
            result = self.repository.review(report_id, confirmed_service="db", **review)
            self.assertEqual(result["confirmed_service_baseline_rank"], 2)
        with self.assertRaises(ContractViolation):
            self.repository.review(reports[0], confirmed_service="api", **review)
        with self.connect() as connection:
            connection.execute(
                """UPDATE incident_feedback_revisions SET reviewed_at = %s
                WHERE incident_id <> '4'""",
                (self.now - timedelta(days=1),),
            )
        _, target, context, report = self.seed("target", age=0)
        original = deepcopy(report)
        self.repository.adjust(target, context, report)
        self.assertEqual(report, original)
        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_feedback_revisions SET reviewed_at = %s WHERE incident_id = '4'",
                (self.now - timedelta(days=1),),
            )
        self.repository.adjust(target, context, report)
        self.assertEqual(report["fault_localization"]["candidates"][0]["api"]["service"], "db")
        self.assertEqual(report["fault_localization"]["feedback_adjustment"]["compared_reviews"], 5)

        same_incident = dict(target, incident_id="4")
        report = deepcopy(original)
        self.repository.adjust(same_incident, context, report)
        self.assertEqual(report, original)

        self.repository.review(reports[0], confirmed_service="api", expected_revision=1, **review)
        self.repository.adjust(target, context, report)
        self.assertEqual(report["fault_localization"]["candidates"][0]["api"]["service"], "db")
        self.repository.retract(reports[0], expected_revision=2, **review)
        after_review = datetime.now(timezone.utc).isoformat()
        report = deepcopy(original)
        self.repository.adjust(
            dict(target, triggered_at=after_review), dict(context, frozen_at=after_review), report
        )
        self.assertEqual(report, original)
        with self.connect() as connection:
            self.assertEqual(
                connection.execute(
                    """SELECT revision, confirmed_service FROM incident_feedback_revisions
                    WHERE incident_id = '0' ORDER BY revision"""
                ).fetchall(),
                [(1, "db"), (2, "api"), (3, None)],
            )


if __name__ == "__main__":
    unittest.main()
