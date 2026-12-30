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
from fractions import Fraction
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
NO_BASELINE_LOGS = "NO_BASELINE_LOG_LINES"
SERIES_LOST = "SERIES_LOST_BEFORE_END"
MAXIMUM_REPORTED_CHANGES = 20
# A collector, the Evidence it yields per service, and what a report calls that.
_CHANGE_COLLECTORS = {
    "prometheus-signals": (SIGNAL_FEATURE_SET, "the declared runtime metrics"),
    "logs": (LOG_FEATURE_SET, "the declared log patterns"),
}
_CHANGE_ID = re.compile(r"^[a-z][a-z0-9_-]{2,63}$")
# Loki decides with RE2 what a pattern matches; this process only checks that RE2 will
# accept it. So a pattern may use just the syntax both read alike, one token at a time.
# Loki also refuses large repetitions, from {0,501} or a product above 1000; two digits
# leave only nested ones, which fail when queried.
_COUNT = r"(?:0|[1-9][0-9]?)"
_SHARED_TOKEN = re.compile(
    r"""
        \\[dDwWsSbBAnrtfv]                      # classes, boundaries, control characters
      | \\x[0-9A-Fa-f]{2}
      | \\[!-/:-@\[-`{-~]                       # an escaped punctuation character
      | \[\^?\]?(?:\\[dDwWsSnrtfv]|\\x[0-9A-Fa-f]{2}|\\[!-/:-@\[-`{-~]
            |\[(?!:)|[^\\\[\]])*\]              # a class without POSIX names
      | \((?!\?) | \(\?: | \(\?[ims]+[:)] | \(\?P<[A-Za-z_][A-Za-z0-9_]*>
      | [*+?](?!\+) | \{ """ + _COUNT + r"""(?:,""" + _COUNT + r"""?)?\}(?!\+)
      | [^\\\[({*+?]
    """,
    re.VERBOSE | re.ASCII,
)


_ZERO_WIDTH = frozenset({"^", "$", r"\b", r"\B", r"\A"})


def _shared_tokens(pattern: str) -> Optional[List[str]]:
    """Split a pattern into tokens, or return None at syntax that is not shared."""

    tokens = []
    position = 0
    while position < len(pattern):
        token = _SHARED_TOKEN.match(pattern, position)
        if token is None:
            return None
        tokens.append(token.group())
        position = token.end()
    return tokens


def _always_reads(tokens: Sequence[str]) -> bool:
    """Whether every match of a valid pattern reads at least one character.

    This looks at the structure only. Trying the pattern instead could backtrack for
    longer than anyone waits.
    """

    # For each open group: whether its finished alternatives read, and whether each
    # item of the current alternative does.
    groups: List[Tuple[List[bool], List[bool]]] = [([], [])]
    quantified = False
    for token in tokens:
        alternatives, items = groups[-1]
        is_quantifier = token[0] in "*+?{"
        if is_quantifier:
            # A second one, as in "a+?", only makes the first one lazy.
            if not quantified and (token in ("*", "?") or token.startswith("{0")):
                items[-1] = False
        elif token == ")":
            groups.pop()
            groups[-1][1].append(all([*alternatives, any(items)]))
        elif token == "|":
            alternatives.append(any(items))
            items.clear()
        elif token[0] == "(":
            if not token.endswith(")"):  # "(?i)" sets flags without opening a group.
                groups.append(([], []))
        else:
            items.append(token not in _ZERO_WIDTH)
        quantified = is_quantifier
    alternatives, items = groups[0]
    return all([*alternatives, any(items)])


def _exact(value: float) -> Fraction:
    """The decimal number that a float is written as, so that 0.1 + 0.2 is 0.3."""

    return Fraction(str(value))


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

    def threshold(self, baseline: Fraction) -> Fraction:
        change = max(
            _exact(self.minimum_change),
            abs(baseline) * _exact(self.minimum_change_ratio),
        )
        return baseline + change if self.direction == "increase" else baseline - change

    def breached(self, value: Fraction, threshold: Fraction) -> bool:
        return value >= threshold if self.direction == "increase" else value <= threshold


