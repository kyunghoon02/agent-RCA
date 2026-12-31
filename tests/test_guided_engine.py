import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate


class GuidedEngineTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def row(self, key, value, baseline=0, **overrides):
        subject, signal = key.split(":")
        return {
            "evidence_id": key, "service": "checkout", "subject": subject,
            "signal": signal, "source": signal, "at": self.now.isoformat(),
            "value": value, "baseline": baseline, **overrides,
        }

    def run_probes(self, rows, **options):
        probes = {key: Mock(return_value=batch) for key, batch in rows.items()}
        return investigate(service="checkout", start=self.now, end=self.now,
                           probes=probes, **options)

    def test_reviewed_order_breaks_ties_and_filters_catalog_keys(self):
        first, second = "a:utilization", "b:utilization"
        rows = {first: [], second: []}
        result = self.run_probes(
            rows, memory_keys=["hidden:token", second, second, first], max_probes=1,
        )
        self.assertEqual(result["memory_guidance"], {
            "status": "matched", "suggested_keys": [second, first], "used_keys": [second],
            "countercheck_keys": [], "missing_keys": [second],
        })
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["observations"], [])
        self.assertNotIn("memory_guidance", self.run_probes(rows))
        self.assertEqual(self.run_probes(rows, memory_keys=["hidden:token"])["memory_guidance"][
            "status"], "no_match")

    def test_memory_cannot_outweigh_information_gain_or_cost(self):
        cheap, costly, opaque = "a:utilization", "b:utilization", "a:opaque"
        result = self.run_probes(
            {cheap: [], costly: [], opaque: []}, memory_keys=[opaque, costly], max_probes=1,
            priority_config={"costs": {costly: 2}},
        )
        self.assertEqual(result["steps"][0]["key"], cheap)
        self.assertEqual(result["memory_guidance"]["used_keys"], [])

    def test_unmodeled_catalog_read_does_not_establish_a_hypothesis(self):
        opaque = "db:opaque"
        row = self.row(opaque, 50)
        result = self.run_probes({opaque: [row]}, memory_keys=[opaque])
        self.assertEqual(result["observations"], [row])
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["memory_guidance"]["missing_keys"], [])

    def test_current_pool_lock_and_dependency_checks_distinguish_mechanisms(self):
        pool, lock, dependency, delay = (
            "pool:utilization", "db:lock_conflict", "upstream:timeout_rate", "upstream:latency_ms",
        )
        for lock_rows, expected in (([], "unknown"), ([self.row(lock, 0)], "rejected")):
            with self.subTest(expected=expected):
                result = self.run_probes({
                    pool: [self.row(pool, 1)], lock: lock_rows,
                    dependency: [self.row(dependency, 0.2)], delay: [self.row(delay, 300, 20)],
                }, memory_keys=[pool], max_probes=4, priority_config={"costs": {pool: 0.1}})
                self.assertEqual([step["key"] for step in result["steps"]], [
                    pool, lock, dependency, delay,
                ])
                levels = {(finding["subject"], finding["family"]): finding["level"]
                          for finding in result["findings"]}
                self.assertEqual(levels["pool", "exhaustion"], "suspected")
                self.assertEqual(levels.get(("db", "contention"), "unknown"), expected)
                self.assertEqual(levels["upstream", "dependency"], "likely")
                self.assertEqual(result["memory_guidance"]["countercheck_keys"], [lock, dependency])

    def test_reserved_check_survives_missing_result_and_cost_limit(self):
        pool, sibling, other = "pool:utilization", "pool:queue_depth", "z:opaque"
        result = self.run_probes(
            {pool: [], sibling: [], other: []},
            memory_keys=[pool, sibling], max_probes=3,
            priority_config={"costs": {pool: 0.1}, "max_total_cost": 1.1},
        )
        self.assertEqual([step["key"] for step in result["steps"]], [pool, other])
        self.assertEqual(result["stop_reason"], "cost_budget")
        self.assertEqual(result["memory_guidance"]["countercheck_keys"], [other])
        self.assertEqual(result["memory_guidance"]["missing_keys"], [pool, other])

    def test_model_plan_and_scoped_validation_keep_precedence(self):
        pool, foreign = "pool:utilization", "z:lock_conflict"
        planner = Mock(return_value={"family": "exhaustion", "subject": "pool", "keys": [pool]})
        for invalid in (
            self.row(foreign, 1, service="other"),
            self.row(foreign, 1, at=(self.now + timedelta(seconds=1)).isoformat()),
        ):
            with self.subTest(invalid=invalid):
                row = self.row(pool, 1)
                result = self.run_probes({pool: [row, row], foreign: [invalid]},
                                         memory_keys=[foreign], max_probes=2, planner=planner)
                self.assertEqual(result["steps"][0]["method"], "model")
                self.assertEqual(result["observations"], [row])
                self.assertEqual(result["memory_guidance"]["countercheck_keys"], [foreign])
                self.assertEqual(result["memory_guidance"]["missing_keys"], [foreign])

    def test_contradictory_current_pool_readings_cannot_confirm(self):
        pool, wait, queue = "pool:utilization", "pool:wait_ms", "pool:queue_depth"
        result = self.run_probes({
            pool: [self.row(pool, 1), self.row(pool, 0.2, evidence_id="counter")],
            wait: [self.row(wait, 20)], queue: [self.row(queue, 5)],
        }, memory_keys=[pool, wait, queue])
        exhaustion = next(f for f in result["findings"] if f["family"] == "exhaustion")
        self.assertEqual(exhaustion["level"], "suspected")
        self.assertEqual(exhaustion["counter_ids"], ["counter"])
