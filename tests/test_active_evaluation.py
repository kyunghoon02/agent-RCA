import unittest
from unittest.mock import patch

from tools import evaluate_active_investigation as evaluation


class ActiveEvaluationTests(unittest.TestCase):
    def test_blind_inputs_and_truth_loaded_after_all_predictions(self):
        calls = []
        read_text = evaluation.Path.read_text

        def read_after_investigations(path, *args, **kwargs):
            self.assertEqual(len(calls), 12)
            return read_text(path, *args, **kwargs)

        def investigate(*, service, start, end, probes):
            calls.append(probes)
            self.assertEqual(service, "service-a")
            for key, probe in probes.items():
                observations = probe()
                self.assertTrue(observations)
                for item in observations:
                    self.assertEqual(set(item), {
                        "evidence_id", "service", "subject", "signal", "source",
                        "at", "value", "baseline",
                    })
                    self.assertRegex(item["subject"], r"^component-[abc]$")
                    self.assertRegex(item["evidence_id"], r"^sample-\d{3}$")
                    self.assertEqual(key, f"{item['subject']}:{item['signal']}")
                    self.assertLess(evaluation.datetime.fromisoformat(item["at"]), end)
                    self.assertGreater(evaluation.datetime.fromisoformat(item["at"]), start)
                observations.clear()
                self.assertTrue(probe())
            return {"findings": []}

        with patch.object(evaluation.Path, "read_text", read_after_investigations):
            report = evaluation.evaluate(investigate)
        for group in report["summary"].values():
            self.assertEqual(group["confirmed_precision"], evaluation._ratio(0, 0))
            self.assertEqual(group["abstention_cases"], evaluation._ratio(group["cases"], group["cases"]))

    def test_local_injections_and_healthy_controls(self):
        cases = {case[0]: case for case in evaluation.collect_cases()}

        def values(case):
            return {item["signal"]: item["value"] for item in case[2]}

        pool, healthy_pool, sql, healthy_sql = (values(cases[f"run-{index:02}"]) for index in range(1, 5))
        self.assertEqual(pool["timeout_rate"], 1.0)
        self.assertEqual(healthy_pool["timeout_rate"], 0.0)
        self.assertGreaterEqual(pool["wait_ms"], 25.0)
        self.assertGreaterEqual(sql["latency_ms"], 25.0)
        self.assertEqual(sql["lock_conflict"], 1)
        self.assertEqual(sql["error_rate"], 1.0)
        self.assertEqual(healthy_sql["lock_conflict"], 0)
        self.assertEqual(healthy_sql["error_rate"], 0.0)
        self.assertNotIn("lock_wait_ms", sql)
        self.assertNotIn("lock_wait_ms", healthy_sql)

        exhausted = values(cases["run-09"])
        healthy = values(cases["run-10"])
        self.assertEqual(exhausted["utilization"], 1.0)
        self.assertEqual(exhausted["queue_depth"], 1)
        self.assertGreaterEqual(exhausted["wait_ms"], 25.0)
        self.assertEqual(exhausted["timeout_rate"], 1.0)
        self.assertEqual(healthy["utilization"], 0.0)
        self.assertEqual(healthy["queue_depth"], 0)
        self.assertEqual(healthy["timeout_rate"], 0.0)

    def test_metrics_separate_confirmations_hypotheses_and_abstentions(self):
        def finding(family, level, role="direct"):
            return {"family": family, "level": level, "subject": "component-a", "role": role}

        predictions = iter([
            [finding("exhaustion", "confirmed"), finding("exhaustion", "suspected")],
            [finding("exhaustion", "confirmed")],
            [finding("contention", "likely"), finding("contention", "confirmed", "upstream")],
            [],
            [],
            [finding("exhaustion", "highly_likely")],
            [finding("exhaustion", "rejected")],
            [],
            [],
            [],
            [finding("contention", "confirmed")],
            [],
        ])
        report = evaluation.evaluate(lambda **kwargs: {"findings": next(predictions)})
        local = report["summary"]["local"]
        self.assertEqual(local["confirmed_precision"], evaluation._ratio(1, 3))
        self.assertEqual(local["confirmed_coverage"], evaluation._ratio(1, 2))
        self.assertEqual(local["false_confirmation_cases"], evaluation._ratio(2, 4))
        self.assertEqual(local["normal_false_confirmation_cases"], evaluation._ratio(1, 2))
        self.assertEqual(local["false_confirmed_findings"], 2)
        self.assertEqual(local["abstention_cases"], evaluation._ratio(1, 4))
        self.assertEqual(local["hypothesis_hits_without_matching_confirmation"], evaluation._ratio(1, 1))
        synthetic = report["summary"]["synthetic"]
        self.assertEqual(synthetic["confirmed_coverage"], evaluation._ratio(0, 3))
        self.assertEqual(synthetic["normal_false_confirmation_cases"], evaluation._ratio(0, 0))
        self.assertEqual(synthetic["hypothesis_hits_without_matching_confirmation"], evaluation._ratio(1, 3))
        extended = report["summary"]["extended_synthetic"]
        self.assertEqual(extended["false_confirmation_cases"], evaluation._ratio(1, 2))
        self.assertEqual(extended["normal_false_confirmation_cases"], evaluation._ratio(0, 1))
