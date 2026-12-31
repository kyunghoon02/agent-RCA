"""Read-only recovery advice backed by reviewed incidents and completed SLI checks."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any, Iterable, Mapping

from .errors import ContractViolation
from .evidence import format_time, parse_time
from .postgresql import ConnectionFactory, _connection, _decode_document


MINIMUM_OBSERVED = 3
MAXIMUM_RESULTS = 20
MAXIMUM_EVIDENCE_PER_ACTION = 10

# Match the original alert signature. Review prose and manually assigned action
# outcomes are deliberately absent from the query.
_HISTORY = """
WITH eligible AS (
    SELECT memory.incident_id, memory.reference_document_id, memory.revision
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
      AND past.document #>> '{alert,name}' = %(alert)s
      AND coalesce(past.document #>> '{alert,labels,operation}', '') = %(operation)s
      AND coalesce(past.document #>> '{alert,labels,sli}', '') = %(sli)s
),
actions AS (
    SELECT action.action_id, action.incident_id, action.performed_at,
           action.document ->> 'description' AS description,
           eligible.reference_document_id, eligible.revision
    FROM eligible
    JOIN recovery_actions AS action USING (incident_id)
    WHERE action.retracted_at IS NULL AND action.recorded_at <= %(cutoff)s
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
       ) AS overlapping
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
    connection_factory: ConnectionFactory, incident_id: str, *, limit: int = 10
) -> dict[str, Any]:
    """Rank historical actions using one read-only PostgreSQL snapshot.

    The current trigger is the evidence cutoff. Review, recording and completion
    must predate that cutoff. Current withdrawals and superseded verifications
    also apply, so this is a conservative lookup, not an archival replay.
    """
    if not incident_id.strip() or len(incident_id) > 200:
        raise ContractViolation("incident_id must hold 1 to 200 characters")
    if type(limit) is not int or not 1 <= limit <= MAXIMUM_RESULTS:
        raise ContractViolation(f"limit must be between 1 and {MAXIMUM_RESULTS}")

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
        if not all(value.strip() for value in (*scope.values(), signature["alert"])):
            return result

        cursor.execute(
            _HISTORY, {**scope, **signature, "incident_id": incident_id, "cutoff": cutoff}
        )
        actions = _summarize(cursor, scope, signature["operation"])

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
    _, _, _, performed_at, _, _, check_id, checked_at, verdict, document, overlap = row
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
    return action["observed_denominator"] >= MINIMUM_OBSERVED and action["success"] > 0


def _summarize(
    rows: Iterable[tuple[Any, ...]], scope: Mapping[str, str], operation: str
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
        action["evidence"].append(
            {
                "incident_id": incident_id,
                "action_id": row[1],
                "reference_document_id": row[4],
                "reference_revision": row[5],
                "check_id": row[6] if reason is None else None,
                "outcome": outcome,
                "reason": reason,
            }
        )

    for action in actions.values():
        denominator = action["success"] + action["failure"]
        action["observed_denominator"] = denominator
        action["observed_normalization_rate"] = (
            action["success"] / denominator if denominator else None
        )
        evidence = action["evidence"]
        action["evidence_truncated"] = len(evidence) > MAXIMUM_EVIDENCE_PER_ACTION
        action["evidence"] = sorted(
            evidence, key=lambda item: item["outcome"] == "unconfirmed"
        )[:MAXIMUM_EVIDENCE_PER_ACTION]

    return sorted(
        actions.values(),
        key=lambda action: (
            not _eligible(action),
            -Fraction(action["success"], action["observed_denominator"] or 1),
            -action["observed_denominator"],
            action["description"],
        ),
    )
