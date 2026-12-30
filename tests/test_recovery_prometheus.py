"""Recovery verdicts from a real Prometheus over isolated synthetic samples.

``make test-recovery-prometheus`` needs Docker. One container is started for the run.
It scrapes nothing, publishes a random port on 127.0.0.1 only and is removed at the
end, so no running service is ever contacted.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional

import tools.run_incident_worker as incident_runtime
from incident_platform.evidence import format_time
from incident_platform.incidents import AlertmanagerNormalizer
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.providers.prometheus import PrometheusHTTPAPI
from incident_platform.recovery import RecoveryPolicy, RecoveryVerifier
from tests.test_recovery import ACTED, FIRST_END, LAST_END, LEASE, OneClaim
from tests.test_sli_rca_pipeline import FIRED_AT, NOW, ONSET


ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_krca_runtime_config(ROOT / "config/examples/standalone-adapter.yaml")
IMAGE = os.environ.get("RECOVERY_PROMETHEUS_IMAGE", "prom/prometheus:v3.5.0")
FIRST_SAMPLE = FIRED_AT.timestamp() - 1800
LAST_SAMPLE = FIRST_END.timestamp() + 900
END = FIRST_END.timestamp()
STOP = END - 45
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
START_SCRIPT = (
    "promtool tsdb create-blocks-from openmetrics /tmp/samples.om /prometheus >/dev/null"
    " && exec prometheus --config.file=/tmp/prometheus.yml"
    " --storage.tsdb.path=/prometheus --storage.tsdb.retention.time=100y"
)


def steady(_timestamp):
    return 2.0


def until_action(timestamp):
    return ONSET <= timestamp < ACTED.timestamp()


@dataclass(frozen=True)
class Case:
    """Requests per second, when they are slow or fail, and when they are scraped."""

    verdict: str
    reason: str
    rate: Callable[[float], float] = steady
    slow: Callable[[float], bool] = until_action
    failing: Callable[[float], bool] = lambda _: False
    interval: int = 15
    # Samples are this much older than the evaluations of the queries.
    age: int = 4
    scraped: Callable[[float], bool] = lambda _: True
    # What rate(...[2m]) of the adapter still shows at the end of the period.
    qps_at_end: Optional[float] = None


CASES = {
    "steady": Case("RECOVERED", "STABLE_PERIOD_NORMAL", qps_at_end=2.0),
    "stopped": Case(
        "INSUFFICIENT_DATA",
        "TRAFFIC_LOST_BEFORE_END",
        rate=lambda now: 2.0 if now < STOP else 0.0,
        qps_at_end=1.22,
    ),
    # The last request is already part of the sample 49 seconds before the end.
    "stopped-at-a-scrape": Case(
        "INSUFFICIENT_DATA",
        "TRAFFIC_LOST_BEFORE_END",
        rate=lambda now: 2.0 if now < STOP - 4 else 0.0,
        qps_at_end=1.14,
    ),
    "resumed-later": Case(
        "INSUFFICIENT_DATA",
        "TRAFFIC_LOST_BEFORE_END",
        rate=lambda now: 0.0 if STOP <= now < END else 2.0,
        qps_at_end=1.22,
    ),
    "scrape-lost": Case(
        "INSUFFICIENT_DATA",
        "RECENT_TRAFFIC_UNCONFIRMED",
        scraped=lambda now: now < STOP,
    ),
    # The last sample with new requests is 34 seconds old and already the past.
    "stopped-and-lost": Case(
        "INSUFFICIENT_DATA",
        "RECENT_TRAFFIC_UNCONFIRMED",
        rate=lambda now: 2.0 if now < STOP else 0.0,
        scraped=lambda now: now < END - 30,
    ),
    "still-slow": Case(
        "NOT_RECOVERED", "SUSTAINED_REGRESSION", slow=lambda now: now >= ONSET
    ),
    "still-failing": Case(
        "NOT_RECOVERED", "SUSTAINED_REGRESSION", failing=lambda now: now >= ONSET
    ),
    "slow-then-stopped": Case(
        "NOT_RECOVERED",
        "SUSTAINED_REGRESSION",
        rate=lambda now: 2.0 if now < STOP else 0.0,
        slow=lambda now: now >= ONSET,
    ),
    "lower-after-action": Case(
        "RECOVERED",
        "STABLE_PERIOD_NORMAL",
        rate=lambda now: 2.0 if now < ACTED.timestamp() else 1.2,
        qps_at_end=1.2,
    ),
    # Its two-minute rate is close to that of "stopped": only new samples differ.
    "lower-at-the-end": Case(
        "RECOVERED",
        "STABLE_PERIOD_NORMAL",
        rate=lambda now: 2.0 if now < STOP else 0.2,
        qps_at_end=1.3,
    ),
    # Common 30-second scrapes, in both positions relative to the evaluations.
    "scrape-30s-steady": Case("RECOVERED", "STABLE_PERIOD_NORMAL", interval=30),
    "scrape-30s-older": Case("RECOVERED", "STABLE_PERIOD_NORMAL", interval=30, age=20),
    "scrape-30s-stopped": Case(
        "INSUFFICIENT_DATA",
        "TRAFFIC_LOST_BEFORE_END",
        rate=lambda now: 2.0 if now < STOP else 0.0,
        interval=30,
    ),
}


def samples(namespace, case):
    """Cumulative counters and histogram buckets, one list per metric family."""

    labels = f'namespace="{namespace}",service="app-server",operation="handle-request"'
    failures, duration = [], []
    exact = failed = total = 0.0
    buckets = dict.fromkeys((*BUCKETS, float("inf")), 0)
    # Requests are added second by second, so a change between scrapes counts.
    for second in range(int(FIRST_SAMPLE), int(LAST_SAMPLE) + 1):
        if (second + case.age - int(END)) % case.interval == 0 and case.scraped(second):
            failures.append(
                f"app_operation_failures_total{{{labels}}} {round(failed)} {second}"
            )
            duration += [
                f'app_operation_duration_seconds_bucket{{{labels},le="'
                f'{"+Inf" if limit == float("inf") else limit}"}} {count} {second}'
                for limit, count in buckets.items()
            ]
            duration += [
                f"app_operation_duration_seconds_count{{{labels}}} {round(exact)} {second}",
                f"app_operation_duration_seconds_sum{{{labels}}} {total:.3f} {second}",
            ]
        before = round(exact)
        exact += case.rate(second)
        arrived = round(exact) - before
        seconds = 0.9 if case.slow(second) else 0.08
        total += arrived * seconds
        failed += arrived * (0.4 if case.failing(second) else 0)
        for limit in buckets:
            buckets[limit] += arrived if seconds <= limit else 0
    return failures, duration


def openmetrics():
    families = [samples(name, case) for name, case in CASES.items()]
    lines = ["# TYPE app_operation_failures counter"]
    lines += [line for failures, _ in families for line in failures]
    lines.append("# TYPE app_operation_duration_seconds histogram")
    lines += [line for _, duration in families for line in duration]
    return "\n".join([*lines, "# EOF", ""])


def docker(*arguments):
    completed = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=300
    )
    if completed.returncode:
        raise RuntimeError(f"docker {arguments[0]} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


@unittest.skipUnless(
    os.environ.get("RECOVERY_PROMETHEUS_TEST") == "1",
    "RECOVERY_PROMETHEUS_TEST=1 and Docker are required for the Prometheus test",
)
class RealPrometheusRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        container = docker(
            "create", "--publish", "127.0.0.1::9090", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--entrypoint", "/bin/sh",
            IMAGE, "-c", START_SCRIPT,
        )
        cls.addClassCleanup(docker, "rm", "--force", "--volumes", container)
        with tempfile.TemporaryDirectory(prefix="agent-rca-recovery-") as temporary:
            for name, content in (
                ("samples.om", openmetrics()),
                ("prometheus.yml", "global: {}\n"),
            ):
                path = Path(temporary) / name
                path.write_text(content, encoding="utf-8", newline="\n")
                path.chmod(0o644)
                docker("cp", str(path), f"{container}:/tmp/{name}")
        docker("start", container)
        for _ in range(120):
            if docker("inspect", "--format", "{{.State.Running}}", container) != "true":
                break
            try:
                # The random port is only known, and only answers, once it runs.
                address = docker("port", container, "9090/tcp").splitlines()[0]
                cls.url = f"http://{address}"
                with urllib.request.urlopen(f"{cls.url}/-/ready", timeout=2):
                    return
            except (OSError, RuntimeError, IndexError, urllib.error.URLError):
                time.sleep(0.5)
        logs = subprocess.run(
            ["docker", "logs", container], capture_output=True, text=True
        )
        raise RuntimeError(f"Prometheus did not start: {logs.stderr[-2000:]}")

    def check(self, name):
        """The first check of one action, through the real client and verifier."""

        config = replace(CONFIG, namespace=name)
        payload = {
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "AppServerRequestSlow",
                        "cluster_id": CONFIG.cluster_id,
                        "namespace": name,
                        "service": "app-server",
                        "operation": "handle-request",
                        "krca_profile": "handle-request",
                        "severity": "warning",
                    },
                    "annotations": {"summary": "Requests are slow"},
                    "startsAt": format_time(FIRED_AT),
                    "endsAt": "0001-01-01T00:00:00Z",
                    "fingerprint": name,
                }
            ]
        }
        document = AlertmanagerNormalizer().normalize(payload, received_at=NOW)[0]
        queue = OneClaim(document=document.incident)
        verifier = RecoveryVerifier(
            queue,
            PrometheusHTTPAPI(self.url),
            config,
            incident_runtime._selected_krca_profile,
            worker_id="recovery-test",
            lease_duration=LEASE,
            policy=RecoveryPolicy(600, 600),
            clock=lambda: LAST_END,
        )
        verifier.process_one()
        (result,) = queue.results
        return result

    def qps_at_end(self, name):
        spec = CONFIG.query_spec
        expression = spec.scoped_expression(
            spec.qps_template, name, CONFIG.profiles[0].alerting_api
        )
        end = format_time(FIRST_END)
        (series,) = PrometheusHTTPAPI(self.url).query_range(
            expression, start=end, end=end, step_seconds=15, timeout_seconds=10
        ).series
        return float(series["values"][-1][1])

    def test_each_verdict(self):
        for name, case in CASES.items():
            with self.subTest(name):
                result = self.check(name)
                self.assertEqual(
                    (result["verdict"], result["reason_codes"]),
                    (case.verdict, [case.reason]),
                    result,
                )

    def test_the_adapter_rate_alone_cannot_tell(self):
        for name, case in CASES.items():
            if case.qps_at_end is not None:
                with self.subTest(name):
                    self.assertAlmostEqual(
                        self.qps_at_end(name), case.qps_at_end, delta=0.01
                    )


if __name__ == "__main__":
    unittest.main()
