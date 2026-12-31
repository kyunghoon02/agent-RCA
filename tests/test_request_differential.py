import json
import unittest
from datetime import datetime

from incident_platform.hypothesis_gate import assess
from incident_platform.request_differential import compare_requests, rerank_services


def span(service, *, error=False, duration=20, own=10):
    return {"service": service, "error": error, "duration_ms": duration, "self_ms": own}


def request(outcome, *spans, route="/private-route", duration=30):
    return {"outcome": outcome, "route": route, "duration_ms": duration, "spans": list(spans)}


def row(service, rank, *, onset=None, role="unresolved", **evidence):
    return {
        "service": service, "rank": rank, "original_rank": rank, "onset": onset,
        "role": role, "findings": [], "observations": [], "code_correlations": [],
        **evidence,
    }


class CompareRequestsTests(unittest.TestCase):
    def test_counts_requests_instead_of_spans_and_excludes_raw_data(self):
        requests = [
            request("ok", span("db", error=index == 0))
            for index in range(5)
        ] + [request("error", *[span("db", error=True)] * 30) for _ in range(5)]
        result = compare_requests(requests, services=["db", "absent"])
        self.assertEqual(result["db"]["error"]["status"], "positive")
        metric = result["db"]["error"]["routes"][0]["error_rate"]
        self.assertEqual((metric["control_samples"], metric["affected_samples"]), (5, 5))
        self.assertEqual((metric["control_value"], metric["affected_value"]), (0.2, 1))
        self.assertEqual(result["absent"]["error"]["status"], "insufficient")
        self.assertNotIn("/private-route", json.dumps(result, allow_nan=False))

    def test_different_route_mix_cannot_create_a_signal(self):
        requests = (
            [request("ok", span("db"), route="/read")] * 50
            + [request("error", span("db"), route="/read")] * 5
            + [request("ok", span("db", error=True), route="/write")] * 5
            + [request("error", span("db", error=True), route="/write")] * 50
            + [request("error", span("db", error=True), route="/other")] * 50
        )
        comparison = compare_requests(requests, services=["db"])["db"]["error"]
        self.assertEqual(comparison["status"], "neutral")
        self.assertEqual(comparison["eligible_routes"], 2)
        self.assertFalse(comparison["routes"][2]["error_rate"]["eligible"])

    def test_opposite_routes_hold_even_when_one_has_many_more_samples(self):
        requests = []
        for route, count, inverse in (("/read", 100, False), ("/write", 5, True)):
            requests += [request("ok", span("db", error=inverse), route=route)] * count
            requests += [request("error", span("db", error=not inverse), route=route)] * count
        result = compare_requests(requests, services=["db"])["db"]["error"]
        self.assertEqual(result["status"], "mixed")

    def test_latency_requires_self_time_and_median_rejects_single_outlier(self):
        normal = request("ok", span("caller"), span("db"))
        slow = request("ok", span("caller", duration=300), span("db", duration=80, own=40),
                       duration=100)
        outlier = request("ok", span("caller", duration=10**9, own=10**8),
                          span("db", duration=10**9, own=10**8), duration=10**9)
        error = request("error", span("caller", duration=500, own=200), duration=500)
        missing_duration = request("ok", span("caller", duration=500, own=200), duration=None)
        result = compare_requests(
            [normal] * 5 + [slow] * 4 + [outlier, error, missing_duration],
            services=["caller", "db"], latency_threshold_ms=100,
        )
        caller = result["caller"]["latency"]
        self.assertEqual(caller["status"], "neutral")
        self.assertEqual(caller["routes"][0]["duration_ms"]["delta"], 280)
        self.assertEqual(caller["routes"][0]["affected_requests"], 5)
        self.assertEqual(result["db"]["latency"]["routes"][0]["self_ms"]["delta"], 30)
        self.assertEqual(result["db"]["latency"]["status"], "positive")

    def test_missing_values_and_low_coverage_hold(self):
        requests = (
            [request("ok", span("db"))] * 5 + [request("ok")] * 3
            + [request("error", span("db", error=True, own=float("nan")))] * 5
            + [request("error", span("db", error=None), span("db"))]
        )
        comparison = compare_requests(requests, services=["db"])["db"]["error"]
        metrics = comparison["routes"][0]
        self.assertEqual(comparison["status"], "insufficient")
        self.assertEqual(metrics["control_present"], 5)
        self.assertEqual(metrics["affected_present"], 6)
        self.assertEqual(metrics["error_rate"]["affected_samples"], 5)
        self.assertEqual(metrics["self_ms"]["affected_samples"], 1)

    def test_parameters_and_minimum_samples(self):
        requests = [request("ok", span("db")), request("error", span("db", error=True))]
        self.assertEqual(compare_requests(requests, services=["db"])["db"]["error"]["status"],
                         "insufficient")
        configured = compare_requests(requests, services=["db"], min_samples=1)
        self.assertEqual(configured["db"]["error"]["status"], "positive")
        self.assertEqual(configured["db"]["latency"]["status"], "insufficient")
        for kwargs in (
            {"min_samples": True}, {"min_samples": 0},
            {"latency_threshold_ms": float("inf")}, {"latency_threshold_ms": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                compare_requests(requests, services=["db"], **kwargs)


class RerankServicesTests(unittest.TestCase):
    def test_assessed_pool_rebuttal_preserves_lock_and_request_evidence(self):
        at = "2026-01-01T00:00:00Z"
        timestamp = datetime.fromisoformat(at.replace("Z", "+00:00"))
        differential = compare_requests(
            [request("ok", span("db"))] * 5
            + [request("error", span("db", error=True))] * 5,
            services=["db"],
        )
        for pool_subject in ("pool", "lock"):
            with self.subTest(pool_subject=pool_subject):
                observations = [
                    dict(evidence_id=signal, service="db", subject=subject, signal=signal,
                         source=source, at=at, value=value, baseline=baseline)
                    for signal, subject, source, value, baseline in (
                        ("utilization", pool_subject, "prometheus", 0.2, 0.2),
                        ("lock_conflict", "lock", "database", 1, 0),
                        ("error_rate", "lock", "traces", 0.5, 0.05),
                    )
                ]
                findings = assess(observations, service="db", start=timestamp, end=timestamp)
                levels = {(item["subject"], item["family"]): item["level"] for item in findings}
                self.assertEqual(levels[pool_subject, "exhaustion"], "rejected")
                self.assertEqual(levels["lock", "contention"], "confirmed")
                [result] = rerank_services(
                    [row("db", 1, observations=observations, findings=findings)], differential,
                )
                self.assertEqual(result["ranking"]["status"], "supported")
                self.assertEqual(result["ranking"]["score"], 6)

    def test_matching_rebuttal_removes_finding_support_but_preserves_request_evidence(self):
        scope = {"role": "direct", "subject": "pool", "family": "exhaustion"}
        candidate = row("db", 1, findings=[
            {**scope, "level": "confirmed", "support_ids": ["full"]},
            {**scope, "level": "rejected", "counter_ids": ["normal"]},
        ], observations=[
            {"service": "db", "evidence_id": "full", "source": "traces"},
            {"service": "db", "evidence_id": "normal", "source": "prometheus"},
        ])
        [result] = rerank_services([candidate], {"db": {"error": {"status": "positive"}}})
        self.assertEqual(result["ranking"]["adjustments"], [
            {"reason": "error_request_difference", "points": 3},
        ])

    def test_earliest_service_loses_despite_timing_and_other_support(self):
        requests = [
            request("ok", span("early", error=True), span("actual"))
        ] * 5 + [
            request("error", span("early"), span("actual", error=True))
        ] * 5
        differential = compare_requests(requests, services=["early", "actual"])
        rows = [
            row(
                "early", 1, onset="2026-01-01T00:00:00Z", role="possible_origin",
                findings=[{"role": "direct", "level": "likely", "support_ids": ["one", "two"]}],
                observations=[
                    {"service": "early", "evidence_id": "one", "source": "loki"},
                    {"service": "early", "evidence_id": "two", "source": "prometheus"},
                ],
                code_correlations=[{
                    "before_sha": "before", "after_sha": "after",
                    "changed_lines": [{"new": [1, 2]}], "evidence_ids": ["one"],
                }],
            ),
            row("actual", 2, onset="2026-01-01T00:00:20Z", role="possible_propagation"),
        ]
        result = rerank_services(rows, differential)
        self.assertEqual([item["service"] for item in result], ["actual", "early"])
        self.assertEqual([item["rank"] for item in result], [1, 2])
        self.assertEqual([item["original_rank"] for item in result], [2, 1])
        self.assertEqual([item["ranking"]["score"] for item in result], [2, -1])
        self.assertEqual(
            [item["reason"] for item in result[1]["ranking"]["adjustments"]],
            ["error_request_counterevidence", "supported_direct_finding",
             "independent_observation_sources", "deployment_code_overlap",
             "counterevidence_caps_priority"],
        )
        self.assertEqual(result[1]["role"], "possible_origin")
        self.assertEqual(rows[0]["rank"], 1)
        self.assertNotIn("ranking", rows[0])

    def test_direct_rebuttal_and_unrelated_observations(self):
        rows = [
            row(
                "early", 1, onset="2026-01-01T00:00:00Z", role="possible_origin",
                findings=[{"role": "direct", "level": "rejected", "counter_ids": ["normal"]}],
                observations=[
                    {"service": "early", "evidence_id": "normal", "source": "prometheus"},
                    {"service": "elsewhere", "evidence_id": "foreign", "source": "loki"},
                ],
                code_correlations=[{
                    "before_sha": "before", "after_sha": "after",
                    "changed_lines": [{"new": [1, 2]}], "evidence_ids": ["foreign"],
                }],
            ),
            row("later", 2, onset="2026-01-01T00:00:20Z"),
        ]
        result = rerank_services(rows, {})
        self.assertEqual([item["service"] for item in result], ["later", "early"])
        self.assertEqual(result[1]["ranking"]["adjustments"], [
            {"reason": "direct_finding_counterevidence", "points": -4},
        ])

    def test_corroborating_onset_and_stable_ties(self):
        rows = [
            row("one", 1), row("two", 1),
            row("earlier", 3, onset="2026-01-01T00:00:00Z", role="possible_origin"),
            row("later", 4, onset="2026-01-01T00:00:20Z"),
        ]
        held = rerank_services(rows, {"earlier": {"error": {"status": "insufficient"}}})
        self.assertEqual([item["rank"] for item in held], [1, 1, 3, 4])
        result = rerank_services(rows, {"earlier": {"error": {"status": "positive"}}})
        self.assertEqual([item["service"] for item in result], ["earlier", "one", "two", "later"])
        self.assertEqual([item["rank"] for item in result], [1, 2, 2, 4])
        self.assertEqual(result[0]["ranking"]["score"], 4)

def timed(service, key, parent, start, duration, *, error=False, own=None, **extra):
    return {
        "service": service, "span_id": key, "parent_span_id": parent, "start_ms": start,
        "duration_ms": duration, "error": error, "self_ms": duration if own is None else own,
        **extra,
    }


class DirectionalRequestsTests(unittest.TestCase):
    def compare(self, normal, affected, *, threshold=None, services=("api", "worker")):
        return compare_requests([normal] * 5 + [affected] * 5, services=services,
                                latency_threshold_ms=threshold)

    def test_error_chain_demotes_relay_unless_its_onset_is_earlier(self):
        def trace(failed):
            return request("error" if failed else "ok",
                           timed("api", "1", None, 0, 30, error=failed),
                           timed("worker", "2", "1", 2, 20, error=failed))
        evidence = self.compare(trace(False), trace(True))
        self.assertEqual(evidence["api"]["propagation"]["error"],
                         {"status": "possible_relay", "downstream": "worker"})
        self.assertEqual(evidence["worker"]["propagation"]["status"], "possible_origin")
        self.assertFalse(evidence["worker"]["propagation"]["causality_verified"])
        self.assertEqual(rerank_services([row("api", 1), row("worker", 2)], evidence)[0]["service"],
                         "worker")
        self.assertEqual(rerank_services([
            row("api", 1, onset="2026-12-31T00:00:00Z"),
            row("worker", 2, onset="2026-12-31T00:00:30Z"),
        ], evidence)[0]["service"], "api")

    def test_shared_failed_child_under_two_distinct_callers(self):
        def trace(failed):
            return request("error" if failed else "ok",
                           timed("api", "1", None, 0, 50, error=failed),
                           timed("left", "2", "1", 1, 20, error=failed),
                           timed("right", "3", "1", 25, 20, error=failed),
                           timed("worker", "4", "2", 2, 10, error=failed),
                           timed("worker", "5", "3", 26, 10, error=failed))
        evidence = self.compare(trace(False), trace(True),
                                services=("api", "left", "right", "worker"))
        self.assertEqual(evidence["api"]["propagation"]["status"], "ambiguous")
        self.assertEqual(evidence["worker"]["propagation"]["error"], {
            "status": "possible_common_dependency", "upstream": ["left", "right"],
        })

    def test_missing_topology_or_unknown_status_never_resolves_direction(self):
        norm = request("ok", timed("api", "1", None, 0, 30),
                       timed("worker", "2", "1", 1, 5))
        failed = timed("api", "1", None, 0, 30, error=True)
        for affected, expected in (
            (request("error", failed, timed("worker", "2", "absent", 1, 5)), "insufficient"),
            (request("error", failed, timed("worker", "2", "1", 1, 5, error=None)), "ambiguous"),
            ({**request("error", failed), "topology_complete": False}, "insufficient"),
            (request("error", failed, timed("worker", "2", "1", 1, 5, error=True),
                     timed("worker", "3", "1", 7, 5)), "ambiguous"),
        ):
            with self.subTest(expected=expected):
                result = self.compare(norm, affected)["api"]
                self.assertEqual(result["error"]["status"], "positive")
                self.assertEqual(result["propagation"]["status"], expected)

    def test_latency_bound_unions_overlapping_attempts_and_abstains_on_unmatched_counts(self):
        normal = request("ok", timed("api", "1", None, 0, 30, own=10),
                         timed("worker", "2", "1", 1, 20),
                         timed("worker", "3", "1", 1, 20), duration=30)
        slow = request("ok", timed("api", "1", None, 0, 110, own=10),
                       timed("worker", "2", "1", 1, 100),
                       timed("worker", "3", "1", 1, 100), duration=110)
        evidence = self.compare(normal, slow, threshold=60)
        estimate = evidence["worker"]["propagation"]["latency"]["routes"][0]
        self.assertEqual(estimate["median_savings_lower_ms"], 0)
        self.assertEqual(estimate["median_savings_upper_ms"], 80)
        self.assertEqual(estimate["median_adjusted_duration_lower_ms"], 30)
        self.assertEqual(estimate["median_adjusted_duration_upper_ms"], 110)
        self.assertEqual(evidence["api"]["propagation"]["latency"]["status"], "possible_relay")
        unmatched = {**slow, "spans": slow["spans"][:2]}
        result = self.compare(normal, unmatched, threshold=60)["worker"]["propagation"]
        self.assertEqual(result["latency"]["status"], "insufficient")

    def test_cache_miss_uses_paired_span_labels_and_fallback_latency(self):
        normal = request("ok", timed("api", "1", None, 0, 30, own=25),
                         timed("worker", "2", "1", 1, 5, cache_hit=True), duration=30)
        slow = request("ok", timed("api", "1", None, 0, 110, own=105),
                       timed("worker", "2", "1", 1, 5, cache_hit=False), duration=110)
        evidence = self.compare(normal, slow, threshold=60)
        self.assertEqual(evidence["worker"]["propagation"]["status"], "possible_cache_miss")
        self.assertEqual(rerank_services([row("api", 1), row("worker", 2)], evidence)[0]["service"],
                         "worker")
        unlabeled = {**normal, "spans": [normal["spans"][0],
                     timed("worker", "2", "1", 1, 5)]}
        self.assertEqual(self.compare(unlabeled, slow, threshold=60)["worker"]["propagation"]
                         ["status"], "estimated")
