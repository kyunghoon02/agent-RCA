"""Bounded lexical incident-memory retrieval and optional local reranking."""

from __future__ import annotations

from threading import Lock

from .embeddings import OllamaEmbeddingProvider
from .errors import KnowledgeRepositoryError
from .postgresql import ConnectionFactory, _connection

_MAX_LIMIT = 20
_MAX_QUERY_BYTES = 16 * 1024
_RERANK_LIMIT = 15  # Together with the query, fits a single Ollama batch.
_RERANK_QUERY_CHARACTERS = 1_200

_LEXICAL_SQL = """
    SELECT memory.document, memory.reference_document_id, memory.revision,
           CASE WHEN %s THEN left(memory.title, 200) || E'\n'
                            || left(memory.content, 1000) END
    FROM incident_memories AS memory
    CROSS JOIN LATERAL (
        SELECT sum(
            8 * (strpos(lower(memory.title), term) > 0)::int
            + (strpos(lower(memory.content), term) > 0)::int
        ) AS score
        FROM unnest(%s::text[]) AS term
    ) AS ranking
    WHERE (memory.cluster_id, memory.namespace, memory.service) = (%s, %s, %s)
      AND memory.review_status = 'approved'
      AND memory.occurred_at < CURRENT_TIMESTAMP
      AND memory.reviewed_at <= CURRENT_TIMESTAMP
      AND memory.search_grams && %s::text[]
      AND ranking.score > 0
    ORDER BY ranking.score DESC, memory.occurred_at DESC, memory.incident_id
    LIMIT %s
"""

_RERANK_SQL = """
    SELECT ordinality
    FROM unnest(%s::text[]) WITH ORDINALITY AS candidates(embedding, ordinality)
    ORDER BY embedding::vector <=> %s::vector, ordinality
"""


class MemorySearch:
    def __init__(
        self, connect: ConnectionFactory, embedder: OllamaEmbeddingProvider | None = None
    ) -> None:
        self._connect = connect
        self._embedder = embedder
        self._rerank_slot = Lock()

    def search(
        self, cluster_id: str, namespace: str, service: str, query: str, limit: int
    ) -> dict:
        if not 1 <= limit <= _MAX_LIMIT:
            raise ValueError("limit must be an integer between 1 and 20")
        if len(query.encode("utf-8")) > _MAX_QUERY_BYTES:
            raise ValueError("memory search query is too long")
        terms = list(dict.fromkeys(query.lower().split()))
        if not terms:
            return {"matches": []}

        # A literal match must contain its prefix. Recheck the full term to
        # preserve substring scoring, including punctuation and Hangul.
        prefixes = list(dict.fromkeys(term[:3] for term in terms))
        rerank = (
            self._embedder is not None
            and len(query) <= _RERANK_QUERY_CHARACTERS
            and self._rerank_slot.acquire(blocking=False)
        )
        try:
            with _connection(self._connect) as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '3s'")
                cursor.execute(
                    _LEXICAL_SQL,
                    (rerank, terms, cluster_id, namespace, service, prefixes,
                     max(limit, _RERANK_LIMIT) if rerank else limit),
                )
                rows = cursor.fetchall()
                if rerank and len(rows) > 1:
                    rows = self._rerank(connection, cursor, query, rows)
        finally:
            if rerank:
                self._rerank_slot.release()

        return {
            "matches": [
                {**document, "reference_document_id": reference_id, "revision": revision}
                for document, reference_id, revision, _ in rows[:limit]
            ]
        }

    def _rerank(self, connection, cursor, query: str, rows: list) -> list:
        from psycopg import Error

        assert self._embedder is not None
        candidates = rows[:_RERANK_LIMIT]
        try:
            # A savepoint lets the outer read transaction finish if vector SQL fails.
            with connection.transaction():
                cursor.execute(
                    "SELECT to_regtype('vector') IS NOT NULL AND EXISTS "
                    "(SELECT 1 FROM pg_extension WHERE extname = 'vector')"
                )
                if not cursor.fetchone()[0]:
                    return rows
                texts = [row[3] for row in candidates]
                query_vector, *vectors = self._embedder.embed([query, *texts])
                cursor.execute(
                    _RERANK_SQL,
                    ([_vector_literal(vector) for vector in vectors],
                     _vector_literal(query_vector)),
                )
                order = [index for (index,) in cursor.fetchall()]
                return [candidates[index - 1] for index in order] + rows[_RERANK_LIMIT:]
        except (Error, KnowledgeRepositoryError):
            return rows


def _vector_literal(vector: tuple[float, ...]) -> str:
    return "[" + ",".join(map(str, vector)) + "]"
