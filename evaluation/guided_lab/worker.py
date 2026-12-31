"""Resource endpoint executed inside a disposable, cgroup-limited container."""

import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import time


CGROUP = Path("/sys/fs/cgroup")


def anonymous_bytes():
    return int(dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())["anon"])


def measure(mode):
    start = time.perf_counter()
    before = int(dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())["nr_throttled"])
    anon_before = anonymous_bytes()
    if mode in {"/cpu", "/cpu-memory"}:
        hashlib.pbkdf2_hmac("sha256", b"lab", b"worker", 700_000)
    if mode in {"/memory", "/cpu-memory"}:
        buffer = bytearray(40 * 1024 * 1024)
        for index in range(0, len(buffer), 4096):
            buffer[index] = 1
    current = int((CGROUP / "memory.current").read_text())
    cap = int((CGROUP / "memory.max").read_text())
    after = int(dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())["nr_throttled"])
    return {
        "cpu_throttle": int(after > before),
        "memory_utilization": min(current / cap, 1),
        "memory_anon_growth_bytes": anonymous_bytes() - anon_before,
        "duration_ms": (time.perf_counter() - start) * 1000,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in {"/normal", "/cpu", "/memory", "/cpu-memory"}:
            self.send_error(404)
            return
        body = json.dumps(measure(self.path)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    with HTTPServer(("0.0.0.0", 8000), Handler) as server:
        server.serve_forever()
