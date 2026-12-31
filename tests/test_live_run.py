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

    def mock_lab(self, error_rate=1.0):
        traffic = SimpleNamespace(alert=lambda *_: {
            "service": "gateway", "operation": "checkout", "error_rate": error_rate,
            "latency_ms": 422.0, "request_rate": 4.0,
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
        if tool == "logs":
            primary = {"dependency": "db", "error": "LockNotAvailable"}
            timeout = {"dependency": "profile", "error": "timeout"}
            return {"services": {"orders": {"errors": [{
                **primary, "operation": "/checkout", "status": 503, "failures": [primary, timeout],
            }]}}}
        return {"waits": [{"holder_pid": 42}]} if tool == "locks" else {"services": {}}

    def test_profile_timeout_caps_checkout_latency_below_injected_delay(self):
        self.mock_lab()
        self.options.environment = "mono"

        def query(tool, *args):
            result = self.query(tool, *args)
            if tool == "logs":
                result = {"services": {"monolith": {"errors": [{
                    "operation": "/checkout", "status": 503, "dependency": "profile", "error": "timeout",
                }]}}}
            return result

        self.assertTrue(run.run_case(self.options, "profile-delay", query, run.Trial(1, 4, 945)))
        check, = self.records("private/checks.jsonl")
        self.assertEqual(check["observed_latency_ms"], 422.0)
        self.assertEqual(check["profile_delay_ms"], 945)

    def test_profile_delay_rejects_unrelated_checkout_errors_in_both_scenarios(self):
        self.mock_lab()

        def query(tool, *args):
            result = self.query(tool, *args)
            if tool == "logs":
                result["services"]["orders"]["errors"][0]["failures"][1]["error"] = "http_error"
            return result

        for scenario in ("profile-delay", "combined"):
            with self.subTest(scenario=scenario), patch.object(sys, "stderr"):
                self.events.clear()
                self.assertFalse(run.run_case(self.options, scenario, query))
        for check in self.records("private/checks.jsonl"):
            self.assertEqual(check["failed_stage"], "validation")
            self.assertIn("profile timeout", check["error"])
        self.assertFalse((self.output / "cases.jsonl").exists())

    def test_profile_delay_requires_measured_checkout_errors(self):
        self.mock_lab(error_rate=0.0)
        with patch.object(sys, "stderr"):
            self.assertFalse(run.run_case(self.options, "profile-delay", self.query))
        check, = self.records("private/checks.jsonl")
        self.assertIn("Expected checkout errors", check["error"])

    def test_combined_collects_in_window_and_live_active_before_cleanup(self):
        self.mock_lab()
        self.options.live_active = True

        def active(alert, environment, fetch):
            self.assertEqual(alert["request_rate"], 4.0)
            self.assertEqual(environment, "msa")
            self.events.append("active")
            return fetch("locks")

        with patch.dict(sys.modules, {"evaluation.live_lab.study": SimpleNamespace(run_live_active=active)}):
            self.assertTrue(run.run_case(self.options, "combined", self.query, run.Trial(1, 4, 945)))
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
        self.assertEqual((check["status"], check["failed_stage"]), ("failed", "collection"))
        self.assertFalse((self.output / "cases.jsonl").exists())

    def test_expanded_plan_is_seeded_and_rotates_intensity(self):
        scenarios = list(run.ALL_SCENARIOS)
        plan = list(run.plan_trials(scenarios, 3, -42, expanded=True))
        self.assertEqual(plan, list(run.plan_trials(scenarios, 3, -42, expanded=True)))
        for repeat in range(1, 4):
            self.assertCountEqual([name for name, trial in plan if trial.repeat == repeat], scenarios)
        delays = [trial.delay_ms for name, trial in plan if name == "profile-delay"]
        self.assertGreater(len(set(delays)), 1)
        for name, trial in plan:
            if name == "load-spike":
                self.assertGreaterEqual(trial.request_rate, 12)
            if name == "low-load":
                self.assertLessEqual(trial.request_rate, 1.25)

    def test_cache_outage_restores_owned_container_on_collection_failure(self):
        container_id = "a" * 64
        inspection = json.dumps([{
            "Id": container_id,
            "Config": {"Labels": {
                "com.docker.compose.project": "rca-live", "com.docker.compose.service": "cache",
            }},
            "State": {"Running": True},
        }])
        with patch.object(run, "command", side_effect=[container_id, inspection, "", "false", ""]) as command:
            with self.assertRaisesRegex(RuntimeError, "probe failed"), run.compose_cache_outage():
                raise RuntimeError("probe failed")
        calls = [entry.args[0] for entry in command.call_args_list]
        self.assertEqual(calls[0][2:4], ["-p", "rca-live"])
        self.assertEqual(calls[-3], ["docker", "container", "stop", container_id])
        self.assertEqual(calls[-1], ["docker", "container", "start", container_id])

    def test_cache_outage_rejects_container_from_another_project(self):
        inspection = json.dumps([{
            "Id": "other-id",
            "Config": {"Labels": {
                "com.docker.compose.project": "other", "com.docker.compose.service": "cache",
            }},
            "State": {"Running": True},
        }])
        with patch.object(run, "command", side_effect=["other-id", inspection]) as command:
            with self.assertRaisesRegex(RuntimeError, "ownership"), run.compose_cache_outage():
                self.fail("Unowned container entered the body")
        self.assertEqual(command.call_count, 2)

    def test_profile_outage_checks_stopped_state_and_restores_original_container(self):
        container_id = "b" * 64
        inspection = json.dumps([{
            "Id": container_id,
            "Config": {"Labels": {
                "com.docker.compose.project": "rca-live", "com.docker.compose.service": "profile",
            }},
            "State": {"Running": True},
        }])
        with patch.object(run, "command", side_effect=[
            container_id, inspection, "", "false", "true", "",
        ]) as command:
            with self.assertRaisesRegex(RuntimeError, "restarted during the outage"):
                with run._compose_outage("profile"):
                    pass
        calls = [call.args[0] for call in command.call_args_list]
        self.assertEqual(calls[0][-5:], ["--profile", "msa", "ps", "-q", "profile"])
        self.assertEqual(calls[2], ["docker", "container", "stop", container_id])
        self.assertEqual(calls[-1], ["docker", "container", "start", container_id])

    def test_unhealthy_control_is_excluded_before_collection(self):
        self.mock_lab()
        with patch.object(sys, "stderr"):
            self.assertFalse(run.run_case(self.options, "load-spike", self.query, run.Trial(2, 14)))
        check, = self.records("private/checks.jsonl")
        self.assertEqual(check["repeat"], 2)
        self.assertEqual(check["request_rate"], 14)
        self.assertEqual(check["failed_stage"], "validation")
        self.assertFalse((self.output / "cases.jsonl").exists())

    def test_cache_case_records_truth_after_recovery(self):
        self.mock_lab()
        with patch.object(run, "compose_cache_outage", self.fake_scope("cache")):
            self.assertTrue(run.run_case(self.options, "cache-outage", self.query, run.Trial(3, 5)))
        self.assertEqual(self.events[:3], ["traffic:start", "recovery", "cache:start"])
        self.assertEqual(self.events[-3:], ["cache:stop", "traffic:stop", "recovery"])
        answer, = self.records("private/truth.jsonl")
        check, = self.records("private/checks.jsonl")
        self.assertEqual(answer["services"], ["cache"])
        self.assertEqual(check["injection"], ["cache-outage"])
        self.assertEqual(check["status"], "passed")

    def test_profile_outage_requires_stopped_container_and_orders_profile_failure(self):
        self.mock_lab()
        for state, service, dependency, error, status, passed in (
            ("running", "orders", "profile", "ConnectError", 503, False),
            (None, "orders", "profile", "timeout", 503, False),
            ("stopped", "orders", "profile", "timeout", 503, True),
            ("stopped", "orders", "profile", "ConnectError", 503, True),
            ("stopped", "orders", "profile", "HTTPError", 503, False),
            ("stopped", "orders", "cache", "timeout", 503, False),
            ("stopped", "gateway", "profile", "timeout", 503, False),
            ("stopped", "orders", "profile", "timeout", 500, False),
        ):
            def query(tool, *args):
                result = self.query(tool, *args)
                if tool == "metrics":
                    result["container_states"] = {"profile": state} if state else {}
                if tool == "logs":
                    orders = result["services"].pop("orders")
                    checkout = orders["errors"][0]
                    checkout["status"] = status
                    checkout["failures"][1] = {"dependency": dependency, "error": error}
                    result["services"][service] = orders
                return result

            with self.subTest(state=state, service=service, dependency=dependency, error=error, status=status), patch.object(
                run, "_compose_outage", side_effect=self.fake_scope("profile"),
            ) as outage, patch.object(sys, "stderr"):
                self.assertEqual(run.run_case(self.options, "profile-outage", query), passed)
                outage.assert_called_once_with("profile")
                self.assertEqual(self.events[-3:], ["profile:stop", "traffic:stop", "recovery"])
        cases = self.records("cases.jsonl")
        answers = self.records("private/truth.jsonl")
        self.assertEqual(len(cases), 2)
        self.assertEqual([answer["services"] for answer in answers], [["profile"], ["profile"]])
        for case in cases:
            self.assertNotIn("profile-outage", json.dumps(case))

    def test_cli_expanded_adds_cache_only_for_msa(self):
        with patch.object(run, "run_case", return_value=True) as run_case, patch.dict(
            sys.modules, {"evaluation.live_lab.probes": SimpleNamespace(query=self.query)},
        ):
            for environment in ("msa", "mono"):
                with self.subTest(environment=environment):
                    run_case.reset_mock()
                    self.assertEqual(run.main([
                        "--environment", environment, "--output", str(self.output),
                        "--expanded", "--repeats", "2", "--seed", "17",
                    ]), 0)
                    names = [call.args[1] for call in run_case.call_args_list]
                    self.assertEqual(names.count("cache-outage"), 2 if environment == "msa" else 0)
                    self.assertEqual(names.count("normal"), 2)
                    self.assertNotIn("profile-outage", names)

    def test_profile_outage_cli_requires_explicit_msa_expanded_selection(self):
        args = ["--output", str(self.output), "--scenario", "profile-outage"]
        with patch.object(run, "run_case", return_value=True) as run_case, patch.object(sys, "stderr"):
            for environment, flags in (("msa", []), ("mono", ["--expanded"]), ("k8s", ["--expanded"])):
                with self.subTest(environment=environment), self.assertRaises(SystemExit):
                    run.main([*args, "--environment", environment, *flags])
            run_case.assert_not_called()
            self.assertEqual(run.main([*args, "--environment", "msa", "--expanded"]), 0)
            run_case.assert_called_once()
            self.assertEqual(run_case.call_args.args[1], "profile-outage")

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
