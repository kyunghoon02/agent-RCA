from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.test_agent_worker_runtime import NOW, config
from tools.run_agent_worker import AgentWorker
from tools.run_investigation_worker import _process_one, _run


class InvestigationProducerTests(unittest.TestCase):
    def test_enqueued_and_duplicate_reports_do_not_run_inline(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                self._check_dispatch(Mock(return_value=accepted), falls_back=False)

    def test_registration_failure_runs_inline(self):
        self._check_dispatch(Mock(side_effect=OSError), falls_back=True)

    def test_synchronous_default_runs_after_analysis_completion(self):
        self._check_dispatch(None, falls_back=True)

    def _check_dispatch(self, enqueue, *, falls_back):
        incident = {"incident_id": "incident", "status": "REPORTED"}
        report = {"report_id": "report", "status": "conclusive", "sli_assessment": {"sli_kind": "latency"}}
        run = SimpleNamespace(incident=incident, report=report, audit=None)
        claim = SimpleNamespace(incident_id="incident", context_id="context", attempt_count=1)
        events = Mock()
        follow_up = events.follow_up
        work = Mock()
        work.complete = events.complete
        if enqueue is not None:
            events.attach_mock(enqueue, "enqueue")
        worker = AgentWorker(
            config(), work, Mock(**{"run.return_value": run}), clock=lambda: NOW,
            investigation=follow_up, enqueue_investigation=enqueue,
        )

        self.assertEqual(worker._process_claim(claim, reaped=0)["status"], "PROCESSED")
        if enqueue is not None:
            enqueue.assert_called_once_with(incident, report)
        if falls_back:
            follow_up.assert_called_once_with(incident, report)
        else:
            follow_up.assert_not_called()
        expected_order = ["complete", "follow_up"]
        if enqueue is not None:
            expected_order = ["enqueue", "follow_up", "complete"] if falls_back else ["enqueue", "complete"]
        self.assertEqual([call[0] for call in events.mock_calls], expected_order)


class InvestigationConsumerTests(unittest.TestCase):
    def setUp(self):
        self.claim = {
            "incident_id": "incident", "incident": {"status": "REPORTED"},
            "report": {"report_id": "report"}, "attempt": 2, "token": "new-token",
        }
        self.queue = Mock(**{"claim.return_value": self.claim, "complete.return_value": True})
        self.investigate = Mock()

    def test_success_acknowledges_with_the_lease_token(self):
        self.assertTrue(_process_one(self.queue, self.investigate, "worker"))
        self.investigate.assert_called_once_with(self.claim["incident"], self.claim["report"])
        self.queue.complete.assert_called_once_with("incident", "new-token")
        self.queue.fail.assert_not_called()

    def test_execution_error_returns_attempt_to_queue_policy(self):
        self.investigate.side_effect = OSError
        self.assertTrue(_process_one(self.queue, self.investigate, "worker"))
        self.queue.fail.assert_called_once_with("incident", "new-token")
        self.queue.complete.assert_not_called()

    def test_acknowledgement_error_allows_lease_recovery_and_interruptible_wait(self):
        self.queue.complete.side_effect = OSError
        stop = Mock(**{"is_set.side_effect": [False, True]})
        _run(self.queue, self.investigate, "worker", stop, 2)
        self.queue.fail.assert_not_called()
        stop.wait.assert_called_once_with(2)

    def test_idle_wait_is_interruptible(self):
        self.queue.claim.return_value = None
        stop = Mock(**{"is_set.side_effect": [False, True]})
        _run(self.queue, self.investigate, "worker", stop, 2)
        self.investigate.assert_not_called()
        stop.wait.assert_called_once_with(2)
