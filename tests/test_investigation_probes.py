from __future__ import annotations

import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from incident_platform.active_investigation import investigate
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
                incident = first >= test.start.timestamp()
                query = parameters["query"][0]
                entry = next(
                    entry for entry in test.config["services"]["checkoutservice"]
                    if all(f'{key}="{entry[key]}"' in query for key in ("subject", "signal"))
                )
                levels = ("0.3", "0.8", "0.6") if incident else ("0.1", "0.2", "0.15")
                if entry["signal"] == "lock_conflict":
                    levels = ("0", "1", "0") if incident else ("0", "0", "0")
                if test.mode == "concurrent_incident" and incident:
                    levels = {
                        "duration_ms": ("8", "45", "20"),
                        "utilization": ("0.8", "1", "0.9"),
                        "wait_ms": ("0", "25", "4"),
                        "queue_depth": ("0", "6", "2"),
                    }.get(entry["signal"], levels)
                series = {
                    "metric": {
                        **{k: test.config[k] for k in ("cluster_id", "namespace", "environment")},
                        "service": "checkoutservice",
                        **entry,
                        "sensitive_returned_label": "SELECT secret FROM users",
                    },
                    "values": [[first + offset, level] for offset, level in zip((0, 30, 60), levels)],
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
                if test.mode == "missing_origin":
                    series["metric"].pop("origin")
                if test.mode == "wrong_origin":
                    series["metric"]["origin"] = "forged"
                if test.mode == "baseline_origin" and not incident:
                    series["metric"]["origin"] = "forged"
                if test.mode == "unconfigured_origin":
                    series["metric"]["origin"] = entry["kind"]
                if test.mode == "invalid_binary":
                    series["values"][0][1] = "0.5"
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
        self.assertEqual(len(probes), 8)
        self.assertEqual(self.calls, [])
        probe = probes["orders-pool:utilization"]
        [record] = probe()
        self.assertEqual(set(record), {
            "evidence_id", "service", "subject", "signal", "source", "at", "value", "baseline"
        })
        self.assertEqual(record["source"], "prometheus:pool-instrumentation")
        self.assertEqual(record["at"], (self.start + timedelta(seconds=30)).isoformat())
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
            "signal": "utilization", "origin": "pool-instrumentation",
        }.items():
            self.assertIn(f'{key}="{value}"', query)
        self.assertIn("time() - timestamp(", query)
        self.assertIn("<= 60", query)
        self.assertEqual(incident["step"], ["30s"])
        self.assertEqual(incident["start"], [self.start.isoformat()])
        self.assertEqual(incident["end"], [self.end.isoformat()])
        self.assertEqual(baseline["start"], [(self.start - timedelta(seconds=150)).isoformat()])
        self.assertEqual(baseline["end"], [(self.start - timedelta(seconds=90)).isoformat()])

    def test_example_confirms_direct_findings_within_default_budget(self):
        self.mode = "concurrent_incident"
        targets = {("fp-9f1c78d2", "contention"), ("orders-pool", "exhaustion")}

        def investigate_example():
            probes = self.build()
            result = investigate(
                service="checkoutservice", start=self.start, end=self.end, probes=probes,
            )
            self.assertEqual(result["stop_reason"], "probes_exhausted")
            self.assertEqual(result["rounds"], len(probes))
            self.assertCountEqual(result["probe_keys"], probes)
            return {
                (finding["subject"], finding["family"]): finding["level"]
                for finding in result["findings"] if finding["role"] == "direct"
            }

        independent = investigate_example()
        self.assertEqual({key for key, level in independent.items() if level == "confirmed"}, targets)

        # Keep the incident samples identical while modeling a single producer per subject.
        for entry in self.config["services"]["checkoutservice"]:
            if entry.get("origin") == "client-timer":
                entry["origin"] = {"sql": "orders-db", "pool": "pool-instrumentation"}[entry["kind"]]
        same_origin = investigate_example()
        self.assertEqual({key: same_origin[key] for key in targets}, dict.fromkeys(targets, "suspected"))

    def test_rejects_incomplete_or_invalid_reads(self):
        for mode in ("multiple", "gap", "invalid", "nonfinite", "stale", "scope",
                     "mismatch", "warning", "oversize", "missing_origin", "wrong_origin",
                     "baseline_origin"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.assertEqual(self.build()["orders-pool:utilization"](), [])

    def test_unconfigured_origins_share_one_source_across_kinds(self):
        self.mode = "unconfigured_origin"
        for entry in self.config["services"]["checkoutservice"]:
            entry.pop("origin", None)
        probes = self.build()
        for key in ("orders-pool:utilization", "fp-9f1c78d2:lock_conflict"):
            with self.subTest(key=key):
                [record] = probes[key]()
                self.assertEqual(record["source"], "prometheus")
        for _, parameters in self.calls:
            self.assertNotIn("origin=", parameters["query"][0])

    def test_lock_conflict_accepts_binary_values_for_sql_and_lock(self):
        entries = self.config["services"]["checkoutservice"]
        for kind in ("sql", "lock"):
            with self.subTest(kind=kind):
                conflict_entry = next(entry for entry in entries if entry["signal"] == "lock_conflict")
                conflict_entry["kind"] = kind
                self.mode = "normal"
                probes = self.build()
                [record] = probes["fp-9f1c78d2:lock_conflict"]()
                [pool_record] = probes["orders-pool:utilization"]()
                self.assertEqual(record["source"], "prometheus:orders-db")
                self.assertNotEqual(record["source"], pool_record["source"])
                self.assertEqual((record["value"], record["baseline"]), (1, 0))
                self.mode = "invalid_binary"
                self.assertEqual(self.build()["fp-9f1c78d2:lock_conflict"](), [])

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
            {"origin": 'db",service="other'},
            {"origin": None},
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
