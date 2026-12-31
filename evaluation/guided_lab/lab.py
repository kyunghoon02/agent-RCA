"""Bounded loopback workload and disposable Docker dependencies."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Empty, Queue
import socket
import socketserver
import struct
import subprocess
from threading import Thread
import time
import uuid


HOST = "127.0.0.1"
POSTGRES_IMAGE = "postgres:17-alpine"
PYTHON_IMAGE = "python:3.12.11-slim-bookworm"
POOL_SIZE = 4
POOL_TIMEOUT = 0.12
LOCK_TIMEOUT_MS = 180
DOWNSTREAM_TIMEOUT = 0.12


def docker(*args):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


@contextmanager
def container(image, port, *, options=(), command=(), copy=None):
    name = f"guided-lab-{uuid.uuid4().hex[:16]}"
    try:
        docker(
            "create", "--pull", "never", "--name", name, "--pids-limit", "64",
            "--publish", f"{HOST}::{port}", *options, image, *command,
        )
        if copy:
            docker("cp", str(copy), f"{name}:/worker.py")
        docker("start", name)
        bound = docker("port", name, f"{port}/tcp")
        host, _, number = bound.rpartition(":")
        if host != HOST:
            raise RuntimeError(f"unsafe Docker binding: {bound!r}")
        yield int(number)
    finally:
        result = subprocess.run(
            ["docker", "rm", "-fv", name], capture_output=True, text=True, timeout=30,
        )
        if result.returncode and "No such container" not in result.stderr:
            raise RuntimeError(result.stderr.strip())


def retry(operation, temporary):
    deadline = time.perf_counter() + 12
    while True:
        try:
            return operation()
        except temporary:
            if time.perf_counter() >= deadline:
                raise
            time.sleep(0.1)


def http(port, path, timeout=8):
    connection = HTTPConnection(HOST, port, timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        return response.status, json.loads(body)
    finally:
        connection.close()


class QuietHandler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        body = json.dumps(data).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, *_):
        pass


class LabHTTPServer(ThreadingHTTPServer):
    daemon_threads = False


@contextmanager
def server(server_type, handler):
    with server_type((HOST, 0), handler) as listener:
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield listener.server_address[1]
        finally:
            listener.shutdown()
            thread.join()


@contextmanager
def endpoints(slow, missing_name):
    class Downstream(QuietHandler):
        def do_GET(self):
            if slow:
                time.sleep(0.32 if slow is True else slow)
            self.send_json(200, {})

    class Resolver(socketserver.BaseRequestHandler):
        def handle(self):
            query, transport = self.request
            transaction = query[:2]
            question = query[12:]
            if missing_name:
                reply = struct.pack("!5H", 0x8183, 1, 0, 0, 0) + question
            else:
                answer = struct.pack("!6HI", 0xC00C, 1, 1, 0, 0, 4, 0x7F000001)
                reply = struct.pack("!5H", 0x8180, 1, 1, 0, 0) + question + answer
            transport.sendto(transaction + reply, self.client_address)

    with server(LabHTTPServer, Downstream) as downstream:
        with server(socketserver.UDPServer, Resolver) as resolver:
            yield downstream, resolver


def resolve(port):
    transaction = uuid.uuid4().bytes[:2]
    query = transaction + struct.pack("!5H", 0x0100, 1, 0, 0, 0)
    query += b"\x07profile\x04test\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(1)
        client.connect((HOST, port))
        client.send(query)
        response = client.recv(512)
    if response[:2] != transaction:
        raise RuntimeError("DNS transaction mismatch")
    flags, _, answers, _, _ = struct.unpack("!5H", response[2:12])
    rcode = flags & 15
    if (rcode, answers) == (3, 0):
        return False
    if (rcode, answers) != (0, 1) or socket.inet_ntoa(response[-4:]) != HOST:
        raise RuntimeError("unexpected lab DNS response")
    return True


@contextmanager
def dependencies():
    import psycopg

    with ExitStack() as stack:
        db_port = stack.enter_context(container(
            POSTGRES_IMAGE, 5432,
            options=("--memory", "256m", "--cpus", "1", "-e", "POSTGRES_PASSWORD=guided-lab"),
        ))
        worker_port = stack.enter_context(container(
            PYTHON_IMAGE, 8000,
            options=("--memory", "64m", "--memory-swap", "64m", "--cpus", "0.25"),
            command=("python", "/worker.py"),
            copy=Path(__file__).with_name("worker.py").resolve(),
        ))

        def connect():
            return psycopg.connect(
                host=HOST, port=db_port, user="postgres", password="guided-lab",
                connect_timeout=2, autocommit=True,
            )

        setup = stack.enter_context(retry(connect, psycopg.OperationalError))
        setup.execute("CREATE TABLE items (id integer PRIMARY KEY, reads integer NOT NULL)")
        setup.execute("INSERT INTO items VALUES (1, 0)")
        retry(lambda: http(worker_port, "/normal"), OSError)
        yield connect, worker_port


def elapsed_ms(start):
    return (time.perf_counter() - start) * 1000


def collect(connect, worker_port, *, pool=False, lock=False, slow=False,
            missing_name=False, resource="normal", surge=False, concurrency=None,
            sample_count=None):
    from psycopg.errors import LockNotAvailable

    # Idle leases and the lock holder are real database sessions. All sessions
    # are closed before the next window.
    with ExitStack() as stack:
        sessions = [stack.enter_context(connect()) for _ in range(POOL_SIZE)]
        for session in sessions:
            session.execute(f"SET lock_timeout = '{LOCK_TIMEOUT_MS}ms'")
            session.execute("SET statement_timeout = '1s'")
        available = Queue(POOL_SIZE)
        for session in sessions:
            available.put_nowait(session)
        held = [available.get_nowait() for _ in sessions] if pool else []

        if lock:
            holder = stack.enter_context(connect())
            holder.execute("BEGIN")
            holder.execute("SELECT id FROM items WHERE id = 1 FOR UPDATE")
            stack.callback(holder.execute, "ROLLBACK")

        downstream, resolver = stack.enter_context(endpoints(slow, missing_name))

        class Entry(QuietHandler):
            def do_GET(self):
                database_start = time.perf_counter()
                database_error = None
                utilization = (POOL_SIZE - available.qsize()) / POOL_SIZE
                queued = 0
                try:
                    session = available.get_nowait()
                except Empty:
                    queued = 1
                    try:
                        session = available.get(timeout=POOL_TIMEOUT)
                    except Empty:
                        session = None
                        database_error = "acquisition_timeout"
                wait = elapsed_ms(database_start)
                statement_start = time.perf_counter()
                if session is not None:
                    try:
                        session.execute("SELECT id FROM items WHERE id = 1 FOR KEY SHARE")
                    except LockNotAvailable as error:
                        database_error = error.sqlstate
                    finally:
                        available.put_nowait(session)
                statement_ms = elapsed_ms(statement_start)

                resolved = resolve(resolver)
                http_start = time.perf_counter()
                timeout = False
                if resolved:
                    try:
                        http(downstream, "/item", timeout=DOWNSTREAM_TIMEOUT)
                    except TimeoutError:
                        timeout = True

                http_ms = elapsed_ms(http_start) if resolved else None
                _, work = http(worker_port, f"/{resource}")
                failed = bool(database_error or timeout or not resolved)
                self.send_json(503 if failed else 200, {
                    "pool_utilization": utilization, "pool_wait_ms": wait,
                    "pool_queued": queued, "db_sqlstate": database_error,
                    "db_duration_ms": statement_ms if session is not None else None,
                    "dns_nxdomain": not resolved, "http_timeout": timeout, "http_ms": http_ms,
                    **work,
                })

        entry = stack.enter_context(server(LabHTTPServer, Entry))

        def request(_):
            begin = time.perf_counter()
            status, observations = http(entry, "/item")
            return {**observations, "status": status, "entry_ms": elapsed_ms(begin)}

        at = datetime.now(UTC)
        start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=concurrency or (4 if surge else 2)) as executor:
            requests = list(executor.map(request, range(sample_count or (12 if surge else 4))))
        for session in held:
            available.put_nowait(session)
        return at, time.perf_counter() - start, requests
