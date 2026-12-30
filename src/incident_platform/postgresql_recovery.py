"""PostgreSQL records of recovery actions and the leased queue of their checks."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional

from .contracts import validate_contract
from .errors import ContractViolation, WorkLeaseLost
from .evidence import format_time, parse_time
from .knowledge import SENSITIVE_CONTENT_PATTERNS
from .postgresql import ConnectionFactory, _connection, _decode_document, _json
from .recovery import RecoveryClaim
from .stategraph import stable_graph_id


def _required_text(value: str, name: str, limit: int) -> str:
    text = value.strip()
    if not 1 <= len(text) <= limit:
        raise ContractViolation(f"{name} must hold 1 to {limit} characters")
    if any(pattern.search(text) for pattern in SENSITIVE_CONTENT_PATTERNS):
        raise ContractViolation(f"{name} contains credential-like content")
    return text


class PostgreSQLRecoveryRepository:
    """Operator writes with history, and fenced claims for the verifier.

    Recording, retracting and claiming all lock the Incident first, so a check
    always knows every action that was recorded before it started.
    """

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    def record(
        self,
        incident_id: str,
        *,
        performed_at: str,
        performed_by: str,
        description: str,
        detail: Optional[str] = None,
        now: datetime,
    ) -> Dict[str, Any]:
        """Store an action once, however often the same command is repeated."""

        performed = parse_time(performed_at, "performed_at").replace(microsecond=0)
        if performed > now:
            raise ContractViolation("performed_at must not be in the future")
        description = _required_text(description, "description", 500)
        identity = {
            "incident_id": incident_id,
            "performed_at": format_time(performed),
            "description": description,
        }
        action_id = stable_graph_id("act", identity)
        document = {
            "schema_version": "1.0.0",
            "action_id": action_id,
            **identity,
            "performed_by": _required_text(performed_by, "performed_by", 200),
        }
        if detail is not None:
            document["detail"] = _required_text(detail, "detail", 250)
        validate_contract("recovery-action.schema.json", document)
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                incident = self._lock_incident(cursor, incident_id)
                started = parse_time(
                    incident["window"]["incident_start"], "incident_start"
                )
                if performed < started:
                    raise ContractViolation(
                        "performed_at must not precede the start of the Incident, "
                        + format_time(started)
                    )
                cursor.execute(
                    """
                    INSERT INTO recovery_actions (
                        action_id, incident_id, performed_at, recorded_at, document
                    ) VALUES (%s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (action_id) DO NOTHING
                    RETURNING action_id
                    """,
                    (action_id, incident_id, performed, now, _json(document)),
                )
                created = cursor.fetchone() is not None
                if created:
                    cursor.execute(
                        """
                        INSERT INTO recovery_verifications (action_id, available_at)
                        VALUES (%s, %s)
                        """,
                        (action_id, now),
                    )
                    # What an earlier check read after this moment follows both.
                    self._reopen_earlier(
                        cursor,
                        incident_id,
                        performed,
                        now,
                        condition="verification.window_end > %s",
                    )
                else:
                    self._require_same(cursor, action_id, document)
        return {"action": document, "created": created}

    def retract(
        self, action_id: str, *, actor: str, reason: str, now: datetime
    ) -> Dict[str, Any]:
        """Withdraw a wrong record; it stays in the history."""

        actor = _required_text(actor, "actor", 200)
        reason = _required_text(reason, "reason", 500)
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT incident_id FROM recovery_actions WHERE action_id = %s",
                    (action_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise ContractViolation("recovery action is not recorded")
                incident_id = row[0]
                self._lock_incident(cursor, incident_id)
                cursor.execute(
                    """
                    UPDATE recovery_actions
                    SET retracted_at = %s, retracted_by = %s, retraction_reason = %s
                    WHERE action_id = %s AND retracted_at IS NULL
                    RETURNING performed_at
                    """,
                    (now, actor, reason, action_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise ContractViolation("recovery action is already retracted")
                cursor.execute(
                    """
                    UPDATE recovery_verifications
                    SET state = 'CANCELLED', completed_at = %s, claim_token = NULL,
                        worker_id = NULL, lease_expires_at = NULL
                    WHERE action_id = %s
                    """,
                    (now, action_id),
                )
                # An earlier observation may have ended only because of this action.
                self._reopen_earlier(
                    cursor,
                    incident_id,
                    row[0],
                    now,
                    condition="""
                    verification.state = 'COMPLETED' AND (
                        SELECT (result.document ->> 'next_action_at')::timestamptz = %s
                           AND result.verdict <> 'RECOVERED'
                        FROM recovery_checks AS result
                        WHERE result.action_id = action.action_id
                        ORDER BY result.check_id DESC LIMIT 1
                    )
                    """,
                )
        return {"action_id": action_id, "state": "CANCELLED"}

    def history(self, incident_id: str) -> List[Dict[str, Any]]:
        """Every action of an Incident in order, with every check that followed it."""

        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                # One statement, so that all parts belong to the same moment.
                cursor.execute(
                    """
                    SELECT action.document, action.recorded_at, action.retracted_at,
                           action.retracted_by, action.retraction_reason,
                           verification.state, verification.available_at,
                           ARRAY(
                               SELECT result.checked_at FROM recovery_checks AS result
                               WHERE result.action_id = action.action_id
                               ORDER BY result.check_id
                           ),
                           ARRAY(
                               SELECT result.document FROM recovery_checks AS result
                               WHERE result.action_id = action.action_id
                               ORDER BY result.check_id
                           )
                    FROM recovery_actions AS action
                    JOIN recovery_verifications AS verification USING (action_id)
                    WHERE action.incident_id = %s
                    ORDER BY action.performed_at, action.action_id
                    """,
                    (incident_id,),
                )
                rows = cursor.fetchall()
                if not rows:
                    cursor.execute(
                        "SELECT 1 FROM incidents WHERE incident_id = %s", (incident_id,)
                    )
                    if cursor.fetchone() is None:
                        raise ContractViolation("Incident does not exist")
        return [self._entry(*row) for row in rows]

    @staticmethod
    def _entry(
        document: Any,
        recorded_at: datetime,
        retracted_at: Optional[datetime],
        retracted_by: Optional[str],
        retraction_reason: Optional[str],
        state: str,
        available_at: datetime,
        checked_at: List[datetime],
        results: List[Any],
    ) -> Dict[str, Any]:
        checks = [
            {"checked_at": format_time(at), **_decode_document(result)}
            for at, result in zip(checked_at, results)
        ]
        return {
            "action": _decode_document(document),
            "recorded_at": format_time(recorded_at),
            "retraction": (
                {
                    "at": format_time(retracted_at),
                    "by": retracted_by,
                    "reason": retraction_reason,
                }
                if retracted_at is not None
                else None
            ),
            "verification": {
                "state": state,
                # The checks of an unfinished verification are not its verdict.
                "verdict": checks[-1]["verdict"] if state == "COMPLETED" else None,
                "next_check_at": (
                    format_time(available_at) if state == "READY" else None
                ),
                "checks": checks,
            },
        }

    def claim_next(
        self,
        *,
        namespace: str,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
    ) -> Optional[RecoveryClaim]:
        token = f"claim-{uuid.uuid4().hex}"
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT action.action_id, action.performed_at,
                           verification.window_end, verification.attempt_count,
                           incident.document
                    FROM recovery_verifications AS verification
                    JOIN recovery_actions AS action USING (action_id)
                    JOIN incidents AS incident USING (incident_id)
                    WHERE incident.document #>> '{source_entity,namespace}' = %s
                      AND (
                        (verification.state = 'READY'
                         AND verification.available_at <= %s)
                        OR
                        (verification.state = 'RUNNING'
                         AND verification.lease_expires_at <= %s)
                      )
                    ORDER BY verification.available_at, verification.action_id
                    FOR UPDATE OF verification, incident SKIP LOCKED
                    LIMIT 1
                    """,
                    (namespace, now, now),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                action_id, performed_at, window_end, attempts, document = row
                incident = _decode_document(document)
                # Read after the lock, so an action recorded just before it counts.
                cursor.execute(
                    """
                    SELECT MIN(performed_at) FROM recovery_actions
                    WHERE incident_id = %s AND performed_at > %s
                      AND retracted_at IS NULL
                    """,
                    (incident["incident_id"], performed_at),
                )
                (next_action_at,) = cursor.fetchone()
                cursor.execute(
                    """
                    UPDATE recovery_verifications
                    SET state = 'RUNNING', claim_token = %s, worker_id = %s,
                        lease_expires_at = %s, attempt_count = %s
                    WHERE action_id = %s
                    """,
                    (token, worker_id, now + lease_duration, attempts + 1, action_id),
                )

        def utc(value: Optional[datetime]) -> Optional[datetime]:
            return value.astimezone(timezone.utc) if value is not None else None

        return RecoveryClaim(
            action_id=action_id,
            incident=incident,
            performed_at=performed_at.astimezone(timezone.utc),
            next_action_at=utc(next_action_at),
            window_end=utc(window_end),
            claim_token=token,
            attempt_count=attempts + 1,
        )

    def postpone(
        self,
        claim: RecoveryClaim,
        *,
        window_end: datetime,
        available_at: datetime,
        now: datetime,
        failed: bool,
    ) -> None:
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                self._release(
                    cursor,
                    claim,
                    now,
                    state="READY",
                    window_end=window_end,
                    available_at=available_at,
                    attempt_count=claim.attempt_count if failed else 0,
                )

    def finish(
        self,
        claim: RecoveryClaim,
        result: Mapping[str, Any],
        *,
        window_end: Optional[datetime],
        next_end: Optional[datetime],
        next_available_at: Optional[datetime],
        now: datetime,
    ) -> None:
        validate_contract("recovery-verification.schema.json", result)
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                self._release(
                    cursor,
                    claim,
                    now,
                    state="COMPLETED" if next_end is None else "READY",
                    window_end=next_end or window_end,
                    available_at=next_available_at or now,
                    attempt_count=0,
                )
                cursor.execute(
                    """
                    INSERT INTO recovery_checks (
                        action_id, verdict, checked_at, document
                    ) VALUES (%s, %s, %s, %s::jsonb)
                    """,
                    (claim.action_id, result["verdict"], now, _json(result)),
                )

    @staticmethod
    def _release(
        cursor: Any,
        claim: RecoveryClaim,
        now: datetime,
        *,
        state: str,
        window_end: Optional[datetime],
        available_at: datetime,
        attempt_count: int,
    ) -> None:
        """Give up a claim that is still held; a stale one changes nothing."""

        cursor.execute(
            """
            UPDATE recovery_verifications
            SET state = %s, window_end = %s, available_at = %s, attempt_count = %s,
                completed_at = %s, claim_token = NULL, worker_id = NULL,
                lease_expires_at = NULL
            WHERE action_id = %s AND state = 'RUNNING' AND claim_token = %s
              AND lease_expires_at > %s
            RETURNING action_id
            """,
            (
                state,
                window_end,
                available_at,
                attempt_count,
                now if state == "COMPLETED" else None,
                claim.action_id,
                claim.claim_token,
                now,
            ),
        )
        if cursor.fetchone() is None:
            raise WorkLeaseLost("recovery verification claim is stale")

    @staticmethod
    def _lock_incident(cursor: Any, incident_id: str) -> Dict[str, Any]:
        cursor.execute(
            "SELECT document FROM incidents WHERE incident_id = %s FOR UPDATE",
            (incident_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise ContractViolation("Incident does not exist")
        return _decode_document(row[0])

    @staticmethod
    def _require_same(
        cursor: Any, action_id: str, document: Mapping[str, Any]
    ) -> None:
        cursor.execute(
            "SELECT document, retracted_at FROM recovery_actions WHERE action_id = %s",
            (action_id,),
        )
        stored, retracted_at = cursor.fetchone()
        if retracted_at is not None:
            raise ContractViolation("this recovery action was retracted")
        if _decode_document(stored) != document:
            raise ContractViolation(
                "this recovery action is already recorded with another performed_by "
                "or detail"
            )

    @staticmethod
    def _reopen_earlier(
        cursor: Any,
        incident_id: str,
        performed_at: datetime,
        now: datetime,
        *,
        condition: str,
    ) -> None:
        """Start earlier verifications again; a running check loses its claim.

        ``condition`` takes ``performed_at`` as its only parameter.
        """

        cursor.execute(
            f"""
            UPDATE recovery_verifications AS verification
            SET state = 'READY', available_at = %s, window_end = NULL,
                attempt_count = 0, completed_at = NULL, claim_token = NULL,
                worker_id = NULL, lease_expires_at = NULL
            FROM recovery_actions AS action
            WHERE action.action_id = verification.action_id
              AND action.incident_id = %s AND action.performed_at < %s
              AND action.retracted_at IS NULL
              AND (verification.state = 'RUNNING' OR ({condition}))
            """,
            (now, incident_id, performed_at, performed_at),
        )
