"""Unit checks for the local lab application (install its requirements first)."""

import asyncio
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, patch

for dependency in (
    "fastapi", "httpx", "psycopg", "redis", "prometheus_client",
    "opentelemetry", "opentelemetry.sdk", "opentelemetry.exporter",
    "opentelemetry.exporter.otlp", "opentelemetry.exporter.otlp.proto",
    "opentelemetry.exporter.otlp.proto.http",
):
    if find_spec(dependency) is None:
        raise unittest.SkipTest(f"Live lab dependency is missing: {dependency}")

import httpx
from fastapi.testclient import TestClient

from evaluation.live_lab.app import main


class LiveAppTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(main, "initialize_items", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "check_item", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "check_cache", new_callable=AsyncMock))
        self.enterContext(patch.object(main, "BatchSpanProcessor"))
        self.enterContext(patch.object(main, "write_log", new_callable=AsyncMock))

    def test_checkout_exports_checkout_metrics_and_success_log(self):
        with TestClient(main.create_app("monolith")) as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok", "service": "monolith"})
            self.assertEqual(client.get("/checkout").status_code, 200)
            metrics = client.get("/metrics").text

        self.assertIn('live_requests_total{service="monolith",status="200"} 1.0', metrics)
        self.assertIn('live_request_duration_seconds_bucket{le="+Inf",service="monolith"} 1.0', metrics)
        self.assertEqual(main.write_log.await_args.args[2]["status"], 200)

    def test_monolith_reports_db_and_profile_failures(self):
        main.check_item.side_effect = main.DependencyFailure("db", "LockNotAvailable", sqlstate="55P03")
        with TestClient(main.create_app("monolith", profile_delay_ms=1000)) as client:
            self.assertEqual(client.get("/checkout").status_code, 503)

        fields = main.write_log.await_args.args[2]
        self.assertEqual(fields["failures"], [
            {"dependency": "db", "error": "LockNotAvailable", "sqlstate": "55P03"},
            {"dependency": "profile", "error": "timeout"},
        ])

    def test_orders_preserves_db_failure_when_profile_request_times_out(self):
        async def slow_profile(*args, **kwargs):
            await asyncio.sleep(10)

        main.check_item.side_effect = main.DependencyFailure("db", "LockNotAvailable", sqlstate="55P03")
        app = main.create_app("orders")
        with TestClient(app) as client:
            with patch.object(app.state.client, "get", side_effect=slow_profile) as get:
                self.assertEqual(client.get("/checkout").status_code, 503)

        get.assert_awaited_once()
        self.assertEqual(main.write_log.await_args.args[2]["failures"], [
            {"dependency": "db", "error": "LockNotAvailable", "sqlstate": "55P03"},
            {"dependency": "profile", "error": "timeout"},
        ])

    def test_gateway_propagates_w3c_trace(self):
        self.check_checkout_trace("gateway", "orders")

    def test_orders_propagates_w3c_trace(self):
        self.check_checkout_trace("orders", "profile")
        main.check_cache.assert_awaited_once()

    def check_checkout_trace(self, role, upstream):
        trace_id = "1234567890abcdef1234567890abcdef"
        app = main.create_app(role)
        with TestClient(app) as client:
            with patch.object(app.state.client, "get", new_callable=AsyncMock) as get:
                get.return_value = httpx.Response(200)
                response = client.get("/checkout", headers={"traceparent": f"00-{trace_id}-1234567890abcdef-01"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(get.await_args.args, (f"http://{upstream}:8000/checkout",))
        self.assertEqual(get.await_args.kwargs["headers"]["traceparent"].split("-")[1], trace_id)
        self.assertEqual(main.write_log.await_args.args[2]["trace_id"], trace_id)
