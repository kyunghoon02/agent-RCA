import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate


class HypothesisDiscriminationTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def probe(self, key, value, baseline, source="timer"):
        subject, signal = key.split(":")
        return Mock(return_value=[{
            "evidence_id": key, "service": "checkout", "subject": subject,
            "signal": signal, "source": source, "at": self.now.isoformat(),
            "value": value, "baseline": baseline,
        }])

    def investigate(self, probes, *prior_keys, **options):
        return investigate(
            service="checkout", start=self.now, end=self.now,
            probes=probes, prior_keys=prior_keys, **options,
        )

    def test_application_latency_selects_direct_lock_check_after_model(self):
        app, errors, lock = "a:duration_ms", "b:error_rate", "c:lock_conflict"
        probes = {
            app: self.probe(app, 200, 20), errors: self.probe(errors, 0.1, 0),
            lock: self.probe(lock, 1, 0, "database"),
        }
        planner = Mock(return_value={"family": "performance", "subject": "a", "keys": [app]})
        result = self.investigate(probes, errors, planner=planner, max_probes=2)
        self.assertEqual(result["probe_keys"], [app, lock])
        self.assertEqual(result["steps"][1]["discrimination"], {
            "reason": "test_competing_signature", "target_family": "contention",
            "reference_family": "performance", "reference_subject": "a",
            "support_ids": [app], "counter_ids": [],
        })
        self.assertEqual(next(f["level"] for f in result["findings"]
                              if f["subject"] == "c" and f["family"] == "contention"), "suspected")
        probes[errors].assert_not_called()
        planner.assert_called_once()

    def test_negative_lock_evidence_redirects_probe_but_missing_evidence_does_not(self):
        app, conflict, wait, pool = (
            "a:duration_ms", "b:lock_conflict", "b:lock_wait_ms", "c:utilization",
        )
        for rows, expected in (([], wait), (self.probe(conflict, 0, 0)(), pool)):
            with self.subTest(rows=rows):
                probes = {
                    app: self.probe(app, 200, 20), conflict: Mock(return_value=rows),
                    wait: self.probe(wait, 20, 10),
                    pool: self.probe(pool, 1, 0.2),
                }
                result = self.investigate(probes, app, wait, max_probes=3)
                self.assertEqual([step["key"] for step in result["steps"]], [app, conflict, expected])
                lock = next(f for f in result["findings"]
                            if f["subject"] == "b" and f["family"] == "contention")
                self.assertEqual(lock["level"], "rejected" if rows else "suspected")

    def test_downstream_timeout_prompts_comparison_with_a_local_duration(self):
        timeout, duration, error = "b:timeout_rate", "a:duration_ms", "b:error_rate"
        result = self.investigate({
            timeout: self.probe(timeout, 0.2, 0), duration: self.probe(duration, 200, 20),
            error: self.probe(error, 0.2, 0),
        }, timeout, error, max_probes=2)
        self.assertEqual(result["probe_keys"], [timeout, duration])
        reason = result["steps"][1]["discrimination"]
        self.assertEqual((reason["reference_family"], reason["target_family"]),
                         ("dependency", "performance"))

    def test_conflicting_pool_readings_select_missing_concurrent_queue_measurement(self):
        pool, wait, queue, symptom = (
            "b:utilization", "b:wait_ms", "b:queue_depth", "a:error_rate",
        )
        result = self.investigate({
            pool: self.probe(pool, 1, 0.2), wait: self.probe(wait, 0, 0),
            queue: self.probe(queue, 3, 0), symptom: self.probe(symptom, 0.2, 0),
        }, pool, wait, symptom, max_probes=3)
        self.assertEqual(result["probe_keys"], [pool, wait, queue])
        reason = result["steps"][2]["discrimination"]
        self.assertEqual(reason["reason"], "resolve_conflicting_evidence")
        self.assertEqual(reason["counter_ids"], [wait])
        finding = next(f for f in result["findings"] if f["family"] == "exhaustion")
        self.assertEqual(finding["level"], "suspected")

    def test_dns_alias_requires_support_and_respects_cost(self):
        app, unrelated, resolver = "a:duration_ms", "b:opaque", "c:opaque"
        probes = {
            app: self.probe(app, 200, 20), unrelated: self.probe(unrelated, 20, 10),
            resolver: self.probe(resolver, 20, 10),
        }
        options = {"signal_hints": {resolver: "dns_timeout_rate"}, "max_probes": 2}
        result = self.investigate(probes, app, unrelated, **options)
        self.assertEqual(result["probe_keys"], [app, resolver])
        self.assertEqual(result["steps"][1]["discrimination"]["target_family"], "dns_resolution")
        self.assertFalse(any(f["family"] == "dns_resolution" for f in result["findings"]))

        result = self.investigate(probes, app, unrelated, priority_config={
            "enabled": True, "costs": {app: 0.1, resolver: 4},
            "max_total_cost": 2, "max_exploration_probes": 0,
        }, **options)
        self.assertEqual(result["probe_keys"], [app, unrelated])

        probes[app] = self.probe(app, 20, 20)
        result = self.investigate(probes, app, unrelated, **options)
        self.assertEqual(result["probe_keys"], [app, unrelated])
        self.assertNotIn("discrimination", result["steps"][1])