@dataclass(frozen=True)
class LogPattern:
    """One line pattern whose matches are counted; the lines are never read."""

    pattern_id: str
    match: str

    def __post_init__(self) -> None:
        if not _CHANGE_ID.fullmatch(self.pattern_id):
            raise ValueError("invalid log pattern_id")
        tokens = _shared_tokens(self.match)
        if tokens is None:
            raise ValueError(
                f"log pattern {self.pattern_id} uses regex syntax outside the subset "
                "that RE2 and Python share"
            )
        try:
            re.compile(self.match, re.ASCII)
        except re.error as error:
            raise ValueError(f"log pattern {self.pattern_id} is not a valid regex") from error
        if not _always_reads(tokens):
            raise ValueError(
                f"log pattern {self.pattern_id} can match without reading a character, "
                "so it would not tell lines apart"
            )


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

    def count_times(self) -> Tuple[int, ...]:
        """Every time whose preceding step lies wholly inside the window.

        Loki evaluates on multiples of the step, whatever start it is given.
        """

        step = self.step_seconds
        first = (math.ceil(self.start / step) + 1) * step
        return tuple(range(first, math.floor(self.end / step) * step + 1, step))


def compare_signal(
    policy: SignalPolicy, samples: Mapping[float, float], window: ComparisonWindow
) -> Dict[str, Any]:
    """Compare one metric series with its own pre-incident baseline."""

    result = _comparison(policy.signal_id, policy.unit)
    baseline = [
        _exact(value) for time, value in samples.items() if time < window.boundary
    ]
    evaluated = sorted(
        (time, _exact(value))
        for time, value in samples.items()
        if time >= window.boundary
    )
    if len(baseline) < window.minimum_baseline_samples:
        result["reason_codes"].append("NO_USABLE_BASELINE")
    if not evaluated:
        result["reason_codes"].append("NO_INCIDENT_SAMPLES")
    elif not _sustained(
        [(time, True) for time, _ in evaluated],
        policy.minimum_samples,
        window.step_seconds,
    ):
        # Not even a constant breach could have been recognized.
        result["reason_codes"].append("TOO_FEW_INCIDENT_SAMPLES")
    if result["reason_codes"]:
        return result
    normal = median(baseline)
    threshold = policy.threshold(normal)
    breaches = _sustained(
        [(time, policy.breached(value, threshold)) for time, value in evaluated],
        policy.minimum_samples,
        window.step_seconds,
    )
    if not breaches and ends_early(
        [time for time in samples if time < window.boundary],
        evaluated[-1][0],
        start=window.start,
        end=window.end,
        step_seconds=window.step_seconds,
        minimum_samples=policy.minimum_samples,
    ):
        # What was seen before the series stopped does not describe the rest.
        result["reason_codes"].append(SERIES_LOST)
        return result
    values = dict(evaluated)
    result.update(
        status="CHANGED" if breaches else "UNCHANGED",
        baseline_value=round(float(normal), 6),
        incident_value=round(
            float(median(values[time] for time in breaches or values)), 6
        ),
        threshold=round(float(threshold), 6),
    )
    if breaches:
        result["onset_at"] = _text(breaches[0])
        result["last_change_at"] = _text(breaches[-1])
    return result


def compare_log_counts(
    change_id: str,
    counts: Mapping[float, int],
    lines: Mapping[float, int],
    window: ComparisonWindow,
    policy: LogPolicy,
) -> Dict[str, Any]:
    """Compare how often a pattern matched. Each count covers the step before it.

    A step that crosses the boundary belongs to neither side. ``incident_value`` is
    the rate from the first raised step to the last match, so that nothing after
    ``last_change_at`` can influence what is reported.
    """

    result = _comparison(change_id, LOG_UNIT)
    result["matches"] = 0
    step = window.step_seconds
    times = window.count_times()
    before = [time for time in times if time <= window.boundary]
    after = [time for time in times if time - step >= window.boundary]
    # An absent series means zero matches only while the service logs at all.
    logged_before = any(lines.get(time, 0) for time in before)
    if not any(lines.values()):
        result["reason_codes"].append("NO_LOG_LINES")
    elif len(before) < window.minimum_baseline_samples:
        result["reason_codes"].append("NO_USABLE_BASELINE")
    elif not any(lines.get(time, 0) for time in after):
        result["reason_codes"].append("NO_INCIDENT_LOG_LINES")
    if result["reason_codes"]:
        return result
    if not logged_before:
        # The service may be silent while healthy, or its logs may only just arrive.
        result["reason_codes"].append(NO_BASELINE_LOGS)

    def total(selected: Sequence[int]) -> Fraction:
        return sum((Fraction(counts.get(time, 0)) for time in selected), Fraction(0))

    def per_minute(selected: Sequence[int]) -> Fraction:
        return total(selected) * 60 / (len(selected) * step)

    # Exact, so that a rate equal to the threshold reaches it.
    baseline = per_minute(before)
    rate = per_minute(after)
    threshold = baseline * _exact(policy.minimum_rate_ratio)
    matches = total(after)
    changed = matches >= policy.minimum_matches and rate >= threshold
    if changed:
        matched = [time for time in after if counts.get(time, 0) > 0]
        # The busiest step is at least the mean, so one always reaches the threshold.
        first = next(time for time in matched if per_minute([time]) >= threshold)
        result["onset_at"] = _text(first - step)
        result["last_change_at"] = _text(matched[-1])
        rate = per_minute(range(first, matched[-1] + 1, step))
    result.update(
        status="CHANGED" if changed else "UNCHANGED",
        baseline_value=round(float(baseline), 6),
        incident_value=round(float(rate), 6),
        threshold=round(float(threshold), 6),
        matches=int(matches),
    )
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


