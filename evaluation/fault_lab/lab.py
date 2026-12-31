import json
import os
import queue
import random
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import redis

ROUTE = "/checkout"
PORT = 8080
DB_DSN = "host=db dbname=lab user=lab password=isolated-lab connect_timeout=2"
FAULT_DELAY = 0.24
WAIT_LIMIT = 0.12
REQUESTS = 24
MATCHED_REQUESTS = 12
CLIENTS = 2
SLOW_REQUEST_MS = 150


def clock_ms():
    return time.perf_counter() * 1000


def call(host, path, method="GET", timeout=3):
    connection = HTTPConnection(host, PORT, timeout=timeout)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class Application:
    def __init__(self):
        self.mode = "normal"
        self.pool = queue.Queue(maxsize=2)
        self.reserved = []
        self.workers = ThreadPoolExecutor(max_workers=2)
        self.worker_release = threading.Event()
        self.holders = []
        self.memory = []
        self.memory_lock = threading.Lock()
        self.cache = redis.Redis(host="cache", socket_timeout=2)
        self.cache.set("product", "ready")
        with psycopg.connect(DB_DSN, autocommit=True) as database:
            database.execute("CREATE TABLE IF NOT EXISTS product (id int PRIMARY KEY)")
            database.execute("INSERT INTO product VALUES (1) ON CONFLICT DO NOTHING")
        for _ in range(self.pool.maxsize):
            self.pool.put_nowait(psycopg.connect(DB_DSN, autocommit=True))

    def configure(self, mode):
        self.worker_release.set()
        for holder in self.holders:
            holder.result(timeout=2)
        self.holders.clear()
        for connection in self.reserved:
            self.pool.put_nowait(connection)
        self.reserved.clear()
        with self.memory_lock:
            self.memory.clear()
        self.mode = mode
        if mode == "pool":
            for _ in range(self.pool.maxsize):
                self.reserved.append(self.pool.get_nowait())
        if mode == "threads":
            self.worker_release.clear()
            for _ in range(2):
                started = threading.Event()

                def hold(ready):
                    ready.set()
                    self.worker_release.wait(timeout=30)

                self.holders.append(self.workers.submit(hold, started))
                if not started.wait(timeout=2):
                    raise RuntimeError("worker did not start")

    def database(self, measure):
        connection = self.pool.get(timeout=WAIT_LIMIT)

        def query():
            if self.mode in {"db_delay", "compound"}:
                connection.execute("SELECT pg_sleep(%s)", (FAULT_DELAY,))
            # FOR SHARE waits behind the runner's exclusive row lock.
            with connection.transaction():
                connection.execute("SET LOCAL lock_timeout = '120ms'")
                connection.execute("SELECT id FROM product WHERE id = 1 FOR SHARE").fetchone()

        try:
            measure("db", query)
        finally:
            self.pool.put_nowait(connection)

    def cached_product(self):
        if self.mode in {"cache_delay", "compound"}:
            self.cache.blpop("lab:empty", timeout=FAULT_DELAY)
        key = "lab:uncached" if self.mode == "cache_miss" else "product"
        return self.cache.get(key) is not None

    def network(self, index):
        status, _ = call("network", f"/ping/{self.mode}/{index}", timeout=1)
        if status != 200:
            raise OSError("dependency unavailable")

    def handle(self, index):
        spans = []
        timings = []
        current_span_id = ""
        span_count = 0
        root_start = 0

        def measure(service, operation, *, cache_lookup=False):
            nonlocal current_span_id, span_count, root_start
            parent_id = current_span_id
            span_count += 1
            span_id = current_span_id = f"s{span_count}"
            child_offset = len(timings)
            started = clock_ms()
            if not parent_id:
                root_start = started
            failed = True
            try:
                result = operation()
                failed = False
                return result
            finally:
                duration = clock_ms() - started
                child_time = sum(timings[child_offset:])
                timings[child_offset:] = [duration]
                current_span_id = parent_id
                span = {
                    "service": service,
                    "span_id": span_id,
                    "parent_span_id": parent_id,
                    "start_ms": round(started - root_start, 3),
                    "duration_ms": round(duration, 3),
                    "self_ms": round(max(0, duration - child_time), 3),
                    "error": failed,
                }
                if cache_lookup and not failed and type(result) is bool:
                    span["cache_hit"] = result
                spans.append(span)

        def checkout():
            if self.mode == "exception":
                raise RuntimeError("checkout exception")
            if self.mode == "version_v2" and index % 2 == 0:
                raise ValueError("v2 rejects a valid checkout")
            if self.mode == "memory":
                with self.memory_lock:
                    if len(self.memory) >= 8:
                        raise MemoryError("application allocation budget exceeded")
                    # Touch each page so allocation is real. The total stays at 8 MiB.
                    self.memory.append(bytes([index % 255 + 1]) * (1024 * 1024))
            if self.mode == "threads":
                future = self.workers.submit(lambda: None)
                try:
                    future.result(timeout=WAIT_LIMIT)
                finally:
                    future.cancel()
            hit = measure("cache", self.cached_product, cache_lookup=True)
            self.database(measure)
            if not hit:
                # Simulate the cost of rebuilding a checkout response after a miss.
                time.sleep(FAULT_DELAY)
            measure("network", lambda: self.network(index))
            return hit

        try:
            hit = measure("app", checkout)
            return 200, {"outcome": "ok", "route": ROUTE, "spans": spans,
                         "topology_complete": True, "cache_hit": hit}
        except (RuntimeError, ValueError, MemoryError, TimeoutError, queue.Empty,
                psycopg.Error, redis.RedisError, OSError):
            return 503, {"outcome": "error", "route": ROUTE, "spans": spans,
                         "topology_complete": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        role = self.server.role
        if self.path == "/health":
            self.respond(200, {"version": os.environ.get("LAB_UNRELATED_VERSION", "stable")})
            return
        if role == "app" and self.path.startswith(f"{ROUTE}?index="):
            self.respond(*self.server.app.handle(int(self.path.split("=")[1])))
            return
        if role == "network" and self.path.startswith("/ping/"):
            _, _, mode, index = self.path.split("/")
            if mode == "network_delay":
                time.sleep(FAULT_DELAY)
            if mode == "network_loss" and int(index) % 2 == 0:
                # Drop this application-layer response by closing the TCP connection.
                return
            if mode == "dns":
                try:
                    socket.getaddrinfo("missing-fault-lab.invalid.", PORT)
                except socket.gaierror:
                    self.respond(503, {})
                    return
            self.respond(200, {})
            return
        self.respond(404, {})

    def do_POST(self):
        if self.server.role == "app" and self.path.startswith("/configure/"):
            self.server.app.configure(self.path.rsplit("/", 1)[-1])
            self.respond(200, {})
        else:
            self.respond(404, {})


def serve(role):
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as server:
        server.role = role
        if role == "app":
            server.app = Application()
        server.serve_forever()


# Injection, root services, expected errors, and spans expected to show latency.
CASES = [
    ("normal", [], 0, ()),
    ("unrelated_deploy", [], 0, ()),
    ("db_delay", ["db"], 0, ("db",)),
    ("db_lock", ["db"], REQUESTS, ()),
    ("pool", ["app"], REQUESTS, ()),
    ("network_delay", ["network"], 0, ("network",)),
    ("network_loss", ["network"], REQUESTS // 2, ()),
    ("dns", ["network"], REQUESTS, ()),
    ("exception", ["app"], REQUESTS, ()),
    ("memory", ["app"], REQUESTS - 8, ()),
    ("threads", ["app"], REQUESTS, ()),
    ("cache_delay", ["cache"], 0, ("cache",)),
    ("cache_miss", ["cache"], 0, ("app",)),
    ("version_v2", ["app"], REQUESTS // 2, ()),
    ("compound", ["cache", "db"], 0, ("cache", "db")),
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ready(host):
    deadline = time.monotonic() + 30
    while True:
        try:
            status, response = call(host, "/health", timeout=1)
            if status == 200:
                return response
        except (OSError, TimeoutError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{host} did not become ready")
        time.sleep(0.25)


def sample(index):
    started = clock_ms()
    status, request = call("127.0.0.1", f"{ROUTE}?index={index}")
    request["duration_ms"] = round(clock_ms() - started, 3)
    require((status, request["outcome"]) in {(200, "ok"), (503, "error")},
            f"inconsistent checkout result: {status} {request}")
    return request


def sample_batch(count):
    with ThreadPoolExecutor(max_workers=CLIENTS) as load:
        return list(load.map(sample, range(count)))


def collect(case):
    mode, services, errors, slow_services = case
    case_id = uuid.uuid4().hex
    require(call("127.0.0.1", "/configure/normal", "POST")[0] == 200, "setup failed")
    matched = sample_batch(MATCHED_REQUESTS)
    require(all(request["outcome"] == "ok" and request["cache_hit"]
                and request["duration_ms"] < SLOW_REQUEST_MS for request in matched),
            f"{mode}: matched requests were not healthy")
    lock = None
    try:
        if mode == "db_lock":
            lock = psycopg.connect(DB_DSN)
            lock.execute("SELECT id FROM product WHERE id = 1 FOR UPDATE").fetchone()
        if mode == "unrelated_deploy":
            require(ready("unrelated")["version"] == "updated", "control deployment was absent")
        require(call("127.0.0.1", f"/configure/{mode}", "POST")[0] == 200, "injection failed")
        requests = sample_batch(REQUESTS)
        require(sum(request["outcome"] == "error" for request in requests) == errors,
                f"{mode}: unexpected error count")
        for service in slow_services:
            require(all(any(span["service"] == service and span["duration_ms"] >= 100
                            for span in request["spans"]) for request in requests),
                    f"{mode}: missing latency on {service}")
        if slow_services or not services:
            require(all((request["duration_ms"] >= SLOW_REQUEST_MS) == bool(slow_services)
                        for request in requests), f"{mode}: unexpected checkout latency")
        if mode == "cache_miss":
            require(all(not request["cache_hit"] for request in requests), "cache was not cold")
    finally:
        if lock is not None:
            lock.close()
        require(call("127.0.0.1", "/configure/normal", "POST")[0] == 200, "reset failed")
    recovery = [sample(index) for index in range(3)]
    require(all(request["outcome"] == "ok" and request["cache_hit"]
                and request["duration_ms"] < SLOW_REQUEST_MS
                and all(span["duration_ms"] < 100 for span in request["spans"])
                for request in recovery), f"{mode}: recovery failed")
    requests = matched + requests
    random.SystemRandom().shuffle(requests)
    return {
        "observation": {"case_id": case_id, "requests": requests},
        "truth": {"case_id": case_id, "services": services, "cause": mode},
        "verified_recovery_requests": len(recovery),
    }


def run_cases(stage):
    ready("127.0.0.1")
    ready("network")
    if stage == "baseline":
        require(ready("unrelated")["version"] == "stable", "wrong baseline revision")
    for case in CASES[:1] if stage == "baseline" else CASES[1:]:
        print(json.dumps(collect(case)), flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "collect":
        run_cases(sys.argv[2])
    else:
        serve(sys.argv[1])
