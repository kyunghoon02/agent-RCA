from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from incident_platform.change_risk import PlannedChange, assess_change
from incident_platform.discovery import DiscoveryRepository, parse_batch
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.postgresql import apply_migrations

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "contracts/examples/change-risk.example.json"
CHANGE = PlannedChange.parse(json.loads(EXAMPLE.read_text(encoding="utf-8-sig")))


class ChangeRiskInputTest(unittest.TestCase):
    def test_scope_and_operation_validation(self):
        record = json.loads(EXAMPLE.read_text(encoding="utf-8-sig"))
        self.assertIsNone(PlannedChange.parse({**record, "operation": None}).operation)
        with self.assertRaises(ValueError):
            PlannedChange.parse({**record, "scope": {"cluster_id": "wrong"}})
        with self.assertRaises(ValueError):
            PlannedChange.parse({**record, "operation": "\n"})


@unittest.skipUnless(os.getenv("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class PostgreSQLChangeRiskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        cls.schema = "change_risk_" + uuid4().hex
        dsn = os.environ["POSTGRES_TEST_DSN"]
        cls.cli_dsn = make_conninfo(dsn, options=f"-c search_path={cls.schema}")
        admin = psycopg.connect(dsn, autocommit=True)
        cls.addClassCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.addClassCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(
            sql.Identifier(cls.schema)
        ))
        cls.connect = staticmethod(lambda: psycopg.connect(cls.cli_dsn))
        apply_migrations(cls.connect)

    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.discovery = DiscoveryRepository(self.connect)
        self.memory = PostgreSQLIncidentMemoryRepository(self.connect)
        self.example = json.loads(
            (ROOT / "contracts/examples/incident-memory.example.json").read_text(encoding="utf-8")
        )
        with self.connect() as connection:
            connection.execute(
                "TRUNCATE discovery_batches, discovery_checkpoints, "
                "incident_memories, incident_memory_revisions"
            )

    def incident(self, incident_id, **fields):
        record = {
            **self.example, "incident_id": incident_id,
            "occurred_at": (self.now - timedelta(days=2)).isoformat(),
            "reviewed_at": (self.now - timedelta(days=1)).isoformat(), **fields,
        }
        self.memory.record(record)
        return record

    def batch(self, connections, *, environment="production", minutes=-1):
        vertices = sorted({vertex for edge in connections for vertex in edge})
        batch = parse_batch({
            **dict(zip(("environment", "cluster_id", "namespace"), CHANGE.scope.values)),
            "environment": environment,
            "batch_id": str(uuid4()),
            "observed_at": (self.now + timedelta(minutes=minutes)).isoformat(),
            "apis": [
                {"service": service, "operation": operation, "count": 1}
                for service, operation in vertices
            ],
            "edges": [
                {"source_service": caller[0], "source_operation": caller[1],
                 "target_service": callee[0], "target_operation": callee[1],
                 "count": 1, "trace_count": 1}
                for caller, callee in connections if caller != callee
            ],
        })
        self.discovery.ingest(batch)
        return batch

    def cli(self, *flags):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools/check_change_risk.py"), str(EXAMPLE), *flags],
            cwd=ROOT, env={**os.environ, "POSTGRES_DSN": self.cli_dsn, "PYTHONPATH": str(ROOT / "src")},
            capture_output=True, text=True, check=False,
        )

    def test_scoped_walk_and_approved_incident_filters(self):
        target = (CHANGE.service, CHANGE.operation)
        caller = ("frontend", "POST /")
        backend = ("database", "connect")
        self.batch([(caller, target), (target, backend), (backend, ("storage", "write")),
                    ((CHANGE.service, "health"), ("health-db", "read"))])
        self.batch([(target, ("staging-only", "read"))], environment="staging")
        self.batch([(target, ("future", "read"))], minutes=1)
        self.batch([(target, ("stale", "read"))], minutes=-90)
        self.incident("eligible-case")
        self.incident("eligible-neighbor", service="database")
        self.incident("different-cluster", cluster_id="another")
        self.incident("different-namespace", namespace="another")
        self.incident("unrelated-service", service="other")
        self.incident("reviewed-later")
        self.incident("occurred-later")
        self.incident("draft-case", review_status="draft")
        self.incident("too-old", occurred_at=(self.now - timedelta(days=400)).isoformat())
        withdrawn = "withdrawn-case"
        self.incident(withdrawn)
        # Retractions are omitted even for an older cutoff.
        self.memory.retract(withdrawn, expected_revision=1, actor="tester", reason="withdrawn")
        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_memory_revisions SET changed_at = %s WHERE incident_id = %s",
                (self.now + timedelta(days=1), "eligible-neighbor"),
            )
            connection.execute(
                """UPDATE incident_memory_revisions SET changed_at = %s
                   WHERE incident_id = ANY(%s) AND revision = 1""",
                (self.now - timedelta(hours=1), [
                    "eligible-case", "reviewed-later", "occurred-later", "draft-case",
                    "different-cluster", "different-namespace", "unrelated-service", "too-old",
                    withdrawn,
                ]),
            )
            connection.execute(
                "UPDATE incident_memories SET reviewed_at = %s WHERE incident_id = %s",
                (self.now + timedelta(days=1), "reviewed-later"),
            )
            connection.execute(
                "UPDATE incident_memories SET occurred_at = %s, reviewed_at = %s WHERE incident_id = %s",
                (self.now, self.now, "occurred-later"),
            )
        report = assess_change(self.connect, CHANGE, self.now, depth=1)
        self.assertEqual(report["assessment"], "review_recommended")
        self.assertEqual([item["service"] for item in report["impact"]["upstream_callers"]], ["frontend"])
        self.assertEqual([item["service"] for item in report["impact"]["downstream_dependencies"]], ["database"])
        self.assertEqual([case["incident_id"] for case in report["similar_incidents"]], ["eligible-case"])
        self.assertEqual(report["evidence_gaps"], ["dependency_traversal_limit"])
        self.assertFalse(report["incident_scope"]["environment_available"])

    def test_cli_advisory_and_explicit_exit_codes(self):
        empty = self.cli()
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(json.loads(empty.stdout)["assessment"], "insufficient_evidence")
        self.assertEqual(self.cli("--fail-on-incomplete").returncode, 4)

        self.incident("eligible-case")
        advisory = self.cli()
        self.assertEqual(advisory.returncode, 0, advisory.stderr)
        self.assertEqual(json.loads(advisory.stdout)["assessment"], "review_recommended")
        self.assertEqual(self.cli("--fail-on-risk").returncode, 3)

    @patch("incident_platform.discovery.CHECKPOINT_BATCHES", 1)
    def test_graph_limit_does_not_publish_partial_dependencies(self):
        target = (CHANGE.service, CHANGE.operation)
        self.batch([(target, ("database", "connect"))])
        self.batch([(target, ("queue", "publish"))])
        with patch("incident_platform.change_risk.MAX_GRAPH_BATCHES", 1):
            result = assess_change(self.connect, CHANGE, self.now)
        self.assertIn("graph_batch_limit", result["evidence_gaps"])
        self.assertEqual(result["impact"]["downstream_dependencies"], [])
        self.assertEqual(result["impact"]["upstream_callers"], [])
        self.assertFalse(result["impact"]["target_observed"])
        self.assertTrue(result["impact"]["limited"])
        self.assertEqual(result["assessment"], "insufficient_evidence")

    def test_fresh_window_replays_retirement_and_counts_duplicate_batch_once(self):
        target = (CHANGE.service, CHANGE.operation)
        self.batch([(target, ("excluded-history", "read"))], minutes=-61)
        self.batch([(target, ("expired", "read"))], minutes=-60)
        self.batch([(target, ("retiring", "read"))], minutes=-2)
        self.discovery.ingest(parse_batch({
            **dict(zip(("environment", "cluster_id", "namespace"), CHANGE.scope.values)),
            "batch_id": str(uuid4()),
            "observed_at": (self.now - timedelta(minutes=1)).isoformat(),
            "service": "retiring",
            "version": "current",
            "source": "routes",
            "complete": True,
            "operations": [],
        }, declared=True))
        current = self.batch([(target, ("current", "read"))], minutes=0)
        self.assertFalse(self.discovery.ingest(current))
        self.batch([(target, ("excluded-future", "read"))], minutes=1)

        with patch("incident_platform.change_risk.MAX_GRAPH_BATCHES", 4):
            result = assess_change(self.connect, CHANGE, self.now)

        impact = result["impact"]
        self.assertTrue(impact["target_observed"])
        self.assertFalse(impact["limited"])
        dependencies = impact["downstream_dependencies"]
        self.assertEqual([item["service"] for item in dependencies], ["current"])
        self.assertEqual(dependencies[0]["path_from_change"][0]["last_seen"], self.now.isoformat())

    def test_no_signal_requires_target_observations_and_incident_history(self):
        target = (CHANGE.service, CHANGE.operation)
        self.batch([(target, target)])
        self.incident("unmatched-history", service=CHANGE.service)
        change = PlannedChange(CHANGE.scope, CHANGE.service, CHANGE.operation, "Quasar supernova")
        result = assess_change(self.connect, change, datetime.now(timezone.utc))
        self.assertEqual(result["assessment"], "no_signal_found")
        self.assertEqual(result["evidence_gaps"], [])
