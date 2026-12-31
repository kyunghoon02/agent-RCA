#!/usr/bin/env python3
"""Serve discovery writes over WSGI or query the scoped graph from an operator CLI."""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import threading

from incident_platform.critical_paths import DEFAULT_QUERY_PATHS, query_critical_paths
from incident_platform.discovery import (
    BatchConflict,
    DiscoveryRepository,
    DiscoveryScope,
    SCOPE_FIELDS,
    parse_batch,
    utc_time,
)
from incident_platform.postgresql import apply_migrations

# Fits maximum-size batches, including JSON-escaped non-BMP API keys.
MAX_BODY_BYTES = 10 * 1024 * 1024
LOG = logging.getLogger(__name__)


def scope_from_environment() -> DiscoveryScope:
    return DiscoveryScope(*(os.environ["DISCOVERY_" + key.upper()] for key in SCOPE_FIELDS))


def connection_factory():
    import psycopg

    settings = {
        "host": os.environ["POSTGRES_HOST"],
        "port": int(os.environ.get("POSTGRES_PORT", "5432")),
        "dbname": os.environ["POSTGRES_DATABASE"],
        "user": os.environ["POSTGRES_USERNAME"],
        "password": os.environ["POSTGRES_PASSWORD"],
        "connect_timeout": 5,
        "application_name": "discovery",
    }

    def connect():
        return psycopg.connect(**settings)

    return connect


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON member")
    return result


def _respond(start_response, status, payload, headers=()):
    body = json.dumps(payload).encode("utf-8")
    start_response(status, [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        *headers,
    ])
    return [body]


class DiscoveryApplication:
    def __init__(self, repository, scope: DiscoveryScope, token: str):
        if len(token) < 32 or not token.isascii() or any(
            character.isspace() or ord(character) < 33 or ord(character) >= 127
            for character in token
        ):
            raise ValueError("DISCOVERY_TOKEN must have at least 32 visible ASCII characters")
        self._repository = repository
        self._scope = scope
        self._authorization = ("Bearer " + token).encode("ascii")

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO")
        if path not in {"/v1/discovery/batches", "/v1/discovery/declarations"}:
            return _respond(start_response, "404 Not Found", {"error": "not_found"})
        if environ.get("REQUEST_METHOD") != "POST":
            return _respond(start_response, "405 Method Not Allowed",
                            {"error": "method_not_allowed"}, [("Allow", "POST")])
        authorization = environ.get("HTTP_AUTHORIZATION", "").encode("utf-8")
        if not hmac.compare_digest(authorization, self._authorization):
            return _respond(start_response, "401 Unauthorized",
                            {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")])
        if environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
            return _respond(start_response, "415 Unsupported Media Type",
                            {"error": "expected_application_json"})
        try:
            length = int(environ.get("CONTENT_LENGTH") or "0")
            if length > MAX_BODY_BYTES:
                return _respond(start_response, "413 Payload Too Large",
                                {"error": "body_too_large"})
            if length <= 0:
                raise ValueError("request body required")
            body = environ["wsgi.input"].read(length)
            if len(body) != length:
                raise ValueError("incomplete body")
            batch = parse_batch(
                json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object),
                declared=path.endswith("/declarations"),
            )
        except (ValueError, RecursionError):
            return _respond(start_response, "400 Bad Request", {"error": "invalid_batch"})
        if batch.scope != self._scope:
            return _respond(start_response, "403 Forbidden", {"error": "scope_mismatch"})
        try:
            inserted = self._repository.ingest(batch)
        except BatchConflict:
            return _respond(start_response, "409 Conflict", {"error": "batch_conflict"})
        except Exception:
            LOG.exception("Discovery database write failed")
            return _respond(start_response, "503 Service Unavailable",
                            {"error": "storage_unavailable"})
        return _respond(start_response, "201 Created" if inserted else "200 OK", {
            "batch_id": str(batch.batch_id), "duplicate": not inserted,
        })


class LazyDiscoveryApplication:
    def __init__(self):
        self._app = None
        self._lock = threading.Lock()

    def __call__(self, environ, start_response):
        if self._app is None:
            with self._lock:
                if self._app is None:
                    token = os.environ.get("DISCOVERY_TOKEN", "")
                    if not token:
                        return _respond(start_response, "404 Not Found", {"error": "not_found"})
                    try:
                        connect = connection_factory()
                        candidate = DiscoveryApplication(
                            DiscoveryRepository(connect), scope_from_environment(), token
                        )
                        apply_migrations(connect)
                        self._app = candidate
                    except Exception:
                        LOG.exception("Discovery initialization failed")
                        return _respond(start_response, "503 Service Unavailable",
                                        {"error": "storage_unavailable"})
        return self._app(environ, start_response)


application = LazyDiscoveryApplication()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("as-of").add_argument("timestamp", type=utc_time)
    diff = commands.add_parser("diff")
    diff.add_argument("start", type=utc_time)
    diff.add_argument("end", type=utc_time)
    paths = commands.add_parser("critical-paths", help="summarize sampled critical path timings")
    paths.add_argument("start", type=utc_time)
    paths.add_argument("end", type=utc_time)
    paths.add_argument("--service")
    paths.add_argument("--limit", type=int, default=DEFAULT_QUERY_PATHS)
    args = parser.parse_args()
    connect = connection_factory()
    repository = DiscoveryRepository(connect)
    scope = scope_from_environment()
    if args.command == "as-of":
        result = repository.graph(scope, args.timestamp)
    elif args.command == "diff":
        result = repository.diff(scope, args.start, args.end)
    else:
        try:
            result = query_critical_paths(
                connect, scope, args.start, args.end, service=args.service, limit=args.limit,
            )
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps(result, default=lambda value: value.isoformat(), indent=2))


if __name__ == "__main__":
    main()
