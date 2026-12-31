"""Past Incidents an operator reviewed, stored in PostgreSQL.

Each case becomes a ReferenceDocument, so the bounded retriever, its ranking and
the ``inspect_reference`` tool treat it like any other reference. Nothing here
creates Evidence, and no worker writes here.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .contracts import validate_contract
from .errors import ContractViolation, KnowledgeRepositoryError
from .evidence import format_time, parse_time
from .knowledge import (
    PAST_INCIDENT_TYPE,
    SENSITIVE_CONTENT_PATTERNS,
    PastIncidentScope,
    ReferenceDocument,
)
from .postgresql import ConnectionFactory, _connection, _decode_document
from .stategraph import stable_graph_id
from .vector_knowledge import PostgreSQLVectorKnowledgeIndex


_PAST_INCIDENT_FIELDS = (
    "incident_id",
    "cluster_id",
    "namespace",
    "service",
    "occurred_at",
    "reviewed_at",
    "outcome",
)
# The same limits for every search, applied before anything is ranked or cut.
_SCOPE_SQL = """
    memory.review_status = 'approved'
    AND memory.cluster_id = %s
    AND memory.namespace = %s
    AND memory.service = ANY(%s)
    AND memory.incident_id <> %s
    AND memory.occurred_at < %s
    AND memory.reviewed_at <= %s
