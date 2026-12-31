"""Bounded scheduling hints from cause reviews visible before an incident."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from math import fsum, isfinite

from .evidence import parse_time
from .incident_replay import MAX_LIMIT, MAX_PERIOD
from .investigation_calibration import (
    CAUSAL_ROLES, LEVELS, HistoryScope, _cause_identity, _cause_truth, _cohort_matches, _objects,
    _timestamp, load_history,
)
from .review_interventions import unsuccessful_interventions

_REVIEWED_SUPPORT = {"confirmed": 0.8, "highly_likely": 0.8, "likely": 0.7, "suspected": 0.5}


@dataclass(frozen=True)
class LearnedPriority:
    weights: dict[str, float]
    reviewed_cases: int
    family_weights: dict[str, dict[str, float]] = field(default_factory=dict)
    signal_reliability: dict[str, float] = field(default_factory=dict)


def _positive_integer(settings, key, default, maximum):
    value = settings.get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{key} must be an integer between 1 and {maximum}")
    return value


def _votes(case, truth, keys, *, unsuccessful=False, support_only=False):
    observations = defaultdict(set)
    for row in _objects(case.result.get("observations")):
        subject, signal, evidence_id = (row.get(name) for name in ("subject", "signal", "evidence_id"))
        if (row.get("service") != case.service
                or not all(isinstance(value, str) and value for value in (subject, signal, evidence_id))):
            continue
        observations[(subject, evidence_id)].add(f"{subject}:{signal}")

    support = {}
    refuted, misleading = set(), set()
    for finding in _objects(case.result.get("findings")):
        prediction = _cause_identity(finding)
        if (prediction is None or prediction[0] != truth[0]
                or finding.get("role") not in CAUSAL_ROLES
                or finding.get("service", case.service) != case.service):
            continue
        level = finding.get("level")
        rejected = level == "rejected" and prediction != truth
        if level not in LEVELS and not rejected:
            continue
        ids = finding.get("counter_ids" if rejected else "support_ids")
        subject = finding.get("subject")
        if not isinstance(ids, list) or not isinstance(subject, str):
            continue
        cited = {key for evidence_id in ids if isinstance(evidence_id, str)
                 for key in observations.get((subject, evidence_id), ())} & keys
        if rejected:
            refuted.update(cited)
        elif prediction == truth:
            strength = _REVIEWED_SUPPORT[level]
            if case.verified_recovery:
                strength += 0.2
            elif unsuccessful:
                # A failed intervention does not refute a reviewed diagnosis.
                strength *= 0.8
            for key in cited:
                support[key] = max(strength, support.get(key, 0))
        else:
            misleading.update(cited)

    # A case supplies at most one vote per probe. Evidence linked to the
    # reviewed cause takes precedence. Mixed uses for alternatives cancel.
    usefulness = {}
    if not support_only:
        usefulness.update({key: -0.75 for key in misleading - refuted})
        usefulness.update(dict.fromkeys(refuted - misleading, 0.65))
    usefulness.update(support)
    steps = case.result.get("steps")
    if "steps" not in case.result:  # Older snapshots only recorded successful probe keys.
        recorded_keys = case.result.get("probe_keys")
        if isinstance(recorded_keys, list):
            for key in dict.fromkeys(key for key in recorded_keys if isinstance(key, str)
                                     and key in usefulness):
                yield key, usefulness[key]
        return

    costs = {}
    failed = set()
    for step in _objects(steps):
        key = step.get("key")
        if not isinstance(key, str) or key not in usefulness:
            continue
        if step.get("outcome") != "success":
            failed.add(key)
            continue
        elapsed = step.get("measured_probe_elapsed_seconds")
        cost = (min(elapsed, 20)
                if type(elapsed) in (float, int) and 0 <= elapsed < float("inf") else 0)
        costs[key] = max(cost, costs.get(key, 0))
    for key, cost in costs.items():
        if key not in failed:
            yield key, usefulness[key] / (1 + cost)


def _signal_outcomes(result, keys):
    outcomes = defaultdict(set)
    for step in _objects(result.get("steps")):
        key, outcome = step.get("key"), step.get("outcome")
        if isinstance(key, str) and key in keys and outcome in ("success", "missing", "failure"):
            outcomes[key.partition(":")[2]].add(outcome)
    for signal, observed in outcomes.items():
        if observed == {"success"}:
            yield signal, 1
        elif "success" not in observed:
            yield signal, -1


def _weights(samples, minimum, scale):
    weights = {}
    for key, votes in samples.items():
        if len(votes) >= minimum:
            weight = 1 + scale * fsum(votes) / (len(votes) + minimum)
            if isfinite(weight) and weight != 1:
                weights[key] = weight
    return weights


def learn_priority(settings, labels, identity, start, connect, keys):
    if not _cohort_matches(labels, "real"):
        return None
    return _learn(settings, identity, start, keys,
                  lambda scope: load_history(connect, scope)[0],
                  lambda scope, cases: unsuccessful_interventions(connect, scope, cases))


def _learn(settings, identity, start, keys, history_at, unsuccessful_at):
    symptom = identity.get("symptom")
    if not isinstance(symptom, str) or not symptom.strip():
        return LearnedPriority({}, 0)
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
        since=since, until=start, as_of=start, limit=limit, symptom=symptom,
    )
    history = history_at(scope)
    eligible = []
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
        if (began is not None and began < since) or (changed is not None and began is None):
            continue
        truth = _cause_truth(case.confirmed_cause) if isinstance(case.confirmed_cause, str) else None
        if truth is None:
            continue
        age = start - (began or case.recorded_at)
        recency = 2 ** (-age / timedelta(days=half_life))
        eligible.append((case, truth, recency))

    unsuccessful = (
        unsuccessful_at(scope, [case for case, _, _ in eligible]) if len(eligible) >= minimum else set()
    )
    samples = defaultdict(list)
    families = defaultdict(lambda: defaultdict(list))
    reliability = defaultdict(list)
    for case, truth, recency in eligible:
        for signal, vote in _signal_outcomes(case.result, keys):
            reliability[signal].append(recency * vote)
        votes = dict(_votes(case, truth, keys, unsuccessful=case.incident_id in unsuccessful))
        if not votes:
            continue
        reviewed += 1
        for key, vote in votes.items():
            samples[key].append(recency * vote)
            if truth[0] == "family":
                families[truth[1]][key].append(recency * vote)
    # Shrink sparse and stale samples toward the existing order. A floor on
    # distinct votes prevents one case from changing a probe's priority.
    if reviewed < minimum:
        return LearnedPriority({}, reviewed)
    return LearnedPriority(
        weights=_weights(samples, per_probe, 0.2),
        reviewed_cases=reviewed,
        family_weights={family: weights for family, votes in families.items()
                        if (weights := _weights(votes, per_probe, 0.1))},
        signal_reliability=_weights(reliability, per_probe, 0.1),
    )
