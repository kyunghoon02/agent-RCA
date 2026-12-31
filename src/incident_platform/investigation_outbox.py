"""Relay committed investigation requests to the durable investigation queue."""

import logging

from .postgresql import _connection, _decode_document

_LOGGER = logging.getLogger(__name__)
_BATCH_SIZE = 10


class InvestigationOutbox:
    def __init__(self, connect, enqueue):
        self._connect = connect
        self._enqueue = enqueue

    def deliver_batch(self) -> None:
        # The queue uses a separate connection. Keep each marker until its
        # queue write commits and copies the snapshot. Retrying after an
        # ambiguous result is idempotent.
        with _connection(self._connect) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT outbox.report_id, outbox.incident, report.document
                    FROM investigation_outbox AS outbox
                    JOIN rca_reports AS report USING (report_id)
                    WHERE outbox.available_at <= now()
                    ORDER BY outbox.available_at, outbox.report_id
                    LIMIT %s
                    FOR UPDATE OF outbox SKIP LOCKED
                    """,
                    (_BATCH_SIZE,),
                )
                for report_id, incident, report in cursor.fetchall():
                    try:
                        self._enqueue(_decode_document(incident), _decode_document(report))
                    except Exception as error:
                        _LOGGER.warning(
                            "Investigation registration failed for %s (%s)",
                            report_id, type(error).__name__,
                        )
                        cursor.execute(
                            """
                            UPDATE investigation_outbox
                            SET available_at = clock_timestamp() + interval '30 seconds'
                            WHERE report_id = %s
                            """,
                            (report_id,),
                        )
                    else:
                        cursor.execute(
                            "DELETE FROM investigation_outbox WHERE report_id = %s",
                            (report_id,),
                        )
