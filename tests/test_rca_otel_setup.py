"""Verify opt-in OTLP settings with projects initialized by the onboarding CLI."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import agent_rca_cli as cli
from tools import rca_otel_setup as otel


class OtelSetupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agent rca otel ")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        with redirect_stdout(io.StringIO()):
            result = cli.main([
                "init", "--project-dir", str(self.project),
                "--namespace", "shop", "--service", "checkout",
                "--operation", "GET /health", "--alertname", "CheckoutSlow",
            ])
        self.assertEqual(result, 0)
        self.original = {path.name: path.read_bytes() for path in self.project.iterdir()}

    def connect(self, language="python"):
        return otel.configure(self.project, {"language": language, "service": "checkout"})

    def test_opt_in_idempotent_and_reversible(self):
        self.assertEqual(otel.compose_files(self.project), [])
        self.assertEqual(otel.compose_env(self.project), {})
        result = self.connect()
        generated = self.project / "otel"
        credential = generated / "settings.json"
        contents = credential.read_bytes()
        token = json.loads(contents)["token"]
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(credential.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(generated.stat().st_mode), 0o700)
        self.assertEqual(self.connect(), result)
        self.assertEqual(credential.read_bytes(), contents)
        self.assertEqual(otel.compose_env(self.project)["DISCOVERY_TOKEN"], token)
        for output in (result, otel.status(self.project),
                       (generated / "README.md").read_text(encoding="utf-8"),
                       (generated / "compose.yaml").read_text(encoding="utf-8")):
            self.assertTrue(token not in output, "Generated output exposed the token")
        self.assertIn("opentelemetry-instrument python app.py", (generated / "README.md").read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.connect("java")
        otel.disconnect(self.project)
        otel.disconnect(self.project)
        self.assertEqual(otel.compose_files(self.project), [])
        self.assertEqual(otel.compose_env(self.project), {})
        self.assertEqual({path.name: path.read_bytes() for path in self.project.iterdir()}, self.original)

    def test_setup_variants(self):
        for language, instruction in (
            ("java", "java -javaagent:./opentelemetry-javaagent.jar -jar app.jar"),
            ("node", "node --require @opentelemetry/auto-instrumentations-node/register app.js"),
            ("generic", "OTLP/HTTP exporter"),
        ):
            with self.subTest(language=language):
                self.connect(language)
                guide = (self.project / "otel/README.md").read_text(encoding="utf-8")
                self.assertIn(instruction, guide)
                self.assertIn(otel.ENDPOINT, guide)
                self.assertIn("Authorization=Bearer%20", guide)
                otel.disconnect(self.project)

    def test_invalid_values_and_port_conflict_do_not_create_settings(self):
        for options in (
            {"language": [], "service": "checkout"},
            {"language": "ruby", "service": "checkout"},
            {"language": "python", "service": "bad\nsecret"},
        ):
            with self.assertRaises(ValueError) as raised:
                otel.configure(self.project, options)
            self.assertNotIn("secret", str(raised.exception))
        env = self.project / ".env"
        env.write_bytes(self.original[".env"].replace(b"VIEWER_PORT=3100", b"VIEWER_PORT=4318"))
        with self.assertRaisesRegex(ValueError, "4318"):
            self.connect()
        self.assertFalse((self.project / "otel").exists())

    def test_unknown_files_are_preserved(self):
        self.connect()
        unknown = self.project / "otel" / "custom.txt"
        unknown.write_text("preserve", encoding="utf-8")
        with self.assertRaises(ValueError):
            otel.disconnect(self.project)
        self.assertEqual(unknown.read_text(encoding="utf-8"), "preserve")

    def test_publish_failure_leaves_original_project_unchanged(self):
        with patch.object(Path, "rename", side_effect=PermissionError("sensitive detail")):
            with self.assertRaises(ValueError) as raised:
                self.connect()
        self.assertNotIn("sensitive detail", str(raised.exception))
        self.assertEqual({path.name: path.read_bytes() for path in self.project.iterdir()}, self.original)

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose is unavailable")
    def test_real_compose_config(self):
        version = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
        if version.returncode:
            self.skipTest("Docker Compose is unavailable")
        self.connect()
        _, adapter = cli.load_project(self.project)
        values = cli.compose_env(self.project, adapter)
        values.update(otel.compose_env(self.project))
        values["ADAPTER_FILE"] = str(self.project / "adapter.yaml")
        values["AGENT_RCA_LOCAL_IMAGE_PREFIX"] = "test-otel"
        command = ["docker", "compose", "--env-file", os.devnull]
        for path in [cli.COMPOSE, cli.IMAGE_OVERRIDE, *otel.compose_files(self.project)]:
            command.extend(("-f", str(path)))
        result = subprocess.run(
            command + ["config", "--format", "json"], capture_output=True, check=False,
            env={**os.environ, **values}, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, "Docker Compose could not render OTLP config")
        services = json.loads(result.stdout)["services"]
        receiver = services["discovery"]
        self.assertEqual(receiver["image"], "test-otel-discovery:local")
        self.assertEqual(receiver["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(receiver["ports"][0]["target"], 4318)
        self.assertEqual(services["discovery-api"]["image"], "test-otel-runtime:local")
        self.assertEqual(services["incident-worker"]["environment"]["INCIDENT_WORKER_DISCOVERY_ENABLED"], "true")
        self.assertTrue(receiver["environment"]["DISCOVERY_TOKEN"] == values["DISCOVERY_TOKEN"],
                        "Receiver did not receive configured credential")
        self.assertTrue(services["discovery-api"]["environment"]["DISCOVERY_TOKEN"] == values["DISCOVERY_TOKEN"],
                        "Discovery API did not receive configured credential")


if __name__ == "__main__":
    unittest.main()
