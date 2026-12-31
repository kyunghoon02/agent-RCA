import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate
from incident_platform.hypothesis_gate import assess
from incident_platform.investigation_status import investigation_status, probe_summary


class SufficientEvidenceTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    primary = "db:lock_conflict"
    corroboration = "db:error_rate"
    extra = "worker:queue_depth"

    def probe(self, key, value, baseline=0):
        subject, signal = key.split(":")
        return Mock(return_value=[{
            "evidence_id": key,
            "service": "api",
            "subject": subject,
            "signal": signal,
            "source": signal,
            "at": self.now.isoformat(),
            "value": value,
            "baseline": baseline,
        }])

    def run_with(self, before=(), after=(), **options):
        probes = {
            **dict(before),
            self.primary: self.probe(self.primary, 1),
            self.corroboration: self.probe(self.corroboration, 0.2, 0.01),
            **dict(after),
            self.extra: self.probe(self.extra, 0),
        }
        return investigate(
            service="api", start=self.now, end=self.now, probes=probes,
            prior_keys=tuple(probes), **options,
        ), probes

    def test_confirmed_direct_cause_skips_an_actual_collector(self):
        assessor = Mock(wraps=assess)
        result, probes = self.run_with(assessor=assessor)
        self.assertEqual(result["stop_reason"], "sufficient_evidence")
        self.assertEqual(result["probe_keys"], [self.primary, self.corroboration])
        self.assertEqual(assessor.call_count, 2)
        probes[self.extra].assert_not_called()
        summary = probe_summary(result)
        self.assertEqual(summary["stop"], "sufficient_evidence")
        status = investigation_status(summary, result)
        self.assertEqual(status["execution"], "completed")
        self.assertEqual(status["assessment"], "anomaly_observed")
        self.assertEqual(status["reasons"], [])

    def test_unread_competing_mechanism_is_checked(self):
        rival = "cache:unavailable"
        for value, stop in ((0, "sufficient_evidence"), (1, "probes_exhausted")):
            with self.subTest(value=value):
                result, probes = self.run_with(after=((rival, self.probe(rival, value)),))
                probes[rival].assert_called_once()
                self.assertEqual(result["stop_reason"], stop)
                self.assertEqual(probes[self.extra].call_count, value)

    def test_missing_or_failed_collection_preserves_remaining_work(self):
        for unavailable in (Mock(return_value=[]), Mock(side_effect=RuntimeError)):
            with self.subTest(unavailable=unavailable):
                result, probes = self.run_with(before=(("api:error_rate", unavailable),))
                probes[self.extra].assert_called_once()
                self.assertEqual(result["stop_reason"], "probes_exhausted")

    def test_required_confirmation_gap_or_counter_evidence_keeps_probing(self):
        for field, values in (("missing_signals", ["queue_depth"]), ("counter_ids", ["opposed"])):
            with self.subTest(field=field):
                def contested(rows, **scope):
                    findings = assess(rows, **scope)
                    for finding in findings:
                        if finding["level"] == "confirmed":
                            finding[field] = values
                    return findings

                result, probes = self.run_with(assessor=contested)
                probes[self.extra].assert_called_once()
                self.assertEqual(result["stop_reason"], "probes_exhausted")

    def test_model_followup_is_preserved(self):
        independent = "cache:queue_depth"
        planner = Mock(return_value={
            "family": "contention", "subject": "db", "keys": [self.corroboration],
        })
        result, probes = self.run_with(
            before=((independent, self.probe(independent, 0)),),
            planner=planner,
        )
        self.assertEqual(result["probe_keys"][:2], [self.corroboration, independent])
        probes[independent].assert_called_once()

    def test_unresolved_model_disagreement_prevents_early_stop(self):
        result, probes = self.run_with(planner=Mock(return_value={
            "family": "saturation", "subject": "db", "keys": [self.primary],
        }))
        probes[self.extra].assert_called_once()
        self.assertEqual(result["stop_reason"], "probes_exhausted")
        self.assertEqual(result["model_crosscheck"]["decision"], "hold")

    def test_probe_and_cost_limits_keep_their_stop_reasons(self):
        for options, stop in (
            ({"max_probes": 2}, "probe_budget"),
            ({"priority_config": {
                "enabled": True, "max_total_cost": 2, "max_exploration_probes": 0,
            }}, "cost_budget"),
        ):
            with self.subTest(stop=stop):
                result, probes = self.run_with(**options)
                self.assertEqual(result["stop_reason"], stop)
                probes[self.extra].assert_not_called()
