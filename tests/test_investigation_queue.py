import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from uuid import uuid4

from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_outbox import InvestigationOutbox
from incident_platform.investigation_queue import InvestigationQueue
from incident_platform.investigation_runtime import _investigate
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from tests import test_sli_rca_pipeline as sli_fixtures
from tools.run_investigation_worker import _process_one


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class InvestigationQueueTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"investigation_queue_{uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(
            admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
        )
        self.connect = lambda: psycopg.connect(dsn, options=f"-c search_path={schema},public")
        apply_migrations(self.connect)
        self.queue = InvestigationQueue(self.connect)

    def store_job(self, name, service="checkout", severity="warning"):
        from psycopg.types.json import Jsonb

        incident = {"incident_id": name, "severity": severity}
        report = {
            "report_id": f"report-{name}",
            "sli_assessment": {"entrypoint": {"service": service}},
        }
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO incidents VALUES
                   (%s, %s, 'REPORTED', now(), now(), now(), %s)""",
                (name, name, Jsonb(incident)),
            )
            connection.execute(
                "INSERT INTO context_packages VALUES (%s, %s, now(), '{}'::jsonb)",
                (name, name),
            )
            connection.execute(
                """INSERT INTO rca_reports VALUES
                   (%s, %s, %s, 'REPORTED', now(), %s, 'report')""",
                (report["report_id"], name, name, Jsonb(report)),
            )
        return incident, report

    def add_job(self, *args, **kwargs):
        job = self.store_job(*args, **kwargs)
        self.assertTrue(self.queue.enqueue(*job))
        return job

    def race(self, operation, count=8):
        barrier = Barrier(count, timeout=10)

        def run(index):
            barrier.wait()
            return operation(index)

        with ThreadPoolExecutor(max_workers=count) as executor:
            return list(executor.map(run, range(count)))

    def test_concurrent_enqueue_and_claim_enforce_both_limits(self):
        job = self.store_job("duplicate")
        self.assertEqual(sum(self.race(lambda _: self.queue.enqueue(*job))), 1)
        for index in range(4):
            self.add_job(f"checkout-{index}")
            self.add_job(f"other-{index}", service=f"service-{index}")
        jobs = self.race(
            lambda index: self.queue.claim(f"worker-{index}", max_inflight=3, per_service=1)
        )
        jobs = [job for job in jobs if job is not None]
        self.assertEqual(len(jobs), 3)
        self.assertEqual(jobs[0]["attempt"], 1)
        services = [job["report"]["sli_assessment"]["entrypoint"]["service"] for job in jobs]
        self.assertEqual(len(set(services)), 3)
        self.assertEqual(self.queue.stats()["running"], 3)

    def test_priority_aging_and_terminal_deduplication(self):
        aged = self.add_job("aged", severity="info")
        self.add_job("warning")
        self.add_job("critical", severity="critical")
        with self.connect() as connection:
            connection.execute(
                """UPDATE investigation_queue SET enqueued_at = now() - interval '6 minutes'
                   WHERE incident_id = 'aged'"""
            )
        for expected in ("aged", "critical", "warning"):
            job = self.queue.claim("worker")
            self.assertEqual(job["incident_id"], expected)
            self.assertEqual(job["incident"]["incident_id"], expected)
            self.assertTrue(self.queue.complete(expected, job["token"]))
            self.assertFalse(self.queue.complete(expected, job["token"]))
        self.assertFalse(self.queue.enqueue(*aged))
        self.assertEqual(self.queue.stats()["completed"], 3)

    def test_expiration_backoff_fencing_and_exhaustion(self):
        self.add_job("retry")
        first = self.queue.claim("first")
        with self.connect() as connection:
            connection.execute(
                "UPDATE investigation_queue SET lease_until = now() - interval '1 second'"
            )
        self.assertEqual(self.queue.stats()["expired"], 1)
        self.assertFalse(self.queue.complete("retry", first["token"]))
        self.assertIsNone(self.queue.claim("second"))
        self.make_ready()
        second = self.queue.claim("second")
        self.assertEqual(second["attempt"], 2)
        self.assertNotEqual(first["token"], second["token"])
        self.assertFalse(self.queue.fail("retry", first["token"]))
        self.assertTrue(self.queue.fail("retry", second["token"]))
        self.assertIsNone(self.queue.claim("third"))
        self.make_ready()
        third = self.queue.claim("third")
        self.assertEqual(third["attempt"], 3)
        with self.connect() as connection:
            connection.execute("UPDATE investigation_queue SET lease_until = now()")
        self.assertIsNone(self.queue.claim("fourth"))
        self.assertFalse(self.queue.complete("retry", third["token"]))
        self.assertEqual(self.queue.stats()["failed"], 1)

    def test_enqueue_requires_matching_persisted_incident_and_report(self):
        incident, report = self.store_job("first")
        _, other_report = self.store_job("second")
        self.assertFalse(self.queue.enqueue(incident, other_report))
        self.assertFalse(self.queue.enqueue(incident, {"report_id": "missing"}))
        self.assertTrue(self.queue.enqueue(incident, report))
        with self.connect() as connection:
            connection.execute("DELETE FROM rca_reports WHERE report_id = %s", (report["report_id"],))
        self.assertIsNone(self.queue.claim("worker"))

    def prepare_sli_report(self):
        pipeline = sli_fixtures.SLIRCAPipelineTests()
        pipeline.setUp()
        localized = pipeline.localize(
            sli_fixtures.failing("storefront", "orders"), sli_fixtures.ERROR_ALERT
        )
        incident_id = pipeline.incident_id
        incident = pipeline.incidents.get(incident_id)
        _, report = pipeline.analyze(localized)
        repository = PostgreSQLIncidentRepository(self.connect, investigation_outbox=True)
        repository.create_or_get_by_deduplication_key(incident)
        repository.store_evidence(incident_id, pipeline.incidents.list_evidence(incident_id))
        repository.store_context(pipeline.incidents.get_context(report["context_id"]))
        markdown = pipeline.incidents.get_report_markdown(report["report_id"])
        return repository, report, markdown

    def test_committed_report_runs_investigation_before_incident_transition(self):
        repository, report, markdown = self.prepare_sli_report()
        incident_id = report["incident_id"]
        repository.store_report(report, markdown)
        repository.store_report(report, markdown)
        self.assertEqual(repository.get(incident_id)["status"], "ANALYZING")

        def enqueue_then_disconnect(incident, report):
            self.assertTrue(self.queue.enqueue(incident, report))
            raise OSError("queue commit acknowledgement lost")

        with self.assertLogs("incident_platform.investigation_outbox", level="WARNING"):
            InvestigationOutbox(self.connect, enqueue_then_disconnect).deliver_batch()
        with self.connect() as connection:
            connection.execute("UPDATE investigation_outbox SET available_at = now()")
        InvestigationOutbox(self.connect, self.queue.enqueue).deliver_batch()
        with self.connect() as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM investigation_outbox"
            ).fetchone()[0], 0)

        assessment = report["sli_assessment"]
        service = assessment["entrypoint"]["service"]
        config = {
            "environment": assessment.get("environment") or "prod",
            "cluster_id": assessment["cluster_id"],
            "namespace": assessment["namespace"],
            "single_scope": True,
            "services": {service: {}},
        }
        investigate = partial(
            _investigate, config=config, prometheus_url="http://unused",
            connect=self.connect, model_enabled=False, probe_factory=lambda *args, **kwargs: {},
        )
        self.assertTrue(_process_one(self.queue, investigate, "worker"))
        self.assertFalse(_process_one(self.queue, investigate, "worker"))
        self.assertEqual(self.queue.stats()["completed"], 1)
        history = InvestigationHistory(self.connect).get(incident_id)
        self.assertIsNotNone(history)
        self.assertEqual(repository.get(incident_id)["status"], "ANALYZING")

    def test_failed_outbox_insert_rolls_back_report(self):
        from psycopg.errors import CheckViolation

        repository, report, markdown = self.prepare_sli_report()
        with self.connect() as connection:
            connection.execute(
                "ALTER TABLE investigation_outbox ADD CONSTRAINT reject_marker CHECK (false)"
            )
        with self.assertRaises(CheckViolation):
            repository.store_report(report, markdown)
        with self.assertRaises(KeyError):
            repository.get_report(report["report_id"])
        self.assertEqual(self.queue.stats()["queued"], 0)
        with self.connect() as connection:
            connection.execute(
                "ALTER TABLE investigation_outbox DROP CONSTRAINT reject_marker"
            )
        repository.store_report(report, markdown)
        InvestigationOutbox(self.connect, self.queue.enqueue).deliver_batch()
        self.assertEqual(self.queue.stats()["queued"], 1)

    def make_ready(self):
        with self.connect() as connection:
            connection.execute("UPDATE investigation_queue SET available_at = now()")
