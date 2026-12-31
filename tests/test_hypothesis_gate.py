import json
import unittest
from datetime import datetime, timedelta, timezone

from incident_platform.hypothesis_gate import assess


START = datetime(2026, 12, 31, tzinfo=timezone.utc)
END = START + timedelta(minutes=10)


def row(evidence_id, signal, value, *, baseline=0, second=0, source="metrics", **overrides):
    return {
        "evidence_id": evidence_id,
        "service": "checkout",
        "subject": "db.pool",
        "signal": signal,
        "source": source,
        "at": (START + timedelta(seconds=second)).isoformat(),
        "value": value,
        "baseline": baseline,
        **overrides,
    }


def results(*observations):
    return {
        (result["subject"], result["family"]): result
        for result in assess(list(observations), service="checkout", start=START, end=END)
    }


def exhaustion():
    return [
        row("util", "utilization", 1, baseline=0.8),
        row("wait", "wait_ms", 15, baseline=10, source="traces"),
        row("queue", "queue_depth", 3, baseline=2, second=60),
    ]


class HypothesisGateTests(unittest.TestCase):
    def test_confirmed_direct_fact_at_inclusive_thresholds(self):
        assessments = results(*exhaustion())
        self.assertEqual(len(assessments), 8)
        json.dumps(list(assessments.values()), allow_nan=False)
        result = assessments["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "confirmed")
        self.assertEqual(result["support_ids"], ["queue", "util", "wait"])
        self.assertEqual(result["role"], "direct")
        self.assertEqual(result["missing_signals"], [])
        self.assertEqual(result["counter_ids"], [])

    def test_single_source_is_not_independent(self):
        observations = [dict(observation, source="metrics") for observation in exhaustion()]
        self.assertEqual(results(*observations)["db.pool", "exhaustion"]["level"], "suspected")

    def test_near_capacity_is_highly_likely_at_most(self):
        utilization, wait, queue = exhaustion()
        near_capacity = dict(utilization, evidence_id="near", value=0.95)
        result = results(near_capacity, wait, queue)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "likely")
        result = results(near_capacity, utilization, wait, queue)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "confirmed")
        self.assertEqual(result["support_ids"], ["queue", "util", "wait"])

    def test_near_capacity_cannot_supply_independence_for_confirmation(self):
        utilization, wait, queue = exhaustion()
        near_capacity = dict(utilization, evidence_id="near", value=0.95, source="probe")
        result = results(near_capacity, utilization, dict(wait, source="metrics"), queue)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "likely")

    def test_subthreshold_wait_and_queue_are_not_support(self):
        for utilization in (0.95, 1):
            with self.subTest(utilization=utilization):
                result = results(
                    row("util", "utilization", utilization, baseline=0.99),
                    row("wait", "wait_ms", 0.00001, source="app"),
                    row("queue", "queue_depth", 0.00001),
                )["db.pool", "exhaustion"]
                self.assertEqual(result["level"], "suspected")
                self.assertEqual(result["support_ids"], ["util"])

    def test_normal_secondary_reading_counters_incomplete_episode(self):
        utilization, wait, queue = exhaustion()
        for elevated, normal in (
            (wait, dict(queue, value=0)),
            (queue, dict(wait, value=wait["baseline"])),
        ):
            with self.subTest(signal=normal["signal"]):
                result = results(utilization, dict(elevated, source="probe"), normal)["db.pool", "exhaustion"]
                self.assertEqual(result["level"], "suspected")
                self.assertEqual(result["counter_ids"], [normal["evidence_id"]])

    def test_no_join_across_service_subject_or_time(self):
        utilization, wait, queue = exhaustion()
        offsets = [
            dict(queue, service="other"),
            dict(queue, subject="other.pool"),
            dict(queue, at=(START + timedelta(seconds=61)).isoformat()),
            dict(queue, at=(START - timedelta(microseconds=1)).isoformat()),
        ]
        for displaced in offsets:
            with self.subTest(displaced=displaced):
                result = results(utilization, wait, displaced)["db.pool", "exhaustion"]
                self.assertEqual(result["level"], "likely")
                self.assertEqual(result["missing_signals"], ["queue_depth"])

    def test_same_episode_counter_downgrades_and_distant_counter_does_not(self):
        counter = row("normal", "wait_ms", 3, baseline=10, source="probe")
        result = results(*exhaustion(), counter)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "suspected")
        self.assertEqual(result["counter_ids"], ["normal"])
        later = dict(counter, at=END.isoformat())
        self.assertEqual(results(*exhaustion(), later)["db.pool", "exhaustion"]["level"], "confirmed")

    def test_conflicting_ids_are_excluded_even_across_service(self):
        observations = exhaustion()
        self.assertEqual(results(*observations, observations[0])["db.pool", "exhaustion"]["level"], "confirmed")
        conflict = dict(observations[0], service="other")
        result = results(*observations, conflict)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "unknown")
        self.assertNotIn("util", result["support_ids"])
        self.assertEqual(results(*reversed([*observations, conflict])), results(*observations, conflict))

    def test_invalid_values_and_naive_timestamps_are_ignored(self):
        for fields in (
            {"value": float("nan")}, {"baseline": float("inf")}, {"value": True},
            {"value": -1}, {"value": 1.01}, {"at": "2026-12-31T00:00:00"},
            {"baseline": 1.01}, {"signal": "change", "baseline": 0.5},
            {"signal": "unknown"}, {"source": None},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(results(dict(row("invalid", "utilization", 1), **fields)), {})

    def test_negative_primary_and_window_boundaries(self):
        observations = [
            row("normal", "utilization", 0.5, second=600),
            row("outside", "utilization", 1, second=601),
        ]
        result = results(*observations)["db.pool", "exhaustion"]
        self.assertEqual(result["level"], "rejected")
        self.assertEqual(result["counter_ids"], ["normal"])
        with self.assertRaises(ValueError):
            assess([], service="checkout", start=END, end=START)
        with self.assertRaises(ValueError):
            assess([], service="checkout", start=START.replace(tzinfo=None), end=END)

    def test_regression_requires_change_before_symptom_and_caps_confidence(self):
        change = row("deploy", "change", 1, second=10, source="deployments")
        for second, expected in ((9, "suspected"), (10, "suspected"), (11, "likely")):
            latency = row("slow", "latency_ms", 300, second=second, baseline=100)
            result = results(change, latency)["db.pool", "regression"]
            self.assertEqual(result["level"], expected)
            self.assertEqual(result["role"], "upstream")

    def test_shared_impact_keeps_alternatives_and_disjoint_facts_can_coexist(self):
        observations = exhaustion() + [
            row("timeout", "timeout_rate", 0.1, baseline=0.01, source="probe"),
            row("latency", "latency_ms", 400, baseline=100),
            row("unavailable", "unavailable", 1, source="health", subject="replica"),
            row("error", "error_rate", 0.2, baseline=0.02, subject="replica"),
        ]
        assessments = results(*observations)
        self.assertEqual(assessments["db.pool", "exhaustion"]["level"], "confirmed")
        self.assertEqual(assessments["db.pool", "dependency"]["level"], "likely")
        self.assertIn("performance", assessments["db.pool", "dependency"]["explanation"])
        self.assertEqual(assessments["db.pool", "performance"]["level"], "likely")
        self.assertEqual(assessments["replica", "availability"]["level"], "highly_likely")

    def test_saturation_contention_and_traffic_primary_signals(self):
        assessments = results(
            row("throttled", "cpu_throttle", 0.25, subject="worker"),
            row("backlog", "queue_depth", 10, source="queue", subject="worker"),
            row("slow-worker", "duration_ms", 50, baseline=30, subject="worker"),
            row("lock", "lock_wait_ms", 30, subject="sql.lookup"),
            row("slow-query", "duration_ms", 100, source="traces", subject="sql.lookup"),
            row("burst", "request_rate", 180, baseline=100, subject="http"),
            row("backlog-http", "queue_depth", 10, second=1, source="queue", subject="http"),
        )
        self.assertEqual(assessments["worker", "saturation"]["level"], "highly_likely")
        self.assertEqual(assessments["sql.lookup", "contention"]["level"], "highly_likely")
        self.assertEqual(assessments["http", "traffic"]["level"], "likely")

    def test_direct_contention_requires_database_conflict_and_request_impact(self):
        conflict = row("conflict", "lock_conflict", 1, source="db")
        for signal, baseline, value in (
            ("error_rate", 0.02, 0.08),
            ("latency_ms", 100, 200),
            ("duration_ms", 100, 200),
        ):
            with self.subTest(signal=signal):
                impact = row("impact", signal, value, baseline=baseline, second=60)
                result = results(conflict, impact)["db.pool", "contention"]
                self.assertEqual(result["level"], "confirmed")
                self.assertEqual(result["role"], "direct")
                self.assertEqual(result["support_ids"], ["conflict", "impact"])
                self.assertEqual(result["counter_ids"], [])
                self.assertEqual(result["missing_signals"], [])

    def test_contention_conflict_and_impact_must_be_independent_and_aligned(self):
        conflict = row("conflict", "lock_conflict", 1, source="db")
        for impact in (
            row("impact", "latency_ms", 200, baseline=100, source="db"),
            row("impact", "latency_ms", 200, baseline=100, second=61),
            row("impact", "latency_ms", 200, baseline=100, subject="other"),
            row("impact", "latency_ms", 200, baseline=100, service="other"),
            row("impact", "latency_ms", 120, baseline=100),
            row("impact", "lock_wait_ms", 200, baseline=100),
        ):
            with self.subTest(impact=impact):
                result = results(conflict, impact)["db.pool", "contention"]
                self.assertEqual(result["level"], "suspected")

    def test_contention_counter_evidence_blocks_confirmation_in_its_episode(self):
        conflict = row("conflict", "lock_conflict", 1, source="db")
        impact = row("impact", "latency_ms", 200, baseline=100)
        for counter in (
            row("counter", "lock_conflict", 0, source="db"),
            row("counter", "latency_ms", 100, baseline=100),
        ):
            with self.subTest(counter=counter):
                result = results(conflict, impact, counter)["db.pool", "contention"]
                self.assertEqual(result["level"], "suspected")
                self.assertEqual(result["counter_ids"], ["counter"])
                later = dict(counter, at=END.isoformat())
                result = results(conflict, impact, later)["db.pool", "contention"]
                self.assertEqual(result["level"], "confirmed")

    def test_lock_conflict_is_binary_and_zero_cannot_confirm_contention(self):
        impact = row("impact", "error_rate", 0.08, baseline=0.02)
        result = results(row("no-conflict", "lock_conflict", 0), impact)["db.pool", "contention"]
        self.assertEqual(result["level"], "rejected")
        for fields in ({"value": 0.5}, {"value": 2}, {"value": True}, {"baseline": 0.5}):
            with self.subTest(fields=fields):
                invalid = dict(row("invalid", "lock_conflict", 1), **fields)
                self.assertEqual(results(invalid), {})


if __name__ == "__main__":
    unittest.main()
