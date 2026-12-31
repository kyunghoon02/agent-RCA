"""Public projection of the stored additional investigation."""

from collections.abc import Mapping
from datetime import datetime
from math import isfinite
from typing import Any


_LEVELS = (
    "confirmed", "highly_likely", "likely", "suspected", "unknown", "rejected",
)
_FINDING_TEXT = ("family", "subject", "explanation")
_FINDING_LISTS = ("support_ids", "counter_ids", "missing_signals")
_OBSERVATION_TEXT = ("evidence_id", "service", "subject", "signal", "source")


def _rows(result: Mapping, field: str) -> list[Mapping]:
    rows = result.get(field)
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _text_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _measurement(value: Any) -> str | float | int | bool | None:
    if isinstance(value, float) and not isfinite(value):
        return None
    return value if isinstance(value, (str, float, int, bool)) else None


def investigation_payload(incident_id: str, result: dict | None) -> dict:
    investigation = None
    if result is not None:
        findings = []
        for row in _rows(result, "findings"):
            level, role = row.get("level"), row.get("role")
            if role not in ("direct", "upstream"):
                continue
            findings.append({
                **{field: _text(row.get(field)) for field in _FINDING_TEXT},
                **{field: _text_list(row.get(field)) for field in _FINDING_LISTS},
                "level": level if level in _LEVELS else "unknown",
                "role": role,
            })

        observations = []
        for row in _rows(result, "observations"):
            at = row.get("at")
            observations.append({
                **{field: _text(row.get(field)) for field in _OBSERVATION_TEXT},
                "at": at if isinstance(at, (str, datetime)) else None,
                "value": _measurement(row.get("value")),
                "baseline": _measurement(row.get("baseline")),
            })
        investigation = {"findings": findings, "observations": observations}

    return {
        "schema_version": "1.0.0",
        "incident_id": incident_id,
        "investigation": investigation,
    }
