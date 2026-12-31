from __future__ import annotations

import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tools import rca_setup_probe


class SetupProbeTest(unittest.TestCase):
    def start_server(self, status: int, body: bytes) -> tuple[str, list[str]]:
        paths: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/prom", paths

    def test_discovers_unique_sorted_display_safe_options(self):
        def row(service, operation, namespace="app"):
            return {"metric": {"namespace": namespace, "service": service, "operation": operation}}

        rows = [
            row("worker", "run"),
            row("api", "GET /orders/{id}"),
            row("worker", "run"),
            row("api", "wrong-namespace", "other"),
            row("api", "escape\x1b[0m"),
            row("api", "spoof\u202e"),
            row("api", "trailing "),
            row("bad service", "run"),
            row("api", ["bad"]),
            {},
        ]
        payload = {"status": "success", "data": {"resultType": "vector", "result": rows}}
        url, paths = self.start_server(200, json.dumps(payload).encode())
        capabilities = {"git": "/bin/git", "kubectl": "/bin/kubectl"}
        with (
            patch.object(
                rca_setup_probe.shutil, "which", side_effect=capabilities.get
            ),
            patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://private"}, clear=True),
        ):
            self.assertEqual(
                rca_setup_probe.detect(url, "app"),
                {
                    "docker": False,
                    "git": True,
                    "kubernetes": True,
                    "otel": True,
                    "prometheus": True,
                    "services": [
                        {"service": "api", "operation": "GET /orders/{id}"},
                        {"service": "worker", "operation": "run"},
                    ],
                },
            )
        self.assertEqual(len(paths), 1)
        path = urlsplit(paths[0])
        self.assertEqual(path.path, "/prom/api/v1/query")
        self.assertEqual(parse_qs(path.query), {
            "query": [
                'count by (namespace, service, operation) '
                '(app_operation_duration_seconds_count{namespace="app",service!="",operation!=""})'
            ],
            "timeout": ["1s"],
        })

    def test_empty_vector_is_available(self):
        url, _ = self.start_server(
            200, b'{"status":"success","data":{"resultType":"vector","result":[]}}'
        )
        result = rca_setup_probe.detect(url, "app")
        self.assertTrue(result["prometheus"])
        self.assertEqual(result["services"], [])

    def test_invalid_endpoints_and_namespaces_send_no_request(self):
        with patch.object(rca_setup_probe.http.client, "HTTPConnection") as connect:
            for url, namespace in (
                ("http://user:secret@localhost", "app"),
                ("http://localhost?token=secret", "app"),
                ("ftp://localhost", "app"),
                ("http://localhost", 'app"}'),
            ):
                with self.subTest(url=url, namespace=namespace):
                    result = rca_setup_probe.detect(url, namespace)
                    self.assertFalse(result["prometheus"])
                    self.assertEqual(result["services"], [])
            connect.assert_not_called()

    def test_redirect_is_not_followed(self):
        url, paths = self.start_server(302, b"")
        self.assertFalse(rca_setup_probe.detect(url, "app")["prometheus"])
        self.assertEqual(len(paths), 1)

    def test_unusable_responses_fail_softly(self):
        for body in (b"not JSON", b'{"status":"error"}', b" " * (256 * 1024 + 1)):
            with self.subTest(size=len(body)):
                url, _ = self.start_server(200, body)
                self.assertFalse(rca_setup_probe.detect(url, "app")["prometheus"])

    def test_caller_deadline_even_if_query_stalls(self):
        release = Event()
        with (
            patch.object(rca_setup_probe, "_TIMEOUT_SECONDS", 0.05),
            patch.object(rca_setup_probe, "_query", side_effect=lambda *args: release.wait()),
        ):
            try:
                result = rca_setup_probe.detect("http://localhost", "app")
                self.assertFalse(release.is_set())
                self.assertFalse(result["prometheus"])
                self.assertEqual(result["services"], [])
            finally:
                release.set()


if __name__ == "__main__":
    unittest.main()
