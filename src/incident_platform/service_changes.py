"""What else changed in a service around a user-facing regression.

An adapter may name runtime metrics (memory, pauses, restarts) and log patterns of
its services. Both are compared with the same pre-incident baseline as the SLI, and
only the comparison is kept: raw samples stay in Prometheus, log lines stay in Loki.
A change is a clue about timing. Nothing here can name a root cause.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .evidence import format_time, parse_time


SIGNAL_FEATURE_SET = "service-signals-v1"
LOG_FEATURE_SET = "service-logs-v1"
CHANGE_FEATURE_SETS = frozenset({SIGNAL_FEATURE_SET, LOG_FEATURE_SET})
SIGNAL_UNITS: Tuple[str, ...] = (
    "ratio",
    "count",
    "bytes",
    "seconds",
    "milliseconds",
    "per_second",
)
LOG_UNIT = "per_minute"
# Prefix of an error name counted without being declared, such as error:TimeoutError.
ERROR_NAME_PREFIX = "error:"
MAXIMUM_ERROR_NAMES = 5
MAXIMUM_REPORTED_CHANGES = 20
_CHANGE_ID = re.compile(r"^[a-z][a-z0-9_-]{2,63}$")


@dataclass(frozen=True)
class SignalPolicy:
    """When one runtime metric counts as changed, and in which direction."""

    signal_id: str
    unit: str
    direction: str
    minimum_change: float
    minimum_change_ratio: float = 0.0
    minimum_samples: int = 4

    def __post_init__(self) -> None:
        if not _CHANGE_ID.fullmatch(self.signal_id):
            raise ValueError("invalid service signal_id")
        if self.unit not in SIGNAL_UNITS:
            raise ValueError(f"unsupported service signal unit: {self.unit}")
        if self.direction not in {"increase", "decrease"}:
            raise ValueError("service signal direction must be increase or decrease")
        if not math.isfinite(self.minimum_change) or self.minimum_change <= 0:
            raise ValueError("service signal minimum_change must be positive")
        if not 0 <= self.minimum_change_ratio < math.inf:
            raise ValueError("service signal minimum_change_ratio cannot be negative")
        if self.minimum_samples < 1:
            raise ValueError("service signal minimum_samples must be positive")

    def threshold(self, baseline: float) -> float:
        change = max(self.minimum_change, abs(baseline) * self.minimum_change_ratio)
        return baseline + change if self.direction == "increase" else baseline - change

    def breached(self, value: float, threshold: float) -> bool:
        return value >= threshold if self.direction == "increase" else value <= threshold


@dataclass(frozen=True)
class LogPattern:
    """One line pattern whose matches are counted; the lines are never read."""

    pattern_id: str
    match: str

    def __post_init__(self) -> None:
        if not _CHANGE_ID.fullmatch(self.pattern_id):
            raise ValueError("invalid log pattern_id")
        try:
            matches_nothing = re.compile(self.match).search("") is not None
        except re.error as error:
            raise ValueError(f"log pattern {self.pattern_id} is not a valid regex") from error
        if matches_nothing:
            raise ValueError(f"log pattern {self.pattern_id} would match every line")


@dataclass(frozen=True)
class LogPolicy:
    """When the matches of one pattern count as changed."""

    minimum_matches: int = 5
    minimum_rate_ratio: float = 3.0

    def __post_init__(self) -> None:
        if self.minimum_matches < 1:
            raise ValueError("log minimum_matches must be positive")
        if not 1 < self.minimum_rate_ratio < math.inf:
            raise ValueError("log minimum_rate_ratio must exceed 1")


@dataclass(frozen=True)
class ComparisonWindow:
    """The SLI's baseline and evaluated intervals, in Unix seconds."""

    start: float
    boundary: float
    end: float
    step_seconds: int
    minimum_baseline_samples: int


def compare_signal(
    policy: SignalPolicy, samples: Mapping[float, float], window: ComparisonWindow
) -> Dict[str, Any]:
    """Compare one metric series with its own pre-incident baseline."""

    result = _comparison(policy.signal_id, policy.unit)
    baseline = [value for time, value in samples.items() if time < window.boundary]
    evaluated = sorted(
        (time, value) for time, value in samples.items() if time >= window.boundary
    )
    if len(baseline) < window.minimum_baseline_samples:
        result["reason_codes"].append("NO_USABLE_BASELINE")
    if not evaluated:
        result["reason_codes"].append("NO_INCIDENT_SAMPLES")
    if result["reason_codes"]:
        return result
    normal = median(baseline)
    threshold = policy.threshold(normal)
    breaches = _sustained(
        [(time, policy.breached(value, threshold)) for time, value in evaluated],
        policy.minimum_samples,
        window.step_seconds,
    )
    values = dict(evaluated)
    result.update(
        status="CHANGED" if breaches else "UNCHANGED",
        baseline_value=round(normal, 6),
        incident_value=round(
            median(values[time] for time in breaches or values), 6
        ),
        threshold=round(threshold, 6),
    )
    if breaches:
        result["onset_at"] = _text(breaches[0])
        result["last_change_at"] = _text(breaches[-1])
    return result