"""
_COLUMNS = (
    "memory.reference_document_id, memory.revision, memory.review_status, "
    "memory.title, memory.content, memory.content_hash, memory.document"
)


def _scope_parameters(scope: PastIncidentScope) -> Tuple[Any, ...]:
    return (
        scope.cluster_id,
        scope.namespace,
        list(scope.services),
        scope.incident_id,
        scope.triggered_at,
        scope.frozen_at,
    )


def _content_hash(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def render_past_incident(record: Mapping[str, Any]) -> str:
    """Write one case as the text that is searched, embedded and shown.

    The reviewer stays in PostgreSQL: neither a model nor an embedding provider
    needs that name.
    """

    lines = [
        f"# {record['title']}",
        "",
        "Reviewed past Incident, for reference only. It is not Evidence for the "
        "current Incident, and its cause may not apply.",
        "",
        f"- Past Incident: {record['incident_id']}",
        f"- Service: {record['service']} in {record['cluster_id']}/{record['namespace']}",
        f"- Occurred at: {record['occurred_at']}",
        f"- Outcome: {record['outcome']}",
        "",
        "## Symptoms",
        "",
        *(f"- {item}" for item in record["symptoms"]),
        "",
        "## Cause confirmed for that Incident",
        "",
        record["confirmed_cause"],
        "",
        "## Actions tried and their results",
        "",
    ]
    for action in record["actions"]:
        detail = f" ({action['detail']})" if "detail" in action else ""
        lines.append(f"- [{action['result']}] {action['description']}{detail}")
    return "\n".join(lines) + "\n"


def _reject_credentials(*texts: str) -> None:
    if any(
        pattern.search(text) for text in texts for pattern in SENSITIVE_CONTENT_PATTERNS
    ):
        raise ContractViolation("past Incident contains credential-like content")


def validate_past_incident(
    record: Mapping[str, Any], *, now: datetime
) -> Dict[str, Any]:
    """Return the record with normalized times, or raise ContractViolation."""

    value = copy.deepcopy(dict(record))
    validate_contract("incident-memory.schema.json", value)
    occurred_at = parse_time(value["occurred_at"], "occurred_at")
    reviewed_at = parse_time(value["reviewed_at"], "reviewed_at")
    if not occurred_at <= reviewed_at <= now:
        raise ContractViolation(
            "past Incident times must satisfy occurred_at <= reviewed_at <= now"
        )
    value["occurred_at"] = format_time(occurred_at)
    value["reviewed_at"] = format_time(reviewed_at)
    _reject_credentials(render_past_incident(value), value["reviewed_by"])
    return value


def _reference_document(row: Sequence[Any]) -> ReferenceDocument:
    reference_id, revision, status, title, content, content_hash, stored = row
    record = _decode_document(stored)
    if _content_hash(content) != content_hash:
        raise KnowledgeRepositoryError("stored past Incident does not match its hash")
    return ReferenceDocument(
        {
            "schema_version": "1.0.0",
            "reference_document_id": reference_id,
            "document_type": PAST_INCIDENT_TYPE,
            "title": title,
            "source_class": "incident-memory",
            "source_kind": "postgresql",
            "source_path_or_uri": f"incident-memory/{record['incident_id']}",
            "version": str(revision),
            "valid_from": record["reviewed_at"],
            "valid_to": None,
            "entity_keys": [
                f"name:{record['service'].casefold()}",
                f"scope-cluster-id:{record['cluster_id'].casefold()}",
                f"scope-namespace:{record['namespace'].casefold()}",
            ],
            "content_hash": content_hash,
            "review_status": status,
            "sensitivity": "internal",
            "past_incident": {key: record[key] for key in _PAST_INCIDENT_FIELDS},
        },
        content,
    )


class PostgreSQLIncidentMemoryRepository:
    """Operator writes with history, and scoped reads for the retriever."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        vector_index: Optional[PostgreSQLVectorKnowledgeIndex] = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._vector_index = vector_index

    def record(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Store the first version of one reviewed Incident."""

        value = validate_past_incident(record, now=datetime.now(timezone.utc))
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO incident_memories (
                        incident_id, reference_document_id, revision, review_status,
                        cluster_id, namespace, service, occurred_at, reviewed_at,
                        title, content, content_hash, document
                    ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (incident_id) DO NOTHING
                    RETURNING revision
                    """,
                    (
                        value["incident_id"],
                        stable_graph_id("ref", {"past_incident": value["incident_id"]}),
                        *self._columns(value),
                    ),
                )
                if cursor.fetchone() is None:
                    raise ContractViolation(
                        "past Incident is already recorded; revise it instead"
                    )
                self._add_revision(
                    cursor, value, 1, "RECORDED", value["reviewed_by"], None
                )
        return self._summary(value, 1, value["review_status"])

    def revise(
        self, record: Mapping[str, Any], *, expected_revision: int, reason: str
    ) -> Dict[str, Any]:
        """Replace a case after a new review; this also restores a retracted one."""

        value = validate_past_incident(record, now=datetime.now(timezone.utc))
        reason = self._required_text(reason, "reason")
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                previous = self._lock(cursor, value["incident_id"], expected_revision)
                if parse_time(value["reviewed_at"], "reviewed_at") <= parse_time(
                    previous["reviewed_at"], "reviewed_at"
                ):
                    raise ContractViolation(
                        "a revision needs a reviewed_at after the previous review"
                    )
                revision = expected_revision + 1
                cursor.execute(
                    """
                    UPDATE incident_memories
                    SET revision = %s, review_status = %s, cluster_id = %s,
                        namespace = %s, service = %s, occurred_at = %s,
                        reviewed_at = %s, title = %s, content = %s,
                        content_hash = %s, document = %s::jsonb
                    WHERE incident_id = %s
                    """,
                    (revision, *self._columns(value), value["incident_id"]),
                )
                self._add_revision(
                    cursor, value, revision, "REVISED", value["reviewed_by"], reason
                )
                if value["review_status"] != "approved":
                    # An approved revision keeps them: search skips the old hash,
                    # and the next sync reuses the chunks that did not change.
                    self._delete_vectors(cursor, value["incident_id"])
        return self._summary(value, revision, value["review_status"])

    def retract(
        self, incident_id: str, *, expected_revision: int, actor: str, reason: str
    ) -> Dict[str, Any]:
        """Stop showing a case; its versions stay in the history."""

        actor = self._required_text(actor, "actor")
        reason = self._required_text(reason, "reason")
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                value = self._lock(cursor, incident_id, expected_revision)
                revision = expected_revision + 1
                cursor.execute(
                    """
                    UPDATE incident_memories
                    SET revision = %s, review_status = 'retired'
                    WHERE incident_id = %s AND review_status <> 'retired'
                    RETURNING revision
                    """,
                    (revision, incident_id),
                )
                if cursor.fetchone() is None:
                    raise ContractViolation("past Incident is already retracted")
                self._add_revision(cursor, value, revision, "RETRACTED", actor, reason)
                self._delete_vectors(cursor, incident_id)
        return self._summary(value, revision, "retired")

    def get(self, incident_id: str) -> Optional[Dict[str, Any]]:
        """Return the current version and the history of changes."""

        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT revision, review_status, document
                    FROM incident_memories WHERE incident_id = %s
                    """,
                    (incident_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                cursor.execute(
                    """
                    SELECT revision, action, actor, reason, changed_at
                    FROM incident_memory_revisions
                    WHERE incident_id = %s ORDER BY revision
                    """,
                    (incident_id,),
                )
                history = cursor.fetchall()
        document = _decode_document(row[2])
        return {
            **self._summary(document, row[0], row[1]),
            "document": document,
            "history": [
                {
                    "revision": item[0],
                    "action": item[1],
                    "actor": item[2],
                    "reason": item[3],
                    "changed_at": format_time(item[4]),
                }
                for item in history
            ],
        }

    def semantic_neighbours(
        self, query_text: str, *, scope: PastIncidentScope, limit: int
    ) -> Tuple[str, ...]:
        """Rank every synced case in scope by meaning and return the closest IDs."""

        index = self._vector_index
        if index is None:
            if not self._read(
                f"SELECT 1 FROM incident_memories AS memory WHERE {_SCOPE_SQL} LIMIT 1",
                _scope_parameters(scope),
            ):
                return ()
            raise KnowledgeRepositoryError("past Incident vector index is unavailable")
        source = f"""
            FROM incident_memories AS memory
            JOIN operational_knowledge_chunks AS chunk
              ON chunk.reference_document_id = memory.reference_document_id
             AND chunk.content_hash = memory.content_hash
             AND chunk.embedding_model = %s
             AND chunk.embedding_dimensions = %s
            WHERE {_SCOPE_SQL}
        """
        parameters = (
            index.embedding_model,
            index.dimensions,
            *_scope_parameters(scope),
        )
        vector = index.query_vector(
            query_text,
            has_vectors=lambda: bool(
                self._read(f"SELECT 1 {source} LIMIT 1", parameters)
            ),
        )
        if vector is None:
            return ()
        rows = self._read(
            f"""
            SELECT memory.reference_document_id {source}
            GROUP BY memory.reference_document_id
            ORDER BY MIN(chunk.embedding <=> %s::vector), memory.reference_document_id
            LIMIT %s
            """,
            (*parameters, vector, limit),
        )
        return tuple(str(row[0]) for row in rows)

    def find_documents(
        self,
        scope: PastIncidentScope,
        *,
        query_terms: Sequence[str],
        include_ids: Sequence[str],
        limit: int,
    ) -> Tuple[ReferenceDocument, ...]:
        """Return the most relevant approved cases in scope, whatever their age."""

        if not 1 <= limit <= 500:
            raise ContractViolation("past Incident limit must be between 1 and 500")
        # The retriever's own lexical score, over the whole scope.
        occurrences = (
            "(length(lower({0})) - length(replace(lower({0}), term, ''))) / length(term)"
        )
        rows = self._read(
            f"""
            SELECT {_COLUMNS}
            FROM incident_memories AS memory
            WHERE {_SCOPE_SQL}
            ORDER BY
                (memory.reference_document_id = ANY(%s)) DESC,
                (
                    SELECT COALESCE(SUM(
                        8 * ({occurrences.format('memory.title')})
                        + {occurrences.format('memory.content')}
                    ), 0)
                    FROM unnest(%s::text[]) AS term
                ) DESC,
                memory.occurred_at DESC,
                memory.incident_id
            LIMIT %s
            """,
            (*_scope_parameters(scope), list(include_ids), list(query_terms), limit),
        )
        return tuple(_reference_document(row) for row in rows)

    def approved_documents(
        self, *, page_size: int = 50
    ) -> Iterator[Tuple[ReferenceDocument, ...]]:
        """Page through every approved case for the vector sync."""

        after = ""
        while True:
            rows = self._read(
                f"""
                SELECT {_COLUMNS}, memory.incident_id
                FROM incident_memories AS memory
                WHERE memory.review_status = 'approved' AND memory.incident_id > %s
                ORDER BY memory.incident_id LIMIT %s
                """,
                (after, page_size),
            )
            if not rows:
                return
            yield tuple(_reference_document(row[:-1]) for row in rows)
            after = rows[-1][-1]

    def prune_vectors(self) -> int:
        """Drop vectors of cases that changed or were retracted during a sync."""

        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    DELETE FROM operational_knowledge_chunks AS chunk
                    USING incident_memories AS memory
                    WHERE chunk.reference_document_id = memory.reference_document_id
                      AND (memory.review_status <> 'approved'
                           OR chunk.content_hash <> memory.content_hash)
                    """
                )
                return cursor.rowcount

    def _read(self, statement: str, parameters: Tuple[Any, ...]) -> List[Any]:
        try:
            with _connection(self._connection_factory) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(statement, parameters)
                    return cursor.fetchall()
        except Exception as error:
            raise KnowledgeRepositoryError("past Incident search failed") from error

    @staticmethod
    def _columns(value: Mapping[str, Any]) -> Tuple[Any, ...]:
        content = render_past_incident(value)
        return (
            value["review_status"],
            value["cluster_id"],
            value["namespace"],
            value["service"],
            value["occurred_at"],
            value["reviewed_at"],
            value["title"],
            content,
            _content_hash(content),
            json.dumps(value, sort_keys=True),
        )

    @staticmethod
    def _lock(cursor: Any, incident_id: str, expected_revision: int) -> Dict[str, Any]:
        cursor.execute(
            """
            SELECT revision, document FROM incident_memories
            WHERE incident_id = %s FOR UPDATE
            """,
            (incident_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise ContractViolation("past Incident is not recorded")
        if row[0] != expected_revision:
            raise ContractViolation(
                f"past Incident is at revision {row[0]}, not {expected_revision}"
            )
        return _decode_document(row[1])

    @staticmethod
    def _add_revision(
        cursor: Any,
        value: Mapping[str, Any],
        revision: int,
        action: str,
        actor: str,
        reason: Optional[str],
    ) -> None:
        cursor.execute(
            """
            INSERT INTO incident_memory_revisions (
                incident_id, revision, action, actor, reason, document
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value["incident_id"],
                revision,
                action,
                actor,
                reason,
                json.dumps(value, sort_keys=True),
            ),
        )

    @staticmethod
    def _delete_vectors(cursor: Any, incident_id: str) -> None:
        # The vector table is optional and holds a copy of the text.
        cursor.execute("SELECT to_regclass('operational_knowledge_chunks') IS NOT NULL")
        if not cursor.fetchone()[0]:
            return
        cursor.execute(
            """
            DELETE FROM operational_knowledge_chunks
            WHERE reference_document_id = (
                SELECT reference_document_id FROM incident_memories
                WHERE incident_id = %s
            )
            """,
            (incident_id,),
        )

    @staticmethod
    def _required_text(value: str, name: str) -> str:
        text = value.strip()
        if not 1 <= len(text) <= 500:
            raise ContractViolation(f"{name} must hold 1 to 500 characters")
        _reject_credentials(text)
        return text

    @staticmethod
    def _summary(
        value: Mapping[str, Any], revision: int, status: str
    ) -> Dict[str, Any]:
        return {
            "incident_id": value["incident_id"],
            "revision": revision,
            "review_status": status,
        }
