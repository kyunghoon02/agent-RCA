"""Test the instrumentation workflow without starting apps or installers."""

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import rca_instrumentation as instrument


class InstrumentationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = self.root / "app"
        self.app.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "project.json").write_text("{}", encoding="utf-8")
        self.managed = self.project / "instrumentation"
        self.parser = argparse.ArgumentParser()
        instrument.register(self.parser.add_subparsers(required=True))

    def run_cli(self, action, *options):
        args = self.parser.parse_args([
            "instrument", "--project-dir", str(self.project), action, "--json", *options
        ])
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = instrument.handle(args)
        return code, json.loads(stdout.getvalue())

    def test_read_only_discovery_requires_explicit_selection(self):
        for name in ("pom.xml", "requirements.txt", "package.json", "service.csproj", "go.mod", "Cargo.toml"):
            (self.app / name).write_text("hidden-token", encoding="utf-8")
        code, result = self.run_cli("plan", "--app-dir", str(self.app))
        self.assertEqual(code, 0)
        self.assertEqual(set(result["detected"]), set(instrument.MARKERS))
        self.assertEqual(result["files"], [])
        self.assertNotIn("hidden-token", json.dumps(result))
        self.assertEqual(self.run_cli("plan", "--app-dir", str(self.app), "--otel")[0], 1)
        self.assertFalse(self.managed.exists())

    def test_java_and_postgres_preview_apply_and_remove(self):
        agent = self.root / "local.jar"
        agent.write_bytes(b"local agent fixture")
        options = ("--app-dir", str(self.app), "--runtime", "java", "--otel", "--postgres",
                   "--java-agent", str(agent))
        with patch.dict("os.environ", {"DATA_SOURCE_NAME": "secret",
                                       "OTEL_EXPORTER_OTLP_HEADERS": "private-header"}):
            code, plan = self.run_cli("plan", *options)
            self.assertEqual(code, 0)
            self.assertFalse(self.managed.exists())
            self.assertEqual(self.run_cli("apply", *options)[0], 1)
            self.assertFalse(self.managed.exists())
            code, applied = self.run_cli("apply", *options, "--approve")
        self.assertEqual(code, 0)
        self.assertEqual(applied["files"], plan["files"])
        self.assertEqual(set(plan["files"]), {path.name for path in self.managed.iterdir()})
        self.assertEqual((self.managed / "opentelemetry-javaagent.jar").read_bytes(), agent.read_bytes())
        for name in ("otel.env.example", "postgres.env.example", "manifest.json"):
            contents = (self.managed / name).read_text(encoding="utf-8")
            self.assertNotIn("secret", contents)
            self.assertNotIn("private-header", contents)
        self.assertEqual(self.run_cli("status")[1]["status"], "applied")
        self.assertEqual(self.run_cli("apply", *options, "--approve")[0], 1)
        self.assertEqual(self.run_cli("remove")[0], 1)
        self.assertEqual(self.run_cli("remove", "--approve")[1]["status"], "removed")
        self.assertEqual(self.run_cli("status")[1]["status"], "absent")
        self.assertTrue(agent.exists())
        self.assertTrue((self.project / "project.json").exists())

    def test_manual_without_writes(self):
        for runtime in ("go", "rust"):
            with self.subTest(runtime=runtime):
                code, result = self.run_cli("apply", "--app-dir", str(self.app), "--runtime",
                                            runtime, "--otel", "--approve")
                self.assertEqual(code, 0)
                self.assertEqual(result["status"], "manual")
                self.assertTrue(result["instructions"])
                self.assertFalse(self.managed.exists())

    def test_remove_preserves_modified_and_extra_files(self):
        self.assertEqual(self.run_cli("apply", "--app-dir", str(self.app), "--postgres", "--approve")[0], 0)
        overlay = self.managed / "postgres-prometheus.yaml"
        original = overlay.read_bytes()
        overlay.write_text("custom", encoding="utf-8")
        self.assertEqual(self.run_cli("status")[1]["status"], "modified")
        self.assertEqual(self.run_cli("remove", "--approve")[0], 1)
        self.assertEqual(overlay.read_text(encoding="utf-8"), "custom")
        overlay.write_bytes(original)
        extra = self.managed / "extra.txt"
        extra.touch()
        self.assertEqual(self.run_cli("remove", "--approve")[0], 1)
        self.assertTrue(extra.exists())
        self.assertTrue(overlay.exists())

    def test_remove_rejects_symlink(self):
        self.assertEqual(self.run_cli("apply", "--app-dir", str(self.app), "--postgres", "--approve")[0], 0)
        overlay = self.managed / "postgres-prometheus.yaml"
        external = self.root / "other.yaml"
        external.write_bytes(overlay.read_bytes())
        overlay.unlink()
        try:
            overlay.symlink_to(external)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            overlay.hardlink_to(external)
        self.assertEqual(self.run_cli("remove", "--approve")[0], 1)
        self.assertTrue(external.is_file())
        self.assertTrue(overlay.samefile(external))

    def test_node_launcher_keeps_arguments_and_credentials_in_environment(self):
        code, _ = self.run_cli("apply", "--app-dir", str(self.app), "--runtime",
                               "node", "--otel", "--approve")
        self.assertEqual(code, 0)
        launcher = self.managed / "launch.py"
        preload = self.root / "preload with spaces.js"
        preload.touch()
        globals_ = {"__file__": str(launcher), "__name__": "fixture"}
        exec(compile(launcher.read_bytes(), str(launcher), "exec"), globals_)
        with patch("sys.argv", [str(launcher), "--", "node", "app.js", "with spaces"]), \
                patch.dict("os.environ", {
                    "OTEL_SERVICE_NAME": "fixture",
                    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
                    "OTEL_EXPORTER_OTLP_HEADERS": "private-header",
                    "RCA_NODE_REGISTER": str(preload),
                }), patch("subprocess.call", return_value=7) as run:
            self.assertEqual(globals_["main"](), 7)
        self.assertEqual(run.call_args.args[0], ["node", "--require", str(preload), "app.js", "with spaces"])
        self.assertEqual(run.call_args.kwargs["env"]["OTEL_EXPORTER_OTLP_HEADERS"], "private-header")


if __name__ == "__main__":
    unittest.main()
