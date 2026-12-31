"""Evaluate bounded, model-proposed hypotheses against scoped probe observations."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
import re

from .hypothesis_gate import _COINCIDENCE, _FLAGS, _RATES, _Observation, _measurement


_MAX_PROPOSALS = 16
_MAX_CHECKS = 6
_MAX_OBSERVATIONS = 1024
_MAX_KEYS = 1024
_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}:[A-Za-z0-9_.-]{1,64}")
_TITLE = re.compile(r"[A-Za-z가-힣][A-Za-z가-힣0-9 -]{2,63}")
_UNSAFE_TITLE = re.compile(
    r"\b(?:https?|www|confirmed|definitive|proven|certain|verified|"
    r"password|passwd|secret|token|credentials?|bearer|api[ -]?key)\b"
    r"|(?:확정|확실|입증|검증됨|비밀번호|비밀키|토큰|인증키)"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|[A-Za-z0-9]{24,}|\d{5,}",
    re.IGNORECASE,
)


def _proposal(raw, allowed):
    if not isinstance(raw, dict) or raw.keys() != {"title", "subject", "checks"}:
        return None
    title, subject, checks = raw["title"], raw["subject"], raw["checks"]
    if (
        not isinstance(title, str) or not _TITLE.fullmatch(title)
        or title != title.strip() or _UNSAFE_TITLE.search(title)
        or not isinstance(subject, str) or not isinstance(checks, list)
        or not 2 <= len(checks) <= _MAX_CHECKS
    ):
        return None
    seen = set()
    support = {}
    refute = {}
    for check in checks:
        if not isinstance(check, dict) or check.keys() != {"key", "expect", "role"}:
            return None
        key, expect, role = check["key"], check["expect"], check["role"]
        if (
            not isinstance(key, str) or key not in allowed or key in seen
            or expect not in ("rise", "fall", "stable") or role not in ("support", "refute")
        ):
            return None
        seen.add(key)
        (support if role == "support" else refute)[key] = expect
    primary = [key for key in support if key.split(":")[0] == subject]
    if not primary or not refute or all(expected == "stable" for expected in support.values()):
        return None
    return title, subject, support, refute, primary


def _observations(rows, allowed, service, start, end):
    by_id = {}
    conflicts = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        evidence_id = row.get("evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            continue
        try:
            row_service, subject, signal, source, stamp = (
                row[field] for field in ("service", "subject", "signal", "source", "at")
            )
            if not all(isinstance(item, str) and item.strip()
                       for item in (row_service, subject, signal, source, stamp)):
                raise ValueError("invalid observation fields")
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if at.utcoffset() is None:
                raise ValueError("observation timestamp must be timezone aware")
            obs = _Observation(
                evidence_id, row_service, subject, signal, source, at,
                _measurement(row["value"], signal), _measurement(row["baseline"], signal),
            )
        except (ValueError, OverflowError, KeyError):
            conflicts.add(evidence_id)
            continue
        if by_id.setdefault(evidence_id, obs) != obs:
            conflicts.add(evidence_id)
    grouped = defaultdict(list)
    for evidence_id, obs in by_id.items():
        key = f"{obs.subject}:{obs.signal}"
        if evidence_id not in conflicts and obs.service == service and start <= obs.at <= end and key in allowed:
            grouped[key].append(obs)
    return grouped


def _direction(obs):
    delta = obs.value - obs.baseline
    if obs.signal in _FLAGS:
        return "rise" if delta > 0 else "fall" if delta < 0 else "stable"
    floor = 0.01 if obs.signal in _RATES else 0.001
    magnitude = abs(delta)
    if magnitude <= max(floor / 2, obs.baseline * 0.05):
        return "stable"
    if magnitude >= max(floor, obs.baseline * 0.20):
        return "rise" if delta > 0 else "fall"
    return None


def _episode(anchor, subject, support, refute, classified):
    groups = {}
    counters = set()
    missing = set()
    for key, expected in support.items():
        local = key.split(":")[0] == subject
        candidates = [
            (obs, direction) for obs, direction in classified[key]
            if anchor.at <= obs.at and obs.at - anchor.at <= _COINCIDENCE and (local or obs.at > anchor.at)
        ]
        groups[key] = {obs for obs, direction in candidates if direction == expected}
        counters.update(obs for obs, direction in candidates if direction != expected)
        if not groups[key]:
            missing.add(key)
    supporting = set().union(*groups.values())
    sources = {obs.source.strip().casefold() for obs in supporting}
    for key, expected in refute.items():
        independent = [
            (obs, direction) for obs, direction in classified[key]
            if abs(obs.at - anchor.at) <= _COINCIDENCE
            and obs.source.strip().casefold() not in (sources or {anchor.source.strip().casefold()})
        ]
        counters.update(obs for obs, direction in independent if direction == expected)
        if not independent:
            missing.add(key)
    return groups, supporting, counters, missing


def _finding(proposal, observations):
    title, subject, support, refute, primary = proposal
    classified = {
        key: [(obs, direction) for obs in observations[key]
              if (direction := _direction(obs)) is not None]
        for key in (*support, *refute)
    }
    anchors = [(obs, direction == support[key], direction != "stable") for key in primary
               for obs, direction in classified[key]]
    has_match = any(matched for _, matched, _ in anchors)
    best = None
    all_counters = set()
    for anchor, matched, changed in sorted(anchors, key=lambda item: (item[0].at, item[0].evidence_id)):
        if has_match and not matched:
            continue
        groups, supporting, counters, missing = _episode(anchor, subject, support, refute, classified)
        all_counters.update(counters)
        changed_groups = [group for key, group in groups.items() if group and support[key] != "stable"]
        independent_support = len(changed_groups) >= 2 and len({
            obs.source.strip().casefold() for group in changed_groups for obs in group
        }) >= 2
        likely = matched and changed and independent_support and not missing
        score = (likely, -len(missing), len(supporting))
        if best is None or score > best[0]:
            best = score, supporting, missing
    if best is None:
        level, supporting, missing = "unknown", set(), set(classified)
    else:
        score, supporting, missing = best
        level = "rejected" if all_counters else "likely" if score[0] else "suspected"
    description = {
        "unknown": "No qualifying primary observation was available.",
        "rejected": "Observations contradicted the proposed pattern.",
        "suspected": "The observed pattern lacks complete independent corroboration.",
        "likely": "Independent observations corroborated the pattern and the refutation checks ran.",
    }[level]
    return {
        "family": "open",
        "title": title,
        "subject": subject,
        "level": level,
        "role": "upstream",
        "support_ids": sorted(obs.evidence_id for obs in supporting),
        "counter_ids": sorted(obs.evidence_id for obs in all_counters),
        "missing_signals": sorted(missing),
        "explanation": f"{title}: {description} Causation remains unconfirmed.",
    }


def assess_open(
    proposals: list[dict],
    observations: list[dict],
    *,
    service: str,
    start: datetime,
    end: datetime,
    allowed_keys: Sequence[str],
) -> list[dict]:
    """Return up to three findings from catalog-bound checks.

    A refute check names the direction that would contradict the proposal.
    Likely findings need a matching primary change and corroborating changes
    on distinct keys from distinct sources. Stable readings can supplement them.
    Only independent, classified observations complete refute checks. Missing
    signals are catalog keys. Oversized evidence and catalogs fail closed so
    truncation cannot hide contradictory or conflicting readings.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        raise ValueError("assessment requires an ordered, timezone-aware window")
    if len(observations) > _MAX_OBSERVATIONS or len(allowed_keys) > _MAX_KEYS:
        return []
    allowed = {key for key in allowed_keys if isinstance(key, str) and _KEY.fullmatch(key)}
    grouped = _observations(observations, allowed, service, start, end)
    findings = []
    seen_titles = set()
    seen_patterns = set()
    for raw in proposals[:_MAX_PROPOSALS]:
        proposal = _proposal(raw, allowed)
        if proposal is None:
            continue
        title, subject, support, refute, _ = proposal
        title_key = " ".join(title.casefold().split())
        pattern = subject, frozenset(support.items()), frozenset(refute.items())
        if title_key in seen_titles or pattern in seen_patterns:
            continue
        seen_titles.add(title_key)
        seen_patterns.add(pattern)
        findings.append(_finding(proposal, grouped))
        if len(findings) == 3:
            break
    return findings
