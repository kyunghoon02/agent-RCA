"""PostgreSQL contract for active investigation storage and reviewed probe hints."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.investigation_history import InvestigationHistory
from incident_platform.postgresql import apply_migrations
from tests.test_incident_memory import case


SCOPE = {
    "environment": "dev",
    "cluster_id": "gcp-dev-01",
    "namespace": "online-boutique",
    "service": "checkoutservice",
    "symptom": "latency",
}


def result(*keys):
    return {
        "findings": [{
            "family": "dependency",
            "subject": "redis",
            "level": "rejected",
            "support_ids": [],
            "counter_ids": ["redis-1"],
            "missing_signals": [],
            "explanation": "Redis latency stayed at baseline.",
            "role": "cause",
        }],
        "observations": [{
            "evidence_id": "redis-1",
            "service": "checkoutservice",
            "subject": "redis",
            "source": "metrics",
            "signal": "latency",
            "at": "2026-07-01T00:00:00Z",
            "value": 1,
            "baseline": 1,
        }],
        "probe_keys": list(keys),
        "rounds": 1,
        "stop_reason": "no_more_probes",
    }


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires a PostgreSQL test DB")
class InvestigationHistoryTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier(f"investigation_history_{uuid4().hex}")
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def connect():
            return psycopg.connect(dsn, options=sql.SQL("-c search_path={}").format(schema).as_string())

        self.connect = connect
        apply_migrations(connect)
        self.history = InvestigationHistory(connect)
        self.memory = PostgreSQLIncidentMemoryRepository(connect)

    def save(self, incident_id, *keys, **scope):
        self.history.save(incident_id=incident_id, result=result(*keys), **(SCOPE | scope))

    def hints(self, incident_id="current", *, before=None):
        return self.history.prior_keys(
            incident_id=incident_id,
            before=before or datetime.now(timezone.utc) + timedelta(minutes=1),
            **SCOPE,
        )

    def test_save_preserves_first_result_and_scope(self):
        record = case()
        incident_id = record["incident_id"]
        self.memory.record(record)
        self.assertIsNone(self.history.get(incident_id))
        self.save(incident_id, "redis:latency")
        self.save(incident_id, "db:errors", environment="production")
        self.assertEqual(self.history.get(incident_id), result("redis:latency"))
        self.assertEqual(self.hints(), ["redis:latency"])

    def test_hints_require_matching_scope_and_earlier_approved_case(self):
        for number, scope in enumerate(
            [{}, *({field: "other"} for field in SCOPE)], start=1
        ):
            record = case(number)
            self.memory.record(record)
            self.save(record["incident_id"], f"db:signal-{number}", **scope)
        valid_id = case()["incident_id"]
        self.save("unreviewed", "db:unreviewed")
        draft = case(8, review_status="draft")
        self.memory.record(draft)
        self.save(draft["incident_id"], "db:draft")
        revised = case(9, namespace="other")
        self.memory.record(revised)
        self.save(revised["incident_id"], "db:out-of-scope")
        self.assertEqual(self.hints(), ["db:signal-1"])
        self.assertEqual(self.hints(valid_id), [])
        with self.connect() as connection:
            recorded_at = connection.execute(
                "SELECT recorded_at FROM active_investigations WHERE incident_id = %s",
                (valid_id,),
            ).fetchone()[0]
            connection.execute(
                "UPDATE incident_memories SET reviewed_at = %s WHERE incident_id = %s",
                (recorded_at + timedelta(seconds=30), valid_id),
            )
        self.assertEqual(self.hints(before=recorded_at), [])
        self.assertEqual(self.hints(before=recorded_at + timedelta(seconds=29)), [])
        self.assertEqual(self.hints(before=recorded_at + timedelta(seconds=31)), ["db:signal-1"])

    def test_hints_prioritize_resolved_cases_deduplicate_bound_and_honor_retraction(self):
        resolved = case()
        ongoing = case(2, outcome="unresolved")
        for record in (resolved, ongoing):
            self.memory.record(record)
        older_id, newer_id = resolved["incident_id"], ongoing["incident_id"]
        self.save(older_id, "redis:latency", "db:errors", "redis:latency")
        remaining = [f"db:probe-{number}" for number in range(30)]
        self.save(newer_id, "db:errors", *remaining)
        self.assertEqual(self.hints(), ["redis:latency", "db:errors", *remaining[:14]])
        self.memory.retract(older_id, expected_revision=1, actor="operator", reason="Wrong case")
        self.assertEqual(self.hints(), ["db:errors", *remaining[:15]])
        self.assertIsNotNone(self.history.get(older_id))
