import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate
from incident_platform.probe_priority import ProbePriority


class DiscriminatingProbeOrderTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def probe(self, key, value, baseline):
        subject, _, signal = key.partition(":")
        return Mock(return_value=[{
            "evidence_id": key, "service": "checkout", "subject": subject,
            "signal": signal, "source": signal, "at": self.now.isoformat(),
            "value": value, "baseline": baseline,
        }])

    def test_engine_prefers_saturation_marker_to_shared_wait_signal(self):
        utilization = "worker:utilization"
        wait = "worker:wait_ms"
        throttle = "worker:cpu_throttle"
        outside = "outside:lock_conflict"
        probes = {
            utilization: self.probe(utilization, 0.99, 0.2),
            wait: self.probe(wait, 30, 10),
            throttle: Mock(return_value=[]),
        }
        for budget, expected in ((3, throttle), (2, wait)):
            with self.subTest(budget=budget):
                result = investigate(
                    service="checkout", start=self.now, end=self.now,
                    probes=probes, prior_keys=(outside, utilization, wait), max_probes=2,
                    priority_config={
                        "enabled": True, "max_total_cost": budget,
                        "costs": {utilization: 0.5, throttle: 2},
                        "max_exploration_probes": 0,
                    },
                )
                self.assertEqual([step["key"] for step in result["steps"]], [utilization, expected])
                if expected == throttle:
                    self.assertEqual(result["steps"][1]["outcome"], "missing")
                    rationale = result["steps"][1]["discrimination"]
                    self.assertEqual(rationale["target_family"], "saturation")
                    self.assertEqual(rationale["reference_family"], "exhaustion")
                    saturation = next(f for f in result["findings"]
                                      if f["family"] == "saturation")
                    self.assertEqual(saturation["level"], "suspected")
                    self.assertEqual(saturation["counter_ids"], [])
        probes[throttle].assert_called_once()
        probes[wait].assert_called_once()

    def test_rank_prefers_new_groups_after_observed_alternative(self):
        duration = "app:duration_ms"
        latency = "app:latency_ms"
        rivals = ["db:lock_conflict", "queue:lock_conflict"]
        keys = [duration, *rivals]
        ranker = ProbePriority([latency, *keys], (), {"costs": {duration: 0.01}})
        self.assertEqual(list(ranker.rank(keys, {}))[0], duration)
        self.assertEqual(list(ranker.rank(keys, {latency: "rise"})), [*rivals, duration])
        self.assertEqual(list(ranker.rank(keys, {latency: "stable"}))[0], duration)
