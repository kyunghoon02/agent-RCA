"""Run with PYTHONPATH=src and RUN_OPEN_DISCOVERY_WIRE=1 on a local Docker daemon."""

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

from incident_platform.active_investigation import investigate
from incident_platform.investigation_probes import build_probes, signal_hints
from tests.test_recovery_prometheus import IMAGE, START_SCRIPT, docker


SERVICE = "checkoutservice"
SUBJECT = "catalog-cache"
START = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
END = START + timedelta(seconds=90)
DIP = START + timedelta(seconds=30)
SIGNALS = {
    "cache_hit_ratio": ("cache-metrics", (0.97, 0.95, 0.99, 0.98), (0.99, 0.25, 0.98, 0.99)),
    "db_reads": ("database-metrics", (5, 6, 5, 5), (5, 6, 20, 5)),
    "service_request_rate": ("request-metrics", (10, 10, 10, 10), (10, 10, 10, 10)),
    "unlisted_signal": ("cache-metrics", (1, 1, 1, 1), (2, 2, 2, 2)),
}


def openmetrics(config):
    scope = {key: config[key] for key in ("cluster_id", "namespace", "environment")}
    lines = []
    for signal, (origin, baseline, incident) in SIGNALS.items():
        metric = f"rca_investigation_{signal}"
        lines.append(f"# TYPE {metric} gauge")
        labels = dict(scope, service=SERVICE, kind="metric", signal=signal, origin=origin)
        series = [dict(labels, subject=SUBJECT)]
        if signal == "cache_hit_ratio":
            series.extend(
                dict(labels, subject=f"foreign-{field}", **{field: "foreign"})
                for field in (*scope, "service")
            )
        for selectors in series:
            matchers = ",".join(f"{key}={json.dumps(value)}" for key, value in selectors.items())
            for offset, level in zip((-180, -150, -120, -90, 0, 30, 60, 90), baseline + incident):
                lines.append(f"{metric}{{{matchers}}} {level} {int(START.timestamp()) + offset}")
    return "\n".join([*lines, "# EOF", ""])


@unittest.skipUnless(os.environ.get("RUN_OPEN_DISCOVERY_WIRE") == "1", "requires local Docker")
class OpenDiscoveryWireTests(unittest.TestCase):
    def test_discovered_cache_drop_supports_unregistered_hypothesis(self):
        config = json.loads(
            Path("config/examples/open-investigation.json").read_text(encoding="utf-8")
        )
        config["services"][SERVICE] = []
        container = docker(
            "create", "--publish", "127.0.0.1::9090", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--entrypoint", "/bin/sh",
            os.environ.get("OPEN_DISCOVERY_PROMETHEUS_IMAGE", IMAGE), "-c", START_SCRIPT,
        )
        self.addCleanup(docker, "rm", "--force", "--volumes", container)
        with tempfile.TemporaryDirectory(prefix="agent-rca-open-discovery-") as directory:
            for name, content in (("samples.om", openmetrics(config)), ("prometheus.yml", "global: {}\n")):
                path = Path(directory) / name
                path.write_text(content, encoding="utf-8", newline="\n")
                path.chmod(0o644)
                docker("cp", str(path), f"{container}:/tmp/{name}")
        docker("start", container)
        for _ in range(60):
            if docker("inspect", "--format", "{{.State.Running}}", container) != "true":
                state = docker("inspect", "--format", "{{json .State}}", container)
                self.fail(f"Prometheus exited: {state}")
            try:
                address = docker("port", container, "9090/tcp").splitlines()[0]
                url = f"http://{address}"
                with urlopen(f"{url}/-/ready", timeout=2):
                    break
            except (OSError, RuntimeError, IndexError):
                time.sleep(0.5)
        else:
            self.fail("Prometheus did not become ready")

        probes = build_probes(config, service=SERVICE, start=START, end=END, prometheus_url=url)
        ratio_key = f"{SUBJECT}:cache_hit_ratio"
        reads_key = f"{SUBJECT}:db_reads"
        demand_key = f"{SUBJECT}:service_request_rate"
        self.assertCountEqual(probes, (ratio_key, reads_key, demand_key))
        proposal = {
            "title": "Cache hit ratio drop",
            "subject": SUBJECT,
            "checks": [
                {"key": ratio_key, "expect": "fall", "role": "support"},
                {"key": reads_key, "expect": "rise", "role": "support"},
                {"key": demand_key, "expect": "rise", "role": "refute"},
            ],
        }
        result = investigate(
            service=SERVICE, start=START, end=END, probes=probes,
            prior_proposals=[proposal], signal_hints=signal_hints(config, SERVICE, list(probes)),
        )
        self.assertCountEqual(result["probe_keys"], [ratio_key, reads_key, demand_key])
        [accepted] = result["proposals"]
        self.assertCountEqual(accepted["checks"], proposal["checks"])
        self.assertEqual(result["stop_reason"], "probes_exhausted")
        rows = {row["signal"]: row for row in result["observations"]}
        ratio = rows["cache_hit_ratio"]
        self.assertEqual(
            (ratio["value"], ratio["baseline"], ratio["at"]), (0.25, 0.95, DIP.isoformat())
        )
        reads = rows["db_reads"]
        self.assertEqual((reads["value"], reads["baseline"]), (20, 6))
        self.assertNotEqual(ratio["source"], reads["source"])
        [finding] = [row for row in result["findings"] if row["family"] == "open"]
        self.assertEqual((finding["title"], finding["level"]), (proposal["title"], "likely"))
        self.assertCountEqual(finding["support_ids"], [ratio["evidence_id"], reads["evidence_id"]])
        self.assertEqual(finding["missing_signals"], [])
