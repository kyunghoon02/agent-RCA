"""Durable investigation work that references persisted incidents and reports."""

from uuid import uuid4

from .postgresql import ConnectionFactory, _connection, _decode_document


class InvestigationQueue:
    """At-least-once delivery, with lease ownership fenced at acknowledgement.

    Workers sharing a queue should use the same concurrency limits. Terminal
    rows suppress repeat enqueue until their source data is deleted.
    """

    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    def enqueue(self, incident: dict, report: dict) -> bool:
        """Schedule a stored report once per incident and report whether it was queued."""
        # Keep the report-time snapshot after the relay acknowledges its marker.
        # Direct enqueues without a marker continue to read the current incident.
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO investigation_queue (
                    incident_id, report_id, service_scope, priority, incident_snapshot
                )
                SELECT i.incident_id, r.report_id, ARRAY[
                    COALESCE(NULLIF(i.document #>> '{alert,labels,environment}', ''),
                             i.document #>> '{source_entity,environment}',
                             r.document #>> '{sli_assessment,environment}', ''),
                    COALESCE(NULLIF(i.document #>> '{alert,labels,cluster_id}', ''),
                             NULLIF(i.document #>> '{alert,labels,cluster}', ''),
                             i.document #>> '{source_entity,cluster_id}',
                             r.document #>> '{sli_assessment,cluster_id}', ''),
                    COALESCE(NULLIF(i.document #>> '{alert,labels,namespace}', ''),
                             i.document #>> '{source_entity,namespace}',
                             r.document #>> '{sli_assessment,namespace}', ''),
                    COALESCE(NULLIF(r.document #>> '{sli_assessment,entrypoint,service}', ''),
                             NULLIF(i.document #>> '{alert,labels,service}', ''),
                             i.document #>> '{source_entity,name}', '')
                ], CASE i.document ->> 'severity'
                    WHEN 'critical' THEN 2
                    WHEN 'warning' THEN 1
                    ELSE 0
                END, pending.incident
                FROM incidents i JOIN rca_reports r USING (incident_id)
                LEFT JOIN investigation_outbox pending USING (report_id)
                WHERE i.incident_id = %s AND r.report_id = %s
                ON CONFLICT (incident_id) DO NOTHING
                """,
                (incident["incident_id"], report["report_id"]),
            )
            return cursor.rowcount == 1

    def claim(
        self, worker_id: str, *, lease_seconds: int = 180,
        max_inflight: int = 4, per_service: int = 1,
    ) -> dict | None:
        """Reap expired leases and claim one ready item within both limits."""
        if not worker_id.strip() or min(lease_seconds, max_inflight, per_service) < 1:
            raise ValueError("worker_id and positive lease and capacity limits are required")
        token = uuid4()
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            # Capacity is a predicate over multiple rows. Serialize claimers
            # before inspecting it so disjoint jobs cannot race past a limit.
            cursor.execute("LOCK TABLE investigation_queue IN SHARE ROW EXCLUSIVE MODE")
            cursor.execute(
                """
                UPDATE investigation_queue
                SET status = CASE WHEN attempt = 3 THEN 'failed' ELSE 'queued' END,
                    available_at = lease_until + attempt * interval '15 seconds',
                    worker_id = NULL, token = NULL, lease_until = NULL
                WHERE status = 'running' AND lease_until <= statement_timestamp()
                """
            )
            cursor.execute(
                """
                WITH running AS (
                    SELECT service_scope FROM investigation_queue WHERE status = 'running'
                ), candidate AS (
                    SELECT q.incident_id
                    FROM investigation_queue q
                    WHERE q.status = 'queued' AND q.available_at <= statement_timestamp()
                      AND (SELECT count(*) FROM running) < %s
                      AND (SELECT count(*) FROM running r
                           WHERE r.service_scope = q.service_scope) < %s
                    ORDER BY CASE WHEN q.enqueued_at <= statement_timestamp() - interval '5 minutes'
                                  THEN 3 ELSE q.priority END DESC,
                             q.enqueued_at, q.incident_id
                    LIMIT 1
                ), claimed AS (
                    UPDATE investigation_queue q
                    SET status = 'running', attempt = attempt + 1,
                        worker_id = %s, token = %s,
                        lease_until = clock_timestamp() + %s * interval '1 second'
                    FROM candidate c WHERE q.incident_id = c.incident_id
                    RETURNING q.incident_id, q.report_id, q.attempt, q.incident_snapshot
                )
                SELECT c.incident_id, COALESCE(c.incident_snapshot, i.document),
                       r.document, c.attempt
                FROM claimed c
                JOIN incidents i USING (incident_id)
                JOIN rca_reports r USING (report_id)
                """,
                (max_inflight, per_service, worker_id, token, lease_seconds),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return {
                "incident_id": row[0],
                "token": str(token),
                "incident": _decode_document(row[1]),
                "report": _decode_document(row[2]),
                "attempt": row[3],
            }

    def complete(self, incident_id: str, token: str) -> bool:
        return self._settle(incident_id, token, succeeded=True)

    def fail(self, incident_id: str, token: str) -> bool:
        return self._settle(incident_id, token, succeeded=False)

    def _settle(self, incident_id: str, token: str, *, succeeded: bool) -> bool:
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE investigation_queue
                SET status = CASE WHEN %s THEN 'completed'
                                  WHEN attempt = 3 THEN 'failed' ELSE 'queued' END,
                    available_at = clock_timestamp() + attempt * interval '15 seconds',
                    worker_id = NULL, token = NULL, lease_until = NULL
                WHERE incident_id = %s AND status = 'running'
                  AND token::text = %s AND lease_until > clock_timestamp()
                """,
                (succeeded, incident_id, token),
            )
            return cursor.rowcount == 1

    def stats(self) -> dict[str, int]:
        """Return persisted status counts and the expired subset of running."""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, count(*), count(*) FILTER (WHERE lease_until <= statement_timestamp())
                FROM investigation_queue GROUP BY status
                """
            )
            counts = dict.fromkeys(("queued", "running", "completed", "failed", "expired"), 0)
            for status, count, expired in cursor.fetchall():
                counts[status] = count
                counts["expired"] += expired
            return counts
