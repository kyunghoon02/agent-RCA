import unittest

from incident_platform.request_differential import compare_requests, rerank_services
from incident_platform.viewer_investigation import investigation_payload


def project(*rows):
    response = investigation_payload("incident", {"cross_service": {"services": list(rows)}})
    return response["investigation"]["cross_service"]["services"]


class ViewerRequestComparisonTests(unittest.TestCase):
    def test_projects_ranking_and_only_the_service_local_request_aggregates(self):
        requests = [
            {
                "route": "/private-route",
                "outcome": outcome,
                "duration_ms": duration,
                "trace_id": "private trace",
                "spans": [{
                    "service": "api", "error": outcome == "error",
                    "duration_ms": duration, "self_ms": duration - 5,
                    "body": "private span",
                }],
            }
            for outcome, duration in (("ok", 10), ("ok", 30), ("error", 30))
            for _ in range(5)
        ]
        differential = compare_requests(requests, services=["api", "db"], latency_threshold_ms=20)
        rows = rerank_services([{"service": "api", "rank": 2}, {"service": "db", "rank": 1}], differential)
        api, db = project(*(dict(row, differential=differential[row["service"]]) for row in rows))
        self.assertEqual(api["rank"], 1)
        self.assertEqual(api["ranking"], rows[0]["ranking"])
        error = api["differential"]["error"]["routes"][0]
        self.assertEqual(error["control_requests"], 10)
        self.assertEqual(error["affected_requests"], 5)
        self.assertEqual(error["error_rate"], {
            "control_samples": 10, "affected_samples": 5,
            "control_value": 0.0, "affected_value": 1.0, "eligible": True,
        })
        self.assertEqual(api["differential"]["latency"]["routes"][0]["self_ms"]["affected_value"], 25)
        self.assertEqual(db["differential"]["error"]["status"], "insufficient")
        self.assertEqual(db["differential"]["error"]["routes"][0]["affected_present"], 0)
        self.assertNotIn("private", str([api, db]))

    def test_caps_routes_and_omits_unknown_fields_and_invalid_metrics(self):
        malformed = {
            "control_requests": 5, "affected_requests": 5, "control_present": 5, "affected_present": 5,
            "route": "/private-route",
            "self_ms": {
                "control_samples": 5, "affected_samples": 5,
                "control_value": float("inf"), "affected_value": 20, "eligible": True,
            },
            "error_rate": {
                "control_samples": True, "affected_samples": 5,
                "control_value": 0, "affected_value": 1, "eligible": True,
            },
            "duration_ms": {
                "control_samples": 5, "affected_samples": 0,
                "control_value": 10, "affected_value": None, "eligible": False, "raw": "private",
            },
        }
        [row] = project({
            "service": "api",
            "ranking": {"status": "supported", "score": 1, "adjustments": [
                {"reason": "private reason", "points": 1},
            ]},
            "differential": {
                "error": {"status": "private status", "routes": [], "eligible_routes": 0},
                "latency": {"status": "insufficient", "eligible_routes": 0, "routes": [malformed] * 40},
                "private cohort": {},
            },
        })
        self.assertNotIn("ranking", row)
        self.assertEqual(set(row["differential"]), {"latency"})
        latency = row["differential"]["latency"]
        self.assertEqual(latency["route_count"], 40)
        self.assertEqual(len(latency["routes"]), 16)
        self.assertEqual(set(latency["routes"][0]), {
            "control_requests", "affected_requests", "control_present", "affected_present", "duration_ms",
        })
        self.assertNotIn("private", str(row))

    def test_legacy_rows_omit_comparison_fields(self):
        [row] = project({"service": "api", "rank": 1})
        self.assertNotIn("ranking", row)
        self.assertNotIn("differential", row)

    def test_collection_summary_projects_only_known_status_and_valid_accounting(self):
        for summary, expected in (
            (None, None),
            ({"status": "private"}, None),
            ({"status": "failed", "http_requests": True, "cost": float("inf")}, {"status": "failed"}),
            ({"status": "unavailable", "http_requests": -1, "cost": 10**400}, {"status": "unavailable"}),
            ({"status": "invalid_config", "cost": float("nan")}, {"status": "invalid_config"}),
            (
                {"status": "budget_exceeded", "http_requests": 0, "cost": 0.0, "raw": "private"},
                {"status": "budget_exceeded", "http_requests": 0, "cost": 0.0},
            ),
        ):
            with self.subTest(summary=summary):
                response = investigation_payload("incident", {"cross_service": {
                    "services": [{"service": "api"}], "differential": summary,
                }})
                cross_service = response["investigation"]["cross_service"]
                if expected is None:
                    self.assertNotIn("differential", cross_service)
                else:
                    self.assertEqual(cross_service["differential"], expected)
