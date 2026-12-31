"""Read-only recovery advice backed by reviewed incidents and completed SLI checks."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any, Iterable, Mapping

from .errors import ContractViolation
from .evidence import format_time, parse_time
from .incident_replay import EXPERIMENT_LABELS
from .postgresql import ConnectionFactory, _connection, _decode_document


MINIMUM_OBSERVED = 3
MAXIMUM_RESULTS = 20
MAXIMUM_EVIDENCE_PER_ACTION = 10
MAXIMUM_RECENT_DAYS = 36500
REPEATED_FAILURE_THRESHOLD = 2

# Match the original alert signature. Review prose and manually assigned action
# outcomes are deliberately absent from the query.
_HISTORY = """
WITH eligible AS (
    SELECT memory.incident_id, memory.reference_document_id, memory.revision,
           past.triggered_at
    FROM incident_memories AS memory
    JOIN incident_memory_revisions AS revision
      ON revision.incident_id = memory.incident_id AND revision.revision = memory.revision
    JOIN incidents AS past ON past.incident_id = memory.incident_id
    WHERE memory.review_status = 'approved'
      AND memory.cluster_id = %(cluster_id)s
      AND memory.namespace = %(namespace)s
      AND memory.service = %(service)s
      AND memory.incident_id <> %(incident_id)s
      AND memory.occurred_at < %(cutoff)s
      AND memory.reviewed_at <= %(cutoff)s
      AND revision.changed_at <= %(cutoff)s
      AND past.triggered_at < %(cutoff)s
      AND past.created_at <= %(cutoff)s
      AND past.document #>> '{alert,labels,cluster_id}' = memory.cluster_id
      AND past.document #>> '{source_entity,namespace}' = memory.namespace
      AND past.document #>> '{alert,labels,service}' = memory.service
      AND coalesce(past.document #>> '{alert,labels,environment}', '') = %(environment)s
      AND coalesce(past.document #>> '{alert,labels,replay_cohort}', 'real') = 'real'
      AND NOT EXISTS (
          SELECT 1 FROM unnest(%(experiment_labels)s::text[]) AS marker(label)
          WHERE coalesce(past.document -> 'alert' -> 'labels' ->> marker.label, '') <> ''
      )
      AND past.document #>> '{alert,name}' = %(alert)s
      AND coalesce(past.document #>> '{alert,labels,operation}', '') = %(operation)s
      AND coalesce(past.document #>> '{alert,labels,sli}', '') = %(sli)s
),
actions AS (
    SELECT action.action_id, action.incident_id, action.performed_at,
           action.document ->> 'description' AS description,
           eligible.reference_document_id, eligible.revision, eligible.triggered_at
    FROM eligible
    JOIN recovery_actions AS action USING (incident_id)
    WHERE action.retracted_at IS NULL AND action.recorded_at <= %(cutoff)s
      AND action.performed_at <= %(cutoff)s
)
SELECT action.incident_id, action.action_id, action.description, action.performed_at,
       action.reference_document_id, action.revision,
       result.check_id, result.checked_at, result.verdict, result.document,
       EXISTS (
           SELECT 1 FROM actions AS other
           WHERE other.incident_id = action.incident_id
             AND other.action_id <> action.action_id
             AND other.performed_at <=
                 (result.document #>> '{observed_period,end}')::timestamptz
       ) AS overlapping, action.triggered_at
FROM actions AS action
LEFT JOIN recovery_verifications AS verification
  ON verification.action_id = action.action_id AND verification.state = 'COMPLETED'
  AND verification.completed_at <= %(cutoff)s
LEFT JOIN LATERAL (
    SELECT check_id, checked_at, verdict, document
    FROM recovery_checks
    WHERE action_id = verification.action_id
      AND checked_at = verification.completed_at
    ORDER BY check_id DESC
    LIMIT 1
) AS result ON true
ORDER BY action.incident_id, action.performed_at, action.action_id
"""


def recommend_recovery(
    connection_factory: ConnectionFactory,
    incident_id: str,
    *,
    limit: int = 10,
    recent_days: int | None = None,
    architecture_changed_at: str | None = None,
) -> dict[str, Any]:
    """Rank historical actions using one read-only PostgreSQL snapshot.

    The current trigger is the evidence cutoff. Review, recording and completion
    must predate that cutoff. Current withdrawals and superseded verifications
    also apply, so this is a conservative lookup, not an archival replay.

    Optional bounds use the historical incident trigger, with the later bound
    winning when both are supplied. Two observed failures in a recent cohort
    place an otherwise eligible action behind eligible actions without that flag.
    """
    if not incident_id.strip() or len(incident_id) > 200:
        raise ContractViolation("incident_id must hold 1 to 200 characters")
    if type(limit) is not int or not 1 <= limit <= MAXIMUM_RESULTS:
        raise ContractViolation(f"limit must be between 1 and {MAXIMUM_RESULTS}")
    if recent_days is not None and (
        type(recent_days) is not int or not 1 <= recent_days <= MAXIMUM_RECENT_DAYS
    ):
        raise ContractViolation(f"recent_days must be between 1 and {MAXIMUM_RECENT_DAYS}")
    changed_at = (
        parse_time(architecture_changed_at, "architecture_changed_at")
        if architecture_changed_at is not None else None
    )

    with _connection(connection_factory) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '10s'")
        cursor.execute(
            """
            SELECT document, least(triggered_at, transaction_timestamp())
            FROM incidents WHERE incident_id = %s
            """,
            (incident_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise ContractViolation("Incident does not exist")
        document, cutoff = row
        if changed_at is not None and changed_at > cutoff:
            raise ContractViolation("architecture_changed_at must not follow the evidence cutoff")
        recent_since = cutoff - timedelta(days=recent_days) if recent_days is not None else None
        cohort_start = max(
            (bound for bound in (recent_since, changed_at) if bound is not None), default=None
        )
        incident = _decode_document(document)
        labels = incident["alert"]["labels"]
        scope = {
            "cluster_id": labels.get("cluster_id", ""),
            "namespace": incident["source_entity"]["namespace"],
            "service": labels.get("service", ""),
        }
        signature = {
            "alert": incident["alert"]["name"],
            "operation": labels.get("operation", ""),
            "sli": labels.get("sli", ""),
        }
        result = {
            "incident_id": incident_id,
            "scope": scope,
            "symptom": signature,
            "evidence_cutoff": format_time(cutoff),
            "minimum_observed_incidents": MINIMUM_OBSERVED,
            "causality_verified": False,
            "status": "DEFERRED",
            "reason": "MISSING_SCOPE",
            "actions_truncated": False,
            "actions": [],
        }
        if cohort_start is not None:
            result["ranking_policy"] = {
                "recent_days": recent_days,
                "architecture_changed_at": format_time(changed_at) if changed_at else None,
                "cohort_start": format_time(cohort_start),
                "repeated_failure_threshold": REPEATED_FAILURE_THRESHOLD if recent_since else None,
            }
        if labels.get("replay_cohort", "real") != "real" or any(
            labels.get(key) for key in EXPERIMENT_LABELS
        ):
            return {**result, "reason": "EXPERIMENT_INCIDENT"}
        if not all(value.strip() for value in (*scope.values(), signature["alert"])):
            return result

        cursor.execute(
            _HISTORY,
            {
                **scope, **signature, "incident_id": incident_id, "cutoff": cutoff,
                "environment": labels.get("environment", ""),
                "experiment_labels": list(EXPERIMENT_LABELS),
            },
        )
        actions = _summarize(
            cursor, scope, signature["operation"], cohort_start, recent_since is not None
        )

    for rank, action in enumerate(
        (action for action in actions if _eligible(action)), start=1
    ):
        action["rank"] = rank
    reason = "INSUFFICIENT_OBSERVED_INCIDENTS"
    if not actions:
        reason = "NO_MATCHING_ACTIONS"
    elif actions[0]["rank"] is not None:
        result["status"] = "RECOMMENDATIONS_AVAILABLE"
        reason = None
    elif cohort_start is not None:
        reason = "NO_ELIGIBLE_RELEVANT_ACTIONS"
    elif any(action["observed_denominator"] >= MINIMUM_OBSERVED for action in actions):
        reason = "NO_OBSERVED_NORMALIZATION"
    return {
        **result,
        "reason": reason,
        "actions_truncated": len(actions) > limit,
        "actions": actions[:limit],
    }


def _outcome(
    row: tuple[Any, ...], scope: Mapping[str, str], operation: str
) -> tuple[str, str | None]:
    _, _, _, performed_at, _, _, check_id, checked_at, verdict, document, overlap, _ = row
    if check_id is None:
        return "unconfirmed", "NO_ELIGIBLE_COMPLETED_CHECK"
    if verdict == "INSUFFICIENT_DATA":
        return "unconfirmed", "INSUFFICIENT_SLI_DATA"
    if overlap:
        return "unconfirmed", "OVERLAPPING_ACTIONS"

    check = _decode_document(document)
    entrypoint = check.get("entrypoint") or {}
    if any(entrypoint.get(key) != value for key, value in scope.items()) or (
        operation and entrypoint.get("operation") != operation
    ):
        return "unconfirmed", "SLI_SCOPE_MISMATCH"

    period = check.get("observed_period")
    if not period:
        return "unconfirmed", "MISSING_OBSERVATION_PERIOD"
    start = parse_time(period["start"], "observed_period.start")
    end = parse_time(period["end"], "observed_period.end")
    if not performed_at <= start < end <= checked_at:
        return "unconfirmed", "OBSERVATION_OUTSIDE_ACTION_WINDOW"

    if next_action := check.get("next_action_at"):
        next_at = parse_time(next_action, "next_action_at")
        if end >= next_at or (
            verdict == "NOT_RECOVERED" and _truncated(check, performed_at, end, next_at)
        ):
            return "unconfirmed", "FOLLOW_UP_ACTION"
    if "BASELINE_ALREADY_ELEVATED" in check.get("reason_codes", ()):
        return "unconfirmed", "BASELINE_ALREADY_ELEVATED"
    return ("success" if verdict == "RECOVERED" else "failure"), None


def _truncated(
    check: Mapping[str, Any], performed: datetime, end: datetime, next_at: datetime
) -> bool:
    policy = check["policy"]
    natural_end = performed + timedelta(
        seconds=policy["settle_seconds"] + policy["maximum_seconds"]
    )
    next_period = end + timedelta(seconds=policy["stable_seconds"])
    return next_at < next_period <= natural_end


def _eligible(action: Mapping[str, Any]) -> bool:
    sample = action.get("ranking", action)
    return sample["observed_denominator"] >= MINIMUM_OBSERVED and sample["success"] > 0


def _rank_key(action: Mapping[str, Any]) -> tuple:
    sample = action.get("ranking", action)
    denominator = sample["observed_denominator"]
    return (
        not _eligible(action),
        sample.get("repeated_recent_failures", False),
        -Fraction(sample["success"], denominator or 1),
        -denominator,
        action["description"],
    )


def _statistics(sample: dict[str, Any]) -> None:
    denominator = sample["success"] + sample["failure"]
    sample["observed_denominator"] = denominator
    sample["observed_normalization_rate"] = sample["success"] / denominator if denominator else None


def _summarize(
    rows: Iterable[tuple[Any, ...]],
    scope: Mapping[str, str],
    operation: str,
    cohort_start: datetime | None,
    penalize_recent_failures: bool,
) -> list[dict[str, Any]]:
    grouped = defaultdict(list)
    for row in rows:
        description = " ".join(row[2].split())
        grouped[description, row[0]].append(row)

    actions: dict[str, dict[str, Any]] = {}
    for (description, incident_id), attempts in grouped.items():
        row = attempts[0]
        outcome, reason = (
            _outcome(row, scope, operation)
            if len(attempts) == 1
            else ("unconfirmed", "REPEATED_ACTION")
        )
        action = actions.setdefault(
            description,
            {
                "description": description,
                "success": 0,
                "failure": 0,
                "unconfirmed": 0,
                "rank": None,
                "evidence": [],
            },
        )
        action[outcome] += 1
        evidence = {
            "incident_id": incident_id,
            "action_id": row[1],
            "reference_document_id": row[4],
            "reference_revision": row[5],
            "check_id": row[6] if reason is None else None,
            "outcome": outcome,
            "reason": reason,
        }
        if cohort_start is not None:
            in_cohort = row[11] >= cohort_start
            ranking = action.setdefault(
                "ranking", {"success": 0, "failure": 0, "unconfirmed": 0, "excluded_incidents": 0}
            )
            ranking[outcome if in_cohort else "excluded_incidents"] += 1
            evidence.update(triggered_at=format_time(row[11]), in_ranking_cohort=in_cohort)
        action["evidence"].append(evidence)

    for action in actions.values():
        _statistics(action)
        if (ranking := action.get("ranking")) is not None:
            _statistics(ranking)
            ranking["repeated_recent_failures"] = (
                penalize_recent_failures and ranking["failure"] >= REPEATED_FAILURE_THRESHOLD
            )
            if ranking["observed_denominator"] < MINIMUM_OBSERVED:
                ranking["reason"] = "INSUFFICIENT_RELEVANT_OBSERVED_INCIDENTS"
            elif not ranking["success"]:
                ranking["reason"] = "NO_RELEVANT_OBSERVED_NORMALIZATION"
            elif ranking["repeated_recent_failures"]:
                ranking["reason"] = "REPEATED_RECENT_FAILURES"
            else:
                ranking["reason"] = "RELEVANT_OBSERVED_NORMALIZATION"
        evidence = action["evidence"]
        action["evidence_truncated"] = len(evidence) > MAXIMUM_EVIDENCE_PER_ACTION
        action["evidence"] = sorted(
            evidence,
            key=lambda item: (not item.get("in_ranking_cohort", True), item["outcome"] == "unconfirmed"),
        )[:MAXIMUM_EVIDENCE_PER_ACTION]

    return sorted(actions.values(), key=_rank_key)