def longest_gap(times: Sequence[float], step_seconds: int) -> int:
    """How many consecutive steps are missing at most between two samples."""

    ordered = sorted(times)
    return max(
        (round((b - a) / step_seconds) - 1 for a, b in zip(ordered, ordered[1:])),
        default=0,
    )


def ends_early(
    baseline_times: Sequence[float],
    last: float,
    *,
    start: float,
    end: float,
    step_seconds: int,
    minimum_samples: int,
) -> bool:
    """Whether a series stopped before the window did.

    One missing step is ordinary scrape timing. A series that also had gaps in its
    baseline may miss as many again, but never enough to hide a sustained change.
    """

    expected = start + math.floor((end - start) / step_seconds + 1e-9) * step_seconds
    usual = longest_gap(baseline_times, step_seconds)
    allowed = max(1, min(usual, minimum_samples - 1))
    return round((expected - last) / step_seconds) > allowed


def _text(value: float) -> str:
    return format_time(datetime.fromtimestamp(value, tz=timezone.utc))


def is_change_evidence(item: Mapping[str, Any]) -> bool:
    facts = item.get("facts")
    return isinstance(facts, Mapping) and facts.get("feature_set") in CHANGE_FEATURE_SETS


def incomplete_changes(
    incident: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    downstream: Optional[Mapping[str, Any]] = None,
    *,
    associated: Sequence[str] = (),
) -> List[str]:
    """Name every comparison that could not be made, or lacks part of its data.

    ``downstream`` is the stored record of the later collection from the suspected
    services. A failed collector leaves no Evidence, so the services it was asked
    about are checked against what arrived, separately for both collections.
    ``associated`` are the services the report ranks. One that no collection was
    asked about is named too, so that its silence is not read as "nothing changed".
    """

    compared = [item for item in evidence if is_change_evidence(item)]
    arrived = {
        (item["facts"]["feature_set"], item["subject"]["name"]) for item in compared
    }
    asked = [((incident["source_entity"]["name"],), incident.get("collector_statuses", ()))]
    if downstream is not None:
        asked.append(
            (downstream["selection"]["services"], downstream["collector_statuses"])
        )
    return [
        *(
            f"Usable data for {item['subject']['name']} {change['change_id']}: "
            + ", ".join(change["reason_codes"])
            for item in compared
            for change in item["facts"]["changes"]
            if change["reason_codes"]
        ),
        *(
            f"A comparison of {name} for {service}: collector {collector} left no Evidence"
            for services, statuses in asked
            for collector in (item["collector"] for item in statuses)
            if collector in _CHANGE_COLLECTORS
            for feature_set, name in (_CHANGE_COLLECTORS[collector],)
            for service in services
            if (feature_set, service) not in arrived
        ),
        *(
            f"A comparison of {_CHANGE_COLLECTORS[collector][1]} for {service}: "
            "the service was not selected for detailed collection"
            for service in dict.fromkeys(associated)
            if not any(service in services for services, _ in asked)
            for collector in dict.fromkeys(
                item["collector"] for _, statuses in asked for item in statuses
            )
            if collector in _CHANGE_COLLECTORS
        ),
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
    limit: Optional[int] = MAXIMUM_REPORTED_CHANGES,
) -> List[Dict[str, Any]]:
    """List the changes, those closest before the regression first.

    A change that lasted past a known Incident end is left out: its stored summary
    cannot be separated from what happened afterwards.
    """

    window = incident["window"]
    end = window["recovery_end"] or window["incident_end"]
    window_end = parse_time(end, "Incident window end") if end is not None else None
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
                window_end is not None
                and parse_time(change["last_change_at"], "last_change_at") > window_end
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
    return changes[:limit]
