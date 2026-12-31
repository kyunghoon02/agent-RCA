"""Exercise the onboarding CLI against scoped local read endpoints."""

from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tools import agent_rca_cli as cli


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.samples = True
        self.authorized = True
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path)
                params = parse_qs(path.query)
                fixture.calls.append((path.path, params, self.headers.get("Authorization")))
                labels = {"namespace": "scope", "service": "backend", "operation": "GET /health"}
                status = 200
                if not fixture.authorized:
                    status, payload = 403, {"error": "sensitive upstream response"}
                elif path.path == "/api/v1/series":
                    payload = {
                        "status": "success",
                        "data": [
                            {**labels, "__name__": "app_operation_duration_seconds_count"},
                            {**labels, "namespace": "unrelated", "__name__": "foreign_metric"},
                        ],
                    }
                elif path.path == "/api/v1/query":
                    result = [{"metric": labels, "value": [1, "1"]}] if fixture.samples else []
                    payload = {"status": "success", "data": {"resultType": "vector", "result": result}}
                elif path.path == "/api/v1/discovery/graph":
                    payload = {"apis": [{"service": "backend", "operation": "GET /health",
                                         "internal_attribute": "sensitive upstream response"}],
                               "edges": []}
                else:
                    status, payload = 404, {}
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "onboarding project"
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.env = patch.dict(os.environ, {
            "AGENT_RCA_PROMETHEUS_READ_TOKEN": "prom-secret",
            "AGENT_RCA_VIEWER_READ_TOKEN": "viewer-secret",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def cli(self, command, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main([command, "--project-dir", str(self.project), "--json", *args])
        rendered = output.getvalue()
        for secret in ("prom-secret", "viewer-secret", "sensitive upstream response"):
            self.assertNotIn(secret, rendered)
        env_file = self.project / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                key, _, secret = line.partition("=")
                if key in cli.CREDENTIALS:
                    self.assertNotIn(secret, rendered)
        return status, json.loads(rendered)

    def init(self):
        return self.cli("init", "--cluster", "local", "--namespace", "scope",
                        "--service", "backend", "--operation", "GET /health",
                        "--prometheus-url", self.url, "--viewer-url", self.url)

    def fake_docker(self, command, env, timeout=15):
        self.assertNotIn("DOCKER_HOST", env)
        self.assertNotIn("COMPOSE_PROJECT_NAME", env)
        self.assertNotIn("AGENT_RCA_PROMETHEUS_READ_TOKEN", env)
        self.assertEqual(env["ADAPTER_FILE"], str(self.project / "adapter.yaml"))
        stdout = ""
        if command[-2:] == ["context", "show"]:
            stdout = "default"
        elif "inspect" in command:
            stdout = "unix:///var/run/docker.sock"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    def test_init_produces_runtime_config_and_preserves_existing_files(self):
        with patch.object(cli, "docker_call") as docker:
            status, result = self.init()
            docker.assert_not_called()
        self.assertEqual((status, result["status"]), (0, "initialized"))
        config, adapter = cli.load_project(self.project)
        self.assertEqual(config["prometheus_url"], self.url)
        self.assertEqual(adapter.profiles[0].alerting_api.operation, "GET /health")
        self.assertEqual(adapter.namespace, "scope")
        original = {path.name: path.read_bytes() for path in self.project.iterdir()}
        self.assertEqual(self.init()[0], 1)
        self.assertEqual(original, {path.name: path.read_bytes() for path in self.project.iterdir()})
        self.assertEqual(self.calls, [])

    def test_discover_reads_scoped_series_and_graph(self):
        self.assertEqual(self.init()[0], 0)
        with patch.object(cli, "docker_call") as docker:
            status, result = self.cli("discover")
            docker.assert_not_called()
        self.assertEqual(status, 0)
        candidates = result["prometheus"]["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metrics"], ["app_operation_duration_seconds_count"])
        self.assertEqual(result["viewer_graph"]["apis"], [{"service": "backend", "operation": "GET /health"}])
        (_, series, prom_auth), (_, graph, viewer_auth) = self.calls
        self.assertIn('namespace="scope"', series["match[]"][0])
        self.assertEqual(graph["environment"], ["standalone"])
        self.assertEqual(graph["cluster_id"], ["local"])
        self.assertEqual(graph["namespace"], ["scope"])
        self.assertEqual((prom_auth, viewer_auth), ("Bearer prom-secret", "Bearer viewer-secret"))

    def test_discover_reports_read_permission_denied_without_upstream_body(self):
        self.assertEqual(self.init()[0], 0)
        self.authorized = False
        status, result = self.cli("discover")
        self.assertEqual(status, 1)
        self.assertIn("403", result["prometheus"]["detail"])

    def test_cluster_label_scopes_discovery_and_adapter_queries(self):
        status, _ = self.cli("init", "--namespace", "scope", "--cluster", "local",
                             "--cluster-label", "deployment_cluster", "--prometheus-url", self.url)
        self.assertEqual(status, 0)
        _, adapter = cli.load_project(self.project)
        spec = adapter.query_spec
        expression = spec.scoped_expression(spec.latency_template, adapter.namespace,
                                            adapter.profiles[0].alerting_api)
        self.assertIn('deployment_cluster="local"', expression)
        self.assertIn("by (deployment_cluster, namespace", expression)
        status, result = self.cli("discover")
        self.assertEqual(status, 0)
        self.assertIn('deployment_cluster="local"', self.calls[0][1]["match[]"][0])
        self.assertEqual(result["prometheus"]["candidates"], [])

    def test_dry_run_uses_scoped_queries_and_never_starts_compose(self):
        self.assertEqual(self.init()[0], 0)
        with (patch.dict(os.environ, {"DOCKER_HOST": "tcp://remote:2375",
                                     "COMPOSE_PROJECT_NAME": "unrelated",
                                     "WEBHOOK_PORT": "1"}),
              patch.object(cli, "docker_call", side_effect=self.fake_docker) as docker):
            status, result = self.cli("start", "--dry-run")
        self.assertEqual((status, result["status"]), (0, "dry_run"))
        self.assertEqual(result["profiles"][0]["analysis_scope"], "entrypoint_only")
        self.assertRegex(result["command"][5], r"^agent-rca-[a-f0-9]{16}$")
        self.assertTrue(all("up" not in call.args[0] for call in docker.call_args_list))
        self.assertEqual(docker.call_args.args[1]["WEBHOOK_PORT"], "8080")
        for path, params, _ in self.calls:
            if path == "/api/v1/query":
                self.assertIn('namespace="scope",service="backend",operation="GET /health"', params["query"][0])

    def test_start_stops_on_missing_samples_and_runs_up_on_success(self):
        self.assertEqual(self.init()[0], 0)
        self.samples = False
        with patch.object(cli, "docker_call", side_effect=self.fake_docker) as docker:
            status, result = self.cli("start")
            self.assertEqual((status, result["status"]), (1, "blocked"))
            self.assertIn("entrypoint_metrics", [check["check"] for check in result["checks"]])
            self.assertTrue(all("up" not in call.args[0] for call in docker.call_args_list))
        self.samples = True
        with patch.object(cli, "docker_call", side_effect=self.fake_docker) as docker:
            status, result = self.cli("start")
            self.assertEqual((status, result["status"]), (0, "started"))
            self.assertEqual(docker.call_args.args[0][-6:], ["up", "-d", "--build", "--wait", "--wait-timeout", "90"])

    def test_remote_docker_endpoint_blocks_start(self):
        self.assertEqual(self.init()[0], 0)

        def remote_docker(command, env, timeout=15):
            if "inspect" in command:
                return subprocess.CompletedProcess(command, 0, "ssh://remote", "")
            return self.fake_docker(command, env, timeout)

        with patch.object(cli, "docker_call", side_effect=remote_docker) as docker:
            status, result = self.cli("start")
            self.assertEqual((status, result["status"]), (1, "blocked"))
            self.assertTrue(all("compose" not in call.args[0] for call in docker.call_args_list))

    def test_credentials_embedded_in_endpoint_are_rejected_without_creating_files(self):
        status, _ = self.cli("init", "--prometheus-url", "http://viewer-secret@localhost")
        self.assertEqual(status, 1)
        self.assertFalse(self.project.exists())


if __name__ == "__main__":
    unittest.main()
