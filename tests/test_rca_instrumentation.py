"""Test the instrumentation workflow without starting apps or installers."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools import rca_instrumentation as instrument
from tools import rca_instrumentation_bundle as bundle
from tools import rca_otel_setup as otel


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

    def offline_options(self, runtime, entry, contents, extra=()):
        archive = self.root / "bundle.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("bundle.json", json.dumps({
                "version": 1, "runtime": runtime, "entry": entry,
            }))
            zipped.writestr(entry, contents)
            for name, content in extra:
                zipped.writestr(name, content)
        return ("--app-dir", str(self.app), "--runtime", runtime, "--otel",
                "--offline-bundle", str(archive), "--bundle-sha256", instrument.digest(archive))

    def test_offline_lifecycle_for_python_and_node(self):
        python_stub = (
            "import subprocess, sys\n"
            "def run():\n"
            "    print('python instrumented', flush=True)\n"
            "    raise SystemExit(subprocess.call(sys.argv[1:]))\n"
        )
        node = shutil.which("node")
        cases = [("python", bundle.PYTHON_ENTRY, python_stub,
                  [sys.executable, "-c", "print('app')"])]
        if node:
            cases.append(("node", bundle.NODE_PACKAGE + "build/src/register.js",
                          "console.log('node instrumented');", [node, "-e", "console.log('app')"]))
        env = {**os.environ, "OTEL_SERVICE_NAME": "test",
               "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318"}
        for runtime, entry, contents, app_command in cases:
            with self.subTest(runtime=runtime):
                extra = [(entry.replace("__init__.py", "sitecustomize.py"), "")]
                if runtime == "python":
                    extra.append(("/".join(["d"] * 32), "maximum depth fixture"))
                options = self.offline_options(runtime, entry, contents,
                                               extra if runtime == "python" else ())
                code, plan = self.run_cli("plan", *options)
                self.assertEqual(code, 0)
                self.assertEqual(plan["offline_bundle"]["entry"], "offline/" + entry)
                self.assertFalse(self.managed.exists())
                self.assertEqual(self.run_cli("apply", *options)[0], 1)
                self.assertEqual(self.run_cli("apply", *options, "--approve")[0], 0)
                command = [sys.executable, str(self.managed / "launch.py"), "--", *app_command]
                run = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.splitlines(), [runtime + " instrumented", "app"])
                self.assertEqual(self.run_cli("status")[1]["status"], "applied")
                destination = self.managed / "offline" / entry
                original = destination.read_bytes()
                destination.write_bytes(b"changed")
                self.assertEqual(self.run_cli("status")[1]["status"], "modified")
                self.assertEqual(self.run_cli("remove", "--approve")[0], 1)
                self.assertEqual(subprocess.run(command, env=env, capture_output=True,
                                                timeout=15).returncode, 2)
                self.assertEqual(destination.read_bytes(), b"changed")
                destination.write_bytes(original)
                self.assertEqual(self.run_cli("remove", "--approve")[1]["status"], "removed")
                self.assertFalse(self.managed.exists())

    def test_maximum_offline_name_length_matches_generated_launcher(self):
        launcher = instrument.launcher_source("python", bundle.PYTHON_ENTRY)
        namespace = {"__name__": "fixture"}
        exec(compile(launcher, "launch.py", "exec"), namespace)
        for length, allowed in ((119, True), (120, False)):
            name = "a" * 120 + "/" + "b" * length
            with self.subTest(length=len(name)):
                self.assertEqual(bundle.safe_name(name), allowed)
                self.assertEqual(instrument.managed_name("offline/" + name), allowed)
                self.assertEqual(namespace["managed_name"]("offline/" + name), allowed)

    def test_offline_bundle_rejects_wrong_hash_and_unsafe_entries(self):
        options = self.offline_options("python", bundle.PYTHON_ENTRY, "")
        self.assertEqual(self.run_cli("apply", *options[:-1], "0" * 64, "--approve")[0], 1)
        link = zipfile.ZipInfo("dependency.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in ("../escape", "/absolute", "C:/absolute", "NUL.txt",
                      "/".join(["a" * 120] * 2), "/".join(["d"] * 33), link):
            with self.subTest(entry=entry):
                options = self.offline_options("python", bundle.PYTHON_ENTRY, "",
                                               [(entry, "/outside")])
                self.assertEqual(self.run_cli("plan", *options)[0], 1)
                self.assertEqual(self.run_cli("apply", *options, "--approve")[0], 1)
                self.assertFalse(self.managed.exists())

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

    def test_project_otel_is_loaded_only_on_opt_in_launch(self):
        options = ("--app-dir", str(self.app), "--runtime", "node", "--otel")
        with patch.object(Path, "read_text", side_effect=AssertionError("settings read during generation")), \
                patch("subprocess.call", side_effect=AssertionError("application started")):
            self.assertEqual(self.run_cli("plan", *options)[0], 0)
            code, applied = self.run_cli("apply", *options, "--approve")
        self.assertEqual(code, 0)
        self.assertIn("--use-project-otel", " ".join(applied["instructions"]))
        self.assertIn("ci --offline --ignore-scripts", " ".join(applied["instructions"]))

        launcher = self.managed / "launch.py"
        preload = self.root / "register.js"
        preload.touch()
        namespace = {"__file__": str(launcher), "__name__": "fixture"}
        exec(compile(launcher.read_bytes(), str(launcher), "exec"), namespace)
        argv = [str(launcher), "--use-project-otel", "--", "node", "app.js", "two words"]
        env = {"RCA_NODE_REGISTER": str(preload)}
        stderr = io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", env, clear=True), \
                patch("subprocess.call", return_value=7) as run, redirect_stderr(stderr):
            self.assertEqual(namespace["main"](), 2)
            run.assert_not_called()
            directory = self.project / otel.DIRECTORY
            directory.mkdir()
            (directory / otel.GUIDE).touch()
            (directory / otel.OVERRIDE).write_text(otel.IMAGES, encoding="utf-8")
            settings = directory / otel.STATE

            def write_settings(token):
                settings.write_text(json.dumps({
                    "token": token, "language": "node", "service": "checkout", "environment": "local",
                }), encoding="utf-8")

            write_settings("invalid-private-token")
            self.assertEqual(namespace["main"](), 2)
            run.assert_not_called()
            token = "ab" * 32
            write_settings(token)
            for conflict in (
                {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://remote.example"},
                {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": otel.ENDPOINT + "?redirect=https://remote.example"},
                {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://remote.example"},
                {"OTEL_EXPORTER_OTLP_HEADERS": "Authorization=private-header"},
                {"OTEL_EXPORTER_OTLP_TRACES_HEADERS": "Authorization=private-header"},
                {"OTEL_CONFIG_FILE": "external-config.yaml"},
            ):
                with self.subTest(variable=next(iter(conflict))), patch.dict("os.environ", conflict):
                    self.assertEqual(namespace["main"](), 2)
                    run.assert_not_called()
            self.assertEqual(namespace["main"](), 7)
            self.assertEqual(run.call_args.args[0], [
                "node", "--require", str(preload), "app.js", "two words",
            ])
            child = run.call_args.kwargs["env"]
            self.assertEqual(child["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"], otel.ENDPOINT)
            self.assertEqual(child["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"], "http/protobuf")
            self.assertEqual(child["OTEL_EXPORTER_OTLP_TRACES_HEADERS"], "Authorization=Bearer%20" + token)
            self.assertEqual(child["OTEL_SERVICE_NAME"], "checkout")
            self.assertEqual(child["OTEL_METRICS_EXPORTER"], "none")
            self.assertEqual(child["OTEL_LOGS_EXPORTER"], "none")
            self.assertEqual(child["NO_PROXY"], "127.0.0.1")
        for private in (token, "invalid-private-token", "private-header"):
            self.assertNotIn(private, stderr.getvalue())
            self.assertNotIn(private, json.dumps(applied))
            for path in self.managed.iterdir():
                self.assertNotIn(private, path.read_text(encoding="utf-8"))
        original = settings.read_bytes()
        self.assertEqual(self.run_cli("remove", "--approve")[0], 0)
        self.assertEqual(settings.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
