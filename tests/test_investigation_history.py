"""PostgreSQL contract for active investigation storage and reviewed probe hints."""

import os
import unittest
from datetime import timedelta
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
            before=before or self.database_time(),
            **SCOPE,
        )

    def database_time(self):
        with self.connect() as connection:
            return connection.execute("SELECT clock_timestamp()").fetchone()[0]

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

    def proposal_case(
        self, number, *, scope=None, level="likely", family="open", verdict="RECOVERED",
        reviewed=True, memory_changes=None, labels=None,
    ):
        from psycopg.types.json import Jsonb

        title = f"Pool contention hypothesis {number}"
        memory = case(number, **({"confirmed_cause": title if reviewed else "Another cause"}
                                | (memory_changes or {})))
        incident_id = memory["incident_id"]
        self.memory.record(memory)
        proposal = {
            "title": title,
            "subject": "db",
            "checks": [{"key": "db:latency", "expect": "rise", "role": "support",
                        "details": "internal evidence"}],
            "details": "internal hypothesis notes",
        }
        self.history.save(
            incident_id=incident_id, **(SCOPE | (scope or {})),
            result={"probe_keys": [f"db:proposal-{number}"], "proposals": [proposal], "findings": [
                {"family": family, "level": level, "title": title},
            ]},
        )
        if verdict is None:
            return incident_id
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO incidents VALUES
                   (%s, %s, 'RESOLVED', now(), now(), now(), %s)""",
                (incident_id, incident_id, Jsonb({"alert": {"labels": labels}}
                                                if labels is not None else {})),
            )
            connection.execute(
                """INSERT INTO recovery_actions
                   (action_id, incident_id, performed_at, recorded_at, document)
                   VALUES (%s, %s, now(), now(), '{}')""",
                (incident_id, incident_id),
            )
            connection.execute(
                """INSERT INTO recovery_verifications (action_id, state, available_at, completed_at)
                   VALUES (%s, 'COMPLETED', now(), now())""",
                (incident_id,),
            )
            connection.execute(
                """INSERT INTO recovery_checks (action_id, checked_at, verdict, document)
                   VALUES (%s, now(), %s, %s)""",
                (incident_id, verdict, Jsonb({"entrypoint": SCOPE})),
            )
        return incident_id

    def proposals(self, incident_id="current", *, before=None):
        return self.history.prior_proposals(
            incident_id=incident_id, **SCOPE,
            before=before or self.database_time(),
        )

    def test_prior_proposals_require_reviewed_matching_open_finding_and_verified_recovery(self):
        accepted = self.proposal_case(1)
        excluded = [
            {"scope": {field: "other"}} for field in SCOPE
        ] + [
            {"reviewed": False}, {"level": "rejected"}, {"level": "unknown"},
            {"family": "dependency"}, {"verdict": None}, {"verdict": "NOT_RECOVERED"},
            {"memory_changes": {"namespace": "other"}},
            {"memory_changes": {"outcome": "unresolved"}},
            {"memory_changes": {"review_status": "draft"}},
        ]
        for number, changes in enumerate(excluded, start=2):
            with self.subTest(changes=changes):
                self.proposal_case(number, **changes)
        self.assertEqual(self.proposals(), [{
            "title": "Pool contention hypothesis 1",
            "subject": "db",
            "checks": [{"key": "db:latency", "expect": "rise", "role": "support"}],
        }])
        self.assertEqual(self.proposals(accepted), [])

    def test_hints_exclude_memory_first_recorded_after_the_cutoff(self):
        record = case()
        incident_id = record["incident_id"]
        self.save(incident_id, "db:late-memory")
        self.memory.record(record)
        with self.connect() as connection:
            changed_at = connection.execute(
                "SELECT changed_at FROM incident_memory_revisions WHERE incident_id = %s",
                (incident_id,),
            ).fetchone()[0]
        self.assertEqual(self.hints(before=changed_at), [])
        self.assertEqual(self.hints(before=changed_at + timedelta(microseconds=1)), ["db:late-memory"])

    def test_hints_and_proposals_exclude_a_backdated_revision_until_stored(self):
        accepted = self.proposal_case(1)
        with self.connect() as connection:
            cutoff = connection.execute("SELECT clock_timestamp()").fetchone()[0]
        self.assertEqual(self.hints(before=cutoff), ["db:proposal-1"])
        self.assertEqual(len(self.proposals(before=cutoff)), 1)

        self.memory.revise(
            case(confirmed_cause="Pool contention hypothesis 1", reviewed_at="2026-07-03T00:00:00Z"),
            expected_revision=1, reason="Backdated review correction",
        )
        with self.connect() as connection:
            changed_at = connection.execute(
                "SELECT changed_at FROM incident_memory_revisions WHERE incident_id = %s AND revision = 2",
                (accepted,),
            ).fetchone()[0]
        for before in (cutoff, changed_at):
            with self.subTest(before=before):
                self.assertEqual(self.hints(before=before), [])
                self.assertEqual(self.proposals(before=before), [])
        after = changed_at + timedelta(microseconds=1)
        self.assertEqual(self.hints(before=after), ["db:proposal-1"])
        self.assertEqual(len(self.proposals(before=after)), 1)
        self.memory.retract(accepted, expected_revision=2, actor="operator", reason="Wrong case")
        self.assertEqual(self.hints(before=after), [])
        self.assertEqual(self.proposals(before=after), [])

    def test_hints_and_proposals_exclude_experiment_origins(self):
        self.proposal_case(1, labels={"replay_cohort": "real", "synthetic": ""})
        markers = (
            {"verification_id": "verification"}, {"controlled_fault_id": "fault"},
            {"experiment_id": "experiment"}, {"synthetic": "true", "replay_cohort": "real"},
            {"replay_cohort": "experiment"},
        )
        for number, labels in enumerate(markers, start=2):
            self.proposal_case(number, labels=labels)
        self.assertEqual(self.hints(), ["db:proposal-1"])
        self.assertEqual([proposal["title"] for proposal in self.proposals()], ["Pool contention hypothesis 1"])

    def test_prior_proposals_honor_cutoff_and_current_withdrawals(self):
        accepted = self.proposal_case(1)
        with self.connect() as connection:
            completed_at = connection.execute(
                "SELECT completed_at FROM recovery_verifications WHERE action_id = %s",
                (accepted,),
            ).fetchone()[0]
        self.assertEqual(self.proposals(before=completed_at), [])
        self.assertEqual(len(self.proposals(before=completed_at + timedelta(microseconds=1))), 1)
        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_memories SET reviewed_at = %s WHERE incident_id = %s",
                (completed_at + timedelta(seconds=1), accepted),
            )
        self.assertEqual(self.proposals(before=completed_at + timedelta(microseconds=1)), [])
        self.memory.retract(accepted, expected_revision=1, actor="operator", reason="Wrong case")
        self.assertEqual(self.proposals(), [])

        cancelled = self.proposal_case(2)
        with self.connect() as connection:
            connection.execute(
                "UPDATE recovery_verifications SET state = 'CANCELLED' WHERE action_id = %s",
                (cancelled,),
            )
        self.assertEqual(self.proposals(), [])

        retracted = self.proposal_case(3)
        with self.connect() as connection:
            connection.execute(
                """UPDATE recovery_actions SET retracted_at = now(), retracted_by = 'operator',
                   retraction_reason = 'Wrong action' WHERE action_id = %s""",
                (retracted,),
            )
        self.assertEqual(self.proposals(), [])

    def test_prior_proposals_return_at_most_three_in_newest_case_order(self):
        for number in range(1, 5):
            self.proposal_case(number)
        self.assertEqual(
            [proposal["title"] for proposal in self.proposals()],
            [f"Pool contention hypothesis {number}" for number in (4, 3, 2)],
        )
