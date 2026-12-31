"""Evaluate immutable investigation snapshots against explicit, versioned reviews."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite, sqrt
from statistics import mean
from typing import Iterable

from .hypothesis_gate import _RULES
from .incident_replay import EXPERIMENT_LABELS, ReplayScope
from .postgresql import ConnectionFactory, _connection, _decode_document

CAUSAL_ROLES = ("direct", "upstream")
LEVELS = ("confirmed", "highly_likely", "likely", "suspected")
TARGETS = ("confirmed_service", "confirmed_cause")


@dataclass(frozen=True)
class HistoryScope(ReplayScope):
    environment: str = ""
    as_of: datetime | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.environment.strip():
            raise ValueError("environment is required")
        if self.as_of is None or self.as_of.utcoffset() is None or self.as_of < self.until:
            raise ValueError("as_of must include a timezone and be at or after until")


@dataclass(frozen=True)
class ReviewedInvestigation:
    incident_id: str
    environment: str
    cluster: str
    namespace: str
    service: str
    cohort: str
    recorded_at: datetime
    result: dict
    confirmed_service: str | None = None
    service_reviewed_at: datetime | None = None
    confirmed_cause: str | None = None
    cause_reviewed_at: datetime | None = None


def _cohort_matches(document: dict | None, cohort: str) -> bool:
    labels = (document or {}).get("alert", {}).get("labels", {})
    if not isinstance(labels, dict):
        return False
    marked = any(labels.get(key) for key in EXPERIMENT_LABELS)
    if labels.get("replay_cohort", cohort) != cohort:
        return False
    return cohort == "experiment" or not marked


def load_history(
    connect: ConnectionFactory, scope: HistoryScope,
) -> tuple[list[ReviewedInvestigation], dict]:
    """Read the latest review revisions visible at as_of, including withdrawals."""
    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '15s'")
        cursor.execute(
            """
            SELECT h.incident_id, h.service, h.recorded_at, h.result, i.document,
                   f.confirmed_service, f.reviewed_at, m.document, m.changed_at
            FROM active_investigations h
            LEFT JOIN incidents i USING (incident_id)
            LEFT JOIN LATERAL (
                SELECT *
                FROM incident_feedback_revisions f
                WHERE f.incident_id = h.incident_id AND f.reviewed_at < %s
                ORDER BY f.revision DESC LIMIT 1
            ) f ON f.cluster_id = h.cluster_id AND f.namespace = h.namespace
               AND f.source_service = h.service AND f.occurred_at <= h.recorded_at
               AND f.reviewed_at > h.recorded_at
               AND NOT EXISTS (
                   SELECT 1 FROM incident_feedback_revisions prior
                   WHERE prior.incident_id = h.incident_id
                     AND prior.reviewed_at <= h.recorded_at
                     AND prior.confirmed_service IS NOT NULL
               )
            LEFT JOIN LATERAL (
                SELECT document, changed_at, action
                FROM incident_memory_revisions m
                WHERE m.incident_id = h.incident_id AND m.changed_at < %s
                ORDER BY m.revision DESC LIMIT 1
            ) m ON m.document ->> 'cluster_id' = h.cluster_id
               AND m.document ->> 'namespace' = h.namespace
               AND m.document ->> 'service' = h.service
               AND m.action <> 'RETRACTED'
               AND m.document ->> 'review_status' = 'approved'
               AND (m.document ->> 'occurred_at')::timestamptz <= h.recorded_at
               AND (m.document ->> 'reviewed_at')::timestamptz < %s
               AND GREATEST(m.changed_at, (m.document ->> 'reviewed_at')::timestamptz)
                   > h.recorded_at
               AND NOT EXISTS (
                   SELECT 1 FROM incident_memory_revisions prior
                   WHERE prior.incident_id = h.incident_id
                     AND prior.changed_at <= h.recorded_at
                     AND prior.document ->> 'review_status' = 'approved'
                     AND (prior.document ->> 'reviewed_at')::timestamptz <= h.recorded_at
                     AND prior.document ->> 'confirmed_cause' IS NOT NULL
               )
            WHERE h.environment = %s AND h.cluster_id = %s AND h.namespace = %s
              AND (%s::text IS NULL OR h.service = %s)
              AND h.recorded_at >= %s AND h.recorded_at < %s
            ORDER BY h.recorded_at DESC, h.incident_id
            LIMIT %s
            """,
            (scope.as_of, scope.as_of, scope.as_of, scope.environment, scope.cluster,
             scope.namespace, scope.service, scope.service, scope.since, scope.until,
             scope.limit + 1),
        )
        rows = cursor.fetchall()
    cases = []
    excluded = Counter()
    for incident_id, service, recorded, result, incident, subject, reviewed, memory, changed in rows[:scope.limit]:
        if not _cohort_matches(_decode_document(incident) if incident is not None else None, scope.cohort):
            excluded["cohort_mismatch"] += 1
            continue
        memory = _decode_document(memory) if memory is not None else {}
        cause = _text(memory.get("confirmed_cause"))
        cause_reviewed = max(changed, datetime.fromisoformat(memory["reviewed_at"])) if cause else None
        cases.append(ReviewedInvestigation(
            incident_id, scope.environment, scope.cluster, scope.namespace, service,
            scope.cohort, recorded, _decode_document(result), subject, reviewed, cause, cause_reviewed,
        ))
    return cases, {"truncated": len(rows) > scope.limit, "excluded": dict(excluded)}


def _ranked(result: dict) -> list[dict]:
    findings = result.get("findings")
    if not isinstance(findings, list):
        return []
    return sorted(
        (item for item in findings if isinstance(item, dict)
         and item.get("role") in CAUSAL_ROLES and item.get("level") in LEVELS),
        key=lambda item: LEVELS.index(item["level"]),
    )


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _objects(value: object) -> Iterable[dict]:
    if isinstance(value, list):
        return (item for item in value if isinstance(item, dict))
    return ()


def _service_predictions(result: dict, stored_service: str | None) -> list[tuple]:
    if "cross_service" in result:
        cross_service = result["cross_service"]
        if not isinstance(cross_service, dict):
            return []
        ranks = {}
        for row in _objects(cross_service.get("services")):
            name = _text(row.get("service"))
            rank = row.get("rank")
            if name and type(rank) is int and rank > 0:
                ranks[name] = min(rank, ranks.get(name, rank))
        # A possible origin and the strength of a local finding do not
        # establish that the service caused the incident.
        return [(name, rank, None) for name, rank in ranks.items()]

    observations = {
        (row.get("evidence_id"), row.get("service"), row.get("subject"))
        for row in _objects(result.get("observations"))
        if all(_text(row.get(key)) for key in ("evidence_id", "service", "subject"))
    }
    predictions = {}
    explicit_service = _text(result.get("service"))
    for finding in _ranked(result):
        explicit_name = _text(finding.get("service")) or explicit_service
        name = explicit_name or _text(stored_service)
        if name is None:
            continue
        support_ids = finding.get("support_ids")
        subject = _text(finding.get("subject"))
        supported = isinstance(support_ids, list) and any(
            isinstance(evidence_id, str) and (evidence_id, name, subject) in observations
            for evidence_id in support_ids
        )
        if not explicit_name and not supported:
            continue
        level = finding["level"]
        if level == "confirmed" and not supported:
            level = None
        rank = LEVELS.index(finding["level"])
        previous = predictions.get(name)
        if previous is None or (previous[1] is None and supported and rank == previous[0]):
            predictions[name] = (rank, level)
    best_ranks = sorted(rank for rank, _ in predictions.values())
    return [(name, best_ranks.index(rank) + 1, level)
            for name, (rank, level) in predictions.items()]


def _cause_identity(finding: dict) -> tuple[str, str] | None:
    family = _text(finding.get("family"))
    if family in _RULES:
        return "family", family
    title = _text(finding.get("title"))
    return ("title", title) if title and family in (None, "open") else None


def _cause_truth(value: str, identities: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
    kind, _, label = value.partition(":")
    label = label.strip()
    if kind == "family":
        return ("family", label) if label in _RULES else None
    if kind == "title":
        return ("title", label) if label else None
    if value in _RULES:
        return "family", value
    # Legacy memory may contain prose or an exact title. Only a match can
    # establish that an untyped review used the same title vocabulary.
    return ("title", value) if ("title", value) in identities else None


def _cause_predictions(result: dict, truth: str) -> tuple[str | None, list[tuple]]:
    predictions = {}
    for finding in _ranked(result):
        identity = _cause_identity(finding)
        if identity:
            predictions.setdefault(identity, finding["level"])
    reviewed = _cause_truth(truth, predictions)
    if reviewed is None:
        return None, []
    kind, label = reviewed
    comparable = [(name, level) for (candidate_kind, name), level in predictions.items()
                  if candidate_kind == kind]
    return label, [(name, rank, level) for rank, (name, level) in enumerate(comparable, 1)]


def _rank_hit(ranking: list[tuple], truth: str, cutoff: int) -> bool:
    for name, rank, _ in ranking:
        if name == truth:
            tied = sum(other_rank == rank for _, other_rank, _ in ranking)
            through_rank = sum(other_rank <= rank for _, other_rank, _ in ranking)
            return max(rank + tied - 1, through_rank) <= cutoff
    return False


def _interval(correct: int, count: int) -> list[float] | None:
    """Two-sided 95% Wilson interval."""
    if not count:
        return None
    z = 1.959963984540054
    p = correct / count
    center = p + z**2 / (2 * count)
    margin = z * sqrt((p * (1 - p) + z**2 / (4 * count)) / count)
    divisor = 1 + z**2 / count
    return [max(0.0, (center - margin) / divisor), min(1.0, (center + margin) / divisor)]


def _accuracy(correct: int, count: int) -> dict:
    return {"numerator": correct, "n": count, "rate": correct / count if count else None,
            "wilson_95": _interval(correct, count)}


def _timestamp(value: object) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return timestamp if timestamp.utcoffset() is not None else None


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    return (end - start).total_seconds() if start and end and start <= end else None


def _metrics(rows: list[tuple[ReviewedInvestigation, dict]], *, stored: bool = True) -> dict:
    stats = {}
    for target in TARGETS:
        reviewed = unscorable = covered = top1 = top3 = false_confirmations = confirmed_cases = 0
        counts = {level: Counter() for level in LEVELS}
        for case, result in rows:
            truth = _text(getattr(case, target))
            if truth is None:
                continue
            reviewed += 1
            if target == "confirmed_service":
                ranking = _service_predictions(result, case.service if stored else None)
            else:
                truth, ranking = _cause_predictions(result, truth)
                if truth is None:
                    unscorable += 1
                    continue
            wrong_confirmation = has_confirmation = False
            for name, _, level in ranking:
                if level is None:
                    continue
                counts[level]["n"] += 1
                counts[level]["correct"] += name == truth
                has_confirmation |= level == "confirmed"
                wrong_confirmation |= level == "confirmed" and name != truth
            covered += bool(ranking)
            top1 += _rank_hit(ranking, truth, 1)
            top3 += _rank_hit(ranking, truth, 3)
            confirmed_cases += has_confirmation
            false_confirmations += wrong_confirmation
        stats[target] = {
            "reviewed": reviewed, "unreviewed": len(rows) - reviewed, "unscorable": unscorable,
            "coverage": _accuracy(covered, reviewed - unscorable),
            "top1": _accuracy(top1, reviewed - unscorable),
            "top3": _accuracy(top3, reviewed - unscorable),
            "false_confirmation": _accuracy(false_confirmations, confirmed_cases),
            "levels": {level: _accuracy(count["correct"], count["n"])
                       for level, count in counts.items()},
        }
    measurements = {"mttd_seconds": [], "mtti_seconds": [], "cost_usd": []}
    for _, result in rows:
        telemetry = result.get("measurement")
        if not isinstance(telemetry, dict):
            continue
        began = _timestamp(telemetry.get("incident_started_at"))
        detected = _timestamp(telemetry.get("detected_at"))
        identified = _timestamp(telemetry.get("identified_at"))
        values = {
            "mttd_seconds": _seconds(began, detected),
            "mtti_seconds": _seconds(detected, identified),
            "cost_usd": telemetry.get("cost_usd"),
        }
        for name, value in values.items():
            if type(value) in (int, float) and isfinite(value) and value >= 0:
                measurements[name].append(value)
    return {
        "cases": len(rows), "targets": stats,
        "measurements": {name: {"n": len(values), "mean": mean(values) if values else None}
                         for name, values in measurements.items()},
    }


def evaluate_history(
    cases: Iterable[ReviewedInvestigation], comparisons: dict | None = None,
) -> list[dict]:
    """Group by full scope. External inputs declare the information cutoff per case.

    Comparisons map method name to incident ID to {input_as_of, result}.
    The cutoff is an attestation about the information used, including withheld labels.
    """
    groups = {}
    seen = set()
    for case in cases:
        if case.incident_id in seen:
            raise ValueError("duplicate incident ID")
        seen.add(case.incident_id)
        scope = (case.environment, case.cluster, case.namespace, case.service, case.cohort)
        groups.setdefault(scope, []).append((case, case.result))
    reports = []
    for scope, baseline in sorted(groups.items()):
        report = dict(zip(("environment", "cluster", "namespace", "service", "cohort"), scope))
        report["stored"] = _metrics(baseline)
        report["comparisons"] = {}
        for method, entries in (comparisons or {}).items():
            if not isinstance(entries, dict):
                raise ValueError("each comparison method must map incident IDs to snapshots")
            matched_stored, matched_external = [], []
            rejected = Counter()
            for case, result in baseline:
                if case.incident_id not in entries:
                    continue
                entry = entries[case.incident_id]
                if not isinstance(entry, dict) or not isinstance(entry.get("result"), dict):
                    rejected["invalid_snapshot"] += 1
                    continue
                cutoff = _timestamp(entry.get("input_as_of"))
                review_times = (case.service_reviewed_at, case.cause_reviewed_at)
                if (cutoff is None or cutoff > case.recorded_at
                        or any(review and cutoff >= review for review in review_times)):
                    rejected["invalid_input_cutoff"] += 1
                    continue
                external_result = entry["result"]
                cause = _text(case.confirmed_cause)
                if cause:
                    truth = _cause_truth(cause, (
                        _cause_identity(candidate)
                        for snapshot in (result, external_result) for candidate in _ranked(snapshot)
                    ))
                    if truth:
                        case = replace(case, confirmed_cause=":".join(truth))
                matched_stored.append((case, result))
                matched_external.append((case, external_result))
            report["comparisons"][method] = {
                "paired_cases": len(matched_stored), "rejected": dict(rejected),
                "incident_ids": [case.incident_id for case, _ in matched_stored],
                "stored": _metrics(matched_stored) if matched_stored else None,
                "external": _metrics(matched_external, stored=False) if matched_external else None,
            }
        reports.append(report)
    return reports


@dataclass(frozen=True)
class DowngradePolicy:
    enabled: bool = False
    minimum_cases: int = 30
    required_accuracy: float = 0.9

    def __post_init__(self) -> None:
        if self.minimum_cases < 30 or not 0 < self.required_accuracy <= 1:
            raise ValueError("minimum_cases must be at least 30 and accuracy in (0, 1]")


def calibrate_finding(
    finding: dict, current: ReviewedInvestigation, history: Iterable[ReviewedInvestigation],
    policy: DowngradePolicy = DowngradePolicy(),
) -> dict:
    """Cap a cause finding at suspected when prior same-level accuracy is inadequate.

    Count at most one comparable prediction per prior incident. Use current.recorded_at
    as the decision cutoff and load history with an as_of at or before that cutoff.
    """
    level = finding.get("level")
    cause_identity = _cause_identity(finding)
    if (not policy.enabled or current.cohort != "real" or finding.get("role") not in CAUSAL_ROLES
            or cause_identity is None or level not in LEVELS[:-1]):
        return finding
    identity = (current.environment, current.cluster, current.namespace, current.service, current.cohort)
    outcomes = {}
    for case in history:
        if (
            case.incident_id == current.incident_id
            or (case.environment, case.cluster, case.namespace, case.service, case.cohort) != identity
            or not case.cause_reviewed_at
            or not case.recorded_at < case.cause_reviewed_at < current.recorded_at
            or not _text(case.confirmed_cause)
        ):
            continue
        ranked = [(candidate["level"], _cause_identity(candidate)) for candidate in _ranked(case.result)]
        truth = _cause_truth(_text(case.confirmed_cause), (key for _, key in ranked))
        if truth is None or truth[0] != cause_identity[0]:
            continue
        prediction = next((key for certainty, key in ranked
                           if certainty == level and key and key[0] == truth[0]), None)
        if prediction is not None:
            correct = prediction == truth
            if case.incident_id in outcomes and outcomes[case.incident_id] != correct:
                raise ValueError("conflicting calibration outcomes for incident")
            outcomes[case.incident_id] = correct
    if len(outcomes) < policy.minimum_cases:
        return finding
    interval = _interval(sum(outcomes.values()), len(outcomes))
    if interval[1] >= policy.required_accuracy:
        return finding
    return {**finding, "level": "suspected"}
