"""Bounded, service-scoped evidence projections for investigation history."""

from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from math import isfinite
import re
from threading import Lock
from uuid import uuid4


_MAX_SAMPLES = 3
_MAX_DETAILS = 64
_IDENTITY_FIELDS = ("evidence_id", "service", "subject", "signal", "source")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_REF = re.compile(r"evref-[0-9a-f]{32}")
_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                 r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
_HEX_IDS = {"trace_id": re.compile(r"[0-9a-f]{32}"), "span_id": re.compile(r"[0-9a-f]{16}")}
_COUNT_FIELDS = {"sample_count", "baseline_count", "timestamp_ns"}
_NUMBER_FIELDS = {"duration_ms", "value", "baseline"}
# Normalized classifications emitted by the deep Loki probe.
_DEEP_ERROR_CLASSES = frozenset({
    "connection_refused", "connection_reset", "deadline_exceeded", "dns_failure",
    "permission_denied", "resource_exhausted", "timeout", "unavailable",
})
_CATEGORIES = {
    "kind": frozenset({
        "metric", "log", "trace", "prometheus", "loki", "tempo", "path", "exception",
        "frame", "span", "function", "sql", "pool", "lock", "dependency", "runtime",
        "docker", "kubernetes", "postgresql",
    }),
    "aggregation": frozenset({"min", "max", "p95", "count", "sum", "avg", "mean"}),
    "exception_type": _DEEP_ERROR_CLASSES | frozenset({
        "TimeoutError", "ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
        "ValueError", "TypeError", "KeyError", "RuntimeError", "TimeoutException",
        "SocketTimeoutException", "SQLException", "IOException", "NullPointerException",
        "IllegalArgumentException", "IllegalStateException", "OutOfMemoryError",
    }),
    "error_code": _DEEP_ERROR_CLASSES | frozenset({
        "OK", "ERROR", "UNSET", "TIMEOUT", "DEADLINE_EXCEEDED", "UNAVAILABLE",
        "RESOURCE_EXHAUSTED", "INTERNAL", "CANCELLED", "ECONNRESET", "ETIMEDOUT",
        "ECONNREFUSED", "EPIPE", "40001", "40P01", "23505",
    }),
    "operation": frozenset({
        "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT",
        "SELECT", "INSERT", "UPDATE", "COMMIT", "ROLLBACK",
    }),
    "reason": _DEEP_ERROR_CLASSES | frozenset({
        "error", "timeout", "ok", "success", "incident", "baseline", "increase",
        "new_exception", "new_frame", "p95_increase", "unavailable", "truncated",
    }),
    "span_kind": frozenset({"internal", "server", "client", "producer", "consumer", "unspecified"}),
    "unit": frozenset({"count", "ms", "s", "ns", "ratio", "percent", "bytes", "requests/s"}),
}
_FIELDS = tuple(sorted(
    _COUNT_FIELDS | _NUMBER_FIELDS | _HEX_IDS.keys() | _CATEGORIES.keys()
    | {"alias", "signal", "at", "status_code", "truncated"}
))


def _identity(row):
    if not isinstance(row, Mapping):
        return None
    identity = tuple(row.get(field) for field in _IDENTITY_FIELDS)
    if all(type(value) is str and 0 < len(value) <= 256 and value.strip() for value in identity):
        return identity
    return None


def _scoped_rows(result, service):
    if not isinstance(result, Mapping) or not isinstance(result.get("observations"), list):
        return {}
    rows = result["observations"]
    counts = Counter(
        row["evidence_id"] for row in rows if isinstance(row, Mapping)
        and type(row.get("evidence_id")) is str
    )
    return {
        identity[0]: row for row in rows if (identity := _identity(row)) is not None
        and identity[1] == service and counts[identity[0]] == 1
    }


