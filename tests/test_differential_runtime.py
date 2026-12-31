import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from incident_platform.investigation_runtime import _investigate


class DifferentialRuntimeTests(unittest.TestCase):
    def setUp(self):
        scope = dict(environment="prod", cluster_id="east", namespace="shop")
        entry = dict(service="checkout", operation="POST /checkout")
        payment = dict(service="payments", operation="POST /charge")
        self.assessment = dict(
            scope, sli_kind="failure_rate", entrypoint=entry, outcome="ASSOCIATED_HOP",
            leading_services=["payments"], hops=[dict(payment, status="ASSOCIATED")],
        )
        self.report = dict(
            sli_assessment=self.assessment,
            fault_localization=dict(
                method="sli-association", status="TOP_N_READY", alerting_api=entry,
                candidates=[dict(api=payment, rank=1)],
            ),
        )
        self.incident = dict(
            incident_id="inc-test", status="REPORTED", alert={"labels": scope.copy()},
            window=dict(incident_start="2026-08-25T03:00:00Z",
                        incident_end="2026-08-25T03:15:00Z"),
        )
        self.differential = dict(enabled=True, latency_threshold_ms=50)
        self.settings = {"differential": self.differential}
        self.config = dict(
            scope, services=dict(checkout={}, payments={}, unrelated={}),
            multi_service={"enabled": True}, deep_probes={"enabled": True},
            investigation=self.settings, prefer_ranked_service=True,
        )
        self.history = Mock()
        self.history.get.return_value = None
        self.history.prior_keys.return_value = []
        self.history.prior_proposals.return_value = []
        self.probe = Mock(return_value=[])
        self.collector = Mock(return_value=dict(status="unavailable", requests=[], http_requests=0))

    def investigate(self):
        self.history.save.reset_mock()
        with patch("incident_platform.deep_probes.build_deep_probes", return_value={}):
            _investigate(
                self.incident, self.report, self.config, "http://prometheus", Mock(), False,
                history_factory=lambda _: self.history,
                probe_factory=lambda *args, **kwargs: {"db:connections": self.probe},
                signal_hint_factory=lambda *args: {}, request_collector=self.collector,
            )
        if self.history.save.called:
            return self.history.save.call_args.kwargs["result"]
        return None

    def test_flag_gates_leave_existing_result_shape(self):
        for settings in (self.config["multi_service"], self.config["deep_probes"], self.differential):
            with self.subTest(settings=settings):
                settings["enabled"] = False
                result = self.investigate()
                self.assertNotIn("differential", result.get("cross_service", {}))
                self.collector.assert_not_called()
                settings["enabled"] = True

    def test_scope_mismatch_or_missing_entrypoint_blocks_collection(self):
        self.incident["alert"]["labels"]["namespace"] = "foreign"
        self.assertIsNone(self.investigate())
        self.incident["alert"]["labels"]["namespace"] = self.config["namespace"]
        del self.config["services"]["checkout"]
        self.assertEqual(self.investigate()["cross_service"]["differential"]["status"], "invalid_config")
        self.collector.assert_not_called()

    def test_failure_rate_comparison_demotes_counterevidence_without_saving_samples(self):
        requests = [
            dict(route="private-route", trace_id="private-id",
                 outcome="error" if affected else "ok",
                 spans=[dict(service="checkout", error=affected),
                        dict(service="payments", error=not affected)])
            for affected in (True, False) for _ in range(5)
        ]
        self.collector.return_value = dict(status="success", requests=requests, http_requests=12)
        result = self.investigate()
        self.collector.assert_called_once()
        args, kwargs = self.collector.call_args
        self.assertEqual(kwargs["entrypoint"], "checkout")
        self.assertEqual(kwargs["services"], ["payments", "checkout"])
        self.assertEqual(kwargs["start"].isoformat(), "2026-08-25T03:00:00+00:00")
        self.assertEqual(kwargs["end"].isoformat(), "2026-08-25T03:15:00+00:00")
        self.assertEqual(args[0]["investigation"]["differential"], dict(enabled=True, max_traces=16))
        self.assertEqual(self.differential["latency_threshold_ms"], 50)
        cross = result["cross_service"]
        self.assertEqual(cross["differential"], dict(status="success", cost=0, http_requests=12))
        checkout, payments = cross["services"]
        self.assertEqual((checkout["service"], checkout["rank"]), ("checkout", 1))
        self.assertEqual((payments["service"], payments["rank"]), ("payments", 2))
        self.assertEqual(payments["ranking"]["status"], "counterevidence")
        self.assertEqual(payments["differential"]["error"]["status"], "negative")
        self.assertNotIn("private-", json.dumps(result))

    def test_latency_requires_threshold_and_preserves_rank_for_small_cohort(self):
        self.assessment["sli_kind"] = "latency"
        self.differential["latency_threshold_ms"] = 0
        invalid = self.investigate()["cross_service"]
        self.assertEqual(invalid["differential"]["status"], "invalid_config")
        self.collector.assert_not_called()
        self.differential["latency_threshold_ms"] = 50
        self.collector.return_value = dict(status="success", requests=[], http_requests=2)
        insufficient = self.investigate()["cross_service"]
        self.assertEqual(insufficient["differential"]["status"], "insufficient")
        self.assertEqual(
            self.collector.call_args.args[0]["investigation"]["differential"]["latency_threshold_ms"], 50,
        )
        self.assertEqual(
            [(row["service"], row["rank"]) for row in insufficient["services"]],
            [(row["service"], row["rank"]) for row in invalid["services"]],
        )
        self.assertTrue(all("ranking" not in row for row in insufficient["services"]))

    def test_cap_requires_explicit_cost_and_full_reservation(self):
        self.settings["priority"] = dict(enabled=True, max_total_cost=3)
        self.differential["max_traces"] = 2
        self.assertEqual(self.investigate()["cross_service"]["differential"]["status"], "invalid_config")
        self.differential["cost_per_request"] = 1
        self.assertEqual(self.investigate()["cross_service"]["differential"]["status"], "budget_exceeded")
        self.collector.assert_not_called()

    def test_latency_uses_slow_successful_requests_for_ranking(self):
        self.assessment["sli_kind"] = "latency"
        self.collector.return_value = dict(
            status="success", http_requests=12,
            requests=[
                dict(route="checkout", outcome="ok", duration_ms=duration,
                     spans=[dict(service="checkout", error=False,
                                 duration_ms=duration, self_ms=duration),
                            dict(service="payments", error=False, duration_ms=6, self_ms=6)])
                for duration in (65, 45) for _ in range(5)
            ],
        )
        cross = self.investigate()["cross_service"]
        self.assertEqual(cross["differential"]["status"], "success")
        checkout, payments = cross["services"]
        self.assertEqual(checkout["service"], "checkout")
        self.assertEqual(checkout["differential"]["latency"]["status"], "positive")
        self.assertEqual(payments["differential"]["latency"]["status"], "neutral")

    def test_failure_cost_limits_real_investigator(self):
        self.settings["priority"] = dict(enabled=True, max_total_cost=4)
        self.differential.update(max_traces=2, cost_per_request=1)
        self.collector.return_value = dict(status="failed", requests=[], http_requests=3)
        cross = self.investigate()["cross_service"]
        self.assertEqual(cross["differential"], dict(status="failed", cost=3, http_requests=3))
        self.probe.assert_not_called()

        self.collector.return_value["http_requests"] = 2
        self.investigate()
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.settings["priority"]["max_total_cost"], 4)

    def test_exception_reserves_worst_case_and_preserves_existing_rank(self):
        self.settings["priority"] = dict(enabled=True, max_total_cost=4)
        self.differential.update(max_traces=2, cost_per_request=1)
        self.collector.side_effect = TimeoutError("private provider data")
        cross = self.investigate()["cross_service"]
        self.assertEqual(cross["differential"], dict(status="failed", cost=4, http_requests=4))
        self.assertEqual([row["service"] for row in cross["services"]], ["payments", "checkout"])
        self.assertTrue(all("ranking" not in row for row in cross["services"]))
        self.probe.assert_not_called()

    def test_optional_modules_share_entrypoint_baselines_and_save_only_bounded_evidence(self):
        self.assessment["sli_kind"] = "latency"
        baseline_settings = dict(enabled=True, artifact_path="private-artifact")
        self.differential.update(route_baselines=baseline_settings, segments={"enabled": True})
        resolved = {"private-route": {"latency_threshold_ms": 70}}
        resolve = Mock(return_value=resolved)
        requests = [dict(route="private-route", trace_id="private-id")]
        self.collector.return_value = dict(status="success", requests=requests, http_requests=3)
        segment = Mock(return_value=[{"affected_count": 5}] * 20)
        modules = {
            "incident_platform.route_baseline": SimpleNamespace(resolve_baselines=resolve),
            "incident_platform.request_segments": SimpleNamespace(compare_segments=segment),
        }
        with patch.dict(sys.modules, modules), patch(
            "incident_platform.differential_runtime.compare_requests", return_value={}
        ) as compare:
            result = self.investigate()
        args, kwargs = self.collector.call_args
        resolve.assert_called_once_with(
            baseline_settings, scope=dict(environment="prod", cluster_id="east", namespace="shop",
                                          service="checkout"), start=kwargs["start"],
        )
        self.assertIsNotNone(kwargs["start"].utcoffset())
        self.assertEqual(args[0]["investigation"]["differential"]["_resolved_baselines"], resolved)
        compare.assert_called_once_with(requests, services=ANY,
                                        latency_threshold_ms=50, route_baselines=resolved)
        self.assertEqual(list(compare.call_args.kwargs["services"]), ["payments", "checkout"])
        segment.assert_called_once_with(requests, latency_threshold_ms=50, route_baselines=resolved)
        summary = result["cross_service"]["differential"]
        self.assertEqual(summary["route_baseline_status"], "resolved")
        self.assertEqual(summary["segments"], [{"affected_count": 5}] * 16)
        self.assertEqual(summary["http_requests"], 3)
        self.assertNotIn("_resolved_baselines", self.differential)
        self.assertNotIn("private-", json.dumps(result))

    def test_optional_module_failures_preserve_global_comparison_and_budget(self):
        self.assessment["sli_kind"] = "latency"
        self.differential.update(route_baselines={"enabled": True}, segments={"enabled": True},
                                 max_traces=2, cost_per_request=1)
        self.settings["priority"] = dict(enabled=True, max_total_cost=4)
        self.collector.return_value = dict(status="success", requests=[], http_requests=2)
        modules = {
            "incident_platform.route_baseline": SimpleNamespace(
                resolve_baselines=Mock(side_effect=ValueError("private artifact"))
            ),
            "incident_platform.request_segments": SimpleNamespace(
                compare_segments=Mock(side_effect=ValueError("private sample"))
            ),
        }
        with patch.dict(sys.modules, modules), patch(
            "incident_platform.differential_runtime.compare_requests", return_value={}
        ) as compare:
            summary = self.investigate()["cross_service"]["differential"]
        compare.assert_called_once_with([], services=ANY, latency_threshold_ms=50)
        self.assertNotIn("_resolved_baselines", self.collector.call_args.args[0]["investigation"]["differential"])
        self.assertEqual(summary, dict(status="insufficient", cost=2, http_requests=2,
                                       route_baseline_status="unavailable", segments=[]))
        self.assertEqual(self.settings["priority"]["max_total_cost"], 4)

    def test_failure_rate_does_not_resolve_latency_baselines(self):
        self.differential.update(route_baselines={"enabled": True}, segments={"enabled": True})
        self.collector.return_value = dict(status="success", requests=[], http_requests=2)
        resolve = Mock()
        segment = Mock(return_value=[])
        modules = {
            "incident_platform.route_baseline": SimpleNamespace(resolve_baselines=resolve),
            "incident_platform.request_segments": SimpleNamespace(compare_segments=segment),
        }
        with patch.dict(sys.modules, modules):
            self.investigate()
        resolve.assert_not_called()
        segment.assert_called_once_with([], latency_threshold_ms=None, route_baselines=None)
        collector_settings = self.collector.call_args.args[0]["investigation"]["differential"]
        self.assertNotIn("latency_threshold_ms", collector_settings)
        self.assertNotIn("_resolved_baselines", collector_settings)
