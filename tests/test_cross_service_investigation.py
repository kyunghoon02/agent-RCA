from threading import Barrier
import unittest

from incident_platform.cross_service_investigation import run_cross_service


class CrossServiceInvestigationTests(unittest.TestCase):
    def setUp(self):
        self.assessment = {"sli_kind": "latency"}
        self.targets = {
            "checkout": (None, ("checkout", "POST"), self.signal(4)),
            "payments": (1, ("payments", "POST"), self.signal(0)),
            "inventory": (1, ("inventory", "POST"), self.signal(0)),
        }

    @staticmethod
    def signal(minutes):
        return {
            "status": "DEGRADED", "kind": "latency",
            "onset_at": f"2026-08-25T03:{minutes:02}:00Z",
        }

    def test_equal_rank_and_onset_remain_tied_with_parallel_service_reads(self):
        all_started = Barrier(3, timeout=5)

        def run(service, budget):
            all_started.wait()
            return {"observations": [{"service": service, "budget": budget}]}

        result = run_cross_service(self.assessment, self.targets, "checkout", run)
        rows = result["cross_service"]["services"]
        self.assertEqual([row["rank"] for row in rows], [1, 1, 3])
        self.assertEqual({row["role"] for row in rows}, {"unresolved"})
        self.assertEqual(sum(row["observations"][0]["budget"] for row in rows), 8)

    def test_independent_origins_are_preserved_when_primary_fails(self):
        self.targets["inventory"] = (1, ("inventory", "POST"), self.signal(2))
        self.assessment["propagation"] = {
            "onset_tolerance_seconds": 30,
            "independent_origin_candidates": ["payments", "inventory"],
            "links": [
                {
                    "caller": {"service": "checkout", "operation": "POST"},
                    "callee": {"service": service, "operation": "POST"},
                    "relation": "CALLEE_BEFORE_CALLER",
                }
                for service in ("payments", "inventory")
            ],
        }

        def run(service, budget):
            if service == "checkout":
                raise TimeoutError
            return {"findings": [{"level": "confirmed"}]}

        with self.assertLogs("incident_platform.cross_service_investigation", level="WARNING"):
            result = run_cross_service(self.assessment, self.targets, "checkout", run)
        self.assertEqual(result["stop_reason"], "investigation_error")
        self.assertEqual(result["findings"], [])
        primary = next(row for row in result["cross_service"]["services"] if row["service"] == "checkout")
        self.assertEqual(primary["probe_summary"]["stop"], "investigation_error")
        self.assertEqual(
            [(row["service"], row["role"]) for row in result["cross_service"]["services"]],
            [
                ("payments", "possible_independent_origin"),
                ("inventory", "possible_independent_origin"),
                ("checkout", "possible_propagation"),
            ],
        )

    def test_probe_peak_cannot_supply_missing_onset(self):
        self.targets["payments"] = (1, ("payments", "POST"), {})
        self.targets["inventory"] = (1, ("inventory", "POST"), {})

        def run(service, budget):
            return {
                "findings": [{"level": "likely" if service == "inventory" else "unknown"}],
                "observations": [{"at": "2026-08-25T03:01:00Z"}],
            }

        result = run_cross_service(self.assessment, self.targets, "checkout", run)
        rows = result["cross_service"]["services"]
        self.assertEqual([row["service"] for row in rows], ["checkout", "inventory", "payments"])
        self.assertTrue(all(row["onset"] is None for row in rows[1:]))
        self.assertEqual(result["cross_service"]["relations"], [])
