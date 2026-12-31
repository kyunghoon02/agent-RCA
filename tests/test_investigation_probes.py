from __future__ import annotations

import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from incident_platform.investigation_probes import build_probes


class InvestigationProbeTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(
            Path("config/examples/investigation-probes.json").read_text(encoding="utf-8")
        )
        self.start = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=1)
        self.mode = "normal"
        self.calls = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                address = urlsplit(self.path)
                parameters = parse_qs(address.query)
                test.calls.append((address.path, parameters))
                first = datetime.fromisoformat(parameters["start"][0]).timestamp()
                level = "0.8" if first >= test.start.timestamp() else "0.2"
                series = {
                    "metric": {
                        **{k: test.config[k] for k in ("cluster_id", "namespace", "environment")},
                        "service": "checkoutservice",
                        "kind": "pool",
                        "subject": "orders-pool",
                        "signal": "utilization",
                        "sensitive_returned_label": "SELECT secret FROM users",
                    },
                    "values": [[first + offset, level] for offset in (0, 30, 60)],
                }
                result = [series]
                payload = {"status": "success", "data": {"resultType": "matrix", "result": result}}
                if test.mode == "multiple":
                    result.append(series)
                if test.mode == "gap":
                    series["values"].pop(1)
                if test.mode == "invalid":
                    series["values"][0][1] = "1.1"
                if test.mode == "nonfinite":
                    series["values"][0][1] = "NaN"
                if test.mode == "stale":
                    series["values"][-1][0] -= 60
                if test.mode == "scope":
                    series["metric"]["namespace"] = "other"
                if test.mode == "mismatch" and first < test.start.timestamp():
                    series["metric"]["instance"] = "replacement"
                if test.mode == "warning":
                    payload["warnings"] = ["sensitive URL"]
                if test.mode == "oversize":
                    payload["extra"] = "x" * (64 * 1024)
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def build(self):
        return build_probes(
            self.config, service="checkoutservice", start=self.start, end=self.end,
            prometheus_url=self.url,
        )

    def test_scoped_read_with_separate_baseline_and_cached_result(self):
        probes = self.build()
        self.assertEqual(len(probes), 5)
        self.assertEqual(self.calls, [])
        probe = probes["orders-pool:utilization"]
        [record] = probe()
        self.assertEqual(set(record), {
            "evidence_id", "service", "subject", "signal", "source", "at", "value", "baseline"
        })
        self.assertEqual(record["source"], "prometheus:pool")
        self.assertEqual(record["at"], self.end.isoformat())
        self.assertEqual((record["value"], record["baseline"]), (0.8, 0.2))
        self.assertNotIn("SELECT", repr(record))
        self.assertNotIn(self.url, repr(record))
        record["value"] = 0
        self.assertEqual(probe()[0]["value"], 0.8)
        self.assertEqual(len(self.calls), 2)
        (path, incident), (_, baseline) = self.calls
        self.assertEqual(path, "/api/v1/query_range")
        self.assertEqual(incident["query"], baseline["query"])
        query = incident["query"][0]
        for key, value in {
            "cluster_id": "dev-krca", "namespace": "online-boutique", "environment": "dev",
            "service": "checkoutservice", "kind": "pool", "subject": "orders-pool",
            "signal": "utilization",
        }.items():
            self.assertIn(f'{key}="{value}"', query)
        self.assertIn("time() - timestamp(", query)
        self.assertIn("<= 60", query)
        self.assertEqual(incident["step"], ["30s"])
        self.assertLess(datetime.fromisoformat(baseline["end"][0]), self.start)

    def test_rejects_incomplete_or_invalid_reads(self):
        for mode in ("multiple", "gap", "invalid", "nonfinite", "stale", "scope",
                     "mismatch", "warning", "oversize"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.assertEqual(self.build()["orders-pool:utilization"](), [])

    def test_deadline_prevents_additional_reads(self):
        probe = self.build()["orders-pool:utilization"]
        with patch("incident_platform.investigation_probes.time.monotonic", side_effect=[0, 13]):
            self.assertEqual(probe(), [])
        self.assertEqual(self.calls, [])

    def test_rejects_untrusted_config_inputs(self):
        entries = self.config["services"]["checkoutservice"]
        original = entries[0].copy()
        for mutation in (
            {"subject": 'raw SQL WHERE id=4'},
            {"subject": 'name",environment="prod'},
            {"expression": "up"},
            {"signal": "utilization"},
        ):
            with self.subTest(mutation=mutation):
                entries[0] = dict(original, **mutation)
                with self.assertRaises(ValueError):
                    self.build()
        entries[0] = original
        entries.extend([original] * 12)
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(self.calls, [])