def _safe_value(key, value, observation):
    if key == "truncated":
        return type(value) is bool
    if key in _COUNT_FIELDS:
        return type(value) is int and 0 <= value <= 2**63 - 1
    if key == "status_code":
        return type(value) is int and (0 <= value <= 16 or 100 <= value <= 599)
    if key in _NUMBER_FIELDS:
        return (
            (type(value) is int and abs(value) <= 2**63 - 1)
            or (type(value) is float and isfinite(value) and abs(value) <= 1e18)
        ) and (key != "duration_ms" or value >= 0)
    if type(value) is not str or len(value) > 128:
        return False
    if key == "alias":
        return value in (observation["subject"], observation["signal"]) and bool(_LABEL.fullmatch(value))
    if key == "signal":
        return value == observation["signal"] and bool(_LABEL.fullmatch(value))
    if (
        key == "operation" and observation["source"] == "tempo"
        and observation["signal"] == "deep_span_p95_ms_increase"
        and value == observation["subject"] and _LABEL.fullmatch(value)
    ):
        return True
    if key in _HEX_IDS:
        return bool(_HEX_IDS[key].fullmatch(value)) and value.strip("0") != ""
    if key == "at" and _AT.fullmatch(value):
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return True
        except ValueError:
            return False
    return key in _CATEGORIES and value in _CATEGORIES[key]


def _safe_fields(data, observation):
    if not isinstance(data, Mapping):
        return {}
    return {
        key: value for key in _FIELDS
        if (value := data.get(key)) is not None and _safe_value(key, value, observation)
    }


def _project(attributes, samples, observation):
    attributes = _safe_fields(attributes, observation)
    samples = [
        clean for sample in samples[:_MAX_SAMPLES]
        if (clean := _safe_fields(sample, observation))
    ] if isinstance(samples, (list, tuple)) else []
    return {"attributes": attributes, "samples": samples} if attributes or samples else {}


def safe_details(result, service) -> dict:
    """Revalidate a stored projection against unique observations of the requested service."""
    if not isinstance(result, Mapping) or type(service) is not str or not service.strip():
        return {}
    details = result.get("evidence_details")
    if not isinstance(details, Mapping):
        return {}
    safe = {}
    for evidence_id, observation in _scoped_rows(result, service).items():
        item = details.get(evidence_id)
        if not isinstance(item, Mapping):
            continue
        ref = item.get("raw_ref")
        if type(ref) is not str or not _REF.fullmatch(ref):
            continue
        projection = _project(item.get("attributes"), item.get("samples"), observation)
        if projection:
            safe[evidence_id] = {"raw_ref": ref, **projection}
    counts = Counter(item["raw_ref"] for item in safe.values())
    unique = [(key, item) for key, item in safe.items() if counts[item["raw_ref"]] == 1]
    return dict(unique[:_MAX_DETAILS])


class EvidenceDetails:
    """Capture optional detail without passing it through the investigation engine."""

    def __init__(self, service):
        self._service = service
        self._rows = {}
        self._lock = Lock()

    def capture(self, observation, attributes, samples):
        try:
            identity = _identity(observation)
            if identity is None or identity[1] != self._service:
                return
            projection = _project(attributes, samples, observation)
            if not projection:
                return
            # Match the evidence window and values too, in case a rejected row
            # reused the accepted row's identity.
            match = tuple(observation.get(key) for key in ("at", "value", "baseline"))
            with self._lock:
                entry = (match, projection)
                if identity in self._rows and self._rows[identity] != entry:
                    self._rows[identity] = None
                elif len(self._rows) < _MAX_DETAILS:
                    self._rows[identity] = entry
        except Exception:
            # A projection failure must never cause a probe to lose its result.
            return

    def attach(self, result):
        details = {}
        with self._lock:
            for evidence_id, row in _scoped_rows(result, self._service).items():
                entry = self._rows.get(_identity(row))
                if entry is None:
                    continue
                match, projection = entry
                if match == tuple(row.get(key) for key in ("at", "value", "baseline")):
                    details[evidence_id] = {"raw_ref": f"evref-{uuid4().hex}", **projection}
        if not details:
            return result
        validated = safe_details({**result, "evidence_details": details}, self._service)
        return {**result, "evidence_details": validated} if validated else result
