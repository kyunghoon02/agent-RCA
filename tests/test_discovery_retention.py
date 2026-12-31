from dataclasses import replace
from datetime import datetime, timedelta, timezone
from os import getenv
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from incident_platform.discovery import BatchConflict, DiscoveryBatch, DiscoveryRepository, DiscoveryScope
from incident_platform.postgresql import apply_migrations
from incident_platform.retention import manage_retention


@unittest.skipUnless(getenv("RETENTION_TEST_DSN"), "requires isolated RETENTION_TEST_DSN")
class PostgreSQLRetentionTest(unittest.TestCase):
    def test_bounded_cleanup_preserves_temporal_reads_and_retries(self):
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
