from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from evaluation.live_lab import study


ALERT = {
    "service": "gateway", "operation": "checkout", "request_rate": 10,
    "error_rate": 0.01, "latency_ms": 100,
}
OBSERVATIONS = {
    "metrics": {"services": {"orders": {"latency_ms": 700}}},
    "locks": {"waits": [{"wait_seconds": 2}]},
    "traces": {"services": {"orders": {"span_count": 10, "error_count": 3}}},
    "logs": {"services": {"orders": {"error_count": 3}}},
}


class IntegratedStudyTest(TestCase):
    def test_initial_status_uses_only_alert_measurements(self):
        for fields, expected in (
            ({}, "NOT_DEGRADED"),
            ({"error_rate": 0.05, "latency_ms": None}, "DEGRADED"),
            ({"latency_ms": 500, "error_rate": None}, "DEGRADED"),
            ({"error_rate": 1.1}, "INSUFFICIENT_DATA"),
            ({"error_rate": True}, "INSUFFICIENT_DATA"),
            ({"latency_ms": -1}, "INSUFFICIENT_DATA"),
            ({"latency_ms": float("inf")}, "INSUFFICIENT_DATA"),
            ({"request_rate": 0}, "INSUFFICIENT_DATA"),
        ):
            with self.subTest(fields=fields):
                report = study._initial_report("opaque", {**ALERT, **fields})
                self.assertEqual(report["sli_assessment"]["impact"]["status"], expected)
        alert = {key: value for key, value in ALERT.items() if key != "request_rate"}
        report = study._initial_report("opaque", alert)
        self.assertEqual(report["sli_assessment"]["impact"]["status"], "INSUFFICIENT_DATA")

    def test_normal_status_skips_mcp_even_if_observations_indicate_fault(self):
        case = {"alert": ALERT, "environment": "msa", "observations": OBSERVATIONS}
        with (
            patch.object(study, "_audit", return_value=4),
            patch.object(study.subprocess, "Popen") as popen,
        ):
            result = study._inspect(Path("."), "opaque", "integrated", case, None)
        popen.assert_not_called()
        self.assertEqual(result["initial_status"], "NOT_DEGRADED")
        self.assertEqual(result["calls"], [])
        self.assertEqual(result["call_count"], 0)
        self.assertIsNone(result["analysis_update"])

    def _inspect_with_transport(self, mode, alert, used=0):
        case = {"alert": alert, "environment": "msa"}
        fetch = Mock(side_effect=OBSERVATIONS.__getitem__)
        with (
            patch.object(study, "_audit", side_effect=lambda *_: used + fetch.call_count),
            patch.object(study, "_lookup", return_value=[]),
            patch.object(study.subprocess, "Popen"),
            patch.object(study, "SnapshotClient") as client,
        ):
            client.return_value.fetch = fetch
            return study._inspect(Path("."), "opaque", mode, case, None)

    def test_degraded_alert_generates_product_update_and_preserves_active_evidence(self):
        alert = {**ALERT, "latency_ms": 500}
        with patch.object(
            study.report_update, "analysis_update", wraps=study.report_update.analysis_update,
        ) as update:
            integrated = self._inspect_with_transport("integrated", alert)
            active = self._inspect_with_transport("active", alert)
        update.assert_called_once()
        incident_id, report_id, raw = update.call_args.args
        self.assertEqual(incident_id, "opaque")
        self.assertEqual(raw["source_report_id"], report_id)
        self.assertEqual(raw["selection"], {
            "service": "orders", "entrypoint": "gateway", "reason": "unique_leader",
        })
        self.assertEqual(raw["attribution"]["affected_services"], ["gateway"])
        self.assertEqual(integrated["analysis_update"]["report_id"], report_id)
        self.assertTrue(integrated["analysis_update"]["cause_candidates"])
        self.assertEqual(integrated["initial_status"], "DEGRADED")
        self.assertEqual(integrated["call_count"], 4)
        for key in ("ranking", "memory", "observations", "investigation", "calls", "call_count"):
            self.assertEqual(integrated[key], active[key])
        self.assertNotIn("analysis_update", active)
        self.assertNotIn("initial_status", active)

    def test_insufficient_data_uses_remaining_budget_and_preserves_unknown_impact(self):
        alert = {**ALERT, "request_rate": 0}
        result = self._inspect_with_transport("integrated", alert, used=3)
        self.assertEqual(result["initial_status"], "INSUFFICIENT_DATA")
        self.assertEqual(result["used"], 4)
        self.assertEqual(result["calls"], ["metrics"])
        self.assertEqual(result["call_count"], 1)
        self.assertEqual(result["investigation"]["attribution"]["affected_services"], [])
        with self.assertRaisesRegex(study.StudyError, "tool budget exhausted"):
            self._inspect_with_transport("integrated", alert, used=4)
