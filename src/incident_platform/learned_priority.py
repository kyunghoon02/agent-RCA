"""Bounded scheduling hints from cause reviews visible before an incident."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from math import isfinite

from .evidence import parse_time
from .incident_replay import MAX_LIMIT, MAX_PERIOD
from .investigation_calibration import (
    HistoryScope, _cause_identity, _cause_truth, _cohort_matches, _objects, _ranked,
    _timestamp, load_history,
)


@dataclass(frozen=True)
class LearnedPriority:
    weights: dict[str, float]
    reviewed_cases: int


def _positive_integer(settings, key, default, maximum):
    value = settings.get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{key} must be an integer between 1 and {maximum}")
    return value


def _votes(case, truth, keys):
    observations = defaultdict(set)
    for row in _objects(case.result.get("observations")):
        subject, signal, evidence_id = (row.get(name) for name in ("subject", "signal", "evidence_id"))
        if (row.get("service") != case.service
                or not all(isinstance(value, str) and value for value in (subject, signal, evidence_id))):
            continue
        observations[(subject, evidence_id)].add(f"{subject}:{signal}")

    correct, wrong = set(), set()
    for finding in _ranked(case.result):
        prediction = _cause_identity(finding)
        if prediction is None or prediction[0] != truth[0]:
            continue
        if finding.get("service", case.service) != case.service:
            continue
        support = finding.get("support_ids")
        subject = finding.get("subject")
        if not isinstance(support, list) or not isinstance(subject, str):
            continue
        votes = correct if prediction == truth else wrong
        for evidence_id in support:
            if isinstance(evidence_id, str):
                votes.update(observations.get((subject, evidence_id), ()))

    # Favor evidence that reached the reviewed cause even if a competing
    # finding cited it too. Missing or failed probes never vote.
    for step in _objects(case.result.get("steps")):
        key = step.get("key")
        if not isinstance(key, str) or key not in keys or step.get("outcome") != "success":
            continue
        elapsed = step.get("measured_probe_elapsed_seconds")
        cost = elapsed if type(elapsed) in (float, int) and 0 <= elapsed <= 20 else 0
        if key in correct:
            # One measured second halves the vote. Configured probe costs
            # independently determine affordability and current scheduling cost.
            yield key, 1 / (1 + cost)
        elif key in wrong:
            yield key, -1.0


def learn_priority(settings, labels, identity, start, connect, keys):
    if not _cohort_matches(labels, "real"):
        return None
    days = _positive_integer(settings, "lookback_days", MAX_PERIOD.days, MAX_PERIOD.days)
    half_life = _positive_integer(settings, "half_life_days", 30, MAX_PERIOD.days)
    limit = _positive_integer(settings, "limit", MAX_LIMIT, MAX_LIMIT)
    minimum = _positive_integer(settings, "minimum_cases", 5, MAX_LIMIT)
    per_probe = _positive_integer(settings, "minimum_cases_per_probe", 3, MAX_LIMIT)
    if minimum < 3 or per_probe < 3:
        raise ValueError("learning requires at least three distinct case votes")
    since = start - timedelta(days=days)
    changed = settings.get("architecture_changed_at")
    if changed is not None:
        changed = parse_time(changed, "architecture_changed_at")
        if changed >= start:
            return LearnedPriority({}, 0)
        since = max(since, changed)
    scope = HistoryScope(
        environment=identity["environment"], cluster=identity["cluster_id"],
        namespace=identity["namespace"], service=identity["service"], cohort="real",
        since=since, until=start, as_of=start, limit=limit,
    )
    history, _ = load_history(connect, scope)
    samples = defaultdict(list)
    seen = {identity["incident_id"]}
    reviewed = 0
    keys = set(keys)
    for case in history:
        if (
            case.incident_id in seen
            or (case.environment, case.cluster, case.namespace, case.service, case.cohort)
            != (scope.environment, scope.cluster, scope.namespace, scope.service, scope.cohort)
            or not (case.cause_reviewed_at and since <= case.recorded_at < case.cause_reviewed_at < start)
            or case.confirmed_service not in (None, scope.service)
        ):
            continue
        seen.add(case.incident_id)
        measurement = case.result.get("measurement")
        began = _timestamp(measurement.get("incident_started_at")) if isinstance(measurement, dict) else None
        if began is not None and began > case.recorded_at:
            began = None
        if changed is not None and (began is None or began < changed):
            continue
        truth = _cause_truth(case.confirmed_cause) if isinstance(case.confirmed_cause, str) else None
        if truth is None:
            continue
        votes = dict(_votes(case, truth, keys))
        if not votes:
            continue
        reviewed += 1
        age = start - (began or case.recorded_at)
        recency = 2 ** (-age / timedelta(days=half_life))
        for key, vote in votes.items():
            samples[key].append(recency * vote)
    # Shrink sparse and stale samples toward the existing order. A floor on
    # distinct votes prevents one case from changing a probe's priority.
    weights = {}
    if reviewed >= minimum:
        for key, votes in samples.items():
            if len(votes) >= per_probe:
                weight = 1 + 0.2 * sum(votes) / (len(votes) + per_probe)
                if isfinite(weight) and weight != 1:
                    weights[key] = weight
    return LearnedPriority(weights, reviewed)
