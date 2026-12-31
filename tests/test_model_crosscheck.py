import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from incident_platform.active_investigation import investigate
from incident_platform.model_crosscheck import crosscheck_ranking


class RankingCrosscheckTests(unittest.TestCase):
    def test_agreement_keeps_engine_groups(self):
        engine = [["api", "gateway"], ["db"], ["cache"]]
        result = crosscheck_ranking(engine, [["gateway", "api"], ["cache"], ["db"]])
        self.assertEqual(result, {
            "decision": "keep_engine", "status": "agreement", "candidate_groups": engine,
        })

    def test_disagreement_requires_independent_support_and_counterevidence(self):
        engine, model = [["api"], ["db"], ["cache"]], [["db"], ["cache"]]
        for support, counter in [([], []), (["db"], []), (["db"], ["api", "db"])]:
            with self.subTest(support=support, counter=counter):
                result = crosscheck_ranking(
                    engine, model, supporting_services=support, counter_services=counter,
                )
                self.assertEqual(result["decision"], "hold")
                self.assertEqual(result["candidate_groups"], [["api", "db"], ["cache"]])

        result = crosscheck_ranking(
            engine, model, supporting_services=["db"], counter_services=["api"],
        )
        self.assertEqual(result, {
            "decision": "use_model", "status": "resolved",
            "candidate_groups": [["db"], ["api"], ["cache"]],
        })
        result = crosscheck_ranking(
            engine, model, supporting_services=["api"], counter_services=["db"],
        )
        self.assertEqual(result["decision"], "keep_engine")
        self.assertEqual(result["status"], "resolved")

    def test_no_model_retains_engine_and_model_only_cannot_self_confirm(self):
        self.assertEqual(crosscheck_ranking([["api"]], [])["status"], "unavailable")
        self.assertEqual(crosscheck_ranking([], [["api"]])["decision"], "hold")


class InvestigationCrosscheckTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def probe(self, key, value, baseline):
        subject, signal = key.split(":")
        return Mock(return_value=[{
            "service": "service", "subject": subject, "signal": signal,
            "evidence_id": key, "source": signal, "at": self.now.isoformat(),
            "value": value, "baseline": baseline,
        }])

    def run_case(self, *, budget=5, broken=False, counter=True, priority_config=None):
        probes = {
            "api:planner_hint": Mock(return_value=[]),
            "db:lock_wait_ms": self.probe("db:lock_wait_ms", 50, 5),
            "db:lock_conflict": self.probe("db:lock_conflict", 0 if counter else 1, 0),
            "api:unavailable": self.probe("api:unavailable", 1, 0),
            "api:error_rate": self.probe("api:error_rate", 0.10, 0.01),
        }
        if broken:
            probes["db:lock_conflict"].side_effect = RuntimeError("unavailable")
        planner = Mock(return_value={
            "family": "availability", "subject": "api", "keys": ["api:planner_hint"],
        })
        result = investigate(
            service="service", start=self.now, end=self.now, probes=probes,
            prior_keys=["db:lock_wait_ms"], planner=planner, max_probes=budget,
            priority_config=priority_config,
        )
        planner.assert_called_once()
        self.assertEqual(planner.call_args.args[0]["findings"], [])
        self.assertEqual(planner.call_args.args[0]["direction_hints"], {})
        self.assertEqual(result, json.loads(json.dumps(result)))
        return result

    def test_new_gated_evidence_can_resolve_a_disagreement(self):
        result = self.run_case()
        comparison = result["model_crosscheck"]
        self.assertEqual(comparison["decision"], "use_model")
        self.assertEqual(comparison["supporting_evidence"], [{
            "family": "availability", "subject": "api",
            "evidence_ids": ["api:error_rate", "api:unavailable"],
        }])
        self.assertEqual(comparison["counter_evidence"], [{
            "family": "contention", "subject": "db", "evidence_ids": ["db:lock_conflict"],
        }])
        checked = [step["key"] for step in result["steps"]
                   if step.get("decision_reason") == "model_crosscheck"]
        self.assertCountEqual(checked, ["api:unavailable", "db:lock_conflict", "api:error_rate"])

    def test_failed_or_unaffordable_evidence_leaves_disagreement_unresolved(self):
        for options in (
            {"budget": 2}, {"broken": True}, {"counter": False},
            {"priority_config": {"enabled": True, "max_total_cost": 2}},
        ):
            with self.subTest(options=options):
                result = self.run_case(**options)
                self.assertEqual(result["model_crosscheck"]["decision"], "hold")
                self.assertFalse(any(
                    finding["level"] in {"confirmed", "highly_likely", "likely"}
                    for finding in result["findings"]
                    if finding["family"] in {"availability", "contention"}
                ))
