import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from evaluation.live_lab import study
from incident_platform.active_investigation import investigate


class FindingAttributionTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def run_probes(self, measurements, **options):
        probes = {}
        for subject, signal, value in measurements:
            key = f"{subject}:{signal}"
            row = {
                "evidence_id": key, "service": "orders", "subject": subject,
                "signal": signal, "source": signal, "at": self.now.isoformat(),
                "value": value, "baseline": 0,
            }
            probes[key] = lambda row=row: [row]
        return investigate(
            service="orders", start=self.now, end=self.now, probes=probes, **options,
        )

    def test_compound_direct_candidates_keep_resource_and_assessed_level(self):
        result = self.run_probes([
            ("database", "lock_wait_ms", 2000),
            ("cache", "unavailable", 1),
            ("cache", "error_rate", 0.5),
        ])
        self.assertEqual(result["attribution"], {
            "investigated_service": "orders",
            "affected_services": [],
            "cause_candidates": [
                {"resource": "cache", "family": "availability", "level": "highly_likely",
                 "support_ids": ["cache:error_rate", "cache:unavailable"]},
                {"resource": "database", "family": "contention", "level": "suspected",
                 "support_ids": ["database:lock_wait_ms"]},
            ],
        })

    def test_normal_evidence_leaves_candidates_empty(self):
        result = self.run_probes([("database", "lock_wait_ms", 0)])
        self.assertEqual(result["attribution"]["cause_candidates"], [])

    def test_upstream_finding_remains_in_assessment(self):
        result = self.run_probes([("gateway", "request_rate", 100)])
        finding = next(row for row in result["findings"] if row["family"] == "traffic")
        self.assertEqual(finding["support_ids"], ["gateway:request_rate"])
        self.assertEqual(finding["level"], "suspected")
        self.assertEqual(result["attribution"]["cause_candidates"], [])

    def test_missing_and_mismatched_support_ids_do_not_create_candidates(self):
        finding = {
            "family": "contention", "subject": "database", "level": "confirmed",
            "role": "direct",
        }
        result = self.run_probes(
            [("database", "lock_wait_ms", 2000), ("other", "lock_wait_ms", 2000)],
            assessor=lambda *args, **kwargs: [
                {**finding, "support_ids": ids}
                for ids in ([], ["missing"], ["other:lock_wait_ms"],
                            ["database:lock_wait_ms", "missing"])
            ],
        )
        self.assertEqual(len(result["findings"]), 4)
        self.assertEqual(result["attribution"]["cause_candidates"], [])

    def test_live_lab_maps_database_and_preserves_service_context(self):
        alert = {"service": "gateway", "operation": "checkout", "request_rate": 10,
                 "error_rate": 0.2, "latency_ms": 900}
        payloads = {
            "metrics": {"services": {
                "orders": {"request_rate": 10, "error_rate": 0.2, "latency_ms": 700},
            }},
            "locks": {"waits": [{"wait_event_type": "Lock", "wait_seconds": 2}]},
        }
        with patch.object(study, "_lookup", return_value=[]):
            result = study._active(alert, "msa", payloads.__getitem__, budget=2, tool="locks")
        self.assertEqual(result["investigation"]["attribution"], {
            "investigated_service": "orders",
            "affected_services": ["gateway"],
            "cause_candidates": [
                {"resource": "database", "resource_service": "db", "family": "contention",
                 "level": "suspected", "support_ids": ["ev-live-lab-locks"]},
            ],
        })
