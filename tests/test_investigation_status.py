import unittest

from incident_platform.cross_service_investigation import run_cross_service
from incident_platform.viewer_investigation import investigation_payload


class InvestigationStatusTests(unittest.TestCase):
    def test_absent_result_retains_null_and_exposes_safe_status(self):
        response = investigation_payload("incident", None)
        self.assertIsNone(response["investigation"])
        self.assertEqual(response["status"]["execution"], "unknown")
        self.assertIsNone(response["status"]["queries"])
        self.assertEqual(response["status"]["reasons"], ["result_missing", "insufficient_evidence"])

    def test_recorded_exception_is_a_failure(self):
        response = investigation_payload("incident", {"stop_reason": "investigation_error"})
        self.assertEqual(response["status"]["execution"], "failed")
        self.assertEqual(response["status"]["reasons"], ["investigation_error", "insufficient_evidence"])

    def test_single_service_preserves_overlapping_reasons_without_private_steps(self):
        for limit in ("time_budget", "cost_budget", "probe_budget"):
            with self.subTest(limit=limit):
                response = investigation_payload("incident", {
                    "steps": [
                        {"outcome": outcome, "key": "private probe", "error": "private error"}
                        for outcome in ("success", "failure", "missing")
                    ],
                    "stop_reason": limit,
                    "proposals": ["private plan"],
                })
                self.assertEqual(response["status"], {
                    "execution": "partial",
                    "assessment": "insufficient_evidence",
                    "queries": {"success": 1, "failure": 1, "missing": 1},
                    "reasons": ["query_failure", "telemetry_missing", limit, "insufficient_evidence"],
                })
                self.assertNotIn("private", str(response))

    def test_cross_service_keeps_execution_separate_from_sli_evidence(self):
        targets = {
            "api": (None, None, {"status": "DEGRADED", "kind": "latency"}),
            "cache": (1, None, {"status": "NOT_DEGRADED", "kind": "latency"}),
            "db": (2, None, {"status": "INSUFFICIENT_DATA", "kind": "latency"}),
        }

        def run(service, budget):
            if service == "api":
                return None
            return {
                "steps": [{"key": "private", "outcome": "success" if service == "cache" else "missing"}],
                "stop_reason": "probes_exhausted",
            }

        result = run_cross_service({"sli_kind": "latency"}, targets, "api", run)
        payload = investigation_payload("incident", result)
        services = {
            row["service"]: row["status"]
            for row in payload["investigation"]["cross_service"]["services"]
        }
        self.assertEqual(services["api"]["execution"], "unknown")
        self.assertEqual(services["api"]["reasons"], ["result_missing"])
        self.assertEqual(services["api"]["assessment"], "anomaly_observed")
        self.assertEqual(services["cache"]["assessment"], "normal_observed")
        self.assertEqual(services["db"]["reasons"], ["telemetry_missing", "insufficient_evidence"])
        self.assertEqual(payload["status"]["execution"], "partial")
        self.assertIsNone(payload["status"]["queries"])
        self.assertEqual(services["cache"]["queries"], {"success": 1, "failure": 0, "missing": 0})
        self.assertNotIn("private", str(payload))

    def test_legacy_cross_service_counts_are_unknown(self):
        result = {"cross_service": {"services": [{"service": "api"}]}}
        status = investigation_payload("incident", result)["status"]
        self.assertIsNone(status["queries"])
        self.assertEqual(status["assessment"], "insufficient_evidence")

    def test_equal_values_do_not_establish_normality(self):
        result = {
            "steps": [{"outcome": "success"}],
            "stop_reason": "probes_exhausted",
            "observations": [{"evidence_id": "e1", "service": "api", "value": 1, "baseline": 1}],
        }
        self.assertEqual(
            investigation_payload("incident", result)["status"]["assessment"], "insufficient_evidence",
        )
        result["findings"] = [{"role": "direct", "level": "likely", "support_ids": ["e1"]}]
        self.assertEqual(
            investigation_payload("incident", result)["status"]["assessment"], "anomaly_observed",
        )
