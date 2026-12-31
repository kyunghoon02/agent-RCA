import unittest

from incident_platform.cross_service_investigation import run_cross_service
from incident_platform.differential_runtime import apply_differential
from incident_platform.request_segments import compare_segments
from incident_platform.viewer_investigation import investigation_payload


def project(result):
    return investigation_payload("incident", result)["investigation"]


def observation(evidence_id, service="api", subject="worker"):
    return {"evidence_id": evidence_id, "service": service, "subject": subject}


class ViewerInvestigationEvidenceTests(unittest.TestCase):
    def test_projects_only_supported_attribution_from_primary_and_peer(self):
        def evidence(service, subject):
            support = f"{service}-lock"
            candidate = {"resource": subject, "family": "contention", "level": "suspected",
                         "support_ids": [support]}
            return {
                "findings": [{"subject": subject, "role": "direct", **candidate}],
                "observations": [{
                    **observation(support, service, subject), "signal": "lock_wait_ms",
                    "source": "metrics", "at": "2026-08-25T03:05:00+00:00",
                    "value": 2000, "baseline": 0,
                }],
                "attribution": {
                    "investigated_service": service, "affected_services": ["checkout", "private"],
                    "cause_candidates": [
                        {**candidate, "raw": "private"},
                        {**candidate, "level": "confirmed"},
                        {**candidate, "support_ids": ["private"]},
                    ],
                },
            }, candidate

        primary, database = evidence("api", "database")
        peer, cache = evidence("checkout", "cache")
        assessment = {"sli_kind": "latency"}
        targets = {"api": (1, None, {}), "checkout": (None, None, {})}
        results = {"api": primary, "checkout": peer}
        result = run_cross_service(assessment, targets, "api", lambda service, _: results[service])
        result["selection"] = {"service": "api", "entrypoint": "checkout", "reason": "unique_leader"}
        self.assertEqual(project(result)["attribution"], {
            "investigated_service": "api", "affected_services": ["checkout"],
            "cause_candidates": [database, cache],
        })
        peer["observations"][0]["service"] = "foreign"
        self.assertEqual(project(result)["attribution"]["cause_candidates"], [database])
        primary["observations"][0]["value"] = 0
        self.assertEqual(project(result)["attribution"]["cause_candidates"], [])
        self.assertNotIn("attribution", project({"findings": primary["findings"]}))

    def test_memory_guidance_bounds_keys_and_omits_invalid_status(self):
        self.assertNotIn("memory_guidance", project({}))
        self.assertNotIn("memory_guidance", project({"memory_guidance": {"status": ["matched"]}}))
        checks = [f"worker-{index}:wait_ms" for index in range(40)]
        payload = project({
            "stop_reason": "probe_budget",
            "memory_guidance": {
                "status": "shadow",
                "suggested_keys": [
                    "worker:wait_ms", "worker:wait_ms", "worker:private_alias",
                    "checkout:deep_path_error_count",
                ],
                "used_keys": {"worker:wait_ms": True},
                "countercheck_keys": checks,
                "missing_keys": ["x" * 129 + ":wait_ms", "user:private:wait_ms", None],
            },
        })
        self.assertEqual(payload["stop_reason"], "probe_budget")
        self.assertEqual(payload["memory_guidance"], {
            "status": "shadow",
            "suggested_keys": ["worker:wait_ms", "checkout:deep_path_error_count"],
            "used_keys": [],
            "countercheck_keys": checks[:32],
            "missing_keys": [],
        })
        cross_service = project({"cross_service": {"services": [
            {"service": "api", "memory_guidance": {
                "status": "review", "missing_keys": ["worker:wait_ms"], "raw": "private",
            }},
            {"service": "worker"},
        ]}})["cross_service"]["services"]
        self.assertEqual(cross_service[0]["memory_guidance"], {
            "status": "review", "suggested_keys": [], "used_keys": [],
            "countercheck_keys": [], "missing_keys": ["worker:wait_ms"],
        })
        self.assertNotIn("memory_guidance", cross_service[1])

    def test_projects_collection_segments_and_only_scoped_propagation(self):
        requests = [
            {"route": "/secret", "outcome": outcome, "segments": {"version": label}}
            for outcome, label in (("ok", "secret-v1"), ("error", "secret-v2"))
            for _ in range(8)
        ]
        segments = compare_segments(requests, latency_threshold_ms=None)
        self.assertTrue(segments)
        summary = {
            "status": "insufficient", "http_requests": 16, "cost": 0,
            "route_baseline_status": "unavailable",
            "segments": [
                dict(segments[0], route="/secret"),
                dict(segments[0], category="secret-v1"),
                dict(segments[0], delta=float("nan")),
            ],
        }
        estimate = {
            "status": "estimated", "samples": 4, "possibly_below_threshold": 3,
            "median_savings_lower_ms": 0, "median_savings_upper_ms": 20,
            "median_adjusted_duration_lower_ms": 10, "median_adjusted_duration_upper_ms": 30,
        }
        comparisons = {
            "api": {"propagation": {
                "status": "possible_relay", "causality_verified": False,
                "error": {"status": "possible_relay", "downstream": "db"},
                "latency": {"status": "possible_relay", "downstream": "secret"},
            }},
            "db": {"propagation": {
                "status": "estimated", "causality_verified": False,
                "error": {"status": "possible_common_dependency", "upstream": ["api", "secret"]},
                "latency": {"status": "estimated", "routes": [
                    dict(estimate, route="/secret"), dict(estimate, samples=True),
                ]},
            }},
        }
        stored = apply_differential(
            {"cross_service": {"services": [{"service": "api"}, {"service": "db"}]}},
            summary, comparisons,
        )
        cross = project(stored)["cross_service"]
        self.assertEqual(cross["differential"]["route_baseline_status"], "unavailable")
        self.assertEqual(cross["differential"]["segments"], segments[:1])
        api, db = [row["differential"]["propagation"] for row in cross["services"]]
        self.assertEqual(api, {
            "status": "possible_relay", "causality_verified": False,
            "error": {"status": "possible_relay", "downstream": "db"},
        })
        self.assertEqual(db, {
            "status": "estimated", "causality_verified": False,
            "latency": {"status": "estimated", "routes": [estimate]},
        })
        self.assertNotIn("secret", str(cross))

    def test_code_evidence_requires_scoped_references_and_omits_raw_values(self):
        runtime = {
            "service": "api", "file": "src/main.py", "function": "load",
            "before_sha": "a" * 40, "after_sha": "b" * 40,
            "changed_lines": [{"old": [1, 2], "new": [1, 3]}],
            "evidence_ids": ["change", "runtime"],
            "runtime_matches": ["trace-operation", "secret"],
            "hypothesis": "n-plus-one-loop", "sql_evidence_ids": ["runtime", "foreign"],
        }
        revision = {
            "service": "api", "assessment": "revision-observation-overlap",
            "revision_kind": "config", "revision_key": "secret",
            "before": "secret", "after": "secret", "changed_at": "2026-12-31T00:00:00Z",
            "evidence_ids": ["change", "runtime", "foreign"],
        }
        projected = project({
            "observations": [
                observation("change"), observation("runtime"), observation("foreign", "other"),
            ],
            "selection": {"service": "api", "entrypoint": "api", "reason": "entrypoint"},
            "code_correlations": [
                runtime, dict(runtime, evidence_ids=["runtime", "foreign"]),
                revision, dict(revision, evidence_ids=["foreign", "change", "runtime"]),
            ],
        })
        complete, partial, change = projected["code_correlations"]
        self.assertEqual(complete["runtime_matches"], ["trace-operation"])
        self.assertEqual(complete["sql_evidence_ids"], ["runtime"])
        self.assertNotIn("runtime_matches", partial)
        self.assertEqual(change, {
            "assessment": "revision-observation-overlap", "revision_kind": "config",
            "changed_at": "2026-12-31T00:00:00+00:00", "evidence_ids": ["change", "runtime"],
        })
        self.assertNotIn("secret", str(projected["code_correlations"]))

    def test_projects_model_crosscheck_at_top_level_and_per_service(self):
        model = {"subject": "worker", "family": "regression"}
        engine = {"subject": "db", "family": "contention"}
        stored = {
            "model_hypothesis": dict(model, raw="secret"),
            "engine_hypotheses": [engine], "candidate_groups": [[model, engine]],
            "decision": "hold", "status": "unresolved",
            "checks": ["worker:change", "worker:secret", "foreign:error_rate"],
            "supporting_evidence": [
                dict(model, evidence_ids=["valid", "foreign", "ambiguous", "wrong-subject"]),
            ],
            "counter_evidence": [dict(engine, evidence_ids=["wrong-subject"])],
            "raw": "secret",
        }
        result = {
            "observations": [
                observation("valid"), observation("ambiguous"), observation("foreign", "other"),
                observation("ambiguous", "other"), observation("wrong-subject", subject="db"),
            ],
            "selection": {"service": "api", "entrypoint": "api", "reason": "entrypoint"},
            "model_crosscheck": stored,
        }
        expected = {
            "model_hypothesis": model, "engine_hypotheses": [engine],
            "candidate_groups": [[model, engine]], "decision": "hold", "status": "unresolved",
            "checks": ["worker:change"],
            "supporting_evidence": [dict(model, evidence_ids=["valid"])],
            "counter_evidence": [dict(engine, evidence_ids=["wrong-subject"])],
        }
        self.assertEqual(project(result)["model_crosscheck"], expected)
        multi = run_cross_service(
            {"sli_kind": "latency"}, {"api": (None, None, {}), "other": (1, None, {})}, "api",
            lambda service, _: result if service == "api" else {"observations": []},
        )
        rows = {row["service"]: row for row in project(multi)["cross_service"]["services"]}
        self.assertEqual(rows["api"]["model_crosscheck"], expected)
        self.assertNotIn("model_crosscheck", rows["other"])

    def test_projects_a_model_hypothesis_when_its_proven_probe_has_no_observations(self):
        model = {"subject": "worker", "family": "regression"}
        stored = {
            "observations": [observation("engine", subject="db")],
            "steps": [{"method": "model", "family": "regression", "key": "worker:change"}],
            "model_crosscheck": {
                "model_hypothesis": model, "engine_hypotheses": [], "candidate_groups": [[model]],
                "decision": "hold", "status": "unresolved",
            },
        }
        self.assertEqual(project(stored)["model_crosscheck"]["model_hypothesis"], model)
        self.assertNotIn("model_crosscheck", project(dict(stored, steps=[])))
