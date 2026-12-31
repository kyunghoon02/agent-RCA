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
from incident_platform.investigation_probes import build_probes, discover_catalog, signal_hints


class InvestigationProbeTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(
            Path("config/examples/investigation-probes.json").read_text(encoding="utf-8")
        )
        self.start = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=1)
        self.mode = "normal"
        self.calls = []
        self.discovered = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                address = urlsplit(self.path)
                parameters = parse_qs(address.query)
                test.calls.append((address.path, parameters))
                first = datetime.fromisoformat(parameters["start"][0]).timestamp()
                if parameters["start"] == parameters["end"]:
                    payload = {
                        "status": "success",
                        "data": {"resultType": "matrix", "result": test.discovered},
                    }
                    if test.mode == "discovery_warning":
                        payload["warnings"] = ["incomplete"]
                    if test.mode == "discovery_oversize":
                        payload["extra"] = "x" * (64 * 1024)
                    self.respond(payload, status=503 if test.mode == "discovery_unavailable" else 200)
                    return
                incident = first >= test.start.timestamp()
                query = parameters["query"][0]
                entry = next(
                    entry for entry in (
                        test.config["services"]["checkoutservice"]
                        + [
                            {key: value for key, value in row["metric"].items() if key in {
                                "kind", "subject", "signal", "origin"
                            }}
                            for row in test.discovered
                        ]
                    )
                    if all(f'{key}="{entry[key]}"' in query for key in ("subject", "signal"))
                )
                levels = ("0.3", "0.8", "0.6") if incident else ("0.1", "0.2", "0.15")
                if entry["signal"] == "cache_hit_ratio":
                    levels = ("0.99", "0.25", "0.99") if incident else ("0.99", "0.95", "0.97")
                if entry["signal"] == "lock_conflict":
                    levels = ("0", "1", "0") if incident else ("0", "0", "0")
                if test.mode == "concurrent_incident" and incident:
                    levels = {
                        "duration_ms": ("8", "45", "20"),
                        "utilization": ("0.8", "1", "0.9"),
                        "wait_ms": ("0", "25", "4"),
                        "queue_depth": ("0", "6", "2"),
                    }.get(entry["signal"], levels)
                if test.mode == "extended":
                    levels = ("0.3", "0.8", "0.6", "0.9", "0.7")
                series = {
                    "metric": {
                        **{k: test.config[k] for k in ("cluster_id", "namespace", "environment")},
                        "service": "checkoutservice",
                        **entry,
                        "sensitive_returned_label": "SELECT secret FROM users",
                    },
                    "values": [[first + index * 30, level] for index, level in enumerate(levels)],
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
                if any(row["metric"]["subject"] == entry["subject"] for row in test.discovered):
                    series["metric"].pop("sensitive_returned_label")
                    series["metric"]["__name__"] = f'rca_investigation_{entry["signal"]}'
                self.respond(payload)

            def respond(self, payload, *, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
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

    def build(self, **kwargs):
        return build_probes(
            self.config, service="checkoutservice", start=self.start, end=self.end,
            prometheus_url=self.url, **kwargs,
        )

    def configure_discovery(self):
        self.config = json.loads(
            Path("config/examples/open-investigation.json").read_text(encoding="utf-8")
        )

    def catalog_row(self, signal, subject, **overrides):
        allowed = self.config["open_signals"]["checkoutservice"]
        return {
            "metric": {
                **{key: self.config[key] for key in ("cluster_id", "namespace", "environment")},
                "service": "checkoutservice",
                "kind": allowed.get(signal, {}).get("kind", "metric"),
                "signal": signal,
                "subject": subject,
                "__name__": f"rca_investigation_{signal}",
                **overrides,
            },
            "values": [[self.end.timestamp(), "0.5"]],
        }

    def test_discovery_merges_scoped_aggregates_and_preserves_explicit_precedence(self):
        self.configure_discovery()
        self.discovered = [
            self.catalog_row("cache_hit_ratio", "checkout-cache", origin="ignored-by-explicit"),
            self.catalog_row("cache_miss_logs", "cache", origin="log-rollup"),
            self.catalog_row("span_delay_ms", "checkout"),
            self.catalog_row("service_request_rate", "checkout"),
        ]
        probes = self.build()
        self.assertEqual(list(probes), [
            "place-order:duration_ms", "checkout-cache:cache_hit_ratio", "cache:cache_miss_logs",
            "checkout:service_request_rate", "checkout:span_delay_ms",
        ])
        [(path, params)] = self.calls
        self.assertEqual(path, "/api/v1/query_range")
        self.assertEqual(params["start"], [self.end.isoformat()])
        query = params["query"][0]
        for branch in query.split(" or "):
            for key in ("cluster_id", "namespace", "environment"):
                self.assertIn(f'{key}="{self.config[key]}"', branch)
            self.assertIn('service="checkoutservice"', branch)
            self.assertIn("time() - timestamp(", branch)
            self.assertIn("<= 60", branch)
        self.assertEqual(signal_hints(self.config, "checkoutservice", list(probes)), {
            "checkout-cache:cache_hit_ratio": "cache_hit_ratio",
            "cache:cache_miss_logs": "cache_miss_logs",
            "checkout:service_request_rate": "request_rate",
            "checkout:span_delay_ms": "span_delay_ms",
        })
        self.assertEqual(signal_hints(self.config, "paymentservice", list(probes)), {})
        [row] = probes["cache:cache_miss_logs"]()
        self.assertEqual(row["source"], "prometheus:log-rollup")
        self.assertEqual((row["value"], row["baseline"]), (0.8, 0.2))
        [row] = probes["checkout-cache:cache_hit_ratio"]()
        self.assertEqual(row["source"], "prometheus")

    def test_discovery_excludes_untrusted_stale_and_ambiguous_series(self):
        self.configure_discovery()
        stale = self.catalog_row("db_reads", "stale")
        stale["values"][0][0] -= 60
        self.discovered = [
            stale,
            self.catalog_row("db_reads", "malformed-origin", origin=None),
            self.catalog_row("db_reads", "raw-label", log_line="private"),
            self.catalog_row("db_reads", "wrong-kind", kind="trace"),
            self.catalog_row("db_reads", "wrong-metric", __name__="another_metric"),
            self.catalog_row("db_reads", "duplicate", origin="a"),
            self.catalog_row("db_reads", "duplicate", origin="b"),
            self.catalog_row("not_allowed", "unknown"),
            self.catalog_row("request_rate", "reserved"),
            *[
                self.catalog_row("db_reads", key, **{key: "foreign"})
                for key in ("cluster_id", "namespace", "environment", "service")
            ],
            self.catalog_row("db_reads", "valid"),
        ]
        self.assertEqual(list(self.build()), [
            "place-order:duration_ms", "checkout-cache:cache_hit_ratio", "valid:db_reads",
        ])

    def test_open_minimum_uses_both_windows_and_preserves_dip_time(self):
        self.configure_discovery()
        self.discovered = [self.catalog_row("cache_hit_ratio", "secondary-cache")]
        probes = self.build()
        for subject in ("checkout-cache", "secondary-cache"):
            with self.subTest(subject=subject):
                [row] = probes[f"{subject}:cache_hit_ratio"]()
                self.assertEqual((row["value"], row["baseline"]), (0.25, 0.95))
                self.assertEqual(row["at"], (self.start + timedelta(seconds=30)).isoformat())

        self.config["open_signals"]["checkoutservice"]["cache_hit_ratio"]["aggregation"] = "max"
        [row] = self.build()["secondary-cache:cache_hit_ratio"]()
        self.assertEqual((row["value"], row["baseline"]), (0.99, 0.99))
        self.assertEqual(row["at"], self.end.isoformat())

    def test_open_signals_reject_invalid_aggregation(self):
        self.configure_discovery()
        entry = self.config["open_signals"]["checkoutservice"]["cache_hit_ratio"]
        for invalid in ("avg", None, ["min"]):
            with self.subTest(aggregation=invalid):
                entry["aggregation"] = invalid
                with self.assertRaisesRegex(ValueError, "aggregation"):
                    self.build()
        self.assertEqual(self.calls, [])

    def test_discovery_opt_in_and_failure_leave_static_probes_available(self):
        self.configure_discovery()
        self.discovered = [self.catalog_row("db_reads", "cache")] * 49
        self.config["discovery"]["enabled"] = False
        static = list(self.build())
        self.assertEqual(self.calls, [])
        self.config["discovery"]["enabled"] = True
        for mode in ("normal", "discovery_warning", "discovery_unavailable", "discovery_oversize"):
            with self.subTest(mode=mode):
                self.mode = mode
                probes = self.build()
                self.assertEqual(list(probes), static)
                self.assertEqual(len(probes["place-order:duration_ms"]()), 1)

    def test_discovery_caps_returned_probes_and_reserves_gate_signal_names(self):
        self.configure_discovery()
        self.discovered = [self.catalog_row("db_reads", f"cache-{index:02}") for index in range(20)]
        self.assertEqual(list(self.build())[2:], [f"cache-{index:02}:db_reads" for index in range(10)])
        self.config["open_signals"]["checkoutservice"]["request_rate"] = {
            "kind": "metric", "alias": "request_rate",
        }
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.build()

    def test_prefix_discovery_adds_and_removes_unregistered_signals(self):
        self.configure_discovery()
        self.config["discovery"]["signal_prefixes"] = ["custom_", "request_", "cache_"]
        self.discovered = [
            self.catalog_row("custom_jobs", "worker", origin="internal"),
            self.catalog_row("custom_jobs", "other-service", service="paymentservice"),
            self.catalog_row("custom_jobs", "other-env", environment="development"),
            self.catalog_row("custom_jobs", "other-cluster", cluster_id="other"),
            self.catalog_row("custom_jobs", "other-namespace", namespace="other"),
            self.catalog_row("custom_jobs", "raw-label", message="private"),
            self.catalog_row("custom_jobs", "noncanonical", __name__="another_metric"),
            self.catalog_row("custom_jobs", "unsupported-kind", kind="sql"),
            self.catalog_row("cache_hit_ratio", "wrong-kind", kind="trace"),
            self.catalog_row("request_rate", "reserved"),
            self.catalog_row("unmatched_jobs", "worker"),
        ]
        probes = self.build()
        self.assertEqual(list(probes)[2:], ["worker:custom_jobs"])
        query = self.calls[0][1]["query"][0]
        self.assertIn('__name__=~"rca_investigation_(custom_|request_|cache_)[a-z0-9_]*"', query)
        self.assertNotIn("worker:custom_jobs", signal_hints(self.config, "checkoutservice", list(probes)))
        [observation] = probes["worker:custom_jobs"]()
        self.assertEqual((observation["signal"], observation["value"]), ("custom_jobs", 0.8))
        catalog = discover_catalog(
            self.config, service="checkoutservice", start=self.start, end=self.end, prometheus_url=self.url,
        )
        self.assertFalse(catalog[0]["discovered"])
        self.assertEqual(catalog[-1], {
            "key": "worker:custom_jobs", "kind": "metric", "signal": "custom_jobs",
            "subject": "worker", "discovered": True,
        })
        self.discovered.clear()
        self.assertNotIn("worker:custom_jobs", self.build())
        self.mode = "gap"
        self.assertEqual(discover_catalog(
            self.config, service="checkoutservice", start=self.start, end=self.end, prometheus_url=self.url,
        ), [])

    def test_prefix_discovery_requires_opt_in_and_a_configured_service(self):
        self.configure_discovery()
        self.config["discovery"] = {"enabled": False, "signal_prefixes": ["custom_"]}
        self.discovered = [self.catalog_row("custom_jobs", "worker")]
        self.assertNotIn("worker:custom_jobs", self.build())
        self.config["discovery"]["enabled"] = True
        self.config["services"].pop("checkoutservice")
        self.config["open_signals"].clear()
        self.assertEqual(self.build(), {})
        self.assertEqual(self.calls, [])
        for prefixes in ([], None, ["."], ["custom.*"], [""], ["a"], ["foo", "foo"]):
            with self.subTest(prefixes=prefixes):
                self.config["discovery"]["signal_prefixes"] = prefixes
                with self.assertRaisesRegex(ValueError, "signal_prefixes"):
                    self.build()

    def test_prefix_candidates_fill_only_remaining_slots_after_registered_signals(self):
        self.configure_discovery()
        self.config["discovery"]["signal_prefixes"] = ["custom_"]
        self.discovered = [
            *[self.catalog_row("custom_jobs", f"aaa-{index:02}") for index in range(20)],
            self.catalog_row("db_reads", "zzz"),
        ]
        self.assertEqual(list(self.build())[2:], [
            "zzz:db_reads", *[f"aaa-{index:02}:custom_jobs" for index in range(9)],
        ])
        self.discovered *= 3
        self.assertEqual(len(self.build()), 2)

    def test_detail_sink_gets_once_only_bounded_successful_samples(self):
        captured = []
        probes = self.build(detail_sink=lambda *detail: captured.append(detail))
        probe = probes["orders-pool:utilization"]
        [observation] = probe()
        self.assertEqual(probe(), [observation])
        [detail] = captured
        self.assertEqual(detail, (
            observation,
            {
                "kind": "pool", "signal": "utilization", "aggregation": "max",
                "sample_count": 3, "baseline_count": 3, "truncated": False,
            },
            [
                {"at": (self.start + timedelta(seconds=offset)).isoformat(), "value": value}
                for offset, value in ((0, 0.3), (30, 0.8), (60, 0.6))
            ],
        ))
        self.mode = "gap"
        self.assertEqual(probes["place-order:duration_ms"](), [])
        self.assertEqual(len(captured), 1)

    def test_detail_sink_keeps_only_three_extreme_incident_samples(self):
        self.mode = "extended"
        self.end += timedelta(minutes=1)
        captured = []
        self.build(detail_sink=lambda *detail: captured.append(detail))["orders-pool:utilization"]()
        [(observation, attributes, samples)] = captured
        self.assertEqual(observation["value"], 0.9)
        self.assertEqual((attributes["sample_count"], attributes["baseline_count"]), (5, 5))
        self.assertTrue(attributes["truncated"])
        self.assertEqual([sample["value"] for sample in samples], [0.8, 0.9, 0.7])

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
