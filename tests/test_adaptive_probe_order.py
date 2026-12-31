import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate


class AdaptiveProbeOrderTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def row(self, key, value, baseline):
        subject, signal = key.split(":")
        return {
            "evidence_id": key,
            "service": "api",
            "subject": subject,
            "signal": signal,
            "source": "collector",
            "at": self.now.isoformat(),
            "value": value,
            "baseline": baseline,
            "metadata": {"labels": ["original"]},
        }

    def run_probes(self, rows, *, max_probes=3, **options):
        return investigate(
            service="api", start=self.now, end=self.now,
            probes={key: Mock(return_value=[row]) for key, row in rows.items()},
            prior_keys=list(rows), max_probes=max_probes, **options,
        )

    def test_refresh_uses_collected_snapshot_once_and_orders_followup_checks(self):
        stable = self.row("api:request_rate", 100, 100)
        symptom = self.row("api:latency_ms", 75, 10)
        rows = {
            stable["evidence_id"]: stable,
            symptom["evidence_id"]: symptom,
            "pod:unavailable": self.row("pod:unavailable", 0, 0),
            "database:lock_conflict": self.row("database:lock_conflict", 1, 0),
            "api:trace_timeout_count": self.row("api:trace_timeout_count", 18, 0),
        }

        def suggest(observations):
            self.assertEqual(observations, [stable, symptom])
            observations[0]["metadata"]["labels"].append("mutated")
            return [
                "database:lock_conflict", "missing:signal", "database:lock_conflict",
                "api:latency_ms", "api:trace_timeout_count", None,
            ]

        refresh = Mock(side_effect=suggest)
        result = self.run_probes(rows, max_probes=4, evidence_refresh=refresh)
        refresh.assert_called_once()
        expected = ["database:lock_conflict", "api:trace_timeout_count"]
        self.assertEqual(result["probe_keys"], ["api:request_rate", "api:latency_ms", *expected])
        self.assertEqual(result["evidence_refresh"], {
            "status": "matched", "suggested_keys": expected, "used_keys": expected,
        })
        self.assertEqual(result["steps"][-1]["decision_reason"], "evidence_refresh")
        self.assertEqual(result["observations"][0]["metadata"]["labels"], ["original"])
        self.assertFalse(any(finding["level"] == "confirmed" for finding in result["findings"]))

    def test_refresh_waits_for_valid_deviation_and_another_affordable_probe(self):
        rows = {
            "api:error_rate": self.row("api:error_rate", 2, 0),
            "api:latency_ms": self.row("api:latency_ms", 10, 10),
            "database:lock_conflict": self.row("database:lock_conflict", 1, 0),
        }
        refresh = Mock()
        result = self.run_probes(rows, evidence_refresh=refresh)
        refresh.assert_not_called()
        self.assertEqual(result["evidence_refresh"]["status"], "not_called")

    def test_empty_and_failed_refresh_use_existing_fallback(self):
        rows = {
            "api:latency_ms": self.row("api:latency_ms", 75, 10),
            "api:error_rate": self.row("api:error_rate", 0.12, 0),
            "database:lock_conflict": self.row("database:lock_conflict", 1, 0),
        }
        legacy = self.run_probes(rows)
        for refresh, status in (
            (Mock(return_value=[]), "no_match"),
            (Mock(side_effect=RuntimeError("refresh failed")), "error"),
        ):
            with self.subTest(status=status):
                result = self.run_probes(rows, evidence_refresh=refresh)
                refresh.assert_called_once()
                self.assertEqual(result.pop("evidence_refresh"), {
                    "status": status, "suggested_keys": [], "used_keys": [],
                })
                self.assertEqual(result, legacy)

    def test_budget_excludes_unaffordable_suggestions(self):
        rows = {
            "api:trace_timeout_count": self.row("api:trace_timeout_count", 18, 0),
            "api:log_error_count": self.row("api:log_error_count", 12, 0),
            "database:lock_conflict": self.row("database:lock_conflict", 1, 0),
        }
        refresh = Mock(return_value=["database:lock_conflict", "api:log_error_count"])
        result = self.run_probes(
            rows, evidence_refresh=refresh, memory_keys=["api:trace_timeout_count"],
            priority_config={"max_total_cost": 2, "costs": {"database:lock_conflict": 5}},
        )
        refresh.assert_called_once()
        self.assertEqual(result["evidence_refresh"]["suggested_keys"], ["api:log_error_count"])
        self.assertEqual(result["stop_reason"], "cost_budget")

    def test_model_crosscheck_keeps_precedence_over_refresh(self):
        rows = {
            "api:latency_ms": self.row("api:latency_ms", 75, 10),
            "api:duration_ms": self.row("api:duration_ms", 75, 10),
            "database:lock_conflict": self.row("database:lock_conflict", 1, 0),
        }
        planner = Mock(return_value={
            "family": "performance", "subject": "api", "keys": ["api:latency_ms"],
        })
        result = self.run_probes(
            rows, max_probes=2, planner=planner,
            evidence_refresh=Mock(return_value=["api:duration_ms"]),
        )
        self.assertEqual(result["probe_keys"], ["api:latency_ms", "database:lock_conflict"])
        self.assertEqual(result["evidence_refresh"]["suggested_keys"], ["api:duration_ms"])
        self.assertEqual(result["evidence_refresh"]["used_keys"], [])
