"""Verify local checkout setup against the CLI and standalone worker contracts."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml

from tools import agent_rca_cli as cli
from tools import rca_git_setup as setup

from incident_platform.code_correlation import _GitBudget, _repository_root, correlate_code
from incident_platform.investigation_probes import build_probes
from incident_platform.investigation_runtime import investigation_from_environment
from unittest.mock import patch


class GitSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source repo"
        self.repo.mkdir()
        self.git("init")
        self.git("remote", "add", "origin", "https://gitlab.example/private/product.git")
        self.first = self.commit(1)
        self.second = self.commit(2)
        self.project = self.root / "RCA project"
        self.init(self.project, "Order.submit")
        self.options = {"path": str(self.repo), "service": "backend"}

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
            capture_output=True, check=True, text=True,
        ).stdout.strip()

    def commit(self, value):
        (self.repo / "orders.py").write_text(
            f"class Order:\n    def submit(self):\n        return {value}\n", encoding="utf-8",
        )
        self.git("add", "orders.py")
        self.git("commit", "-m", f"revision {value}")
        return self.git("rev-parse", "HEAD")

    def init(self, project, operation):
        args = cli.parser().parse_args([
            "init", "--project-dir", str(project), "--service", "backend", "--operation", operation,
        ])
        result, code = cli.execute(args)
        self.assertEqual((result["status"], code), ("initialized", 0))

    def override(self):
        path, = setup.compose_files(self.project)
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def test_init_project_connect_reconnect_disconnect(self):
        previous = {path.name: path.read_bytes() for path in self.project.iterdir()}
        self.assertEqual(setup.compose_files(self.project), [])
        self.assertIn("disconnected", setup.status(self.project))
        self.assertIn("Mappings and probes configured", setup.configure(self.project, self.options))
        data = self.override()
        config_file = self.project.resolve() / "git-investigation.json"
        self.assertEqual(data["configs"]["agent_rca_git_investigation"],
                         {"file": config_file.as_posix()})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(config_file.stat().st_mode), 0o644)
        for name in ("agent-worker", "investigation-worker"):
            worker = data["services"][name]
            volume, = worker["volumes"]
            self.assertEqual(volume["source"], (self.repo / ".git").as_posix())
            self.assertTrue(volume["read_only"])
            self.assertFalse(volume["bind"]["create_host_path"])
            self.assertEqual(volume["target"], worker["environment"]["KRCA_CHECKOUT_GIT_DIR"] + "/.git")
            self.assertEqual(worker["configs"][0]["target"], worker["environment"]["ACTIVE_INVESTIGATION_CONFIG"])
        self.assertNotIn("gitlab.example", json.dumps(data))
        self.assertEqual(setup.configure(self.project, self.options), setup.status(self.project))
        setup.disconnect(self.project)
        self.assertEqual(setup.compose_files(self.project), [])
        self.assertEqual(previous, {path.name: path.read_bytes() for path in self.project.iterdir()})

    def test_runtime_consumes_generated_mapping_and_git_metadata(self):
        setup.configure(self.project, self.options)
        data = self.override()
        config_file = Path(data["configs"]["agent_rca_git_investigation"]["file"])
        config = json.loads(config_file.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=5)
        probes = build_probes(config, service="backend", start=start, end=now,
                              prometheus_url="http://localhost:9090")
        self.assertEqual(list(probes), ["Order.submit:duration_ms"])
        checkout = self.root / "metadata only"
        shutil.copytree(self.repo / ".git", checkout / ".git")
        self.assertTrue(_repository_root(_GitBudget(checkout)))
        env = {"ACTIVE_INVESTIGATION_CONFIG": str(config_file),
               "PROMETHEUS_URL": "http://localhost:9090"}
        connect = object()
        run = investigation_from_environment(env, connect)
        with patch("incident_platform.investigation_runtime._investigate") as investigate:
            run({}, {"sli_assessment": {"impact": {"status": "DEGRADED"}}})
            self.assertEqual(investigate.call_args.args[2], config)

        deployments = [
            ("first", start, self.first, "v1"),
            ("second", now - timedelta(minutes=2), self.second, "v2"),
        ]
        timestamp = (now - timedelta(minutes=1)).isoformat()
        observations = [{"kind": "function", "subject": "Order.submit",
                         "evidence_id": "test-evidence", "at": timestamp,
                         "version": "v2", "service": "backend"}]
        with patch.dict("os.environ", {"KRCA_CHECKOUT_GIT_DIR": str(checkout)}):
            with patch("incident_platform.code_correlation._deployments", return_value=deployments):
                results = correlate_code(config, connect=connect, service="backend",
                                         start=start, end=now, observations=observations)
        self.assertEqual(len(results), 1)

    def test_route_requires_explicit_mapping(self):
        self.project = self.root / "route project"
        self.init(self.project, "GET /checkout")
        self.assertIn("Mapping needed", setup.configure(self.project, self.options))
        self.assertIn("Mapping needed", setup.status(self.project))

    def test_rejects_unsafe_path_and_unknown_service(self):
        for options in (
            {**self.options, "path": "${PRIVATE_VARIABLE}"},
            {**self.options, "path": "https://github.example/org/repo"},
            {**self.options, "path": self.repo / ".git"},
            {**self.options, "service": "other"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                setup.configure(self.project, options)
        self.assertEqual(setup.compose_files(self.project), [])

    def test_preserves_user_owned_override(self):
        path = self.project / "compose.git.yaml"
        path.write_text("services: {}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            setup.configure(self.project, self.options)
        with self.assertRaises(ValueError):
            setup.disconnect(self.project)
        self.assertEqual(path.read_text(encoding="utf-8"), "services: {}\n")

    def test_preserves_user_owned_investigation_file(self):
        config_file = self.project / "git-investigation.json"
        config_file.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            setup.configure(self.project, self.options)
        self.assertEqual(setup.compose_files(self.project), [])
        self.assertEqual(config_file.read_text(encoding="utf-8"), "{}")

    def test_disconnect_preserves_replacement_investigation_file(self):
        setup.configure(self.project, self.options)
        config_file = self.project / "git-investigation.json"
        config_file.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            setup.disconnect(self.project)
        self.assertEqual(config_file.read_text(encoding="utf-8"), "{}")

    def test_compose_publish_failure_rolls_back_investigation_file(self):
        files = set(self.project.iterdir())
        link = os.link

        def fail_override_link(source, target):
            if target.name == "compose.git.yaml":
                raise PermissionError
            link(source, target)

        with patch.object(setup.os, "link", side_effect=fail_override_link), self.assertRaises(ValueError):
            setup.configure(self.project, self.options)
        self.assertEqual(set(self.project.iterdir()), files)
