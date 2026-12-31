"""Wire validation and PostgreSQL replay tests for sampled critical paths."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from unittest.mock import patch

from incident_platform.critical_paths import query_critical_paths
from incident_platform.discovery import parse_batch
from tests import test_discovery as existing
from tools import run_discovery


def observation(minute):
    value = existing.observation(minute)
    value["critical_paths"] = [{
        "root_service": "app-server",
        "root_operation": "GET /orders",
        "duration_us": 100,
        "error": False,
        "incomplete": True,
        "segments": [
            {"service": "pay", "operation": "POST /pay", "duration_us": 60},
            {"service": "app-server", "operation": "orders.render", "duration_us": 30},
        ],
    }]
    return value


class CriticalPathContractTest(unittest.TestCase):
    def test_valid_paths_preserve_segment_order_and_empty_matches_legacy(self):
        value = observation(0)
        self.assertEqual(parse_batch(value).body["critical_paths"], value["critical_paths"])
        legacy = existing.observation(0)
        self.assertEqual(parse_batch(legacy), parse_batch({**legacy, "critical_paths": []}))

    def test_rejects_invalid_paths(self):
        value = observation(0)
        path = value["critical_paths"][0]
        segment = path["segments"][0]
        for bad_paths in (
            None,
            [path] * 33,
            [{**path, "segments": [segment] * 33}],
            [{**path, "trace_id": "unexpected"}],
            [{**path, "root_service": "missing"}],
            [{**path, "error": 0}],
            [{**path, "incomplete": "true"}],
            [{**path, "duration_us": 89}],
            [{**path, "duration_us": 2**63}],
            [{**path, "segments": [{**segment, "duration_us": True}]}],
            [{**path, "segments": [{**segment, "duration_us": -1}]}],
            [{**path, "segments": [{**segment, "operation": "SELECT * FROM orders"}]}],
            [{**path, "segments": [{**segment, "operation": "GET https://example.com/orders"}]}],
            [{**path, "segments": [{**segment, "operation": "GET /orders?id=42"}]}],
            [{**path, "segments": [{**segment, "service": "x" * 101}]}],
        ):
            with self.subTest(paths=repr(bad_paths)[:90]), self.assertRaises(ValueError):
                parse_batch({**value, "critical_paths": bad_paths})
        raw_root = "GET https://example.com/orders"
        value["apis"][0]["operation"] = raw_root
        value["edges"][0]["source_operation"] = raw_root
        path["root_operation"] = raw_root
        with self.assertRaises(ValueError):
            parse_batch(value)


@unittest.skipUnless(os.getenv("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class PostgreSQLCriticalPathTest(unittest.TestCase):
    # Use the existing disposable PostgreSQL schema fixture without inheriting its tests.
    setUpClass = classmethod(existing.PostgreSQLDiscoveryTest.setUpClass.__func__)
    setUp = existing.PostgreSQLDiscoveryTest.setUp

    def test_filters_limits_retries_and_checkpoint_replay(self):
        latest = observation(2)
        latest["critical_paths"][0]["error"] = True
        scope = existing.SCOPE
        with patch("incident_platform.discovery.CHECKPOINT_BATCHES", 2):
            for value in (existing.observation(0), latest, observation(1)):
                self.assertEqual(existing.request(self.app, value)[0], 201)
            self.repository.backfill_checkpoints(scope)
        self.assertEqual(existing.request(self.app, latest)[0], 200)
        changed = deepcopy(latest)
        changed["critical_paths"][0]["error"] = False
        self.assertEqual(existing.request(self.app, changed)[0], 409)
        self.repository.ingest(parse_batch({**observation(2), "namespace": "other"}))
        self.assertEqual(self.repository.graph(scope, existing.at(2))["apis"][0]["observations"], 3)

        start, end = existing.at(0), existing.at(2)
        result = query_critical_paths(self.connect, scope, start, end, service="pay")
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["incomplete_count"], 2)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["unattributed_us"], 20)
        self.assertEqual(result["contributions"], [
            {"service": "pay", "operation": "POST /pay", "duration_us": 120},
            {"service": "app-server", "operation": "orders.render", "duration_us": 60},
        ])
        limited = query_critical_paths(self.connect, scope, start, end, limit=1)
        self.assertTrue(limited["truncated"])
        self.assertTrue(limited["contributions_truncated"])
        self.assertTrue(limited["incomplete"])
        self.assertEqual(limited["error_count"], 1)
        empty = query_critical_paths(self.connect, scope, start, start)
        self.assertEqual(empty["sample_count"], 0)
        unmatched = query_critical_paths(self.connect, scope, start, end, service="missing")
        self.assertEqual(unmatched["sample_count"], 0)

    def test_cli_queries_postgresql_without_writes(self):
        self.repository.ingest(parse_batch(observation(0)))

        def connect_read_only():
            connection = self.connect()
            connection.read_only = True
            return connection

        output = io.StringIO()
        argv = [
            "run_discovery.py", "critical-paths", existing.at(0).isoformat(),
            existing.at(0).isoformat(), "--service", "pay", "--limit", "1",
        ]
        with (
            patch("sys.argv", argv),
            patch.object(run_discovery, "connection_factory", return_value=connect_read_only),
            patch.object(run_discovery, "scope_from_environment", return_value=existing.SCOPE),
            redirect_stdout(output),
        ):
            run_discovery.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["contributions"][0]["duration_us"], 60)
