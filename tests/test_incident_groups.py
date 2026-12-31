"""Exercise durable SLI grouping with distinct workers and PostgreSQL sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from threading import Event
from time import monotonic, sleep
import unittest
from uuid import uuid4

import test_sli_rca_pipeline as fixture
from test_sli_duplicate_analysis import CountingRunner, FailFirstRunner

from incident_platform.incident_groups import PostgreSQLIncidentGroups
from incident_platform.postgresql import (
    PostgreSQLIncidentAnalysisWorkRepository,
    PostgreSQLIncidentLocalizationWorkRepository,
    PostgreSQLIncidentRepository,
    PostgreSQLIncidentWorkRepository,
    apply_migrations,
)


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "POSTGRES_TEST_DSN is required")
class IncidentGroupsPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = "groups_" + uuid4().hex
        with psycopg.connect(dsn) as connection:
            connection.execute(f"CREATE SCHEMA {schema}")

        def cleanup():
            with psycopg.connect(dsn) as connection:
                connection.execute(f"DROP SCHEMA {schema} CASCADE")

        self.addCleanup(cleanup)

        def connect():
            return psycopg.connect(
                dsn, options=f"-c search_path={schema} -c statement_timeout=10000",
                application_name=schema,
            )

        self.connect = connect
        apply_migrations(connect)
        self.pipeline = fixture.SLIRCAPipelineTests()
        self.pipeline.reset()
        self.pipeline.incidents = PostgreSQLIncidentRepository(connect)
        self.pipeline.collection_work = PostgreSQLIncidentWorkRepository(connect)
        self.pipeline.localization_work = PostgreSQLIncidentLocalizationWorkRepository(connect)
        self.telemetry = fixture.failing("storefront", "orders")
        for service in ("storefront", "orders", "payments"):
            self.telemetry[(service, "latency")] = fixture.step(100.0, 3000.0)

    def worker(self, runner, *, enabled=True, group_connect=None):
        service = fixture.SLIAwareRCAService(
            PostgreSQLIncidentRepository(self.connect),
            fixture.BoundedKnowledgeRetriever(
                fixture.StaticKnowledgeRepository(), utc_now=lambda: fixture.NOW
            ),
            runner,
            skip_related_sli_model=enabled,
            incident_groups=PostgreSQLIncidentGroups(group_connect or self.connect),
        )
        return fixture.agent_runtime.AgentWorker(
            fixture.agent_config(),
            PostgreSQLIncidentAnalysisWorkRepository(self.connect),
            service,
            clock=lambda: fixture.NOW + timedelta(seconds=1),
        )

    def localize(self, alert, **labels):
        incident = fixture.AlertmanagerIngestionService(self.pipeline.incidents).ingest(
            fixture.alert_payload(alert, **labels), received_at=fixture.NOW
        )[0].incident
        worker = self.pipeline.build_worker(self.telemetry, now=fixture.NOW, oom_service=None)
        collected = worker.process_one()
        self.assertEqual(collected["status"], "PROCESSED", collected)
        localized = worker.process_one()
        self.assertEqual(localized["status"], "PROCESSED", localized)
        self.last_context_id = localized["context_id"]
        return incident["incident_id"]

    def check_pair(self, anchor, complement, second):
        groups = PostgreSQLIncidentGroups(self.connect)
        pairs = groups.list(incident_id=complement)
        self.assertEqual(pairs, groups.list(incident_id=anchor))
        self.assertEqual(len(pairs), 1)
        self.assertEqual(
            [(m["incident_id"], m["role"]) for m in pairs[0]["members"]],
            [(anchor, "anchor"), (complement, "complement")],
        )
        self.assertEqual(second["related_model_incident_id"], anchor)
        repo = self.pipeline.incidents
        report = repo.get_report(second["report_id"])
        context = repo.get_context(report["context_id"])
        self.assertEqual(report["incident_id"], complement)
        self.assertIsNone(report["root_cause"])
        self.assertLessEqual(fixture.report_evidence_ids(report), set(context["evidence_ids"]))

    def test_restarted_worker_uses_persisted_anchor(self):
        anchor = self.localize(fixture.ERROR_ALERT)
        first_runner = CountingRunner()
        first = self.worker(first_runner).process_one()
        self.assertEqual(first["status"], "PROCESSED", first)
        complement = self.localize(fixture.LATENCY_ALERT)
        second_runner = CountingRunner()
        second = self.worker(second_runner).process_one()
        self.assertEqual(second["status"], "PROCESSED", second)
        self.check_pair(anchor, complement, second)
        self.assertEqual((first_runner.calls, second_runner.calls), (1, 0))

    def test_concurrent_workers_serialize_same_signature(self):
        anchor = self.localize(fixture.ERROR_ALERT)
        complement = self.localize(fixture.LATENCY_ALERT)
        entered_model = Event()
        release_model = Event()

        class PausedRunner(CountingRunner):
            def run(self, invocation):
                entered_model.set()
                if not release_model.wait(8):
                    raise RuntimeError("timed out waiting for concurrent worker")
                return super().run(invocation)

        first_runner = PausedRunner()
        second_runner = CountingRunner()
        first_worker = self.worker(first_runner)
        second_worker = self.worker(second_runner)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(first_worker.process_one)
            try:
                self.assertTrue(entered_model.wait(5))
                second = pool.submit(second_worker.process_one)
                deadline = monotonic() + 5
                with self.connect() as connection:
                    connection.autocommit = True
                    while monotonic() < deadline:
                        waiting = connection.execute(
                            "SELECT 1 FROM pg_stat_activity "
                            "WHERE application_name = current_setting('application_name') "
                            "AND wait_event = 'advisory'"
                        ).fetchone()
                        if waiting:
                            break
                        sleep(0.05)
                    else:
                        self.fail("second worker did not wait for the group lock")
            finally:
                release_model.set()
            first_result = first.result(timeout=10)
            second_result = second.result(timeout=10)
        self.assertEqual(first_result["status"], "PROCESSED", first_result)
        self.assertEqual(second_result["status"], "PROCESSED", second_result)
        # Equal queue timestamps are ordered by incident ID.
        if first_result["incident_id"] != anchor:
            anchor, complement = complement, anchor
        self.check_pair(anchor, complement, second_result)
        self.assertEqual((first_runner.calls, second_runner.calls), (1, 0))

    def test_failed_model_cannot_seed_a_group(self):
        anchor = self.localize(fixture.ERROR_ALERT)
        runner = FailFirstRunner()
        first = self.worker(runner).process_one()
        self.assertEqual(first["analysis_mode"], "deterministic", first)
        self.assertEqual(PostgreSQLIncidentGroups(self.connect).list(incident_id=anchor), [])
        self.localize(fixture.LATENCY_ALERT)
        second = self.worker(runner).process_one()
        self.assertEqual(second["analysis_mode"], "agent", second)
        self.assertEqual(runner.calls, 2)

    def test_abandoned_reservation_releases_lock_and_retry_runs_model(self):
        anchor = self.localize(fixture.ERROR_ALERT)
        self.worker(CountingRunner()).process_one()
        complement = self.localize(fixture.LATENCY_ALERT)
        context_id = self.last_context_id
        runner = CountingRunner()
        worker = self.worker(runner)
        candidate = worker._agent._duplicate_candidate(complement, context_id, None)
        self.assertIsNotNone(candidate)
        groups = PostgreSQLIncidentGroups(self.connect)
        with groups.session(candidate) as session:
            self.assertEqual(session.match().anchor_incident_id, anchor)
        second = worker.process_one()
        self.assertEqual(second["analysis_mode"], "agent", second)
        self.assertEqual(runner.calls, 1)
        group, = groups.list(incident_id=complement)
        self.assertEqual(group["reserved_for"], complement)
        self.assertEqual(len(group["members"]), 1)

    def test_flag_off_keeps_both_model_runs(self):
        runner = CountingRunner()
        for alert in (fixture.ERROR_ALERT, fixture.LATENCY_ALERT):
            self.localize(alert)
            result = self.worker(runner, enabled=False).process_one()
            self.assertEqual(result["analysis_mode"], "agent", result)
        self.assertEqual(runner.calls, 2)
        self.assertEqual(PostgreSQLIncidentGroups(self.connect).list(), [])

    def test_group_connection_failure_keeps_local_report(self):
        def unavailable():
            raise ConnectionError("group session unavailable")

        runner = CountingRunner()
        self.localize(fixture.ERROR_ALERT)
        with self.assertLogs("incident_platform.sli_reporting", level="WARNING"):
            result = self.worker(runner, group_connect=unavailable).process_one()
        self.assertEqual(result["status"], "PROCESSED", result)
        self.assertEqual(result["analysis_mode"], "agent", result)
        self.assertEqual(runner.calls, 1)
        self.assertEqual(PostgreSQLIncidentGroups(self.connect).list(), [])

    def test_same_scope_and_hop_with_different_signal_keeps_both_runs(self):
        runner = CountingRunner()
        anchor = self.localize(fixture.ERROR_ALERT)
        first = self.worker(runner).process_one()
        self.assertEqual(first["analysis_mode"], "agent", first)
        self.telemetry[("payments", "latency")] = fixture.step(100.0, 4000.0)
        complement = self.localize(fixture.LATENCY_ALERT)
        second = self.worker(runner).process_one()
        self.assertEqual(second["analysis_mode"], "agent", second)
        self.assertEqual(runner.calls, 2)
        groups = PostgreSQLIncidentGroups(self.connect)
        self.assertNotEqual(groups.list(incident_id=anchor), groups.list(incident_id=complement))
