from contextlib import contextmanager
from itertools import count
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation.live_lab import run


class LiveRunTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        self.options = SimpleNamespace(
            environment="msa", output=self.output, duration=15, live_active=False, chaos_file=None,
        )
        self.events = []

    def records(self, path):
        return [json.loads(line) for line in (self.output / path).read_text(encoding="utf-8").splitlines()]

    def fake_scope(self, name, value=None):
        @contextmanager
        def scope(*_):
            self.events.append(f"{name}:start")
            try:
                yield value
            finally:
                self.events.append(f"{name}:stop")

        return scope

    def fake_recovery(self):
        self.events.append("recovery")
        return [1.0, 2.0, 3.0]

    def mock_lab(self):
        traffic = SimpleNamespace(alert=lambda *_: {
            "service": "gateway", "operation": "checkout", "error_rate": 1.0,
            "latency_ms": 403.0, "request_rate": 4.0,
        })
        patches = patch.multiple(
            run, Traffic=self.fake_scope("traffic", traffic), compose_delay=self.fake_scope("delay"),
            pg_lock=self.fake_scope("lock", 42), recovery=self.fake_recovery,
            require_waiter=lambda pid: self.events.append(f"waiter:{pid}"),
        )
        patches.start()
        self.addCleanup(patches.stop)
        clock = patch.object(run.time, "sleep")
        clock.start()
        self.addCleanup(clock.stop)
        epoch = patch.object(run.time, "time", side_effect=count(100, 15))
        epoch.start()
        self.addCleanup(epoch.stop)

    def query(self, tool, environment, start, end):
        self.assertEqual(environment, self.options.environment)
        self.assertLess(start, end)
        self.assertNotIn("lock:stop", self.events)
        self.assertNotIn("delay:stop", self.events)
        self.events.append(tool)
        return {"waits": [{"holder_pid": 42}]} if tool == "locks" else {"services": {}}

    def test_combined_collects_in_window_and_live_active_before_cleanup(self):
        self.mock_lab()
        self.options.live_active = True

        def active(alert, environment, fetch):
            self.assertEqual(alert["request_rate"], 4.0)
            self.assertEqual(environment, "msa")
            self.events.append("active")
            return fetch("locks")

        with patch.dict(sys.modules, {"evaluation.live_lab.study": SimpleNamespace(run_live_active=active)}):
            self.assertTrue(run.run_case(self.options, "combined", self.query))
        self.assertEqual(self.events, [
            "traffic:start", "delay:start", "lock:start", "waiter:42", "waiter:42",
            "locks", "metrics", "logs", "traces", "active", "waiter:42", "locks",
            "lock:stop", "delay:stop", "traffic:stop", "recovery",
        ])
        case, = self.records("cases.jsonl")
        answer, = self.records("private/truth.jsonl")
        check, = self.records("private/checks.jsonl")
        active_record, = self.records("private/live-active.jsonl")
        self.assertEqual(case["case_id"], answer["case_id"])
        self.assertEqual(case["case_id"], check["case_id"])
        self.assertEqual(case["case_id"], active_record["case_id"])
        self.assertEqual(set(case), {"case_id", "environment", "alert", "observations"})
        self.assertEqual(answer["services"], ["db", "profile"])
        self.assertEqual(check["recovery_ms"], [1.0, 2.0, 3.0])

    def test_backend_error_is_recorded_and_faults_are_undone(self):
        self.mock_lab()

        def query(tool, *_):
            if tool == "traces":
                return {"error": "backend unavailable"}
            return self.query(tool, *_)

        with patch.object(sys, "stderr"):
            self.assertFalse(run.run_case(self.options, "combined", query))
        self.assertEqual(self.events[-4:], ["lock:stop", "delay:stop", "traffic:stop", "recovery"])
        check, = self.records("private/checks.jsonl")
        self.assertIn("traces probe failed", check["error"])
        self.assertFalse((self.output / "cases.jsonl").exists())

    def test_recovery_requires_three_consecutive_successes_under_threshold(self):
        samples = [
            run.Sample(0, 20, True), run.Sample(0, 600, True), run.Sample(0, 20, False),
            run.Sample(0, 31, True), run.Sample(0, 32, True), run.Sample(0, 33, True),
        ]
        with patch.object(run, "checkout", side_effect=samples), patch.object(run.time, "sleep"):
            self.assertEqual(run.recovery(), [31, 32, 33])

    def test_failed_compose_injection_attempts_base_recreation(self):
        with patch.object(run, "command", side_effect=[RuntimeError("injection failed"), ""]) as command:
            with self.assertRaisesRegex(RuntimeError, "injection failed"), run.compose_delay("mono"):
                self.fail("Failed injection entered the body")
        inject, restore = [entry.args[0] for entry in command.call_args_list]
        self.assertEqual(inject[:8], restore[:8])
        self.assertEqual(inject[10:], restore[8:])
        self.assertEqual(restore[-1], "monolith")
        self.assertEqual(len(inject), len(restore) + 2)

    def test_k8s_cleanup_uses_only_scoped_config_after_failed_wait(self):
        manifest = self.output / "chaos.yaml"
        manifest.write_text("""
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: original
spec:
  action: delay
  selector:
    labelSelectors:
      app: profile
  mode: all
  direction: to
  target:
    mode: all
    selector:
      labelSelectors:
        app: orders
  delay:
    latency: 750ms
""", encoding="utf-8")
        with patch.object(run, "command", side_effect=["", RuntimeError("wait failed"), ""]) as command:
            with self.assertRaisesRegex(RuntimeError, "wait failed"), run.k8s_delay(manifest):
                self.fail("Failed wait entered the body")
        apply, wait, delete = command.call_args_list
        args = apply.args[0]
        self.assertEqual(args[1], "--kubeconfig")
        self.assertEqual(Path(args[2]).parts[-2:], ("rca-live-lab", "kubeconfig"))
        self.assertEqual(args[3:7], ["--context", "kind-rca-live-lab", "--namespace", "rca-live"])
        payload = json.loads(apply.kwargs["payload"])
        self.assertEqual(payload["spec"]["selector"]["namespaces"], ["rca-live"])
        self.assertEqual(payload["spec"]["target"]["selector"]["namespaces"], ["rca-live"])
        resource = f"networkchaos/{payload['metadata']['name']}"
        self.assertIn(resource, wait.args[0])
        self.assertIn(resource, delete.args[0])

    def test_cli_can_rerun_one_case(self):
        with patch.object(run, "run_case", return_value=True) as run_case, patch.dict(
            sys.modules, {"evaluation.live_lab.probes": SimpleNamespace(query=self.query)},
        ):
            self.assertEqual(run.main([
                "--environment", "msa", "--output", str(self.output), "--scenario", "pg-lock",
            ]), 0)
        run_case.assert_called_once()
        self.assertEqual(run_case.call_args.args[1], "pg-lock")
