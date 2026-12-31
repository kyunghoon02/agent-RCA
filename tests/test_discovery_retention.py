from dataclasses import replace
from datetime import datetime, timedelta, timezone
from os import getenv
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from incident_platform.critical_paths import PRUNED_BODY_SHA256, query_critical_paths
from incident_platform.discovery import (
    BatchConflict, DiscoveryBatch, DiscoveryRepository, DiscoveryScope, parse_batch,
)
from incident_platform.postgresql import apply_migrations
from incident_platform.retention import manage_retention
from test_discovery import TOKEN, request
from tools.run_discovery import DiscoveryApplication


@unittest.skipUnless(getenv("RETENTION_TEST_DSN"), "requires isolated RETENTION_TEST_DSN")
class PostgreSQLRetentionTest(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = getenv("RETENTION_TEST_DSN")
        schema = "retention_test_" + uuid4().hex
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        def connect():
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

        apply_migrations(connect)
        self.connect = connect

    def test_bounded_cleanup_preserves_temporal_reads_and_retries(self):
        import psycopg

        connect = self.connect
        repository = DiscoveryRepository(connect)
        scope = DiscoveryScope("qa", "local", "app")
        another_scope = replace(scope, namespace="other")
        old = datetime(2001, 1, 1, tzinfo=timezone.utc)
        recent = datetime.now(timezone.utc)
        before = old - timedelta(seconds=1)

        def batch(number, at=old, target=scope):
            return DiscoveryBatch(target, UUID(int=number), at, "observed", {
                "apis": [["app", "GET /", number]], "edges": [],
            })

        first, held, third, anchor = (batch(number) for number in (1, 2, 3, 4))

        def maintain(apply=False, target=scope):
            result = manage_retention(
                connect, target, retention_days=30, limit=1,
                protect_batch_ids=(held.batch_id,), apply=apply,
            )
            self.assertEqual(result["mode"], "apply" if apply else "dry-run")
            return [row["batch_id"] for row in result["checkpoints"]]

        def checkpoint_count(target):
            with connect() as connection:
                return connection.execute(
                    "SELECT count(*) FROM discovery_checkpoints WHERE namespace = %s",
                    (target.namespace,),
                ).fetchone()[0]

        with patch("incident_platform.discovery.CHECKPOINT_BATCHES", 1):
            for event in (
                first, held, third, anchor, batch(5, before), batch(6, recent),
                batch(7, recent), batch(1, target=another_scope), batch(2, target=another_scope),
            ):
                self.assertTrue(repository.ingest(event))

            times = (before, old, old + timedelta(minutes=1), recent)
            graphs = [repository.graph(scope, timestamp) for timestamp in times]
            diff = repository.diff(scope, before, recent)
            with connect() as writer, writer.cursor() as cursor:
                DiscoveryRepository._lock_scope(cursor, scope)
                self.assertEqual(maintain(), [str(first.batch_id)])
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    maintain(apply=True)
            self.assertEqual(checkpoint_count(scope), 7)
            self.assertEqual(maintain(apply=True), [str(first.batch_id)])
            self.assertEqual(maintain(apply=True), [str(third.batch_id)])
            self.assertEqual(maintain(apply=True), [])
            self.assertEqual(checkpoint_count(scope), 5)
            self.assertEqual(checkpoint_count(another_scope), 2)
            self.assertEqual([repository.graph(scope, timestamp) for timestamp in times], graphs)
            self.assertEqual(repository.diff(scope, before, recent), diff)
            self.assertFalse(repository.ingest(first))
            with self.assertRaises(BatchConflict):
                repository.ingest(replace(first, body={"apis": [], "edges": []}))

            self.assertTrue(repository.ingest(batch(8, recent + timedelta(seconds=1))))
            repository.backfill_checkpoints(scope)
            self.assertEqual(checkpoint_count(scope), 6)

            self.assertTrue(repository.ingest(batch(9, before - timedelta(seconds=1))))
            self.assertEqual(checkpoint_count(scope), 9)
            self.assertEqual(maintain(apply=True), [str(first.batch_id)])

    def test_prunes_only_unprotected_details_and_preserves_retry_identity(self):
        from psycopg.types.json import Jsonb

        connect = self.connect
        repository = DiscoveryRepository(connect)
        scope = DiscoveryScope("qa", "local", "app")
        old = datetime(2001, 1, 1, tzinfo=timezone.utc)
        paths = [{
            "root_service": "app", "root_operation": "GET /",
            "duration_us": 320, "error": False, "incomplete": False,
            "segments": [
                {"service": "service" + str(i), "operation": "db.query", "duration_us": i}
                for i in range(20)
            ],
        }]

        def payload(number, at=old, namespace="app"):
            return {
                "environment": "qa", "cluster_id": "local", "namespace": namespace,
                "batch_id": str(UUID(int=number)), "observed_at": at.isoformat(),
                "apis": [{"service": "app", "operation": "GET /", "count": 5}],
                "edges": [], "critical_paths": paths,
            }

        recorded_at = old + timedelta(days=2)
        active_at = old + timedelta(days=4)
        evidence_at = old + timedelta(days=1)
        prunable, protected, recorded, active, recent, other = map(parse_batch, (
            payload(1), payload(2), payload(3, recorded_at), payload(4, active_at),
            payload(5, datetime.now(timezone.utc)), payload(6, namespace="other"),
        ))
        evidenced = parse_batch(payload(7, evidence_at))
        for batch in (prunable, protected, recorded, active, recent, other, evidenced):
            self.assertTrue(repository.ingest(batch))
        with connect() as connection:
            for name, status, at in (("recorded", "REPORTED", recorded_at),
                                     ("active", "COLLECTING", active_at)):
                connection.execute(
                    """INSERT INTO incidents VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (name, name, status, at, at, at, Jsonb({
                        "source_entity": {"namespace": "app"},
                        "window": {"baseline_start": at.isoformat()},
                    })),
                )
            connection.execute(
                "INSERT INTO evidence_items VALUES (%s,%s,%s,%s,%s)",
                ("evidence", "recorded", "hash", recorded_at, Jsonb({
                    "window": {"start": evidence_at.isoformat(), "end": recorded_at.isoformat()},
                })),
            )

        def read_body(batch):
            with connect() as connection:
                return connection.execute(
                    "SELECT body, octet_length(body::text) FROM discovery_batches WHERE batch_id = %s",
                    (batch.batch_id,),
                ).fetchone()

        def maintain(*, apply=False, prune=True):
            return manage_retention(
                connect, scope, retention_days=30, limit=1, apply=apply,
                prune_critical_paths=prune, protect_batch_ids=(protected.batch_id,),
            )["critical_path_batches"]

        graph = repository.graph(scope, active_at)
        before = read_body(prunable)
        self.assertEqual(maintain(apply=True, prune=False), [])
        self.assertEqual([row["batch_id"] for row in maintain()], [str(prunable.batch_id)])
        self.assertEqual(read_body(prunable), before)
        self.assertEqual(query_critical_paths(connect, scope, old, old)["sample_count"], 2)
        self.assertEqual(len(maintain(apply=True)), 1)
        self.assertEqual(maintain(apply=True), [])
        after, size = read_body(prunable)
        self.assertLess(size, before[1])
        self.assertEqual(after["apis"], before[0]["apis"])
        self.assertEqual(after["edges"], before[0]["edges"])
        self.assertEqual(len(after[PRUNED_BODY_SHA256]), 64)
        self.assertNotIn("critical_paths", after)
        for batch in (protected, recorded, active, recent, other, evidenced):
            self.assertIn("critical_paths", read_body(batch)[0])
        self.assertEqual(repository.graph(scope, active_at), graph)
        report = query_critical_paths(connect, scope, old, old, service="unmatched")
        self.assertEqual(report["sample_count"], 0)
        self.assertEqual(report["pruned_batch_count"], 1)
        self.assertFalse(repository.ingest(parse_batch(payload(1))))
        app = DiscoveryApplication(repository, scope, TOKEN)
        self.assertEqual(request(app, payload(1))[0], 200)
        for changed in (
            {**payload(1), "critical_paths": []},
            {**payload(1), "critical_paths": [{**paths[0], "error": True}]},
            {**payload(1), "apis": [{"service": "app", "operation": "GET /", "count": 6}]},
            payload(1, old + timedelta(seconds=1)),
        ):
            with self.assertRaises(BatchConflict):
                repository.ingest(parse_batch(changed))
            self.assertEqual(request(app, changed)[0], 409)
        forged = {**payload(1), PRUNED_BODY_SHA256: after[PRUNED_BODY_SHA256]}
        with self.assertRaises(ValueError):
            parse_batch(forged)
        self.assertEqual(request(app, forged)[0], 400)
        with self.assertRaises(ValueError):
            repository.ingest(replace(prunable, body=after))
