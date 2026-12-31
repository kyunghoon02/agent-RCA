"""Read explicit unsuccessful intervention outcomes for reviewed probe history."""

from .errors import ContractViolation
from .postgresql import _connection
from .recovery_advice import _outcome


def unsuccessful_interventions(connect, scope, cases):
    ids = [case.incident_id for case in cases if not case.verified_recovery]
    if connect is None or not ids:
        return set()
    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '5s'")
        cursor.execute(
            """
            WITH actions AS (
                SELECT incident_id, action_id, performed_at,
                       count(*) OVER (PARTITION BY incident_id) AS action_count
                FROM recovery_actions
                WHERE incident_id = ANY(%s) AND recorded_at < %s AND performed_at < %s
                  AND (retracted_at IS NULL OR retracted_at >= %s)
            )
            SELECT action.incident_id, action.action_id, NULL, action.performed_at,
                   NULL, NULL, result.check_id, result.checked_at, result.verdict,
                   result.document, FALSE, NULL
            FROM actions AS action
            JOIN recovery_verifications AS verification USING (action_id)
            CROSS JOIN LATERAL (
                SELECT check_id, checked_at, verdict, document
                FROM recovery_checks
                WHERE action_id = action.action_id AND checked_at = verification.completed_at
                ORDER BY check_id DESC
                LIMIT 1
            ) AS result
            WHERE action.action_count = 1 AND verification.state = 'COMPLETED'
              AND verification.completed_at < %s AND result.verdict = 'NOT_RECOVERED'
            """,
            (ids, scope.as_of, scope.as_of, scope.as_of, scope.as_of),
        )
        rows = cursor.fetchall()
    entrypoint = {"cluster_id": scope.cluster, "namespace": scope.namespace,
                  "service": scope.service}
    unsuccessful = set()
    for row in rows:
        try:
            outcome, _ = _outcome(row, entrypoint, "")
        except (AttributeError, ContractViolation, KeyError, TypeError, ValueError, OverflowError):
            continue
        if outcome == "failure":
            unsuccessful.add(row[0])
    return unsuccessful
