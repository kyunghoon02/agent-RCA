from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from incident_platform.investigation_runtime import (
    _investigate,
    investigation_from_environment,
)
from tests.test_agent_worker_runtime import NOW, config
from tools.run_agent_worker import AgentWorker
from tools.run_investigation_worker import _process_one


class InvestigationRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(environment="prod", cluster_id="east", namespace="shop")
        self.config = dict(self.scope, services={"checkout": {}})
        self.incident = {
            "incident_id": "inc-test",
            "status": "REPORTED",
            "alert": {"labels": dict(self.scope)},
            "window": {
                "incident_start": "2026-08-25T12:00:00+09:00",
                "incident_end": "2026-08-25T03:15:00Z",
            },
        }
        self.report = {
            "report_id": "rpt-test",
            "status": "inconclusive",
            "sli_assessment": {
                "cluster_id": "east",
                "namespace": "shop",
                "sli_kind": "latency",
                "entrypoint": {"service": "checkout"},
            },
        }
        self.history = Mock()
        self.history.get.return_value = None
        self.history.prior_keys.return_value = ["prior"]
        self.history.prior_proposals.return_value = [{"proposal": "reviewed"}]
        self.probes = Mock(return_value={"probe": object()})
        self.signal_hints = Mock(return_value={"probe": {"signal": "latency"}})
        self.investigator = Mock(return_value={"outcome": "unresolved"})
        self.planner = Mock()

    def run_investigation(self, model_enabled=False):
        _investigate(
            self.incident, self.report, self.config, "http://prometheus:9090",
            Mock(), model_enabled, history_factory=Mock(return_value=self.history),
            probe_factory=self.probes, investigator=self.investigator,
            planner_factory=self.planner,
            signal_hint_factory=self.signal_hints,
        )

    def test_investigation_uses_utc_window_and_exact_history_scope(self):
        self.run_investigation()
        start = datetime(2026, 8, 25, 3, 0, tzinfo=timezone.utc)
        end = datetime(2026, 8, 25, 3, 15, tzinfo=timezone.utc)
        identity = dict(self.scope, incident_id="inc-test", service="checkout", symptom="latency")
        self.history.prior_keys.assert_called_once_with(**identity, before=start)
        self.history.prior_proposals.assert_called_once_with(**identity, before=start)
        self.probes.assert_called_once_with(
            self.config, service="checkout", start=start, end=end,
            prometheus_url="http://prometheus:9090",
        )
        self.investigator.assert_called_once_with(
            service="checkout", start=start, end=end, probes=self.probes.return_value,
            prior_keys=["prior"], planner=None, signal_hints=self.signal_hints.return_value,
            prior_proposals=self.history.prior_proposals.return_value,
        )
        self.signal_hints.assert_called_once_with(self.config, "checkout", ["probe"])
        self.planner.assert_not_called()
        self.history.save.assert_called_once_with(
            **identity, result={
                "outcome": "unresolved",
                "selection": dict(service="checkout", entrypoint="checkout", reason="entrypoint"),
                "source_report_id": "rpt-test",
            },
        )

    def test_history_result_omits_source_for_report_without_id(self):
        del self.report["report_id"]
        self.run_investigation()
        self.assertNotIn("source_report_id", self.history.save.call_args.kwargs["result"])

    def ranked_report(self):
        from incident_platform.fault_localization import association_localization

        assessment = self.report["sli_assessment"]
        assessment["entrypoint"]["operation"] = "POST /checkout"
        assessment.update(outcome="ASSOCIATED_HOP", leading_services=["payments"], hops=[{
            "service": "payments", "operation": "POST /charge", "status": "ASSOCIATED",
            "correlation": 0.9, "path": [assessment["entrypoint"]], "evidence_ids": ["ev-1"],
        }])
        self.report["fault_localization"] = association_localization(
            assessment, {"state_paths": [], "source_entity": {}},
        )
        self.config["prefer_ranked_service"] = True
        self.config["services"]["payments"] = []
        return assessment, self.report["fault_localization"]

    def test_unique_ranked_service_uses_its_own_probes_and_history(self):
        self.ranked_report()
        self.run_investigation()
        self.assertEqual(self.probes.call_args.kwargs["service"], "payments")
        self.assertEqual(self.history.prior_keys.call_args.kwargs["service"], "payments")
        self.assertEqual(self.history.prior_proposals.call_args.kwargs["service"], "payments")
        self.assertEqual(self.history.save.call_args.kwargs["service"], "payments")
        self.assertEqual(self.history.save.call_args.kwargs["result"]["selection"], {
            "service": "payments", "entrypoint": "checkout", "reason": "unique_leader",
        })
        self.investigator.assert_called_once()

    def test_multi_service_uses_report_ranking_and_isolates_probe_failures(self):
        from incident_platform.fault_localization import association_localization

        assessment, _ = self.ranked_report()
        self.config["multi_service"] = {"enabled": True}
        self.config["services"].update(inventory=[], foreign=[], catalog=[])
        impact = dict(status="DEGRADED", kind="latency", onset_at="2026-08-25T03:02:00Z")
        assessment["impact"] = impact
        payments = assessment["hops"][0]
        payments["signal"] = {**impact, "onset_at": "2026-08-25T03:00:00Z"}
        for service in ("foreign", "inventory", "catalog"):
            assessment["hops"].append({**payments, "service": service})
        assessment["propagation"] = {
            "onset_tolerance_seconds": 30,
            "links": [{
                "caller": assessment["entrypoint"],
                "callee": {"service": "payments", "operation": payments["operation"]},
                "relation": "CALLEE_BEFORE_CALLER",
            }],
        }
        localization = association_localization(assessment, {"state_paths": [], "source_entity": {}})
        localization["candidates"][1]["entity"] = {"name": "foreign", "cluster_id": "west"}
        self.report["fault_localization"] = localization

        def investigate(**kwargs):
            service = kwargs["service"]
            if service == "inventory":
                raise OSError("unavailable")
            return {
                "findings": [{"level": "likely", "title": service}],
                "observations": [{"peak_at": "2026-08-25T03:14:00Z"}],
                "probe_keys": [service],
            }

        self.investigator.side_effect = investigate
        with self.assertLogs("incident_platform.cross_service_investigation", level="WARNING"):
            self.run_investigation()
        budgets = {
            call.kwargs["service"]: call.kwargs["max_probes"]
            for call in self.investigator.call_args_list
        }
        self.assertEqual(budgets, {"payments": 3, "checkout": 3, "inventory": 2})
        result = self.history.save.call_args.kwargs["result"]
        self.assertEqual(result["probe_keys"], ["payments"])
        self.assertEqual([finding["title"] for finding in result["findings"]], ["payments"])
        rows = {row["service"]: row for row in result["cross_service"]["services"]}
        self.assertEqual(rows["payments"]["rank"], 1)
        self.assertEqual(rows["payments"]["onset"], "2026-08-25T03:00:00+00:00")
        self.assertEqual(rows["checkout"]["role"], "possible_propagation")
        self.assertEqual(rows["inventory"]["findings"], [])
        self.assertEqual(result["cross_service"]["relations"], [{
            "source": "payments", "target": "checkout", "reason": "earlier_callee_onset",
        }])
        self.history.get.return_value = result
        self.run_investigation()
        self.assertEqual(self.investigator.call_count, 3)
        self.history.save.assert_called_once()

    def test_attribution_distinguishes_degraded_entrypoint_from_investigated_service(self):
        assessment, _ = self.ranked_report()
        self.investigator.return_value = {"attribution": {
            "investigated_service": "payments", "affected_services": [],
            "cause_candidates": [],
        }}
        for status, kind, expected in (
            ("DEGRADED", "latency", ["checkout"]),
            ("INSUFFICIENT_DATA", "latency", []),
            ("DEGRADED", "failure_rate", []),
        ):
            with self.subTest(status=status, kind=kind):
                assessment["impact"] = {"status": status, "kind": kind}
                self.run_investigation()
                attribution = self.history.save.call_args.kwargs["result"]["attribution"]
                self.assertEqual(attribution, {
                    "investigated_service": "payments", "affected_services": expected,
                    "cause_candidates": [],
                })

    def test_ranking_falls_back_for_ineligible_or_conflicting_leaders(self):
        for case in ("disabled", "tie", "unconfigured", "insufficient", "scope", "report_tie"):
            with self.subTest(case=case):
                assessment, localization = self.ranked_report()
                if case == "disabled":
                    del self.config["prefer_ranked_service"]
                elif case == "tie":
                    assessment.update(outcome="TIED_HOPS", leading_services=["payments", "other"])
                elif case == "unconfigured":
                    del self.config["services"]["payments"]
                elif case == "insufficient":
                    assessment["outcome"] = "INSUFFICIENT_TELEMETRY"
                elif case == "scope":
                    localization["candidates"][0]["entity"] = {
                        "cluster_id": "west", "name": "payments", "namespace": "shop",
                    }
                elif case == "report_tie":
                    localization["candidates"].append({"rank": 1, "api": {"service": "other"}})
                self.run_investigation()
                self.assertEqual(self.history.save.call_args.kwargs["result"]["selection"], {
                    "service": "checkout", "entrypoint": "checkout", "reason": "entrypoint",
                })

    def test_optional_lookup_failures_leave_probes_available(self):
        self.history.prior_keys.side_effect = OSError("unavailable")
        self.history.prior_proposals.side_effect = OSError("unavailable")
        self.signal_hints.side_effect = ValueError("unavailable")
        with self.assertLogs("incident_platform.investigation_runtime", level="WARNING"):
            self.run_investigation()
        call = self.investigator.call_args.kwargs
        self.assertEqual(call["prior_keys"], [])
        self.assertEqual(call["prior_proposals"], [])
        self.assertEqual(call["signal_hints"], {})
        self.assertIs(call["probes"], self.probes.return_value)
        self.history.save.assert_called_once()

    def test_conflicting_scopes_skip_even_when_single_scope_is_set(self):
        self.config["single_scope"] = True
        self.incident["alert"]["labels"]["cluster"] = "west"
        self.run_investigation()
        self.history.get.assert_not_called()
        self.probes.assert_not_called()

    def test_missing_scope_requires_single_scope_declaration(self):
        del self.incident["alert"]["labels"]["environment"]
        self.run_investigation()
        self.history.get.assert_not_called()
        self.config["single_scope"] = True
        self.run_investigation(model_enabled=True)
        self.planner.assert_called_once_with()
        self.assertIs(self.investigator.call_args.kwargs["planner"], self.planner.return_value)

    def test_incomplete_window_and_existing_result_skip_probes(self):
        self.history.get.return_value = {"outcome": "unresolved"}
        self.run_investigation()
        self.history.get.assert_called_once_with("inc-test")
        self.history.reset_mock()
        self.incident["window"]["incident_end"] = None
        self.run_investigation()
        self.history.get.assert_not_called()
        self.probes.assert_not_called()

    def test_firing_alert_uses_the_persisted_report_timestamp(self):
        self.incident["window"]["incident_end"] = None
        self.report["generated_at"] = "2026-08-25T03:10:00Z"
        self.run_investigation()
        self.assertEqual(
            self.probes.call_args.kwargs["end"],
            datetime(2026, 8, 25, 3, 10, tzinfo=timezone.utc),
        )

    def test_opt_in_requires_config_and_endpoint(self):
        for environment in ({}, {"ACTIVE_INVESTIGATION_CONFIG": "absent.json"},
                            {"PROMETHEUS_URL": "http://prometheus:9090"}):
            self.assertIsNone(investigation_from_environment(environment, Mock()))

    def test_queued_reports_apply_current_policy(self):
        follow_up = investigation_from_environment(
            {
                "ACTIVE_INVESTIGATION_CONFIG": "scope.json",
                "PROMETHEUS_URL": "http://prometheus:9090",
            },
            Mock(),
        )
        for status, root_cause, eligible in (
            ("DEGRADED", {"cause_id": "cause"}, False),
            ("NOT_DEGRADED", None, False),
            ("INSUFFICIENT_DATA", None, True),
        ):
            with self.subTest(status=status, root_cause=root_cause):
                self.report["sli_assessment"]["impact"] = {"status": status}
                self.report["root_cause"] = root_cause
                queue = Mock()
                queue.claim.return_value = {
                    "incident_id": "inc-test", "token": "lease", "attempt": 1,
                    "incident": self.incident, "report": self.report,
                }
                with (
                    patch("tools.run_investigation_worker._emit"),
                    patch("incident_platform.investigation_runtime.Path.read_text", return_value="{}") as read,
                    patch("incident_platform.investigation_runtime._investigate") as investigate,
                ):
                    self.assertTrue(_process_one(queue, follow_up, "worker"))
                queue.complete.assert_called_once_with("inc-test", "lease")
                queue.fail.assert_not_called()
                self.assertEqual(read.call_count, int(eligible))
                self.assertEqual(investigate.call_count, int(eligible))

    def test_synchronous_follow_up_preserves_completed_report(self):
        for async_enabled, status, root_cause, eligible in (
            (False, "DEGRADED", {"cause_id": "cause"}, False),
            (False, "NOT_DEGRADED", None, False),
            (False, "INSUFFICIENT_DATA", None, True),
            (True, "INSUFFICIENT_DATA", None, False),
        ):
            with self.subTest(async_enabled=async_enabled, status=status, root_cause=root_cause):
                self.report["sli_assessment"]["impact"] = {"status": status}
                self.report["root_cause"] = root_cause
                agent, work, investigation = Mock(), Mock(), Mock()
                agent.run.return_value = SimpleNamespace(
                    report=self.report, audit=None, incident=self.incident,
                )
                claim = SimpleNamespace(incident_id="inc-test", context_id="ctx-test", attempt_count=1)
                worker = AgentWorker(
                    config(investigation_async=async_enabled), work, agent,
                    clock=lambda: NOW, investigation=investigation,
                )

                result = worker._process_claim(claim, reaped=0)

                self.assertEqual(result["status"], "PROCESSED")
                self.assertEqual(result["report_id"], "rpt-test")
                work.complete.assert_called_once_with(claim, now=NOW, outcome="SUCCEEDED")
                self.assertEqual(investigation.call_count, int(eligible))

    def test_follow_up_failure_cannot_fail_completed_work(self):
        work = Mock()
        agent = Mock()
        agent.run.return_value = SimpleNamespace(
            report=self.report, audit=None, incident=self.incident,
        )
        claim = SimpleNamespace(incident_id="inc-test", context_id="ctx-test", attempt_count=1)

        investigation = Mock(side_effect=OSError("unavailable"))
        order = Mock()
        order.attach_mock(agent.run, "report")
        order.attach_mock(work.complete, "complete")
        order.attach_mock(investigation, "investigation")
        worker = AgentWorker(config(), work, agent, clock=lambda: NOW, investigation=investigation)
        with self.assertLogs("tools.run_agent_worker", level="WARNING"):
            result = worker._process_claim(claim, reaped=0)
        self.assertEqual([call[0] for call in order.mock_calls], ["report", "complete", "investigation"])
        investigation.assert_called_once_with(self.incident, self.report)
        self.assertEqual(result["status"], "PROCESSED")
        self.assertEqual(result["report_id"], "rpt-test")
        work.fail.assert_not_called()
