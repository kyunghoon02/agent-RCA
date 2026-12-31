import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from incident_platform.investigation_probes import build_probes
from incident_platform.investigation_runtime import _investigate
from incident_platform.providers.prometheus import PrometheusRangeResult


class RuntimeRecordingProbeTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(cluster_id="east", namespace="shop", environment="prod")
        self.start = datetime(2026, 8, 25, 3, 0, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=1)
        self.config = {
            **self.scope,
            "services": {"checkout": [], "inventory": []},
            "runtime_probes": {
                "enabled": True,
                "services": {"checkout": [
                    {"kind": "docker", "subject": "container", "origin": "docker-exporter"},
                    {"kind": "kubernetes", "subject": "deployment", "origin": "kube-exporter"},
                    {"kind": "postgresql", "subject": "orders-db", "origin": "pg-exporter"},
                ]},
            },
        }
        self.client = Mock()
        self.client.query_range.side_effect = self.query
        self.patch = patch(
            "incident_platform.investigation_probes.PrometheusHTTPAPI", return_value=self.client
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.mode = "normal"

    def query(self, expression, *, start, end, step_seconds, timeout_seconds):
        labels = dict(re.findall(r'(\w+)="([^"]+)"', expression))
        labels["__name__"] = f'rca_investigation_{labels["signal"]}'
        self.assertEqual(labels["service"], "checkout")
        self.assertTrue(all(labels[key] == value for key, value in self.scope.items()))
        first = datetime.fromisoformat(start).timestamp()
        last = datetime.fromisoformat(end).timestamp()
        self.assertEqual(step_seconds, 30)
        self.assertLessEqual(timeout_seconds, 2)
        self.assertIn(f">= {first - step_seconds}", expression)
        self.assertIn("time() - timestamp(", expression)
        value = "0"
        if first > self.start.timestamp():
            value = "42" if labels["kind"] == "postgresql" else "1"
        if self.mode == "wrong_scope":
            labels["service"] = "inventory"
        if self.mode == "missing":
            return PrometheusRangeResult(())
        if self.mode == "current_only":
            first += 3600
        return PrometheusRangeResult(({
            "metric": labels,
            "values": [[first, value], [last, value]],
        },))

    def build(self, service="checkout"):
        return build_probes(
            self.config, service=service, start=self.start, end=self.end,
            prometheus_url="http://prometheus:9090",
        )

    def test_requires_opt_in_and_service_allowlist(self):
        self.assertEqual(self.build("inventory"), {})
        self.config["runtime_probes"]["services"]["unlisted"] = (
            self.config["runtime_probes"]["services"]["checkout"]
        )
        self.assertEqual(self.build("unlisted"), {})
        self.config["runtime_probes"]["enabled"] = False
        self.assertEqual(self.build(), {})
        self.client.query_range.assert_not_called()

    def test_rejects_custom_query_configuration(self):
        self.config["runtime_probes"]["services"]["checkout"][0]["query"] = "up"
        with self.assertRaisesRegex(ValueError, "requires kind, subject and origin"):
            self.build()
        self.client.query_range.assert_not_called()

    def test_unavailable_evidence_stays_unknown(self):
        for mode in ("missing", "wrong_scope", "current_only"):
            with self.subTest(mode=mode):
                self.mode = mode
                callback = self.build()["container:unavailable"]
                self.assertEqual(callback(), [])

    def test_runtime_saves_historical_observations_through_existing_engine(self):
        history = Mock()
        history.get.return_value = None
        history.prior_keys.return_value = []
        history.prior_proposals.return_value = []
        incident = {
            "incident_id": "inc-test", "status": "REPORTED", "alert": {"labels": self.scope},
            "window": {"incident_start": self.start.isoformat(), "incident_end": self.end.isoformat()},
        }
        report = {"sli_assessment": {"entrypoint": {"service": "checkout"}, "sli_kind": "latency"}}
        _investigate(
            incident, report, self.config, "http://prometheus:9090", Mock(), False,
            history_factory=Mock(return_value=history),
        )
        result = history.save.call_args.kwargs["result"]
        self.assertEqual({
            (obs["subject"], obs["signal"], obs["source"], obs["value"], obs["baseline"], obs["at"])
            for obs in result["observations"]
        }, {
            ("container", "unavailable", "prometheus:docker-exporter", 1, 0, self.end.isoformat()),
            ("deployment", "unavailable", "prometheus:kube-exporter", 1, 0, self.end.isoformat()),
            ("orders-db", "lock_wait_ms", "prometheus:pg-exporter", 42, 0, self.end.isoformat()),
        })
        self.assertEqual(self.client.query_range.call_count, 6)
