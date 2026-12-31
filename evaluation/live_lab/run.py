"""Collect blinded checkout cases from an already running local lab."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
from random import SystemRandom
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4


LAB = Path(__file__).resolve().parent
INTERVAL = 0.25
MIN_DURATION = 15
DELAY_MS = 750
SCENARIOS = {
    "normal": (),
    "pg-lock": ("pg-lock",),
    "profile-delay": ("profile-delay",),
    "combined": ("pg-lock", "profile-delay"),
}


@dataclass(frozen=True)
class Sample:
    started: float
    latency_ms: float
    success: bool


def checkout():
    connection = HTTPConnection("127.0.0.1", 18100, timeout=5)
    started = time.time()
    tick = time.monotonic()
    try:
        connection.request("GET", "/checkout")
        response = connection.getresponse()
        response.read()
        success = 200 <= response.status < 300
    except (OSError, HTTPException):
        success = False
    finally:
        connection.close()
    return Sample(started, (time.monotonic() - tick) * 1000, success)


class Traffic:
    def __enter__(self):
        self.samples = []
        self.stop = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=24)
        self.thread = threading.Thread(target=self._send)
        self.thread.start()
        return self

    def _send(self):
        tick = time.monotonic()
        while not self.stop.is_set():
            self.samples.append(self.pool.submit(checkout))
            tick += INTERVAL
            self.stop.wait(max(0, tick - time.monotonic()))

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()
        self.pool.shutdown()

    def alert(self, environment, start, end):
        samples = [future.result() for future in list(self.samples)]
        samples = [sample for sample in samples if start <= sample.started < end]
        if not samples:
            raise RuntimeError("No checkout samples in the measurement window")
        return {
            "service": "monolith" if environment == "mono" else "gateway",
            "operation": "checkout",
            "error_rate": sum(not sample.success for sample in samples) / len(samples),
            "latency_ms": statistics.quantiles(
                [sample.latency_ms for sample in samples], n=100, method="inclusive"
            )[94] if len(samples) > 1 else samples[0].latency_ms,
            "request_rate": len(samples) / (end - start),
        }


def command(args, *, payload=None):
    result = subprocess.run(
        args, input=payload, capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)} exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


def database():
    import psycopg

    return psycopg.connect(
        host="127.0.0.1", port=18132, user="lab", password="isolated-lab",
        dbname="lab", connect_timeout=5, options="-c statement_timeout=5000",
    )


@contextmanager
def pg_lock():
    with database() as connection:
        row = connection.execute("SELECT id FROM items WHERE id=1 FOR UPDATE").fetchone()
        if row != (1,):
            raise RuntimeError("Expected items row id=1 in the lab database")
        try:
            yield connection.info.backend_pid
        finally:
            connection.rollback()


def require_waiter(blocker_pid):
    deadline = time.monotonic() + 10
    with database() as connection:
        connection.autocommit = True
        while True:
            row = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND %s = ANY(pg_blocking_pids(pid)))",
                (blocker_pid,),
            ).fetchone()
            if row == (True,):
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("No checkout session blocked by the injected row lock")
            time.sleep(INTERVAL)


@contextmanager
def compose_delay(environment):
    service = "monolith" if environment == "mono" else "profile"
    compose = [
        "docker", "compose", "-p", "rca-live",
        "-f", str(LAB / "compose.yaml"), "-f", str(LAB / "observability.yaml"),
    ]
    recreate = [
        "--profile", environment, "up", "-d", "--no-deps", "--force-recreate",
        "--wait", "--wait-timeout", "45", service,
    ]
    with tempfile.TemporaryDirectory(prefix="rca-live-") as directory:
        override = Path(directory) / "delay.yaml"
        override.write_text(json.dumps({
            "services": {service: {"environment": {"PROFILE_DELAY_MS": str(DELAY_MS)}}},
        }), encoding="utf-8")
        try:
            command(compose + ["-f", str(override)] + recreate)
            actual = command(compose + [
                "--profile", environment, "exec", "-T", service, "printenv", "PROFILE_DELAY_MS",
            ])
            if actual != str(DELAY_MS):
                raise RuntimeError(f"Expected PROFILE_DELAY_MS={DELAY_MS} on {service}")
            yield
        finally:
            command(compose + recreate)


def local_selector(selector, app):
    return (
        selector.get("namespaces", ["rca-live"]) == ["rca-live"]
        and not (set(selector) - {"namespaces", "labelSelectors"})
        and selector.get("labelSelectors", {}).get("app") == app
    )


def scoped_chaos(path):
    import yaml

    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Expected one NetworkChaos manifest")
    spec = manifest.get("spec", {})
    selector = spec.get("selector", {})
    target = spec.get("target")
    if (
        manifest.get("apiVersion") != "chaos-mesh.org/v1alpha1"
        or manifest.get("kind") != "NetworkChaos"
        or manifest.get("metadata", {}).get("namespace", "rca-live") != "rca-live"
        or spec.get("action") != "delay"
        or not local_selector(selector, "profile")
        or (target is not None and not local_selector(target.get("selector", {}), "orders"))
        or "externalTargets" in spec
    ):
        raise ValueError("Expected a NetworkChaos delay scoped to profile in rca-live")
    selector["namespaces"] = ["rca-live"]
    if target is not None:
        target["selector"]["namespaces"] = ["rca-live"]
    manifest["metadata"] = {"namespace": "rca-live", "name": f"checkout-delay-{uuid4().hex}"}
    return manifest


@contextmanager
def k8s_delay(path):
    kubectl = [
        "kubectl", "--kubeconfig", str(Path(tempfile.gettempdir()) / "rca-live-lab" / "kubeconfig"),
        "--context", "kind-rca-live-lab", "--namespace", "rca-live",
    ]
    manifest = scoped_chaos(path)
    resource = f"networkchaos/{manifest['metadata']['name']}"
    try:
        command(kubectl + ["apply", "-f", "-"], payload=json.dumps(manifest))
        command(kubectl + ["wait", "--for=condition=AllInjected", "--timeout=60s", resource])
        yield
        command(kubectl + ["wait", "--for=condition=AllInjected", "--timeout=1s", resource])
    finally:
        command(kubectl + ["delete", resource, "--ignore-not-found=true", "--wait=true", "--timeout=90s"])


def recovery():
    deadline = time.monotonic() + 45
    consecutive = []
    while time.monotonic() < deadline:
        sample = checkout()
        if sample.success and sample.latency_ms < 500:
            consecutive.append(round(sample.latency_ms, 2))
            if len(consecutive) == 3:
                return consecutive
        else:
            consecutive.clear()
        time.sleep(INTERVAL)
    raise RuntimeError("Expected three consecutive successful checkouts under 500 ms")


def append(path, row):
    line = json.dumps(row, ensure_ascii=False, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def truth(case_id, environment, scenario):
    faults = SCENARIOS[scenario]
    services, mechanism, cause, restored = [], [], [], []
    if "pg-lock" in faults:
        services.append("db")
        mechanism.append("PostgreSQL row lock")
        cause.append("An open transaction held a write lock on items.id=1")
        restored.append("Rolled back the locking transaction")
    if "profile-delay" in faults:
        services.append("monolith" if environment == "mono" else "profile")
        mechanism.append("NetworkChaos delay" if environment == "k8s" else "Injected application delay")
        cause.append("Injected latency in the profile request path")
        restored.append("Deleted NetworkChaos" if environment == "k8s" else "Recreated the service with its base configuration")
    return {
        "case_id": case_id, "services": services, "function": "checkout" if faults else "",
        "mechanism": "; ".join(mechanism), "cause": "; ".join(cause), "recovery": "; ".join(restored),
    }


def run_case(options, scenario, query):
    case_id = uuid4().hex
    environment = options.environment
    output = options.output
    faults = SCENARIOS[scenario]
    check = {"case_id": case_id, "scenario": scenario, "environment": environment, "injection": []}
    checks_path = output / "private" / "checks.jsonl"
    try:
        with Traffic() as traffic, ExitStack() as injections:
            if "profile-delay" in faults:
                delay = k8s_delay(options.chaos_file) if environment == "k8s" else compose_delay(environment)
                injections.enter_context(delay)
                check["injection"].append("profile-delay")
            blocker = None
            if "pg-lock" in faults:
                blocker = injections.enter_context(pg_lock())
                require_waiter(blocker)
                check["injection"].append("pg-lock")
            start = time.time()
            time.sleep(options.duration)
            end = time.time()
            observations = {}
            names = ["locks", "metrics", "logs", "traces"]
            if environment == "k8s":
                names.append("pods")

            def fetch(tool, *, stop=None):
                if tool not in names:
                    raise ValueError(f"Unsupported observation tool: {tool}")
                if tool == "locks" and blocker is not None:
                    require_waiter(blocker)
                result = query(tool, environment, start, time.time() if stop is None else stop)
                if (
                    not isinstance(result, dict) or "error" in result
                    or result.get("ok") is False or result.get("isError") is True
                ):
                    raise RuntimeError(f"{tool} probe failed: {result!r}")
                return result

            for name in names:
                observations[name] = fetch(name, stop=end)
            if blocker is not None and not any(
                wait.get("holder_pid") == blocker for wait in observations["locks"].get("waits", [])
            ):
                raise RuntimeError("Locks probe missed the waiter for the injected row lock")
            alert = traffic.alert(environment, start, end)
            if options.live_active:
                from .study import run_live_active

                active = run_live_active(alert, environment, fetch)
                append(output / "private" / "live-active.jsonl", {"case_id": case_id, "result": active})
        check["cleanup"] = "passed"
    except (Exception, KeyboardInterrupt) as error:
        check["error"] = str(error) or type(error).__name__
        print(f"{scenario} failed: {check['error']}", file=sys.stderr)
        if isinstance(error, KeyboardInterrupt):
            raise
    finally:
        try:
            check["recovery_ms"] = recovery()
        except Exception as error:
            check["recovery_error"] = str(error)
            print(f"{scenario} recovery failed: {error}", file=sys.stderr)
        finally:
            append(checks_path, check)

    if "recovery_error" in check or "cleanup" not in check:
        return False
    append(output / "private" / "truth.jsonl", truth(case_id, environment, scenario))
    append(output / "cases.jsonl", {
        "case_id": case_id, "environment": environment, "alert": alert, "observations": observations,
    })
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, choices=("mono", "msa", "k8s"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--chaos-file", type=Path)
    parser.add_argument("--duration", type=int, default=MIN_DURATION, help="Measurement seconds per case (minimum 15)")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="Run only this scenario, repeatable")
    parser.add_argument("--live-active", action="store_true")
    options = parser.parse_args(argv)
    if options.duration < MIN_DURATION:
        parser.error("--duration must be at least 15 seconds")
    scenarios = list(dict.fromkeys(options.scenario or SCENARIOS))
    if options.environment == "k8s" and any("profile-delay" in SCENARIOS[name] for name in scenarios):
        if not options.chaos_file or not options.chaos_file.is_file():
            parser.error("k8s profile delay requires an existing --chaos-file")

    from .probes import query

    SystemRandom().shuffle(scenarios)
    for scenario in scenarios:
        if not run_case(options, scenario, query):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
