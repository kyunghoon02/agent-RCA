#!/usr/bin/env python3
"""Preview local declarations or explicitly submit them to a discovery backend."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from incident_platform.discovery_declared import (
    DeclarationError,
    declared_services,
    identifier,
    load_local,
)


def _timestamp(value):
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
        value,
    ):
        raise DeclarationError("Expected an RFC3339 timestamp")
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise DeclarationError("Invalid observation timestamp") from None


def _send(batches, environment):
    token = environment.get("DISCOVERY_TOKEN", "")
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise DeclarationError("DISCOVERY_TOKEN must be a valid bearer token of at least 32 characters")
    origin = environment.get("DISCOVERY_BACKEND_URL", "")
    try:
        url = urlsplit(origin)
        if (
            not origin.isascii()
            or any(character.isspace() or ord(character) < 32 for character in origin)
            or url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.path not in ("", "/")
            or any(character in origin for character in "?#\\")
        ):
            raise ValueError
        port = url.port
    except ValueError:
        raise DeclarationError("DISCOVERY_BACKEND_URL must be an HTTP(S) origin") from None
    connection_class = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    for batch in batches:
        connection = connection_class(url.hostname, port, timeout=15)
        try:
            connection.request(
                "POST",
                "/v1/discovery/declarations",
                body=json.dumps(batch).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            status = response.status
        except (OSError, ValueError, http.client.HTTPException):
            # Suppress exception details and response bodies, which can contain secrets.
            raise DeclarationError("Discovery submission failed") from None
        finally:
            connection.close()
        if not 200 <= status < 300:
            raise DeclarationError(f"Discovery backend returned HTTP {status}")


def main(argv=None, environment=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Routes JSON accepts a list of {method, path} records or an object with a routes list. "
            "Protobuf JSON accepts a FileDescriptorSet. "
            "Submission uses DISCOVERY_BACKEND_URL, DISCOVERY_TOKEN, DISCOVERY_ENVIRONMENT, "
            "DISCOVERY_CLUSTER_ID, and DISCOVERY_NAMESPACE."
        ),
    )
    parser.add_argument("source", choices=("openapi", "routes", "protobuf", "compose", "kubernetes"))
    parser.add_argument("input", type=Path)
    parser.add_argument("--service", help="Service for OpenAPI, routes, or protobuf input")
    parser.add_argument("--version", required=True)
    parser.add_argument("--observed-at", help="RFC3339 timestamp, required for repeatable submission")
    parser.add_argument("--send", action="store_true")
    parser.add_argument(
        "--all-active-versions",
        action="store_true",
        help="Assert that routes contains the aggregate inventory across all active versions",
    )
    args = parser.parse_args(argv)
    environment = os.environ if environment is None else environment
    try:
        api_source = args.source in {"openapi", "routes", "protobuf"}
        if api_source != (args.service is not None):
            raise DeclarationError("--service is required for API input and forbidden for service inventories")
        if args.all_active_versions and args.source != "routes":
            raise DeclarationError("Only routes can declare a complete inventory")
        if args.send and not args.observed_at:
            raise DeclarationError("--send requires --observed-at; reuse it for retries")
        observed_at = _timestamp(args.observed_at) if args.observed_at else None
        context = {}
        for key in ("environment", "cluster_id", "namespace"):
            env_name = f"DISCOVERY_{key.upper()}"
            value = environment.get(env_name)
            if args.send and value is None:
                raise DeclarationError(f"{env_name} is required")
            context[key] = identifier(value) if value is not None else None
        version = identifier(args.version, 160)
        declarations = declared_services(
            args.source, load_local(args.input, args.source), args.service, context["namespace"]
        )
        batches = []
        for declaration in declarations:
            batch = {
                **context,
                "observed_at": observed_at,
                "service": declaration.service,
                "version": version,
                "source": args.source,
                "complete": args.all_active_versions,
                "operations": list(declaration.operations),
            }
            if observed_at and all(context.values()):
                canonical = json.dumps(batch, sort_keys=True, separators=(",", ":"))
                batch["batch_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, canonical))
            batches.append(batch)
        if args.send:
            _send(batches, environment)
            print(json.dumps({"submitted": len(batches)}))
        else:
            print(json.dumps(batches, indent=2))
        return 0
    except DeclarationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
