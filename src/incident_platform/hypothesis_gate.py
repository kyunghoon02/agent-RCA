"""Assess incident hypotheses from scoped, timestamped measurements."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite


_COINCIDENCE = timedelta(minutes=1)
_RATES = {"utilization", "timeout_rate", "error_rate", "cpu_throttle"}
_FLAGS = {"change", "unavailable", "lock_conflict"}
_MAGNITUDES = {
    "wait_ms", "queue_depth", "latency_ms", "lock_wait_ms", "request_rate",
    "duration_ms",
}
_SIGNALS = _RATES | _FLAGS | _MAGNITUDES

# Each group is required for corroboration. Alternatives within a group
# represent different ways to observe the same part of the hypothesis.
_RULES = {
    "exhaustion": (("utilization",), ("wait_ms",), ("queue_depth",)),
    "saturation": (("utilization", "cpu_throttle"), ("queue_depth", "wait_ms"), ("latency_ms", "duration_ms")),
    "dependency": (("timeout_rate",), ("latency_ms", "error_rate")),
    "regression": (("change",), ("latency_ms", "duration_ms", "error_rate")),
    "contention": (("lock_wait_ms",), ("wait_ms", "latency_ms", "duration_ms")),
    "traffic": (("request_rate",), ("queue_depth", "latency_ms", "error_rate")),
    "availability": (("unavailable",), ("error_rate", "timeout_rate")),
    "performance": (("duration_ms", "latency_ms"), ("error_rate", "timeout_rate")),
}
_UPSTREAM = {"dependency", "regression", "traffic"}
_DIRECT_CONTENTION = (("lock_conflict",), ("error_rate", "latency_ms", "duration_ms"))
_LEVELS = ("unknown", "rejected", "suspected", "likely", "highly_likely", "confirmed")


@dataclass(frozen=True)
class _Observation:
    evidence_id: str
    service: str
    subject: str
    signal: str
    source: str
    at: datetime
    value: float
    baseline: float


def _measurement(value: object, signal: str) -> float:
    if type(value) not in (int, float):
        raise ValueError("measurement must be numeric")
    number = float(value)
    if not isfinite(number) or number < 0:
        raise ValueError("measurement must be finite and nonnegative")
    if (signal in _RATES and number > 1) or (signal in _FLAGS and number not in (0, 1)):
        raise ValueError("measurement outside signal range")
    return number


def _parse(raw: dict, evidence_id: str) -> _Observation:
    service, subject, signal, source = (
        raw[key] for key in ("service", "subject", "signal", "source")
    )
    if any(not isinstance(item, str) or not item.strip() for item in (service, subject, signal, source)):
        raise ValueError("observation identifiers must be nonempty strings")
    if signal not in _SIGNALS or not isinstance(raw["at"], str):
        raise ValueError("invalid signal or timestamp")
    at = datetime.fromisoformat(raw["at"].replace("Z", "+00:00"))
    if at.utcoffset() is None:
        raise ValueError("timestamp must be timezone aware")
    return _Observation(
        evidence_id, service, subject, signal, source, at,
        _measurement(raw["value"], signal), _measurement(raw["baseline"], signal),
    )


def _scoped_observations(observations: list[dict], service: str, start: datetime, end: datetime):
    by_id = {}
    rejected_ids = set()
    for raw in observations:
        if not isinstance(raw, dict):
            continue
        evidence_id = raw.get("evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            continue
        try:
            observation = _parse(raw, evidence_id)
        except (KeyError, ValueError, OverflowError):
            rejected_ids.add(evidence_id)
            continue
        if by_id.setdefault(evidence_id, observation) != observation:
            rejected_ids.add(evidence_id)
    by_subject = defaultdict(list)
    for evidence_id, observation in by_id.items():
        if evidence_id not in rejected_ids and observation.service == service and start <= observation.at <= end:
            by_subject[observation.subject].append(observation)
    return by_subject


def _positive(observation: _Observation, family: str) -> bool:
    signal, value, baseline = observation.signal, observation.value, observation.baseline
    if signal in _FLAGS:
        return value == 1
    if signal == "utilization":
        return value >= (0.95 if family == "exhaustion" else 0.90)
    if signal in _RATES:
        return value - baseline >= 0.01 and value >= baseline * 1.5
    if family == "exhaustion" and value < 1:
        return False
    return value > baseline and value >= baseline * 1.5


def _negative(observation: _Observation, family: str) -> bool:
    if observation.signal == "utilization":
        return observation.value < (0.90 if family == "exhaustion" else 0.85)
    if family == "exhaustion":
        return not _positive(observation, family)
    return observation.value == 0 or observation.value <= observation.baseline


def _independently_corroborated(groups: list[list[_Observation]]) -> bool:
    # Two sources must corroborate different required parts of the hypothesis.
    return any(
        left.source != right.source
        for index, group in enumerate(groups)
        for other in groups[index + 1:]
        for left in group
        for right in other
    )


def _episode(family: str, rules: tuple, window: list[_Observation], observations: list[_Observation]):
    groups = [
        [obs for obs in window if obs.signal in signals and _positive(obs, family)]
        for signals in rules
    ]
    if family in {"regression", "traffic"} and groups[0]:
        onset = min(obs.at for obs in groups[0])
        groups[1] = [obs for obs in groups[1] if obs.at > onset]
        if groups[1]:
            last_effect = max(obs.at for obs in groups[1])
            groups[0] = [obs for obs in groups[0] if obs.at < last_effect]
    support = {obs for group in groups for obs in group}
    missing = sorted({signal for signals, group in zip(rules, groups) if not group for signal in signals})
    # Match negative readings to same-signal support, or to primary pool
    # utilization when checking for concurrent waiting.
    support_times = defaultdict(list)
    for obs in support:
        support_times[obs.signal].append(obs.at)
    if family == "exhaustion":
        for signal in ("wait_ms", "queue_depth"):
            support_times[signal].extend(obs.at for obs in groups[0])
    counters = {
        obs for obs in observations
        if not _positive(obs, family) and _negative(obs, family)
        and any(abs(obs.at - at) <= _COINCIDENCE for at in support_times[obs.signal])
    }
    return groups, support, missing, counters


def _assess_family(family: str, subject: str, observations: list[_Observation]):
    rules = _RULES[family]
    if family == "contention" and any(obs.signal == "lock_conflict" for obs in observations):
        rules = _DIRECT_CONTENTION
    relevant = [obs for obs in observations if any(obs.signal in group for group in rules)]
    positives = [obs for obs in relevant if _positive(obs, family)]
    best = None
    for index, first in enumerate(positives):
        window = []
        for position in range(index, len(positives)):
            obs = positives[position]
            if obs.at - first.at > _COINCIDENCE:
                break
            window.append(obs)
        groups, support, missing, counters = _episode(family, rules, window, relevant)
        if not groups[0]:
            continue
        level = "suspected"
        if _independently_corroborated(groups):
            level = "likely"
            if not missing and not counters and family not in {"regression", "traffic"}:
                level = "highly_likely"
                if family == "exhaustion":
                    exhausted = [obs for obs in groups[0] if obs.value == 1]
                    confirmed_groups = [exhausted, *groups[1:]]
                    if exhausted and _independently_corroborated(confirmed_groups):
                        level = "confirmed"
                        support = {obs for group in confirmed_groups for obs in group}
                elif rules == _DIRECT_CONTENTION:
                    level = "confirmed"
        if counters:
            level = "suspected"
        score = (_LEVELS.index(level), sum(bool(group) for group in groups), not counters, len(support))
        if best is None or score > best[0]:
            best = score, level, support, missing, counters

    if best is None:
        counters = {
            obs for obs in relevant if obs.signal in rules[0] and _negative(obs, family)
        }
        level = "rejected" if counters else "unknown"
        support = set()
        missing = sorted({signal for group in rules for signal in group})
    else:
        _, level, support, missing, counters = best

    explanation = {
        "confirmed": "Full pool utilization, elevated wait and queued work were observed together with independent corroboration. The observations do not establish root cause.",
        "highly_likely": "Independent sources corroborate the full signal pattern in one episode.",
        "likely": "Independent sources corroborate the hypothesis in one episode. The observations do not establish causation.",
        "suspected": "The episode contains an indicator, with incomplete, dependent or conflicting corroboration.",
        "unknown": "No qualifying primary indicator was observed.",
        "rejected": "Observed primary readings were within normal bounds, with no qualifying primary indicator.",
    }[level]
    if family == "contention" and level == "confirmed":
        explanation = (
            "The database returned a lock conflict, and an independent source observed "
            "elevated request errors or latency in the same episode."
        )
    result = {
        "family": family,
        "subject": subject,
        "level": level,
        "support_ids": sorted(obs.evidence_id for obs in support),
        "counter_ids": sorted(obs.evidence_id for obs in counters),
        "missing_signals": missing,
        "explanation": explanation,
        "role": "upstream" if family in _UPSTREAM else "direct",
    }
    return result, support


def assess(observations: list[dict], *, service: str, start: datetime, end: datetime) -> list[dict]:
    """Return all eight hypothesis assessments per observed subject.

    Bounds are inclusive. Invalid rows and conflicting evidence IDs are omitted.
    Positive samples must fall within a one-minute episode. Temporal associations
    such as a deployment followed by a symptom are capped at likely.
    Missing signals name the alternatives in each unfulfilled signal group.
    Producers must use lock_conflict=1 only for a conflict returned by the database.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        raise ValueError("assessment requires an ordered, timezone-aware window")

    results = []
    for subject, observations_for_subject in sorted(_scoped_observations(observations, service, start, end).items()):
        measurements = sorted(observations_for_subject, key=lambda obs: (obs.at, obs.evidence_id))
        assessments = [_assess_family(family, subject, measurements) for family in _RULES]
        credible = [
            (result["family"], support)
            for result, support in assessments
            if result["level"] in {"likely", "highly_likely", "confirmed"}
        ]
        for result, support in assessments:
            if result["level"] != "highly_likely":
                continue
            alternatives = [
                family for family, other_support in credible
                if family != result["family"] and support & other_support
            ]
            if alternatives:
                result["level"] = "likely"
                result["explanation"] = (
                    "Some supporting observations also support other hypotheses: "
                    + ", ".join(alternatives) + "."
                )
        results.extend(result for result, _ in assessments)
    return results
