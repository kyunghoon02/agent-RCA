from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from incident_platform.investigation_runtime import (
    _investigate,
    investigation_from_environment,
)
from tests.test_agent_worker_runtime import NOW, config
from tools.run_agent_worker import AgentWorker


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
        self.probes = Mock(return_value={"probe": object()})
        self.investigator = Mock(return_value={"outcome": "unresolved"})
        self.planner = Mock()

    def run_investigation(self, model_enabled=False):
        _investigate(
            self.incident, self.report, self.config, "http://prometheus:9090",
            Mock(), model_enabled, history_factory=Mock(return_value=self.history),
            probe_factory=self.probes, investigator=self.investigator,
            planner_factory=self.planner,
        )

    def test_investigation_uses_utc_window_and_exact_history_scope(self):
        self.run_investigation()
        start = datetime(2026, 8, 25, 3, 0, tzinfo=timezone.utc)
        end = datetime(2026, 8, 25, 3, 15, tzinfo=timezone.utc)
        identity = dict(self.scope, incident_id="inc-test", service="checkout", symptom="latency")
        self.history.prior_keys.assert_called_once_with(**identity, before=start)
        self.probes.assert_called_once_with(
            self.config, service="checkout", start=start, end=end,
            prometheus_url="http://prometheus:9090",
        )
        self.investigator.assert_called_once_with(
            service="checkout", start=start, end=end, probes=self.probes.return_value,
            prior_keys=["prior"], planner=None,
        )
        self.planner.assert_not_called()
        self.history.save.assert_called_once_with(**identity, result=self.investigator.return_value)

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
