"""Exercise two distinct SLI Incidents through one worker without network calls."""

from dataclasses import replace
from datetime import timedelta
from time import perf_counter
import unittest
from unittest.mock import patch

import test_sli_rca_pipeline as fixture
from incident_platform.sli_duplicate import (
    DuplicateCandidate,
    SLIDuplicateGuard,
    leading_service_changes,
)


class CountingRunner(fixture.AssociationClaimingRunner):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def run(self, invocation):
        self.calls += 1
        return super().run(invocation)


class FailFirstRunner(CountingRunner):
    def run(self, invocation):
        if self.calls == 0:
            self.calls += 1
            raise RuntimeError("fixture model unavailable")
        return super().run(invocation)


class DuplicateAnalysisTests(unittest.TestCase):
    def run_pair(self, *, separate=False, changed_signal=False, runner=None, **service_options):
        pipeline = fixture.SLIRCAPipelineTests()
        pipeline.reset()
        telemetry = fixture.failing("storefront", "orders")
        for service in ("storefront", "orders", "payments"):
            telemetry[(service, "latency")] = fixture.step(100.0, 3000.0)
        second_telemetry = telemetry
        if separate:
            second_telemetry = fixture.healthy_telemetry()
            for service in ("storefront", "orders", "inventory"):
                second_telemetry[(service, "latency")] = fixture.step(100.0, 3000.0)
        if changed_signal:
            second_telemetry = {
                **telemetry,
                ("payments", "latency"): fixture.step(100.0, 4000.0),
            }
        work = fixture.InMemoryIncidentAnalysisWorkRepository(pipeline.incidents)
        runner = runner or CountingRunner()
        now = fixture.NOW + timedelta(seconds=1)
        worker = fixture.agent_runtime.AgentWorker(
            fixture.agent_config(min_claim_interval_seconds=1),
            work,
            fixture.SLIAwareRCAService(
                pipeline.incidents,
                fixture.BoundedKnowledgeRetriever(
                    fixture.StaticKnowledgeRepository(), utc_now=lambda: fixture.NOW
                ),
                runner,
                **service_options,
            ),
            clock=lambda: now,
        )
        results = []
        reports = []
        started = perf_counter()
        for samples, alert in (
            (telemetry, fixture.ERROR_ALERT),
            (second_telemetry, fixture.LATENCY_ALERT),
        ):
            localized = pipeline.localize(samples, alert)
            work.enqueue(
                pipeline.incident_id,
                context_id=localized["context_id"],
                available_at=fixture.NOW,
            )
            result = worker.process_one()
            self.assertEqual(result["status"], "PROCESSED", result)
            results.append(result)
            report = pipeline.incidents.get_report(result["report_id"])
            context = pipeline.incidents.get_context(localized["context_id"])
            self.assertEqual(report["context_id"], context["context_id"])
            self.assertLessEqual(
                fixture.report_evidence_ids(report), set(context["evidence_ids"])
            )
            reports.append(report)
            now += timedelta(seconds=2)
        self.assertEqual(len({report["incident_id"] for report in reports}), 2)
        print(
            f"fixture {self._testMethodName} model_calls={runner.calls} "
            f"reports={len(reports)} elapsed_seconds={perf_counter() - started:.3f} "
            f"analysis_ms={[round(item['analysis_elapsed_ms'], 1) for item in results]} "
            f"attempt_ms={[round(item['attempt_elapsed_ms'], 1) for item in results]}"
        )
        return runner.calls, results, reports

    def test_default_baseline(self):
        calls, results, reports = self.run_pair()
        self.assertEqual(calls, 2)
        self.assertEqual([item["analysis_mode"] for item in results], ["agent"] * 2)
        self.assertEqual(
            [report["sli_assessment"]["leading_services"] for report in reports],
            [["payments"], ["payments"]],
        )

    def test_opt_in_skips_only_second_model(self):
        calls, results, reports = self.run_pair(skip_related_sli_model=True)
        self.assertEqual(calls, 1)
        self.assertEqual(
            [item["analysis_mode"] for item in results], ["agent", "deterministic"]
        )
        self.assertIn(reports[0]["incident_id"], " ".join(reports[1]["limitations"]))
        self.assertEqual(results[1]["related_model_incident_id"], reports[0]["incident_id"])
        self.assertEqual(results[1]["llm_calls"], 0)
        self.assertIsNone(reports[1]["root_cause"])
        metrics = fixture.agent_runtime.AgentWorkerMetrics()
        for result in results:
            metrics.observe(result, observed_at=fixture.NOW)
        rendered = metrics.render({}).decode()
        self.assertIn("agent_rca_worker_related_sli_model_skips_total 1", rendered)
        for phase in ("queue_claim", "incident_update_to_claim", "analysis", "work_completion", "attempt"):
            self.assertIn(f'phase_duration_seconds_count{{phase="{phase}"}} 2', rendered)

    def test_same_time_separate_dependency_keeps_both_model_runs(self):
        calls, _, reports = self.run_pair(separate=True, skip_related_sli_model=True)
        self.assertEqual(calls, 2)
        self.assertEqual(
            [report["sli_assessment"]["leading_services"] for report in reports],
            [["payments"], ["inventory"]],
        )

    def test_same_hop_and_onset_with_different_signal_keeps_both_models(self):
        calls, _, reports = self.run_pair(
            changed_signal=True, skip_related_sli_model=True
        )
        self.assertEqual(calls, 2)
        self.assertEqual(
            [report["sli_assessment"]["leading_services"] for report in reports],
            [["payments"], ["payments"]],
        )

    def test_failed_first_model_cannot_anchor_a_skip(self):
        calls, results, _ = self.run_pair(
            runner=FailFirstRunner(), skip_related_sli_model=True
        )
        self.assertEqual(calls, 2)
        self.assertEqual(
            [item["analysis_mode"] for item in results], ["deterministic", "agent"]
        )
        self.assertNotIn("model_skip_reason", results[0])

    def test_guard_consumes_one_anchor_and_rejects_stale_or_ambiguous_matches(self):
        anchor = DuplicateCandidate(
            "first", "failure_rate", fixture.NOW, fixture.NOW + timedelta(seconds=60),
            "signature", frozenset({"latency"}),
        )
        alert = replace(anchor, incident_id="second", kind="latency")
        guard = SLIDuplicateGuard()
        with patch("incident_platform.sli_duplicate.monotonic", return_value=1) as clock:
            guard.remember(anchor)
            self.assertEqual(guard.take_match(alert), "first")
            self.assertIsNone(guard.take_match(alert))
            guard.remember(anchor)
            clock.return_value = 301
            self.assertIsNone(guard.take_match(alert))
            guard.remember(anchor)
            guard.remember(replace(anchor, incident_id="third"))
            self.assertIsNone(guard.take_match(alert))
            self.assertIsNone(guard.take_match(alert))

    def test_guard_compares_only_equivalent_leading_service_changes(self):
        change = {
            "service": "payments",
            "source": "prometheus",
            "change_id": "request-timeout",
            "unit": "milliseconds",
            "onset_at": fixture.format_time(fixture.NOW),
            "baseline_value": 0,
            "incident_value": 472.8,
            "evidence_id": "first-evidence",
        }

        def changes(*items):
            return leading_service_changes(items, "payments")

        anchor = DuplicateCandidate(
            "first", "failure_rate", fixture.NOW, fixture.NOW + timedelta(seconds=60),
            "signature", frozenset({"latency"}), changes(change),
        )
        alert = replace(anchor, incident_id="second", kind="latency")
        equivalent = {**change, "incident_value": 472, "evidence_id": "second-evidence"}
        self.assertTrue(anchor.matches(replace(alert, changes=changes(equivalent))))
        for update in (
            {"incident_value": 460},
            {"baseline_value": 0.001},
            {"baseline_value": 473},
            {"onset_at": fixture.format_time(fixture.NOW + timedelta(seconds=1))},
            {"unit": "seconds"},
            {"source": "loki"},
            {"change_id": "other-timeout"},
        ):
            with self.subTest(update=update):
                other = changes({**change, **update})
                self.assertFalse(anchor.matches(replace(alert, changes=other)))
        self.assertFalse(anchor.matches(replace(alert, changes=())))
        added = changes(change, {**change, "change_id": "another"})
        self.assertFalse(anchor.matches(replace(alert, changes=added)))
        self.assertIsNone(changes(change, {**change, "service": "orders"}))
