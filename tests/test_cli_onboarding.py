"""Regression coverage for interactive and scripted agent-rca setup."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import agent_rca_cli as cli


class InteractiveOnboardingTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.project = Path(workspace.name) / "project"

    def run_cli(self, command, *options):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = cli.main([command, "--project-dir", str(self.project), "--json", *options])
        return code, json.loads(output.getvalue())

    def test_explicit_interactive_selects_discovered_scope(self):
        detected = {"services": [{"service": "catalog", "operation": "GET /items"}]}
        with (patch.object(cli, "import_module", return_value=SimpleNamespace(
                detect=lambda *_: detected)),
              patch.object(cli, "integration", return_value=None),
              patch("builtins.input", side_effect=["", "", "", "1", "", "", "y"])):
            code, result = self.run_cli("init", "--interactive")
        self.assertEqual((code, result["status"]), (0, "initialized"))
        _, adapter = cli.load_project(self.project)
        self.assertEqual(adapter.profiles[0].alerting_api.service, "catalog")
        self.assertEqual(adapter.profiles[0].alerting_api.operation, "GET /items")

    def test_interactive_eof_cancels_without_files(self):
        with patch("builtins.input", side_effect=EOFError):
            code, result = self.run_cli("init", "--interactive")
        self.assertEqual((code, result["status"]), (130, "cancelled"))
        self.assertFalse(self.project.exists())

    def test_interactive_explains_integrations_before_confirmation_and_reports_next_steps(self):
        repository = self.project.with_name("repo")
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
        subprocess.run(["git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "Initial commit", "--allow-empty"], check=True)
        output, prompts = io.StringIO(), io.StringIO()
        with (redirect_stdout(output), redirect_stderr(prompts),
              patch("tools.rca_setup_probe.detect", return_value={
                  "services": [{"service": "catalog", "operation": "GET /items"}],
              }),
              patch.dict(os.environ, {"ANTHROPIC_API_KEY": "model-secret"}),
              patch("builtins.input", side_effect=["", "", "", "1", "y", str(repository),
                                                  "y", "python", "anthropic", "", "", "y"]) as read):
            self.assertEqual(cli.main(["init", "--interactive", "--project-dir", str(self.project),
                                       "--prometheus-url", "http://metrics.test/private-path"]), 0)
            self.assertEqual(read.call_count, 12)
        transcript = prompts.getvalue()
        for explanation, question in (
            ("읽기 전용", "Git 저장소를 연결할까요"),
            ("4318", "OpenTelemetry를 설정할까요"),
            ("요금이 발생", "RCA 모델 (anthropic/off"),
            ("선택한 설정", "이 설정으로 초기화할까요"),
        ):
            self.assertLess(transcript.index(explanation), transcript.index(question))
        for choice in ("catalog", "GET /items", "python", "anthropic", "임베딩"):
            self.assertIn(choice, transcript)
        completion = output.getvalue()
        for detail in ("초기화를 완료", "adapter.yaml", "git-investigation.json", "otel/README.md",
                       "agent-rca status", "agent-rca doctor"):
            self.assertIn(detail, completion)
        state = json.loads((self.project / "otel" / "settings.json").read_text(encoding="utf-8"))
        for secret in ("model-secret", "private-path", state["token"]):
            self.assertNotIn(secret, transcript + completion)
        self.assertEqual(self.run_cli("status")[1]["git"].split(". ")[1], "Mapping needed")
        output = io.StringIO()
        with redirect_stdout(output), patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.assertEqual(cli.main(["status", "--project-dir", str(self.project)]), 0)
        self.assertIn("OpenTelemetry  catalog (python)", output.getvalue())
        self.assertIn("RCA 모델  ANTHROPIC_API_KEY 필요", output.getvalue())

    def test_interactive_embedding_requires_explicit_openai_confirmation(self):
        for answers, provider in (
            ([""], "keyword"), (["openai", ""], "keyword"),
            (["openai", "y"], "openai"), (["ollama"], "ollama"),
        ):
            with self.subTest(provider=provider, answers=answers):
                prompts = io.StringIO()
                with (redirect_stderr(prompts),
                      patch.dict(os.environ, {"OPENAI_API_KEY": "private-openai-key"}),
                      patch("builtins.input", side_effect=answers)):
                    self.assertEqual(cli.interactive_embedding(), provider)
                transcript = prompts.getvalue()
                self.assertLess(transcript.index("요금이 발생"), transcript.index("지식 검색 ("))
                self.assertIn("OPENAI_API_KEY 환경 변수 감지됨", transcript)
                self.assertNotIn("private-openai-key", transcript)

    def test_embedding_yaml_validates_and_cli_can_override(self):
        config_file = self.project.with_suffix(".yaml")
        options = ("--config", str(config_file), "--non-interactive")
        config_file.write_text("embedding: remote-key\n", encoding="utf-8")
        self.assertEqual(self.run_cli("init", *options)[0], 1)
        self.assertFalse(self.project.exists())
        config_file.write_text("embedding: openai\n", encoding="utf-8")
        self.assertEqual(self.run_cli("init", *options, "--embedding", "ollama")[0], 0)
        self.assertEqual(self.run_cli("config")[1]["embedding"], "ollama")

    def test_yaml_openai_without_key_reports_requirement(self):
        config_file = self.project.with_suffix(".yaml")
        config_file.write_text("embedding: openai\n", encoding="utf-8")
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            code, result = self.run_cli("init", "--config", str(config_file), "--non-interactive")
            self.assertEqual(code, 0)
            self.assertIn("may incur charges", result["detail"])
            self.assertEqual(self.run_cli("status")[1]["embedding"], "openai (missing OPENAI_API_KEY)")
            config, adapter = cli.load_project(self.project)
            with self.assertRaisesRegex(cli.CheckError, "Set OPENAI_API_KEY"):
                cli.runtime_env(self.project, config, adapter)

    def test_embedding_selection_controls_compose_and_never_persists_key(self):
        self.assertEqual(self.run_cli("init")[0], 0)

        def docker(command, env):
            return subprocess.CompletedProcess(command, 0, "default" if "show" in command
                                               else "unix:///var/run/docker.sock")

        with (patch.dict(os.environ, {"OPENAI_API_KEY": "private-openai-key",
                                      "KNOWLEDGE_EMBEDDING_PROVIDER": "openai",
                                      "AGENT_RCA_KNOWLEDGE_RETRIEVAL": "hybrid"}),
              patch.object(cli, "docker_call", side_effect=docker)):
            for provider in ("keyword", "openai", "ollama", "keyword"):
                with self.subTest(provider=provider):
                    if provider != "keyword":
                        code, result = self.run_cli("connect", "embedding", provider)
                        self.assertEqual(code, 0)
                        self.assertIn("agent-rca start", result["detail"])
                    elif self.run_cli("config")[1]["embedding"] != "keyword":
                        code, result = self.run_cli("disconnect", "embedding")
                        self.assertEqual(code, 0)
                        self.assertIn("agent-rca start", result["detail"])
                    config, adapter = cli.load_project(self.project)
                    command, env = cli.compose_command(self.project, cli.runtime_env(self.project, config, adapter))
                    self.assertEqual(self.run_cli("status")[1]["embedding"], provider)
                    self.assertEqual("OPENAI_API_KEY" in env, provider == "openai")
                    self.assertNotIn("private-openai-key", command)
                    for output in ("status", "config"):
                        self.assertNotIn("private-openai-key", json.dumps(self.run_cli(output)[1]))
                    for filename in (".env", "project.json"):
                        self.assertNotIn("private-openai-key",
                                         (self.project / filename).read_text(encoding="utf-8"))
                    self.assertEqual(str(cli.PGVECTOR_OVERRIDE) in command,
                                     provider != "keyword" or config.get("use_pgvector", False))
                    if provider == "keyword":
                        self.assertNotIn("AGENT_RCA_KNOWLEDGE_RETRIEVAL", env)
                        self.assertNotIn("KNOWLEDGE_EMBEDDING_PROVIDER", env)
                    else:
                        self.assertEqual(env["AGENT_RCA_KNOWLEDGE_RETRIEVAL"], "hybrid")
                        self.assertEqual(env["AGENT_RCA_INCIDENT_MEMORY_ENABLED"], "true")
                        self.assertEqual(env["KNOWLEDGE_EMBEDDING_PROVIDER"], provider)
                        self.assertTrue(env["KNOWLEDGE_EMBEDDING_MODEL"])
        self.assertIn(str(cli.PGVECTOR_OVERRIDE), command)

    def test_sync_vectors_requires_matching_running_worker(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.run_cli("sync-vectors")[0], 1)
        self.assertEqual(self.run_cli("connect", "embedding", "ollama")[0], 0)
        compose = ["docker", "compose", "--project-name", "test"]
        commands = []
        worker_overrides = {}

        def docker(command, env, **kwargs):
            commands.append(command)
            if "-c" in command:
                return subprocess.run(
                    [cli.sys.executable, *command[command.index("-c"):]],
                    env={**os.environ, **env, **worker_overrides}, check=False, capture_output=True,
                )
            return subprocess.CompletedProcess(command, 0)

        worker = compose + ["exec", "-T", "agent-worker", "python"]
        with (patch.object(cli, "compose_command", side_effect=lambda _, env: (compose, env)),
              patch.object(cli, "docker_call", side_effect=docker)):
            for settings in (
                {"KNOWLEDGE_EMBEDDING_PROVIDER": "openai"},
                {"AGENT_RCA_KNOWLEDGE_RETRIEVAL": "lexical"},
            ):
                worker_overrides.clear()
                worker_overrides.update(settings)
                commands.clear()
                code, result = self.run_cli("sync-vectors")
                self.assertEqual(code, 1)
                self.assertIn("agent-rca start", result["detail"])
                self.assertEqual(len(commands), 1)
                self.assertEqual(commands[0][:len(worker) + 1], worker + ["-c"])
            worker_overrides.clear()
            commands.clear()
            self.assertEqual(self.run_cli("sync-vectors"), (0, {"status": "synced", "embedding": "ollama"}))
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[1], worker + ["tools/sync_knowledge_vectors.py", "--source", "all"])

    def test_otel_connect_protects_settings_in_legacy_project(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        root_ignore = self.project / ".gitignore"
        root_ignore.write_bytes(b"/.env\n/custom.txt\n")
        connect = ("connect", "otel", "--language", "python", "--service", "catalog")
        self.assertEqual(self.run_cli(*connect)[0], 0)
        settings = self.project / "otel" / "settings.json"
        original = settings.read_bytes()
        ignored = subprocess.run(["git", "-C", str(self.project), "check-ignore", "otel/settings.json"],
                                 capture_output=True, text=True, check=True)
        self.assertEqual(ignored.stdout.strip(), "otel/settings.json")
        self.assertEqual(self.run_cli(*connect)[0], 0)
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(self.run_cli("disconnect", "otel")[0], 0)
        self.assertEqual(root_ignore.read_bytes(), b"/.env\n/custom.txt\n")
        root_ignore.unlink()
        self.assertEqual(self.run_cli(*connect)[0], 0)
        self.assertFalse(root_ignore.exists())
        self.assertEqual(subprocess.run(
            ["git", "-C", str(self.project), "check-ignore", "-q", "otel/settings.json"]
        ).returncode, 0)

    def test_bare_init_auto_prompts_only_on_tty(self):
        with (patch.object(cli.sys.stdin, "isatty", return_value=True),
              patch.object(cli.sys.stdout, "isatty", return_value=True),
              patch.object(cli, "interactive_init", return_value=False) as prompt,
              patch("builtins.print")):
            self.assertEqual(cli.main(["init"]), 0)
            prompt.assert_called_once()

    def test_scripted_init_overrides_yaml_and_rejects_unknown_keys(self):
        config = self.project.with_suffix(".yaml")
        config.write_text("env: {ANTHROPIC_API_KEY: secret}\n", encoding="utf-8")
        options = ("--config", str(config), "--non-interactive")
        with patch("builtins.input", side_effect=AssertionError):
            self.assertEqual(self.run_cli("init", *options)[0], 1)
            self.assertFalse(self.project.exists())
            config.write_text("namespace: yaml-app\noperation: GET /health\n", encoding="utf-8")
            self.assertEqual(self.run_cli("init", *options, "--namespace", "cli-app")[0], 0)
        _, adapter = cli.load_project(self.project)
        self.assertEqual(adapter.namespace, "cli-app")
        self.assertEqual(adapter.profiles[0].alerting_api.operation, "GET /health")

    def test_partial_integration_setup_is_rolled_back(self):
        source = self.project.with_suffix(".yaml")
        source.write_text("git: {path: ., service: app-server}\notel: {language: python, service: app-server}\n",
                          encoding="utf-8")

        def configure(project, options):
            (project / options.get("language", "git")).mkdir()
            if "language" in options:
                raise ValueError("installation failed")

        with patch.object(cli, "integration", return_value=SimpleNamespace(configure=configure)):
            self.assertEqual(self.run_cli("init", "--config", str(source), "--non-interactive")[0], 1)
        self.assertFalse(self.project.exists())

    def test_prometheus_and_model_connections_preserve_adapter_and_credentials(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        private_files = {name: (self.project / name).read_bytes() for name in ("adapter.yaml", ".env")}
        self.assertEqual(self.run_cli("connect", "prometheus", "--url", "https://metrics.test/private")[0], 0)
        self.assertEqual(self.run_cli("connect", "model", "openai")[0], 1)
        self.assertEqual(self.run_cli("connect", "model", "anthropic")[0], 0)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "private-token"}):
            config, adapter = cli.load_project(self.project)
            env = cli.runtime_env(self.project, config, adapter)
            self.assertEqual(env["AGENT_RCA_MODEL_ENABLED"], "true")
            self.assertEqual(env["ANTHROPIC_API_KEY"], "private-token")
            code, view = self.run_cli("config")
            self.assertEqual(code, 0)
            self.assertEqual(view["prometheus_url"], "https://metrics.test/[redacted]")
            self.assertNotIn("private-token", json.dumps(view))
        self.assertEqual(self.run_cli("disconnect", "model")[0], 0)
        self.assertEqual(self.run_cli("disconnect", "prometheus")[0], 0)
        self.assertEqual(self.run_cli("status")[1]["prometheus"], "disconnected")
        for filename, original in private_files.items():
            self.assertEqual((self.project / filename).read_bytes(), original)

    def test_configuration_replace_failure_preserves_existing_project(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        config_path = self.project / "project.json"
        before = config_path.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("write failed")):
            code, _ = self.run_cli("connect", "prometheus", "--url", "http://new-metrics.test")
        self.assertEqual(code, 1)
        self.assertEqual(config_path.read_bytes(), before)
        self.assertFalse((self.project / ".connection-lock").exists())

    def test_compose_applies_integration_files_and_uses_managed_secret(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        git_file = self.project / "git.yaml"
        git_file.write_text("services: {}\n", encoding="utf-8")
        otel_file = self.project / "otel.yaml"
        otel_file.write_text("services: {} # ${DISCOVERY_TOKEN}\n", encoding="utf-8")
        setups = {
            "git": SimpleNamespace(compose_files=lambda _: [git_file]),
            "otel": SimpleNamespace(compose_files=lambda _: [otel_file],
                                    compose_env=lambda _: {"DISCOVERY_TOKEN": "managed-secret"}),
        }

        def docker(command, env):
            return subprocess.CompletedProcess(command, 0, "default" if "show" in command
                                               else "unix:///var/run/docker.sock")

        with (patch.dict(os.environ, {"DISCOVERY_TOKEN": "foreign-secret"}),
              patch.object(cli, "integration", side_effect=lambda target, **_: setups.get(target)),
              patch.object(cli, "docker_call", side_effect=docker)):
            config, adapter = cli.load_project(self.project)
            command, env = cli.compose_command(self.project, cli.runtime_env(self.project, config, adapter))
        self.assertEqual(command[-4:], ["-f", str(git_file), "-f", str(otel_file)])
        self.assertEqual(env["DISCOVERY_TOKEN"], "managed-secret")
        self.assertNotIn("managed-secret", command)
