import http.client
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "wire-test-token-" + "x" * 32
ROUTE = "/items/{id}"
RAW_IDS = ("private-item-one", "private-item-two")


def otlp_request(trace_number, raw_id, now):
    attributes = {
        "http.request.method": "GET",
        "http.route": ROUTE,
        "url.full": f"https://private.example/items/{raw_id}?secret=wire-value",
        "url.path": f"/items/{raw_id}",
    }
    return json.dumps({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "items"}},
            ]},
            "scopeSpans": [{"spans": [{
                "traceId": f"{trace_number:032x}",
                "spanId": "0000000000000001",
                "name": f"GET /items/{raw_id}",
                "kind": 2,
                "startTimeUnixNano": str(now),
                "endTimeUnixNano": str(now + 1_000_000),
                "attributes": [
                    {"key": key, "value": {"stringValue": value}}
                    for key, value in attributes.items()
                ],
            }]}],
        }],
    }).encode("utf-8")


@unittest.skipUnless(os.environ.get("RUN_DISCOVERY_WIRE") == "1", "requires RUN_DISCOVERY_WIRE=1")
class DiscoveryWireTests(unittest.TestCase):
    def test_otlp_retry_deduplication_and_declared_route(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        binary = directory / ("discovery.exe" if os.name == "nt" else "discovery")
        build = subprocess.run(
            ["go", "build", "-o", str(binary), "."],
            cwd=ROOT / "discovery", capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

        requests = queue.Queue()
        first_request = True
        request_lock = threading.Lock()

        class Backend(BaseHTTPRequestHandler):
            def do_POST(self):
                nonlocal first_request
                self.connection.settimeout(5)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with request_lock:
                    status = 503 if first_request else 204
                    first_request = False
                    requests.put((self.path, self.headers.get("Authorization"), body))
                self.send_response(status)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        self.addCleanup(backend.server_close)
        server_thread = threading.Thread(target=backend.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 5)
        self.addCleanup(backend.shutdown)

        env = {
            **os.environ,
            "DISCOVERY_ENVIRONMENT": "test",
            "DISCOVERY_CLUSTER_ID": "wire",
            "DISCOVERY_NAMESPACE": "default",
            "DISCOVERY_TOKEN": TOKEN,
            "DISCOVERY_BACKEND_URL": f"http://127.0.0.1:{backend.server_port}",
            "DISCOVERY_FLUSH_SECONDS": "1",
        }
        routes = directory / "routes.json"
        routes.write_text(json.dumps([{"method": "GET", "path": ROUTE}]), encoding="utf-8")
        preview = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "import_discovery.py"),
             "routes", str(routes), "--service", "items", "--version", "v1"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        declaration, = json.loads(preview.stdout)
        self.assertIs(declaration["complete"], False)
        self.assertEqual(declaration["operations"], ["GET /items/{id}"])

        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        env["DISCOVERY_LISTEN"] = f"127.0.0.1:{port}"
        log_path = directory / "discovery.log"
        with log_path.open("wb") as log_file:
            process = subprocess.Popen(
                [str(binary)], env=env, stdout=log_file, stderr=subprocess.STDOUT,
            )
        self.addCleanup(self.stop_process, process)
        self.wait_for_listener(process, port, log_path)

        now = time.time_ns()
        original = otlp_request(1, RAW_IDS[0], now)
        distinct = otlp_request(2, RAW_IDS[1], now)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"}
        for body in (original, original, distinct):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("POST", "/v1/traces", body, headers)
                response = connection.getresponse()
                payload = response.read()
                self.assertEqual(response.status, 200, payload)
            finally:
                connection.close()

        first, retry = (self.read_batch(requests, log_path) for _ in range(2))
        self.assertTrue(first["batch_id"])
        self.assertEqual(retry["batch_id"], first["batch_id"])
        self.assertEqual(retry, first)
        self.assertEqual(first["apis"], [{
            "service": declaration["service"],
            "operation": declaration["operations"][0],
            "count": 2,
        }])
        with self.assertRaises(queue.Empty):
            requests.get(timeout=2)

    def read_batch(self, requests, log_path):
        try:
            path, authorization, body = requests.get(timeout=15)
        except queue.Empty:
            self.fail(f"Timed out waiting for discovery batch\n{self.read_log(log_path)}")
        self.assertEqual(path, "/v1/discovery/batches")
        self.assertEqual(authorization, f"Bearer {TOKEN}")
        for secret in (*RAW_IDS, "private.example", "wire-value",
                       "00000000000000000000000000000001", "00000000000000000000000000000002"):
            self.assertNotIn(secret.encode(), body)
        return json.loads(body)

    def wait_for_listener(self, process, port, log_path):
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        self.fail(f"Discovery listener did not start\n{self.read_log(log_path)}")

    @staticmethod
    def read_log(path):
        return path.read_bytes()[-4096:].decode("utf-8", errors="replace")

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
