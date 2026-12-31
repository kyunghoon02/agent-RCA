"""Exercise consent, scoped Compose settings and signal checks through the CLI."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools import agent_rca_cli as cli
from tools import rca_investigation_setup as setup


class InvestigationSetupTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.project = self.root / "project"
        self.overlay = self.project / setup.OVERLAY

    def run_cli(self, command, *options):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main([command, "--project-dir", str(self.project), "--json", *options])
        return code, json.loads(out.getvalue())

    def test_connect_previews_then_applies_and_disconnect_only_removes_owned_overlay(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        before = {path: path.read_bytes() for path in self.project.iterdir()}
        options = ("investigation", "--memory-mode", "shadow")
        code, report = self.run_cli("connect", *options)
        self.assertEqual((code, report["status"]), (0, "preview"))
        self.assertEqual(report["preview"]["settings"]["payload"]["namespace"], "app")
        self.assertFalse(self.overlay.exists())
        with patch.object(cli, "docker_call", side_effect=AssertionError):
            self.assertEqual(self.run_cli("connect", *options, "--yes")[0], 0)
            self.assertEqual(self.run_cli("connect", *options, "--yes")[0], 0)
            self.assertEqual(self.run_cli("status")[1]["investigation"], "configured (shadow)")
            self.assertEqual(self.run_cli("disconnect", "investigation")[0], 0)
        self.assertEqual({path: path.read_bytes() for path in self.project.iterdir()}, before)

        self.overlay.write_text("services: {}\n", encoding="utf-8")
        self.assertEqual(self.run_cli("connect", *options, "--yes")[0], 1)
        self.assertEqual(self.run_cli("disconnect", "investigation")[0], 1)
        self.assertEqual(self.overlay.read_text(encoding="utf-8"), "services: {}\n")

    def test_noninteractive_init_requires_consent_and_rejects_cross_service_catalog(self):
        self.assertEqual(self.run_cli("init", "--non-interactive", "--investigation")[0], 1)
        self.assertFalse(self.project.exists())
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps({"services": {"other-service": []}}), encoding="utf-8")
        self.assertEqual(self.run_cli("init", "--non-interactive", "--investigation", "--yes",
                                      "--investigation-catalog", str(catalog))[0], 1)
        self.assertFalse(self.project.exists())
        self.assertEqual(self.run_cli("init", "--non-interactive", "--investigation", "--yes")[0], 0)
        self.assertTrue(self.overlay.is_file())

    def test_interactive_init_previews_investigation_and_honors_cancel(self):
        prompts = ["", "", "", "1", "n", "n", "", "", "y", "", "", "guided"]
        with patch("tools.rca_setup_probe.detect", return_value={
            "services": [{"service": "app-server", "operation": "handle-request"}],
        }):
            with patch("builtins.input", side_effect=[*prompts, "n"]):
                self.assertEqual(self.run_cli("init", "--interactive")[1]["status"], "cancelled")
                self.assertFalse(self.project.exists())
            with patch("builtins.input", side_effect=[*prompts, "y"]):
                self.assertEqual(self.run_cli("init", "--interactive")[0], 0)
        self.assertEqual(self.run_cli("status")[1]["investigation"], "configured (guided)")

    def test_git_overlay_preserves_mappings_and_doctor_checks_signals(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "Initial commit", "--allow-empty"], check=True)
        self.assertEqual(self.run_cli("connect", "git", "--path", str(repo), "--service", "app-server")[0], 0)
        git_before = {name: (self.project / name).read_bytes()
                      for name in ("compose.git.yaml", "git-investigation.json")}
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps({
            "services": {"app-server": [
                {"kind": "function", "subject": "checkout", "signal": "duration_ms"},
                {"kind": "pool", "subject": "orders", "signal": "wait_ms"},
            ]},
            "open_signals": {"app-server": {"cache_hit_ratio": {
                "kind": "metric", "alias": "cache_hit_ratio", "aggregation": "min",
            }}},
            "discovery": {"enabled": True},
        }), encoding="utf-8")
        self.assertEqual(self.run_cli("connect", "investigation", "--catalog", str(catalog),
                                      "--memory-mode", "guided", "--yes")[0], 0)
        config, adapter = cli.load_project(self.project)
        runtime = cli.runtime_env(self.project, config, adapter)
        payload = json.loads(runtime["AGENT_RCA_INVESTIGATION_PAYLOAD"])
        self.assertEqual(payload["code_correlation"], json.loads(git_before["git-investigation.json"])["code_correlation"])
        self.assertTrue(payload["discovery"]["enabled"])
        self.assertEqual(len(payload["services"]["app-server"]), 2)

        def docker(command, env):
            return subprocess.CompletedProcess(command, 0, "default" if "show" in command
                                               else "unix:///var/run/docker.sock")

        with patch.object(cli, "docker_call", side_effect=docker):
            command, _ = cli.compose_command(self.project, runtime)
            self.assertLess(command.index(str(self.project / "compose.git.yaml")), command.index(str(self.overlay)))
        workers = yaml.safe_load(self.overlay.read_text(encoding="utf-8"))["services"]
        self.assertEqual(set(workers), {"agent-worker", "investigation-worker"})
        for worker in workers.values():
            self.assertEqual(worker["environment"]["ACTIVE_INVESTIGATION_MEMORY_MODE"], "guided")
            self.assertIn("PROMETHEUS_BASE_URL", worker["environment"]["PROMETHEUS_URL"])
        original = setup._probes

        def probes(*args, verify=False, **kwargs):
            if verify:
                return {"checkout:duration_ms": lambda: [{"value": 10}], "orders:wait_ms": lambda: []}
            return original(*args, **kwargs)

        with (patch.object(setup, "_probes", side_effect=probes),
              patch.object(cli, "compose_command", return_value=([], runtime)),
              patch.object(cli, "has_sample", return_value=True)):
            code, report = self.run_cli("doctor")
        self.assertEqual(code, 0)
        self.assertEqual([item["status"] for item in report["checks"]
                          if item["check"].startswith("investigation")], ["configured", "verified", "missing"])
        self.assertEqual(self.run_cli("disconnect", "investigation")[0], 0)
        for name, original_bytes in git_before.items():
            self.assertEqual((self.project / name).read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()
