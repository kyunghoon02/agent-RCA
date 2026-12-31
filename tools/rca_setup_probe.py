"""Read-only capability hints for the standalone setup wizard."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlencode, urlsplit

_TIMEOUT_SECONDS = 2.0
_MAX_BODY_BYTES = 256 * 1024
_MAX_OPTIONS = 50
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_OPERATION = re.compile(r"[A-Za-z0-9/_][A-Za-z0-9_./{}: -]{0,127}")


def _options(payload: object, namespace: str) -> list[dict[str, str]] | None:
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        return None
    rows = data.get("result")
    if not isinstance(rows, list):
        return None

    pairs = set()
    for row in rows:
        labels = row.get("metric") if isinstance(row, dict) else None
        if not isinstance(labels, dict) or labels.get("namespace") != namespace:
            continue
        service = labels.get("service")
        operation = labels.get("operation")
        if (
            isinstance(service, str)
            and _NAME.fullmatch(service)
            and isinstance(operation, str)
            and _OPERATION.fullmatch(operation)
            and operation == operation.rstrip()
        ):
            pairs.add((service, operation))
    return [
        {"service": service, "operation": operation}
        for service, operation in sorted(pairs)[:_MAX_OPTIONS]
    ]


def _query(url: str, namespace: str) -> list[dict[str, str]] | None:
    if not _NAME.fullmatch(namespace) or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    if any(c in url for c in "?#\\"):
        return None

    try:
        target = urlsplit(url)
        if (
            target.scheme not in ("http", "https")
            or not target.hostname
            or target.username is not None
        ):
            return None
        connect = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        query = (
            "count by (namespace, service, operation) "
            "(app_operation_duration_seconds_count"
            f'{{namespace="{namespace}",service!="",operation!=""}})'
        )
        params = urlencode({"query": query, "timeout": "1s"})
        connection = connect(target.hostname, target.port, timeout=_TIMEOUT_SECONDS)
        try:
            connection.request("GET", f"{target.path.rstrip('/')}/api/v1/query?{params}")
            with connection.getresponse() as response:
                if response.status != 200:
                    return None
                body = response.read(_MAX_BODY_BYTES + 1)
                if len(body) > _MAX_BODY_BYTES:
                    return None
            return _options(json.loads(body), namespace)
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return None


def detect(prometheus_url: str, namespace: str) -> dict:
    """Return local tool hints and standalone histogram labels from one instant query.

    Docker, Git and Kubernetes indicate CLI availability on PATH. OTel indicates a
    collector CLI on PATH or a configured OTLP endpoint in the current environment.
    These flags do not test daemons, cluster access, or collectors. Prometheus is
    true when the query returns a valid vector, even if it contains no choices.
    Only the supplied HTTP(S) endpoint is queried, without redirects or proxies.
    """
    result: Queue[list[dict[str, str]] | None] = Queue(maxsize=1)

    def query() -> None:
        result.put(_query(prometheus_url, namespace))

    # Bound the caller's wait even if DNS stalls or the response trickles in.
    thread = Thread(target=query, daemon=True)
    thread.start()
    try:
        options = result.get(timeout=_TIMEOUT_SECONDS)
    except Empty:
        options = None

    return {
        "docker": shutil.which("docker") is not None,
        "git": shutil.which("git") is not None,
        "kubernetes": shutil.which("kubectl") is not None,
        "otel": any(shutil.which(name) for name in ("otelcol", "otelcol-contrib"))
        or any(
            bool(os.environ.get(name))
            for name in (
                "OTEL_EXPORTER_OTLP_ENDPOINT",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            )
        ),
        "prometheus": options is not None,
        "services": options or [],
    }
