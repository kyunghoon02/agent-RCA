"""Run with RUN_AGENT_RCA_CLI_WIRE=1 and a local Linux-container Docker daemon."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
import uuid

from tools import agent_rca_cli as cli


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "cli-wire"
OPENER = build_opener(ProxyHandler({}), cli.NoRedirect())
REQUEST_RATE = 'rate(app_operation_duration_seconds_count{namespace="wire-app"}[2m])'
WORKER_PROBE = """
import json
import os
import sys
import time
from incident_platform.providers.prometheus import PrometheusHTTPAPI

end = time.time()
result = PrometheusHTTPAPI(os.environ["PROMETHEUS_BASE_URL"]).query_range(
    sys.argv[1], start=str(end - 3), end=str(end), step_seconds=1, timeout_seconds=5,
)
print(json.dumps(result.series))
"""


@unittest.skipUnless(os.getenv("RUN_AGENT_RCA_CLI_WIRE") == "1", "requires local Docker")
class AgentRcaCliWireTest(unittest.TestCase):
    def run_command(self, command, stage, timeout=30, env=None, safe_output=False):
        try:
            result = subprocess.run(
                command, cwd=cli.ROOT, env=env or self.env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.fail(f"{stage} timed out after {timeout}s")
        if result.returncode:
            output = f": {result.stdout.strip()}" if safe_output else ""
            self.fail(f"{stage} exited {result.returncode}{output}")
        return result.stdout.strip()

    def invoke(self, verb, *args, timeout=30):
        output = self.run_command(
            [sys.executable, "-m", "tools.agent_rca_cli", verb,
             "--project-dir", str(self.project), "--json", *args],
            verb, timeout=timeout, safe_output=True,
        )
        return json.loads(output)

    def remove_local_images(self, docker, project_name):
        for service in ("runtime", "viewer", "mcp"):
            tag = f"{project_name}-{service}:local"
            if self.run_command(docker + ["image", "ls", "-q", tag], "find standalone image"):
                self.run_command(docker + ["image", "rm", tag], "remove standalone image")

    def request(self, url, payload=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(url, json.dumps(payload).encode() if payload else None, headers)
        with OPENER.open(request, timeout=5) as response:
            return json.load(response)

    def wait_for(self, stage, probe, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if result := probe():
                    return result
            except (OSError, URLError):
                pass
            time.sleep(1)
        self.fail(f"{stage} did not become ready within {timeout}s")

    def test_standalone(self):
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("DOCKER_", "COMPOSE_", "BUILDKIT_", "BUILDX_"))
            and not key.upper().endswith("_PROXY")
            and key.upper() not in {"AGENT_RCA_PROMETHEUS_READ_TOKEN", "AGENT_RCA_VIEWER_READ_TOKEN"}
        }
        context = self.run_command(["docker", "context", "show"], "read Docker context")
        docker = ["docker", "--context", context]
        endpoint = self.run_command(
            docker + ["context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
            "inspect Docker context",
        )
        self.assertTrue(endpoint.startswith(("unix:///", "npipe:////./pipe/")),
                        "A local Docker context is required")
        fixture_name = f"rca-wire-{uuid.uuid4().hex[:12]}"
        fixture = docker + ["compose", "--project-name", fixture_name, "--env-file",
                            os.devnull, "-f", str(FIXTURE / "compose.yaml")]
        self.addCleanup(self.run_command, fixture + ["down", "--volumes"], "remove metric fixture")
        self.run_command(fixture + ["up", "-d"], "start metric fixture", timeout=180)
        port = self.run_command(fixture + ["port", "prometheus", "9090"], "read Prometheus port")
        host_prometheus = f"http://{port}"
        query = urlencode({"query": REQUEST_RATE})
        self.wait_for("Prometheus scrape",
                      lambda: self.request(f"{host_prometheus}/api/v1/query?{query}")["data"]["result"])

        temporary = tempfile.TemporaryDirectory(prefix="rca-cli-wire-")
        self.addCleanup(temporary.cleanup)
        self.project = (Path(temporary.name) / "onboarding project").resolve()
        with socket.socket() as webhook_socket, socket.socket() as viewer_socket:
            webhook_socket.bind(("127.0.0.1", 0))
            viewer_socket.bind(("127.0.0.1", 0))
            webhook_port = webhook_socket.getsockname()[1]
            viewer_port = viewer_socket.getsockname()[1]
            self.assertEqual(self.invoke(
                "init", "--cluster", "wire-cluster", "--namespace", "wire-app",
                "--service", "backend", "--operation", "GET /health",
                "--prometheus-url", host_prometheus,
                "--runtime-prometheus-url", f"http://{fixture_name}:9090",
                "--webhook-port", str(webhook_port), "--viewer-port", str(viewer_port),
            )["status"], "initialized")

        discovery = self.invoke("discover")
        candidates = discovery["prometheus"]["candidates"]
        self.assertEqual([(row["service"], row["operation"]) for row in candidates],
                         [("backend", "GET /health")])
        self.assertIn("app_operation_duration_seconds_bucket", candidates[0]["metrics"])
        self.assertIn("app_operation_failures_total", candidates[0]["metrics"])

        doctor = self.invoke("doctor")
        self.assertEqual(doctor["status"], "ready")
        samples = doctor["profiles"][0]["operations"][0]["samples"]
        self.assertEqual(samples, {"qps": True, "latency": True, "failure_rate": True,
                                   "latency_baseline": False})

        project_hash = hashlib.sha256(os.path.normcase(str(self.project)).encode()).hexdigest()
        project_name = f"agent-rca-{project_hash[:16]}"
        project_containers = docker + ["ps", "-aq", "--filter", f"label=com.docker.compose.project={project_name}"]
        dry_run = self.invoke("start", "--dry-run")
        self.assertEqual(dry_run["status"], "dry_run")
        self.assertEqual(self.run_command(project_containers, "check dry-run side effects"), "")
        self.assertIn(project_name, dry_run["command"])

        with patch.dict(os.environ, self.env, clear=True):
            _, adapter = cli.load_project(self.project)
            values = cli.compose_env(self.project, adapter)
            compose, compose_env = cli.compose_command(self.project, values)
        self.assertEqual(dry_run["command"], compose + ["up", "-d", "--build", "--wait",
                                                       "--wait-timeout", "90"])
        self.addCleanup(self.remove_local_images, docker, project_name)
        self.addCleanup(self.run_command, compose + ["down", "--volumes"],
                        "remove standalone stack", timeout=90, env=compose_env)
        started = self.invoke("start", timeout=930)
        self.assertEqual(started["status"], "started")
        self.assertEqual(started["project_name"], project_name)

        prometheus = self.run_command(fixture + ["ps", "-q", "prometheus"], "find Prometheus container")
        self.run_command(docker + ["network", "connect", "--alias", fixture_name,
                                   f"{project_name}_default", prometheus], "connect runtime Prometheus")
        self.addCleanup(self.run_command, docker + ["network", "disconnect",
                        f"{project_name}_default", prometheus], "disconnect runtime Prometheus")
        response = json.loads(self.run_command(
            compose + ["exec", "-T", "incident-worker", "python", "-c", WORKER_PROBE, REQUEST_RATE],
            "query Prometheus from incident-worker", env=compose_env,
        ))
        self.assertEqual([row["metric"]["namespace"] for row in response], ["wire-app"])
        self.assertGreater(float(response[0]["values"][-1][1]), 0)
        self.assertEqual(self.run_command(
            compose + ["exec", "-T", "agent-worker", "printenv", "AGENT_RCA_MODEL_ENABLED",
                       "ACTIVE_INVESTIGATION_MODEL_ENABLED"],
            "verify model flags", env=compose_env,
        ).splitlines(), ["false", "false"])
        self.verify_webhook_to_viewer(webhook_port, viewer_port, fixture_name,
                                      values["WEBHOOK_BEARER_TOKEN"])

    def verify_webhook_to_viewer(self, webhook_port, viewer_port, fingerprint, token):
        labels = {
            "alertname": "AppServerRequestSlow", "cluster": "wire-cluster",
            "namespace": "wire-app", "service": "backend", "operation": "GET /health",
            "severity": "warning", "rca_enabled": "true", "agent_rca_enabled": "true",
        }
        alert = {
            "status": "firing", "labels": labels, "annotations": {"summary": fingerprint},
            "startsAt": datetime.now(timezone.utc).isoformat(), "fingerprint": fingerprint,
        }
        self.request(f"http://127.0.0.1:{webhook_port}/v1/alertmanager/webhook", {
            "version": "4", "status": "firing", "receiver": "cli-wire", "groupKey": fingerprint,
            "groupLabels": {"alertname": labels["alertname"]}, "commonLabels": labels,
            "commonAnnotations": {}, "alerts": [alert],
        }, token=token)
        url = f"http://127.0.0.1:{viewer_port}/api/viewer/api/v1/incidents?namespace=wire-app"
        items = self.wait_for("Webhook incident in Viewer", lambda: self.request(url)["items"])
        self.assertEqual([item["alert_name"] for item in items], [labels["alertname"]])


if __name__ == "__main__":
    unittest.main()
