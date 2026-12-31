"""Persist active investigations and retrieve probe hints from reviewed incidents."""

from __future__ import annotations

from datetime import datetime

from .postgresql import ConnectionFactory, _connection, _decode_document, _json


_MAX_PRIOR_CASES = 10
_MAX_PRIOR_KEYS = 16


class InvestigationHistory:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    def save(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, result: dict,
    ) -> None:
        """Keep the first recorded investigation, including on concurrent retries."""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO active_investigations (
                    incident_id, environment, cluster_id, namespace, service, symptom, result
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (incident_id) DO NOTHING
                """,
                (incident_id, environment, cluster_id, namespace, service, symptom, _json(result)),
            )

    def get(self, incident_id: str) -> dict | None:
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT result FROM active_investigations WHERE incident_id = %s",
                (incident_id,),
            )
            row = cursor.fetchone()
        return _decode_document(row[0]) if row else None

    def prior_keys(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, before: datetime,
    ) -> list[str]:
        """Return distinct successful probe keys in reviewed case and probe order."""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                WITH prior_cases AS (
                    SELECT history.incident_id, history.recorded_at, history.result,
                           COALESCE(memory.document ->> 'outcome' = 'resolved', FALSE) AS resolved
                    FROM active_investigations AS history
                    JOIN incident_memories AS memory USING (incident_id)
                    WHERE history.environment = %s AND history.cluster_id = %s
                      AND history.namespace = %s AND history.service = %s
                      AND history.symptom = %s AND history.incident_id <> %s
                      AND history.recorded_at < %s
                      AND memory.review_status = 'approved'
                      AND memory.cluster_id = history.cluster_id
                      AND memory.namespace = history.namespace
                      AND memory.service = history.service
                      AND memory.occurred_at < %s AND memory.reviewed_at < %s
                      AND jsonb_typeof(history.result -> 'probe_keys') = 'array'
                      AND history.result -> 'probe_keys' <> '[]'::jsonb
                    ORDER BY resolved DESC, history.recorded_at DESC, history.incident_id
                    LIMIT %s
                ),
                probes AS (
                    SELECT probe.value #>> '{}' AS key,
                           row_number() OVER (
                               ORDER BY cases.resolved DESC, cases.recorded_at DESC,
                                        cases.incident_id, probe.position
                           ) AS position
                    FROM prior_cases AS cases
                    CROSS JOIN LATERAL jsonb_array_elements(cases.result -> 'probe_keys')
                        WITH ORDINALITY AS probe(value, position)
                    WHERE jsonb_typeof(probe.value) = 'string'
                      AND (probe.value #>> '{}') ~ '^[^:]+:.+$'
                )
                SELECT key FROM probes
                GROUP BY key
                ORDER BY min(position)
                LIMIT %s
                """,
                (
                    environment, cluster_id, namespace, service, symptom, incident_id,
                    before, before, before, _MAX_PRIOR_CASES, _MAX_PRIOR_KEYS,
                ),
            )
            return [row[0] for row in cursor.fetchall()]
