import math
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate
from incident_platform.probe_priority import ProbePriority


class ProbePriorityTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def probe(self, key, changed=True):
        subject, signal = key.split(":")
        return Mock(return_value=[{
            "evidence_id": key, "service": "api", "subject": subject, "signal": signal,
            "source": "test", "at": self.now.isoformat(),
            "value": 20 if changed else 10, "baseline": 10,
        }])

    def investigate(self, probes, **options):
        return investigate(service="api", start=self.now, end=self.now, probes=probes, **options)

    def test_information_gain_is_entropy_difference_for_uniform_binary_candidates(self):
        key = "api:utilization"
        priority = ProbePriority([key], (), {})
        # Two registered candidates predict change and one null candidate does not.
        probability = (2 * 0.8 + 0.2) / 3
        entropy = -sum(p * math.log2(p) for p in (probability, 1 - probability))
        conditional = -sum(p * math.log2(p) for p in (0.8, 0.2))
        self.assertAlmostEqual(priority.rank([key], {})[key]["expected_information_gain_bits"],
                               entropy - conditional)

    def test_history_and_cost_break_equally_informative_ties(self):
        keys = ["api:utilization", "db:utilization"]
        priority = ProbePriority(keys, keys[1:], {})
        self.assertEqual(list(priority.rank(keys, {})), keys[::-1])
        priority = ProbePriority(keys, keys[1:], {"costs": {keys[1]: 2}})
        self.assertEqual(list(priority.rank(keys, {})), keys)

    def test_unmodeled_probes_use_history_and_cost_without_invented_gain(self):
        keys = ("api:log_errors", "api:trace_gap", "db:lag")
        result = self.investigate(
            {key: self.probe(key) for key in keys},
            prior_keys=[keys[1]],
            priority_config={"enabled": True, "costs": {keys[2]: 0.5}},
        )
        self.assertEqual(result["probe_keys"], [keys[2], keys[1], keys[0]])
        for step in result["steps"]:
            self.assertEqual(step["expected_information_gain_bits"], 0)
            self.assertEqual(step["decision_reason"], "history_and_cost")

    def test_mixed_catalog_exploration_respects_budget_and_configuration(self):
        modeled = "api:utilization"
        novel = "api:log_errors"
        other_novel = "api:trace_gap"
        probes = {key: self.probe(key) for key in (modeled, novel, other_novel)}
        config = {"enabled": True, "max_total_cost": 2, "costs": {other_novel: 2}}
        result = self.investigate(probes, max_probes=2, priority_config=config)
        self.assertEqual(result["probe_keys"], [novel, modeled])
        self.assertEqual(result["steps"][0]["decision_reason"], "unmodeled_exploration")
        self.assertEqual(result["steps"][0]["expected_information_gain_bits"], 0)
        self.assertEqual(result["steps"][1]["decision_reason"], "information_gain_per_cost")

        result = self.investigate(
            probes, max_probes=1, priority_config={**config, "max_exploration_probes": 0},
        )
        self.assertEqual(result["probe_keys"], [modeled])
        result = self.investigate(
            probes, max_probes=2,
            priority_config={**config, "costs": {novel: 3, other_novel: 3}},
        )
        self.assertEqual(result["probe_keys"], [modeled])
        self.assertEqual(result["stop_reason"], "cost_budget")

    def test_outcome_updates_next_probe_without_changing_evidence_or_gate(self):
        first = "api:wait_ms"
        keys = (first, "api:latency_ms", "api:utilization", "db:error_rate")
        for changed, second in ((True, "api:latency_ms"), (False, "db:error_rate")):
            with self.subTest(changed=changed):
                probes = {key: self.probe(key, changed) for key in keys}
                default = self.investigate(probes)
                result = self.investigate(probes, priority_config={
                    "enabled": True, "costs": {first: 0.1},
                })
                self.assertEqual(result["probe_keys"][:2], [first, second])
                self.assertEqual(result["findings"], default["findings"])
                self.assertCountEqual(result["observations"], default["observations"])
                step = result["steps"][0]
                self.assertEqual(step["decision_reason"], "information_gain_per_cost")
                self.assertEqual(step["estimated_cost"], 0.1)
                self.assertEqual(step["cost_estimate_source"], "configured")
                self.assertGreaterEqual(step["measured_probe_elapsed_seconds"], 0)
                self.assertNotIn("estimated_cost", default["steps"][0])

    def test_model_receives_rank_and_independent_followup_still_takes_precedence(self):
        keys = ("api:utilization", "api:queue_depth", "db:utilization")
        probes = {key: self.probe(key) for key in keys}
        planner = Mock(return_value={"family": "exhaustion", "subject": "api", "keys": [keys[0]]})
        result = self.investigate(probes, planner=planner, max_probes=2, priority_config={
            "enabled": True, "costs": {keys[1]: 0.1},
        })
        state = planner.call_args.args[0]
        self.assertEqual(state["remaining_keys"], list(state["probe_priorities"]))
        self.assertEqual(state["remaining_keys"][0], keys[1])
        self.assertEqual(result["probe_keys"], [keys[0], keys[2]])
        self.assertEqual([step["decision_reason"] for step in result["steps"]],
                         ["model_selection", "independent_probe"])

    def test_fixed_open_checks_are_admitted_only_with_full_budget(self):
        keys = ("api:lag", "api:wait", "db:errors")
        probes = {key: self.probe(key) for key in keys}
        proposal = {"title": "Worker delay", "subject": "api", "checks": [
            {"key": keys[0], "expect": "rise", "role": "support"},
            {"key": keys[1], "expect": "rise", "role": "support"},
            {"key": keys[2], "expect": "rise", "role": "refute"},
        ]}
        plan = {"family": "open", "subject": "api", "proposal": proposal, "keys": list(keys)}
        for options in ({"prior_proposals": [proposal]}, {"planner": Mock(return_value=plan)}):
            with self.subTest(options=options):
                config = {"enabled": True, "default_cost": 0.1, "max_total_cost": 0.3}
                result = self.investigate(probes, **options, priority_config=config)
                self.assertEqual(result["probe_keys"], [keys[0], keys[2], keys[1]])
                self.assertTrue(all(s["decision_reason"] == "fixed_open_check" for s in result["steps"]))
                self.assertTrue(all(s["expected_information_gain_bits"] > 0 for s in result["steps"]))
                result = self.investigate(
                    probes, **options, priority_config={**config, "max_total_cost": 0.2},
                )
                self.assertEqual(result["proposals"], [])
                self.assertEqual(result["rounds"], 2)
                self.assertTrue(all(s["expected_information_gain_bits"] == 0 for s in result["steps"]))
                self.assertEqual(result["stop_reason"], "cost_budget")

    def test_failed_attempt_counts_toward_cost_budget(self):
        failing = Mock(side_effect=ValueError("collector failed"))
        skipped = self.probe("db:error_rate")
        result = self.investigate({"api:error_rate": failing, "db:error_rate": skipped},
                                  priority_config={"enabled": True, "max_total_cost": 1})
        self.assertEqual(result["steps"][0]["outcome"], "failure")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["stop_reason"], "cost_budget")
        skipped.assert_not_called()
