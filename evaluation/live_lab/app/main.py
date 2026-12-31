"""Checkout service for the local mono and MSA experimental deployments."""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager

import httpx
import psycopg
import redis.asyncio as redis
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from starlette.background import BackgroundTask

DATABASE_URL = "postgresql://lab:isolated-lab@db:5432/lab"
REDIS_URL = "redis://cache:6379"
TEMPO_URL = "http://tempo:4318/v1/traces"
LOKI_URL = "http://loki:3100/loki/api/v1/push"
PROFILE_TIMEOUT = 0.4
LOGGER = logging.getLogger("uvicorn.error")


class DependencyFailure(Exception):
    def __init__(self, dependency: str, error: str, **details: str | int):
        super().__init__(error)
        self.fields = {"dependency": dependency, "error": error, **details}


async def initialize_items() -> None:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as connection:
        await connection.execute("CREATE TABLE IF NOT EXISTS items (id int PRIMARY KEY)")
        await connection.execute("INSERT INTO items (id) VALUES (1) ON CONFLICT DO NOTHING")


async def check_item() -> None:
    try:
        async with await psycopg.AsyncConnection.connect(DATABASE_URL, connect_timeout=1) as connection:
            await connection.execute("SET LOCAL lock_timeout = '300ms'")
            cursor = await connection.execute("SELECT id FROM items WHERE id = 1 FOR KEY SHARE")
            if await cursor.fetchone() is None:
                raise DependencyFailure("db", "item_missing")
    except psycopg.Error as exc:
        details = {"sqlstate": exc.sqlstate} if exc.sqlstate else {}
        raise DependencyFailure("db", type(exc).__name__, **details) from exc


async def get_profile(delay_ms: int) -> None:
    await asyncio.sleep(delay_ms / 1000)


async def check_cache(cache: redis.Redis) -> None:
    try:
        if await cache.get("item:1") is None:
            await cache.set("item:1", "1", ex=60)
    except redis.RedisError as exc:
        raise DependencyFailure("cache", type(exc).__name__) from exc


async def call_service(
    client: httpx.AsyncClient, tracer: trace.Tracer, service: str, timeout: float
) -> None:
    with tracer.start_as_current_span(f"GET {service}/checkout", kind=SpanKind.CLIENT) as span:
        span.set_attribute("server.address", service)
        headers: dict[str, str] = {}
        inject(headers)
        try:
            response = await asyncio.wait_for(
                client.get(f"http://{service}:8000/checkout", headers=headers), timeout,
            )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise DependencyFailure(service, "timeout") from exc
        except httpx.RequestError as exc:
            raise DependencyFailure(service, type(exc).__name__) from exc
        span.set_attribute("http.response.status_code", response.status_code)
        if response.is_error:
            raise DependencyFailure(service, "http_error", upstream_status=response.status_code)


async def check_profile(
    role: str, delay_ms: int, client: httpx.AsyncClient, tracer: trace.Tracer,
) -> None:
    if role == "orders":
        await call_service(client, tracer, "profile", timeout=PROFILE_TIMEOUT)
        return
    try:
        await asyncio.wait_for(get_profile(delay_ms), PROFILE_TIMEOUT)
    except TimeoutError as exc:
        raise DependencyFailure("profile", "timeout") from exc


async def observe_dependency(tracer: trace.Tracer, dependency: str, operation):
    with tracer.start_as_current_span(dependency) as span:
        try:
            await operation
        except DependencyFailure as exc:
            span.set_status(StatusCode.ERROR, str(exc))
            for key, value in exc.fields.items():
                span.set_attribute(key, value)
            return exc.fields
    return None


async def write_log(client: httpx.AsyncClient, role: str, fields: dict) -> None:
    line = json.dumps(fields, separators=(",", ":"))
    LOGGER.info("%s", line)
    payload = {"streams": [{"stream": {"service_name": role}, "values": [[str(time.time_ns()), line]]}]}
    try:
        response = await client.post(LOKI_URL, json=payload, timeout=0.25)
        response.raise_for_status()
    except httpx.HTTPError:
        LOGGER.debug("Loki log delivery failed", exc_info=True)


def create_app(role: str, profile_delay_ms: int = 0) -> FastAPI:
    if role not in {"monolith", "gateway", "orders", "profile"}:
        raise ValueError(f"Unknown ROLE: {role}")
    if profile_delay_ms < 0:
        raise ValueError("PROFILE_DELAY_MS must be nonnegative")

    registry = CollectorRegistry()
    requests = Counter("live_requests_total", "Checkout requests", ["service", "status"], registry=registry)
    duration = Histogram(
        "live_request_duration_seconds", "Checkout duration", ["service"], registry=registry,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if role in {"monolith", "orders"}:
            await initialize_items()
        provider = TracerProvider(resource=Resource.create({"service.name": role}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=TEMPO_URL, timeout=1)))
        cache = redis.from_url(REDIS_URL, socket_timeout=0.3, socket_connect_timeout=0.3) if role == "orders" else None
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                app.state.client = client
                app.state.tracer = provider.get_tracer(__name__)
                app.state.cache = cache
                yield
        finally:
            if cache is not None:
                await cache.aclose()
            await asyncio.to_thread(provider.shutdown)

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": role}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @app.get("/checkout")
    async def checkout(request: Request):
        started = time.perf_counter()
        tracer = request.app.state.tracer
        client = request.app.state.client
        status = 200
        fields: dict = {"service": role, "route": "/checkout"}
        failures = []
        with tracer.start_as_current_span(
            "GET /checkout", context=extract(dict(request.headers)), kind=SpanKind.SERVER,
        ) as span:
            fields["trace_id"] = f"{span.get_span_context().trace_id:032x}"
            try:
                if role == "gateway":
                    await call_service(client, tracer, "orders", timeout=2.0)
                elif role == "profile":
                    await get_profile(profile_delay_ms)
                else:
                    checks = [
                        observe_dependency(tracer, "db", check_item()),
                        observe_dependency(
                            tracer, "profile", check_profile(role, profile_delay_ms, client, tracer),
                        ),
                    ]
                    if role == "orders":
                        checks.append(observe_dependency(tracer, "cache", check_cache(request.app.state.cache)))
                    failures = [failure for failure in await asyncio.gather(*checks) if failure]
            except DependencyFailure as exc:
                failures = [exc.fields]
            if failures:
                status = 503
                fields.update(failures[0])
                fields["failures"] = failures
                span.set_status(StatusCode.ERROR)
                span.set_attribute("failed_dependencies", [failure["dependency"] for failure in failures])
                for key, value in failures[0].items():
                    span.set_attribute(key, value)
            span.set_attribute("http.response.status_code", status)

        elapsed = time.perf_counter() - started
        requests.labels(role, str(status)).inc()
        duration.labels(role).observe(elapsed)
        fields.update(status=status, duration_ms=round(elapsed * 1000, 3))
        return JSONResponse(
            {"status": "ok" if status == 200 else "unavailable"},
            status_code=status,
            background=BackgroundTask(write_log, client, role, fields),
        )

    return app


app = create_app(os.getenv("ROLE", "monolith"), int(os.getenv("PROFILE_DELAY_MS", "0")))