def compare_log_counts(
    change_id: str,
    counts: Mapping[float, float],
    lines: Mapping[float, float],
    window: ComparisonWindow,
    policy: LogPolicy,
) -> Dict[str, Any]:
    """Compare how often a pattern matched. Each count covers the step before it."""

    result = _comparison(change_id, LOG_UNIT)
    result["matches"] = 0
    if not sum(lines.values()):
        # An absent series means zero matches only when the service logs at all.
        result["reason_codes"].append("NO_LOG_LINES")
        return result
    baseline_minutes = (window.boundary - window.start) / 60
    evaluated_minutes = (window.end - window.boundary) / 60
    if baseline_minutes <= 0 or evaluated_minutes <= 0:
        result["reason_codes"].append("NO_USABLE_BASELINE")
        return result
    baseline = (
        sum(value for time, value in counts.items() if time <= window.boundary)
        / baseline_minutes
    )
    evaluated = sorted(
        (time, value) for time, value in counts.items() if time > window.boundary
    )
    matches = sum(value for _, value in evaluated)
    rate = matches / evaluated_minutes
    threshold = baseline * policy.minimum_rate_ratio
    changed = matches >= policy.minimum_matches and rate >= threshold and rate > 0
    result.update(
        status="CHANGED" if changed else "UNCHANGED",
        baseline_value=round(baseline, 6),
        incident_value=round(rate, 6),
        threshold=round(threshold, 6),
        matches=int(matches),
    )
    if not any(value for time, value in lines.items() if time <= window.boundary):
        # The service may be silent while healthy, or its logs may only just arrive.
        result["reason_codes"].append("NO_BASELINE_LOG_LINES")
    if changed:
        per_step = threshold * window.step_seconds / 60
        above = [time for time, value in evaluated if value > 0 and value >= per_step]
        result["onset_at"] = _text(max(above[0] - window.step_seconds, window.boundary))
        result["last_change_at"] = _text(above[-1])
    return result


def unavailable(change_id: str, unit: str, reason: str) -> Dict[str, Any]:
    """Record a comparison that could not be made, so it is not read as normal."""

    result = _comparison(change_id, unit)
    result["reason_codes"].append(reason)
    return result


def _comparison(change_id: str, unit: str) -> Dict[str, Any]:
    return {
        "change_id": change_id,
        "unit": unit,
        "status": "INSUFFICIENT_DATA",
        "reason_codes": [],
        "baseline_value": None,
        "incident_value": None,
        "threshold": None,
        "onset_at": None,
        "last_change_at": None,
    }


def _sustained(
    samples: Sequence[Tuple[float, bool]], minimum: int, step_seconds: int
) -> List[float]:
    sustained: List[float] = []
    run: List[float] = []
    for time, breached in (*samples, (math.inf, False)):
        if not breached or (run and time - run[-1] > step_seconds):
            if len(run) >= minimum:
                sustained.extend(run)
            run = []
        if breached:
            run.append(time)
    return sustained


def _text(value: float) -> str:
    return format_time(datetime.fromtimestamp(value, tz=timezone.utc))


def is_change_evidence(item: Mapping[str, Any]) -> bool:
    facts = item.get("facts")
    return isinstance(facts, Mapping) and facts.get("feature_set") in CHANGE_FEATURE_SETS


def missing_changes(evidence: Sequence[Mapping[str, Any]]) -> List[str]:
    """Name every comparison that could not be made."""

    return [
        f"Usable data for {item['subject']['name']} {change['change_id']}: "
        + ", ".join(change["reason_codes"])
        for item in evidence
        if is_change_evidence(item)
        for change in item["facts"]["changes"]
        if change["status"] == "INSUFFICIENT_DATA"
    ]


def format_change_value(value: float, unit: str) -> str:
    if unit == "ratio":
        return f"{value * 100:.1f}%"
    if unit == "bytes":
        return f"{value / (1024 * 1024):.1f} MiB"
    suffix = {
        "seconds": " s",
        "milliseconds": " ms",
        "per_second": "/s",
        "per_minute": "/min",
        "count": "",
    }[unit]
    return f"{value:.4g}{suffix}"


def reported_changes(
    incident: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    *,
    regression_onset: Optional[str],
) -> List[Dict[str, Any]]:
    """List the changes, those closest before the regression first.

    A change that lasted past a known Incident end is left out: its stored summary
    cannot be separated from what happened afterwards.
    """

    window = incident["window"]
    end = window["recovery_end"] or window["incident_end"]
    limit = parse_time(end, "Incident window end") if end is not None else None
    onset = (
        parse_time(regression_onset, "SLI onset_at")
        if regression_onset is not None
        else None
    )
    changes = []
    for item in evidence:
        if not is_change_evidence(item):
            continue
        for change in item["facts"]["changes"]:
            if change["status"] != "CHANGED" or (
                limit is not None
                and parse_time(change["last_change_at"], "last_change_at") > limit
            ):
                continue
            offset = (
                (parse_time(change["onset_at"], "onset_at") - onset).total_seconds()
                if onset is not None
                else None
            )
            changes.append(
                {
                    "service": item["subject"]["name"],
                    "source": item["source"],
                    "change_id": change["change_id"],
                    "unit": change["unit"],
                    "baseline_value": change["baseline_value"],
                    "incident_value": change["incident_value"],
                    "onset_at": change["onset_at"],
                    "onset_offset_seconds": offset,
                    "reason_codes": list(change["reason_codes"]),
                    "evidence_id": item["evidence_id"],
                }
            )
    changes.sort(
        key=lambda item: (
            (item["onset_offset_seconds"] or 0) > 0,
            abs(item["onset_offset_seconds"] or 0),
            item["service"],
            item["change_id"],
        )
    )
    return changes[:MAXIMUM_REPORTED_CHANGES]
