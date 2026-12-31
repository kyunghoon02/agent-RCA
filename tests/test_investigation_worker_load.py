"""Exercise the PostgreSQL queue and worker with delayed synthetic investigations."""

import json
import os
import unittest
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from threading import Barrier, Lock
from time import perf_counter, sleep
from uuid import uuid4

from incident_platform.investigation_queue import InvestigationQueue
from incident_platform.postgresql import apply_migrations
from tools.run_investigation_worker import _process_one


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class InvestigationWorkerLoadTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"investigation_worker_load_{uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(
            admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
        )
        self.connect = lambda: psycopg.connect(
            dsn, options=f"-c search_path={schema},public -c statement_timeout=20000"
        )
        apply_migrations(self.connect)
        self.queue = InvestigationQueue(self.connect)

    def seed_jobs(self, services, jobs_per_service):
        from psycopg.types.json import Jsonb

        jobs = []
        with self.connect() as connection:
            connection.execute(
                "CREATE TABLE synthetic_results (incident_id text PRIMARY KEY, report_id text NOT NULL)"
            )
            for service in services:
                for index in range(jobs_per_service):
                    incident_id = f"{service}-{index}"
                    report_id = f"report-{incident_id}"
                    incident = {"incident_id": incident_id, "severity": "warning"}
                    report = {
                        "report_id": report_id,
                        "sli_assessment": {"entrypoint": {"service": service}},
                    }
                    connection.execute(
                        "INSERT INTO incidents VALUES (%s, %s, 'REPORTED', now(), now(), now(), %s)",
                        (incident_id, incident_id, Jsonb(incident)),
                    )
                    connection.execute(
                        "INSERT INTO context_packages VALUES (%s, %s, now(), '{}'::jsonb)",
                        (incident_id, incident_id),
                    )
                    connection.execute(
                        "INSERT INTO rca_reports VALUES (%s, %s, %s, 'REPORTED', now(), %s, 'report')",
                        (report_id, incident_id, incident_id, Jsonb(report)),
                    )
                    jobs.append((incident, report))
        return jobs

    def run_workers(self, action):
        start = Barrier(8, timeout=30)

        def run(index):
            start.wait()
            return action(f"worker-{index}")

        with ThreadPoolExecutor(max_workers=8) as executor:
            return list(executor.map(run, range(8)))

    def release_retries(self, expected_count):
        # Accelerate the two real backoff windows for the test. Ensure the
        # queue scheduled a future retry before making it eligible.
        with self.connect() as connection:
            deferred = connection.execute(
                """SELECT count(*) FROM investigation_queue
                   WHERE status = 'queued' AND available_at > statement_timestamp()"""
            ).fetchone()[0]
            self.assertEqual(deferred, expected_count)
            connection.execute(
                "UPDATE investigation_queue SET available_at = now() WHERE status = 'queued'"
            )

    def test_concurrent_workers_drain_jobs_and_retries(self):
        services = ("billing", "catalog", "checkout", "identity", "search", "shipping")
        jobs = self.seed_jobs(services, jobs_per_service=6)
        retry_once = "billing-0"
        always_fails = "checkout-0"
        delay_seconds = 0.05
        attempts = Counter()
        active_by_service = Counter()
        service_peaks = Counter()
        attempt_ms = defaultdict(list)
        failed_attempts = Counter()
        first_four = Barrier(4, timeout=30)
        lock = Lock()
        overall_peak = 0

        def investigate(incident, report):
            nonlocal overall_peak
            incident_id = incident["incident_id"]
            service = report["sli_assessment"]["entrypoint"]["service"]
            started = perf_counter()
            with lock:
                attempts[incident_id] += 1
                attempt = attempts[incident_id]
                active_by_service[service] += 1
                active = sum(active_by_service.values())
                overall_peak = max(overall_peak, active)
                service_peaks[service] = max(service_peaks[service], active_by_service[service])
                hold_for_overlap = attempts.total() <= 4
            try:
                if hold_for_overlap:
                    first_four.wait()
                sleep(delay_seconds)
                if incident_id == always_fails or (incident_id == retry_once and attempt == 1):
                    with lock:
                        failed_attempts[service] += 1
                    raise RuntimeError("synthetic investigation failure")
                # The callback represents the result sink. A repeated successful
                # execution fails on the primary key instead of hiding a duplicate.
                with self.connect() as connection:
                    connection.execute(
                        "INSERT INTO synthetic_results VALUES (%s, %s)",
                        (incident_id, report["report_id"]),
                    )
            finally:
                with lock:
                    active_by_service[service] -= 1
                    attempt_ms[service].append((perf_counter() - started) * 1000)

        def drain(worker_id):
            processed = 0
            while _process_one(self.queue, investigate, worker_id):
                processed += 1
            return processed

        self.assertEqual(sum(self.run_workers(lambda _: self.queue.enqueue(*jobs[0]))), 1)
        for job in jobs[1:]:
            self.assertTrue(self.queue.enqueue(*job))

        started = perf_counter()
        self.assertEqual(sum(self.run_workers(drain)), 36)
        self.assertEqual(self.queue.stats(), dict(queued=2, running=0, completed=34, failed=0, expired=0))
        self.release_retries(expected_count=2)
        self.assertEqual(sum(self.run_workers(drain)), 2)
        self.assertEqual(self.queue.stats(), dict(queued=1, running=0, completed=35, failed=0, expired=0))
        self.release_retries(expected_count=1)
        self.assertEqual(sum(self.run_workers(drain)), 1)
        drain_ms = (perf_counter() - started) * 1000

        self.assertEqual(self.queue.stats(), dict(queued=0, running=0, completed=35, failed=1, expired=0))
        for job in jobs:
            self.assertFalse(self.queue.enqueue(*job))
        self.assertEqual(sum(self.run_workers(drain)), 0)

        expected_results = {}
        for incident, report in jobs:
            incident_id = incident["incident_id"]
            expected_attempts = {retry_once: 2, always_fails: 3}.get(incident_id, 1)
            self.assertEqual(attempts[incident_id], expected_attempts, incident_id)
            if incident_id != always_fails:
                expected_results[incident_id] = report["report_id"]
        with self.connect() as connection:
            result_rows = connection.execute("SELECT incident_id, report_id FROM synthetic_results").fetchall()
            terminal_rows = connection.execute(
                "SELECT service_scope[4], status, count(*) FROM investigation_queue GROUP BY 1, 2"
            ).fetchall()
        self.assertEqual(dict(result_rows), expected_results)
        self.assertEqual(overall_peak, 4)
        self.assertEqual(service_peaks, dict.fromkeys(services, 1))

        terminal = {(service, status): count for service, status, count in terminal_rows}
        service_metrics = {}
        for service in services:
            completed = terminal.get((service, "completed"), 0)
            failed = terminal.get((service, "failed"), 0)
            self.assertEqual(failed, int(service == "checkout"), service)
            self.assertEqual(completed, 6 - failed, service)
            service_metrics[service] = {
                "peak_active": service_peaks[service],
                "completed": completed,
                "failed": failed,
                "failed_attempts": failed_attempts[service],
                "median_callback_ms": round(median(attempt_ms[service]), 2),
                "max_callback_ms": round(max(attempt_ms[service]), 2),
            }
        timings = [duration for durations in attempt_ms.values() for duration in durations]
        print(json.dumps({
            "scenario": "synthetic delay, retry backoff accelerated",
            "workers": 8,
            "jobs": len(jobs),
            "attempts": attempts.total(),
            "injected_delay_ms": delay_seconds * 1000,
            "drain_ms": round(drain_ms, 2),
            "median_callback_ms": round(median(timings), 2),
            "max_callback_ms": round(max(timings), 2),
            "peak_active": overall_peak,
            "completed": 35,
            "failed": 1,
            "failed_attempts": sum(failed_attempts.values()),
            "services": service_metrics,
        }, sort_keys=True))
