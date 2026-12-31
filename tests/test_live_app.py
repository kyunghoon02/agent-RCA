"""Unit checks for the local lab application (install its requirements first)."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

for dependency in ("fastapi", "redis", "psycopg", "prometheus_client", "opentelemetry.exporter.otlp"):
    pytest.importorskip(dependency)

import httpx
from fastapi.testclient import TestClient

from evaluation.live_lab.app import main


@pytest.fixture(autouse=True)
def isolate_dependencies():
    with (
        patch.object(main, "initialize_items", new_callable=AsyncMock),
        patch.object(main, "check_item", new_callable=AsyncMock),
        patch.object(main, "check_cache", new_callable=AsyncMock),
        patch.object(main, "BatchSpanProcessor"),
        patch.object(main, "write_log", new_callable=AsyncMock),
    ):
        yield


def test_checkout_exports_checkout_metrics_and_success_log():
    with TestClient(main.create_app("monolith")) as client:
        assert client.get("/health").json() == {"status": "ok", "service": "monolith"}
        assert client.get("/checkout").status_code == 200
        metrics = client.get("/metrics").text

    assert 'live_requests_total{service="monolith",status="200"} 1.0' in metrics
    assert 'live_request_duration_seconds_bucket{le="+Inf",service="monolith"} 1.0' in metrics
    assert main.write_log.await_args.args[2]["status"] == 200


def test_monolith_reports_db_and_profile_failures():
    main.check_item.side_effect = main.DependencyFailure("db", "LockNotAvailable", sqlstate="55P03")
    with TestClient(main.create_app("monolith", profile_delay_ms=1000)) as client:
        assert client.get("/checkout").status_code == 503

    fields = main.write_log.await_args.args[2]
    assert fields["failures"] == [
        {"dependency": "db", "error": "LockNotAvailable", "sqlstate": "55P03"},
        {"dependency": "profile", "error": "timeout"},
    ]


def test_orders_preserves_db_failure_when_profile_request_times_out():
    async def slow_profile(*args, **kwargs):
        await asyncio.sleep(10)

    main.check_item.side_effect = main.DependencyFailure("db", "LockNotAvailable", sqlstate="55P03")
    app = main.create_app("orders")
    with TestClient(app) as client:
        with patch.object(app.state.client, "get", side_effect=slow_profile) as get:
            assert client.get("/checkout").status_code == 503

    get.assert_awaited_once()
    assert main.write_log.await_args.args[2]["failures"] == [
        {"dependency": "db", "error": "LockNotAvailable", "sqlstate": "55P03"},
        {"dependency": "profile", "error": "timeout"},
    ]


@pytest.mark.parametrize(("role", "upstream"), [("gateway", "orders"), ("orders", "profile")])
def test_checkout_propagates_w3c_trace(role, upstream):
    trace_id = "1234567890abcdef1234567890abcdef"
    app = main.create_app(role)
    with TestClient(app) as client:
        with patch.object(app.state.client, "get", new_callable=AsyncMock) as get:
            get.return_value = httpx.Response(200)
            response = client.get("/checkout", headers={"traceparent": f"00-{trace_id}-1234567890abcdef-01"})

    assert response.status_code == 200
    assert get.await_args.args == (f"http://{upstream}:8000/checkout",)
    assert get.await_args.kwargs["headers"]["traceparent"].split("-")[1] == trace_id
    assert main.write_log.await_args.args[2]["trace_id"] == trace_id
    if role == "orders":
        main.check_cache.assert_awaited_once()
