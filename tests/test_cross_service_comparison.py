"""Paired synthetic comparison of the initial SLI ranks and investigation ranks."""

from collections import Counter
import unittest

from incident_platform.cross_service_investigation import run_cross_service, select_targets
from incident_platform.sli import RANKED_HOP_STATUSES


SCOPE = {"cluster_id": "fixture", "namespace": "shop"}
SERVICES = ("checkout", "payments", "inventory")


def api(service):
    return {"service": service, "operation": "POST"}


def signal(minute):
    if minute is None:
        return {}
    return {
        "status": "DEGRADED", "kind": "latency",
        "onset_at": f"2026-08-25T03:{minute:02}:00Z",
    }


def compare(initial_ranks, onsets, linked, independent=()):
    """Run both rankings without access to the fixture's adjudicated origin set."""
    assessment = {
        **SCOPE, "entrypoint": api("checkout"), "sli_kind": "latency",
        "impact": signal(onsets[0]),
        "hops": [
            {**api(service), "status": sorted(RANKED_HOP_STATUSES)[0], "signal": signal(minute)}
            for service, minute in zip(SERVICES[1:], onsets[1:])
        ],
        "propagation": {
            "onset_tolerance_seconds": 30,
            "independent_origin_candidates": list(independent),
            "links": [
                {"caller": api("checkout"), "callee": api(service),
                 "relation": "CALLEE_BEFORE_CALLER"}
                for service in linked
            ],
        },
    }
    localization = {
        "method": "sli-association", "status": "TOP_N_READY", "alerting_api": api("checkout"),
        "candidates": [{"api": api(service), "rank": rank} for service, rank in initial_ranks.items()],
    }
    primary = min(initial_ranks, key=initial_ranks.get)
    targets = select_targets(assessment, localization, SCOPE, SERVICES, primary, "checkout")
    result = run_cross_service(assessment, targets, primary, lambda service, budget: {
        "observations": [{"service": service, "budget": budget}],
    })
    rows = result["cross_service"]["services"]
    reranked = {row["service"]: row["rank"] for row in rows}
    return initial_ranks, reranked, result


def leaders(ranks):
    return {service for service, rank in ranks.items() if rank == min(ranks.values())}


class CrossServiceComparisonTests(unittest.TestCase):
    def test_paired_origin_recovery_on_synthetic_scenarios(self):
        scenarios = (
            ("propagation", ({"checkout": 1, "payments": 2}, (4, 0, None), ("payments",)),
             {"payments"}, ({"checkout"}, {"payments"})),
            ("independent", ({"checkout": 1, "payments": 2, "inventory": 2}, (4, 0, 0),
                             ("payments", "inventory"), ("payments", "inventory")),
             {"payments", "inventory"}, ({"checkout"}, {"payments", "inventory"})),
            ("initially_correct", ({"payments": 1, "checkout": 2}, (4, 0, None), ("payments",)),
             {"payments"}, ({"payments"}, {"payments"})),
            ("misleading_temporal_relation", ({"checkout": 1, "payments": 2}, (4, 0, None),
                                              ("payments",)),
             {"checkout"}, ({"checkout"}, {"payments"})),
            ("insufficient", ({"payments": 1, "inventory": 1}, (None, None, None), ()),
             None, ({"payments", "inventory"}, {"payments", "inventory"})),
        )
        scores = Counter()
        for name, inputs, truth, expected in scenarios:
            with self.subTest(scenario=name):
                initial, reranked, result = compare(*inputs)
                predictions = leaders(initial), leaders(reranked)
                self.assertEqual(predictions, expected)
                rows = result["cross_service"]["services"]
                self.assertEqual(sum(row["observations"][0]["budget"] for row in rows), 8)
                if truth is None:
                    scores["unreviewed"] += 1
                    self.assertTrue(all(row["role"] == "unresolved" for row in rows))
                    continue
                before, after = (prediction == truth for prediction in predictions)
                scores.update(reviewed=1, initial=before, reranked=after,
                              improved=after and not before, regressed=before and not after)

        self.assertEqual(scores, {
            "reviewed": 4, "unreviewed": 1, "initial": 2, "reranked": 3,
            "improved": 2, "regressed": 1,
        })
