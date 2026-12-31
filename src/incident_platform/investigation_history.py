"""Persist active investigations and retrieve probe hints from reviewed incidents."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

from .incident_replay import EXPERIMENT_LABELS
from .postgresql import ConnectionFactory, _connection, _decode_document, _json


_MAX_PRIOR_CASES = 10
_MAX_PRIOR_KEYS = 16
_MAX_PRIOR_PROPOSALS = 3
_ELIGIBLE_FINDING_LEVELS = ("confirmed", "highly_likely", "likely", "suspected")
_EXCLUDE_EXPERIMENT_ORIGINS = """
    AND NOT EXISTS (
        SELECT 1 FROM incidents AS origin
        WHERE origin.incident_id = history.incident_id
          AND (
              origin.document #>> '{alert,labels,replay_cohort}' = 'experiment'
              OR EXISTS (
                  SELECT 1 FROM unnest(%s::text[]) AS marker(key)
                  WHERE (origin.document #> '{alert,labels}') -> marker.key
                        NOT IN ('null', 'false', '0', '""', '[]', '{}')
              )
          )
    )
"""


def _reviewed_proposals(result: dict, title: str, confirmed_cause: str | None) -> Iterator[dict]:
    findings = result.get("findings")
    proposals = result.get("proposals")
    if not isinstance(findings, list) or not isinstance(proposals, list):
        return
    accepted_titles = [
        finding.get("title") for finding in findings
        if isinstance(finding, dict) and finding.get("family") == "open"
        and finding.get("level") in _ELIGIBLE_FINDING_LEVELS
    ]
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        name, subject, checks = (proposal.get(field) for field in ("title", "subject", "checks"))
        if not isinstance(name, str) or not name.strip() or name not in (title, confirmed_cause):
            continue
        if name not in accepted_titles or not isinstance(subject, str) or not subject.strip():
            continue
        if isinstance(checks, list) and checks and all(_valid_proposal_check(check) for check in checks):
            yield {
                "title": name,
                "subject": subject,
                "checks": [{field: check[field] for field in ("key", "expect", "role")}
                           for check in checks],
            }


def _valid_proposal_check(check: object) -> bool:
    if not isinstance(check, dict) or not isinstance(check.get("key"), str):
        return False
    subject, _, signal = check["key"].partition(":")
    return (
        bool(subject.strip() and signal.strip())
        and check.get("expect") in ("rise", "fall", "stable")
        and check.get("role") in ("support", "refute")
    )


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
                f"""
                WITH prior_cases AS (
                    SELECT history.incident_id, history.recorded_at, history.result,
                           COALESCE(memory.document ->> 'outcome' = 'resolved', FALSE) AS resolved
                    FROM active_investigations AS history
                    JOIN incident_memories AS memory USING (incident_id)
                    JOIN incident_memory_revisions AS revision
                      ON revision.incident_id = memory.incident_id
                     AND revision.revision = memory.revision
                    WHERE history.environment = %s AND history.cluster_id = %s
                      AND history.namespace = %s AND history.service = %s
                      AND history.symptom = %s AND history.incident_id <> %s
                      AND history.recorded_at < %s
                      AND memory.review_status = 'approved'
                      AND memory.cluster_id = history.cluster_id
                      AND memory.namespace = history.namespace
                      AND memory.service = history.service
                      AND memory.occurred_at < %s AND memory.reviewed_at < %s
                      AND revision.changed_at < %s
                      {_EXCLUDE_EXPERIMENT_ORIGINS}
                      AND jsonb_typeof(history.result -> 'probe_keys') = 'array'
                      AND history.result -> 'probe_keys' <> '[]'::jsonb
                    ORDER BY resolved DESC, history.recorded_at DESC, history.incident_id
                    LIMIT %s
                ),
                probes AS (
                    SELECT probe.value #>> '{{}}' AS key,
                           row_number() OVER (
                               ORDER BY cases.resolved DESC, cases.recorded_at DESC,
                                        cases.incident_id, probe.position
                           ) AS position
                    FROM prior_cases AS cases
                    CROSS JOIN LATERAL jsonb_array_elements(cases.result -> 'probe_keys')
                        WITH ORDINALITY AS probe(value, position)
                    WHERE jsonb_typeof(probe.value) = 'string'
                      AND (probe.value #>> '{{}}') ~ '^[^:]+:.+$'
                )
                SELECT key FROM probes
                GROUP BY key
                ORDER BY min(position)
                LIMIT %s
                """,
                (
                    environment, cluster_id, namespace, service, symptom, incident_id,
                    before, before, before, before, list(EXPERIMENT_LABELS),
                    _MAX_PRIOR_CASES, _MAX_PRIOR_KEYS,
                ),
            )
            return [row[0] for row in cursor.fetchall()]

    def prior_proposals(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, before: datetime,
    ) -> list[dict]:
        """Return operator-reviewed open hypotheses with a verified recovery."""
        proposals = []
        seen = set()
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT history.result, memory.title, memory.document ->> 'confirmed_cause'
                FROM active_investigations AS history
                JOIN incident_memories AS memory USING (incident_id)
                JOIN incident_memory_revisions AS revision
                  ON revision.incident_id = memory.incident_id
                 AND revision.revision = memory.revision
                WHERE history.environment = %s AND history.cluster_id = %s
                  AND history.namespace = %s AND history.service = %s
                  AND history.symptom = %s AND history.incident_id <> %s
                  AND history.recorded_at < %s
                  AND memory.review_status = 'approved'
                  AND memory.document ->> 'outcome' = 'resolved'
                  AND memory.cluster_id = history.cluster_id
                  AND memory.namespace = history.namespace
                  AND memory.service = history.service
                  AND memory.occurred_at < %s AND memory.reviewed_at < %s
                  AND revision.changed_at < %s
                  {_EXCLUDE_EXPERIMENT_ORIGINS}
                  AND jsonb_typeof(history.result -> 'proposals') = 'array'
                  AND history.result -> 'proposals' <> '[]'::jsonb
                  AND EXISTS (
                      SELECT 1
                      FROM recovery_actions AS action
                      JOIN recovery_verifications AS verification USING (action_id)
                      CROSS JOIN LATERAL (
                          SELECT verdict, document
                          FROM recovery_checks
                          WHERE action_id = action.action_id
                            AND checked_at = verification.completed_at
                          ORDER BY check_id DESC
                          LIMIT 1
                      ) AS recovery
                      WHERE action.incident_id = history.incident_id
                        AND action.retracted_at IS NULL AND action.recorded_at < %s
                        AND verification.state = 'COMPLETED' AND verification.completed_at < %s
                        AND recovery.verdict = 'RECOVERED'
                        AND recovery.document #>> '{{entrypoint,cluster_id}}' = history.cluster_id
                        AND recovery.document #>> '{{entrypoint,namespace}}' = history.namespace
                        AND recovery.document #>> '{{entrypoint,service}}' = history.service
                  )
                ORDER BY history.recorded_at DESC, history.incident_id
                """,
                (environment, cluster_id, namespace, service, symptom, incident_id,
                 before, before, before, before, list(EXPERIMENT_LABELS), before, before),
            )
            for result, title, confirmed_cause in cursor:
                for proposal in _reviewed_proposals(_decode_document(result), title, confirmed_cause):
                    identity = (proposal["title"], proposal["subject"])
                    if identity not in seen:
                        seen.add(identity)
                        proposals.append(proposal)
                        if len(proposals) == _MAX_PRIOR_PROPOSALS:
                            return proposals
        return proposals
