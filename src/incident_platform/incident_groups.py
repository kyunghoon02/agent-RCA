"""Persist evidence-matched pairs and serialize matching analysis across workers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
import json
from typing import Any, Iterator, NamedTuple

from .postgresql import ConnectionFactory
from .sli_duplicate import (
    ANCHOR_LIFETIME_SECONDS,
    ONSET_TOLERANCE_SECONDS,
    DuplicateCandidate,
)


class GroupMatch(NamedTuple):
    group_id: str
    anchor_incident_id: str


class GroupSession:
    """Operations performed while the candidate signature's session lock is held."""

    def __init__(self, connection: Any, candidate: DuplicateCandidate) -> None:
        self._connection = connection
        self._candidate = candidate

    def match(self) -> GroupMatch | None:
        candidate = self._candidate
        tolerance = timedelta(seconds=ONSET_TOLERANCE_SECONDS)
        with self._connection.transaction():
            rows = self._connection.execute(
                """
                SELECT g.group_id, m.candidate
                FROM incident_groups g
                JOIN incident_group_members m ON m.group_id = g.group_id AND m.role = 'anchor'
                WHERE hashtextextended(g.signature, 0) = hashtextextended(%s, 0)
                  AND g.signature = %s
                  AND g.anchor_onset BETWEEN %s AND %s
                  AND g.created_at > statement_timestamp() - make_interval(secs => %s)
                  AND g.blocked_at IS NULL
                  AND g.reserved_for IS NULL
                  AND NOT EXISTS (SELECT 1 FROM incident_groups WHERE reserved_for = %s)
                  AND NOT EXISTS (
                      SELECT 1 FROM incident_group_members
                      WHERE incident_id = %s
                  )
                """,
                (
                    candidate.signature, candidate.signature,
                    candidate.onset - tolerance, candidate.onset + tolerance,
                    ANCHOR_LIFETIME_SECONDS, candidate.incident_id, candidate.incident_id,
                ),
            ).fetchall()
            matches = []
            for group_id, document in rows:
                anchor = DuplicateCandidate.from_document(candidate.signature, document)
                if candidate.matches(anchor):
                    matches.append(GroupMatch(group_id, anchor.incident_id))
            if len(matches) > 1:
                self._connection.execute(
                    "UPDATE incident_groups SET blocked_at = clock_timestamp() WHERE group_id = ANY(%s)",
                    ([match.group_id for match in matches],),
                )
            if len(matches) != 1:
                return None
            match = matches[0]
            # Consume the slot before reporting. If the process dies, another
            # incident cannot skip using this anchor, even with no member report.
            self._connection.execute(
                "UPDATE incident_groups SET reserved_for = %s WHERE group_id = %s",
                (candidate.incident_id, match.group_id),
            )
            return match

    def record_anchor(self, context_id: str, report_id: str, agent_run_id: str) -> None:
        candidate = self._candidate
        with self._connection.transaction():
            inserted = self._connection.execute(
                """
                INSERT INTO incident_groups (group_id, signature, anchor_onset, anchor_agent_run_id)
                SELECT %s, %s, %s, %s
                WHERE NOT EXISTS (SELECT 1 FROM incident_group_members WHERE incident_id = %s)
                  AND NOT EXISTS (SELECT 1 FROM incident_groups WHERE reserved_for = %s)
                ON CONFLICT (group_id) DO NOTHING
                RETURNING group_id
                """,
                (
                    candidate.incident_id, candidate.signature, candidate.onset,
                    agent_run_id, candidate.incident_id, candidate.incident_id,
                ),
            ).fetchone()
            if inserted is not None:
                self._record_member(inserted[0], context_id, report_id, "anchor")

    def record_complement(self, match: GroupMatch, context_id: str, report_id: str) -> None:
        with self._connection.transaction():
            self._record_member(match.group_id, context_id, report_id, "complement")

    def _record_member(self, group_id: str, context_id: str, report_id: str, role: str) -> None:
        self._connection.execute(
            """
            INSERT INTO incident_group_members
                (incident_id, group_id, context_id, report_id, role, candidate)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                self._candidate.incident_id, group_id, context_id, report_id, role,
                json.dumps(self._candidate.as_document()),
            ),
        )


class PostgreSQLIncidentGroups:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    @contextmanager
    def session(self, candidate: DuplicateCandidate) -> Iterator[GroupSession]:
        # Use a dedicated connection. Closing it releases the lock even after a
        # process crash, and no transaction remains open during the model run.
        with self._connect() as connection:
            connection.autocommit = True
            connection.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                ("agent-rca:incident-groups:v1:" + candidate.signature,),
            )
            yield GroupSession(connection, candidate)

    def list(self, *, incident_id: str | None = None, limit: int = 20) -> list[dict]:
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT g.group_id, g.created_at, g.blocked_at, g.signature, g.anchor_agent_run_id,
                       g.reserved_for,
                       jsonb_agg(
                           m.candidate || jsonb_build_object(
                               'context_id', m.context_id, 'report_id', m.report_id,
                               'role', m.role, 'joined_at', m.joined_at
                           ) ORDER BY m.role
                       )
                FROM incident_groups g
                JOIN incident_group_members m ON m.group_id = g.group_id
                WHERE %s::text IS NULL OR g.reserved_for = %s OR g.group_id = (
                    SELECT group_id FROM incident_group_members WHERE incident_id = %s
                )
                GROUP BY g.group_id
                ORDER BY g.created_at DESC, g.group_id
                LIMIT %s
                """,
                (incident_id, incident_id, incident_id, limit),
            ).fetchall()
        return [
            {
                "group_id": group_id,
                "created_at": created_at.isoformat(),
                "blocked_at": blocked_at.isoformat() if blocked_at else None,
                "matched_evidence": json.loads(signature),
                "anchor_agent_run_id": agent_run_id,
                "reserved_for": reserved_for,
                "members": members,
            }
            for group_id, created_at, blocked_at, signature, agent_run_id, reserved_for, members in rows
        ]
