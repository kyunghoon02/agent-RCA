"""PostgreSQL/pgvector adapter for bounded Operational Knowledge retrieval."""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .embeddings import SUPPORTED_DIMENSIONS, EmbeddingProvider, validate_vector
from .errors import ContractViolation, KnowledgeRepositoryError
from .knowledge import (
    ReferenceDocument,
    SemanticSearchCandidate,
    SemanticSearchHit,
)


ConnectionFactory = Callable[[], Any]
DEFAULT_VECTOR_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[2] / "db" / "vector_migrations"
)


@dataclass(frozen=True)
class KnowledgeVectorPolicy:
    """Budgets that prevent unbounded chunking and embedding requests."""

    max_chunk_characters: int = 1_600
    chunk_overlap_characters: int = 200
    max_chunks_per_document: int = 64
    max_total_chunks: int = 4_000
    max_embedding_batch_size: int = 64

    def __post_init__(self) -> None:
        if not 200 <= self.max_chunk_characters <= 4_000:
            raise ValueError("Knowledge chunk size must be between 200 and 4000")
        if not 0 <= self.chunk_overlap_characters < self.max_chunk_characters:
            raise ValueError("Knowledge chunk overlap must be smaller than chunk size")
        if not 1 <= self.max_chunks_per_document <= 128:
            raise ValueError("Knowledge chunks per document must be between 1 and 128")
        if not 1 <= self.max_total_chunks <= 10_000:
            raise ValueError("Knowledge total chunk budget must be between 1 and 10000")
        if not 1 <= self.max_embedding_batch_size <= 256:
            raise ValueError("Knowledge embedding batch size must be between 1 and 256")


@dataclass(frozen=True)
class KnowledgeVectorSyncResult:
    documents: int
    chunks: int
    embedding_model: str
    dimensions: int
    unchanged_documents: int = 0
    embedded_chunks: int = 0
    reused_chunks: int = 0


@dataclass(frozen=True)
class _PreparedChunk:
    index: int
    text: str
    embedded_text: str
    embedded_text_hash: str


_PreparedDocuments = Dict[str, Tuple[ReferenceDocument, Tuple[_PreparedChunk, ...]]]


class QueryEmbeddingCache:
    """Bounded in-memory query vectors, so a repeated query costs no request.

    Only the vector is kept, under a digest of the model, dimensions and exact
    text. Search results are never kept: review status and scope are read from
    PostgreSQL on every retrieval. A failed request leaves no entry.
    """

    def __init__(
        self,
        *,
        max_entries: int = 256,
        ttl_seconds: float = 900.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if not 1 <= max_entries <= 10_000 or not 0 < ttl_seconds <= 86_400:
            raise ValueError("query embedding cache bounds are invalid")
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()

    @staticmethod
    def _key(provider: EmbeddingProvider, text: str) -> str:
        identity = json.dumps([provider.model_name, provider.dimensions, text])
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def get(self, provider: EmbeddingProvider, text: str) -> Optional[str]:
        key = self._key(provider, text)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if self._clock() - entry[0] >= self._ttl_seconds:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, provider: EmbeddingProvider, text: str, vector: str) -> None:
        key = self._key(provider, text)
        with self._lock:
            self._entries[key] = (self._clock(), vector)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


@contextmanager
def _connection(connection_factory: ConnectionFactory) -> Iterator[Any]:
    connection = connection_factory()
    try:
        with connection:
            yield connection
    finally:
        close = getattr(connection, "close", None)
        if callable(close) and not getattr(connection, "closed", False):
            close()


def apply_vector_migrations(
    connection_factory: ConnectionFactory,
    migrations_dir: Path = DEFAULT_VECTOR_MIGRATIONS_DIR,
) -> List[str]:
    """Apply opt-in pgvector migrations without changing core PostgreSQL setup."""

    paths = sorted(migrations_dir.glob("[0-9][0-9][0-9]_*.sql"))
    if not paths:
        raise ValueError(f"no pgvector migrations found in {migrations_dir}")
    applied: List[str] = []
    with _connection(connection_factory) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS vector_schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for path in paths:
                version = path.name
                cursor.execute(
                    "SELECT 1 FROM vector_schema_migrations WHERE version = %s",
                    (version,),
                )
                if cursor.fetchone() is not None:
                    continue
                cursor.execute(path.read_text(encoding="utf-8"))
                cursor.execute(
                    "INSERT INTO vector_schema_migrations (version) VALUES (%s)",
                    (version,),
                )
                applied.append(version)
    return applied


def chunk_markdown(
    content: str,
    *,
    max_characters: int = 1_600,
    overlap_characters: int = 200,
) -> Tuple[str, ...]:
    """Split a hash-verified document into deterministic overlapping text windows."""

    if not content.strip():
        raise ContractViolation("Operational Knowledge document must be non-empty")
    if max_characters < 200:
        raise ValueError("chunk size must be at least 200 characters")
    if not 0 <= overlap_characters < max_characters:
        raise ValueError("chunk overlap must be smaller than chunk size")
    normalized = content.strip()
    chunks: List[str] = []
    start = 0
    while start < len(normalized):
        hard_end = min(len(normalized), start + max_characters)
        end = hard_end
        if hard_end < len(normalized):
            search_floor = start + max_characters // 2
            newline = normalized.rfind("\n", search_floor, hard_end)
            space = normalized.rfind(" ", search_floor, hard_end)
            boundary = max(newline, space)
            if boundary > start:
                end = boundary
        chunk = normalized[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(normalized):
            break
        next_start = max(0, end - overlap_characters)
        if next_start <= start:
            next_start = end
        start = next_start
    return tuple(chunks)


class PostgreSQLVectorKnowledgeIndex:
    """Hash-pinned pgvector chunk index behind the SemanticKnowledgeIndex port."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        embedding_provider: EmbeddingProvider,
        *,
        policy: Optional[KnowledgeVectorPolicy] = None,
        query_cache: Optional[QueryEmbeddingCache] = None,
    ) -> None:
        if embedding_provider.dimensions not in SUPPORTED_DIMENSIONS:
            raise ValueError("embedding dimensions are not supported by the index")
        self._connection_factory = connection_factory
        self._embedding_provider = embedding_provider
        self._policy = policy or KnowledgeVectorPolicy()
        self._query_cache = query_cache

    @property
    def embedding_model(self) -> str:
        return self._embedding_provider.model_name

    @property
    def dimensions(self) -> int:
        return self._embedding_provider.dimensions

    def query_vector(
        self, query_text: str, *, has_vectors: Callable[[], bool]
    ) -> Optional[str]:
        """Return the query vector, or None when there is nothing to compare.

        ``has_vectors`` is asked before a request, so a corpus or scope that was
        never synced costs nothing.
        """

        provider = self._embedding_provider
        if self._query_cache is not None:
            cached = self._query_cache.get(provider, query_text)
            if cached is not None:
                return cached
        if not has_vectors():
            return None
        vector = _vector_literal(
            provider.embed((query_text,))[0], provider.dimensions
        )
        if self._query_cache is not None:
            self._query_cache.put(provider, query_text, vector)
        return vector

    def sync_documents(
        self,
        documents: Sequence[ReferenceDocument],
    ) -> KnowledgeVectorSyncResult:
        """Embed only what changed and atomically replace the changed documents.

        A document is unchanged when its stored rows for this model are exactly
        the expected ones: same hash, version, chunk texts and embedded titles,
        with none missing or left over.
        """

        prepared: _PreparedDocuments = {
            document.metadata["reference_document_id"]: (
                document,
                self._prepare_chunks(document),
            )
            for document in documents
        }
        if len(prepared) != len(documents):
            raise ContractViolation("Knowledge documents to sync must be unique")
        total = sum(len(chunks) for _, chunks in prepared.values())
        if total > self._policy.max_total_chunks:
            raise KnowledgeRepositoryError("Knowledge corpus exceeds its chunk budget")

        changed = self._changed_documents(prepared)
        wanted = {
            chunk.embedded_text_hash: chunk
            for _, chunks in changed.values()
            for chunk in chunks
        }
        vectors = self._stored_vectors(sorted(changed), wanted)
        missing = [chunk for key, chunk in wanted.items() if key not in vectors]
        batch_size = self._policy.max_embedding_batch_size
        for offset in range(0, len(missing), batch_size):
            batch = missing[offset : offset + batch_size]
            embedded = self._embedding_provider.embed(
                [chunk.embedded_text for chunk in batch]
            )
            if len(embedded) != len(batch):
                raise KnowledgeRepositoryError(
                    "embedding count does not match chunk count"
                )
            for chunk, vector in zip(batch, embedded):
                vectors[chunk.embedded_text_hash] = _vector_literal(
                    vector, self._embedding_provider.dimensions
                )
        if changed:
            self._replace_documents(changed, vectors)
        changed_chunks = sum(len(chunks) for _, chunks in changed.values())
        return KnowledgeVectorSyncResult(
            documents=len(documents),
            chunks=total,
            embedding_model=self.embedding_model,
            dimensions=self.dimensions,
            unchanged_documents=len(documents) - len(changed),
            embedded_chunks=len(missing),
            reused_chunks=changed_chunks - len(missing),
        )

    def _prepare_chunks(
        self, document: ReferenceDocument
    ) -> Tuple[_PreparedChunk, ...]:
        chunks = chunk_markdown(
            document.content,
            max_characters=self._policy.max_chunk_characters,
            overlap_characters=self._policy.chunk_overlap_characters,
        )
        if len(chunks) > self._policy.max_chunks_per_document:
            raise KnowledgeRepositoryError("Knowledge document exceeds its chunk budget")
        prepared = []
        for index, chunk in enumerate(chunks):
            text = f"{document.metadata['title']}\n\n{chunk}"
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            prepared.append(_PreparedChunk(index, chunk, text, f"sha256:{digest}"))
        return tuple(prepared)

    def _changed_documents(self, prepared: _PreparedDocuments) -> _PreparedDocuments:
        stored: Dict[str, set] = {}
        for row in self._fetch(
            """
            SELECT reference_document_id, content_hash, document_version,
                   chunk_index, chunk_text, embedded_text_hash,
                   embedding_dimensions
            FROM operational_knowledge_chunks
            WHERE reference_document_id = ANY(%s) AND embedding_model = %s
            """,
            (sorted(prepared), self.embedding_model),
        ):
            stored.setdefault(row[0], set()).add(tuple(row[1:]))
        return {
            reference_id: (document, chunks)
            for reference_id, (document, chunks) in prepared.items()
            if stored.get(reference_id)
            != {
                (
                    document.metadata["content_hash"],
                    document.metadata["version"],
                    chunk.index,
                    chunk.text,
                    chunk.embedded_text_hash,
                    self.dimensions,
                )
                for chunk in chunks
            }
        }

    def _stored_vectors(
        self, reference_ids: Sequence[str], wanted: Dict[str, _PreparedChunk]
    ) -> Dict[str, str]:
        """Vectors of chunks that a changed document still contains unchanged."""

        if not reference_ids:
            return {}
        return {
            row[0]: str(row[2])
            for row in self._fetch(
                """
                SELECT embedded_text_hash, chunk_text, embedding::text
                FROM operational_knowledge_chunks
                WHERE reference_document_id = ANY(%s)
                  AND embedding_model = %s
                  AND embedding_dimensions = %s
                  AND embedded_text_hash = ANY(%s)
                """,
                (
                    list(reference_ids),
                    self.embedding_model,
                    self.dimensions,
                    sorted(wanted),
                ),
            )
            if wanted[row[0]].text == row[1]
        }

    def _fetch(self, statement: str, parameters: Tuple[Any, ...]) -> List[Any]:
        try:
            with _connection(self._connection_factory) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(statement, parameters)
                    return cursor.fetchall()
        except Exception as error:
            raise KnowledgeRepositoryError("pgvector Knowledge read failed") from error

    def _replace_documents(
        self, changed: _PreparedDocuments, vectors: Dict[str, str]
    ) -> None:
        try:
            with _connection(self._connection_factory) as connection:
                with connection.cursor() as cursor:
                    for reference_id, (document, chunks) in changed.items():
                        cursor.execute(
                            """
                            DELETE FROM operational_knowledge_chunks
                            WHERE reference_document_id = %s
                              AND embedding_model = %s
                            """,
                            (reference_id, self.embedding_model),
                        )
                        for chunk in chunks:
                            cursor.execute(
                                """
                                INSERT INTO operational_knowledge_chunks (
                                    reference_document_id, content_hash,
                                    document_version, chunk_index, chunk_text,
                                    embedding_model, embedded_text_hash,
                                    embedding_dimensions, embedding
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector)
                                """,
                                (
                                    reference_id,
                                    document.metadata["content_hash"],
                                    document.metadata["version"],
                                    chunk.index,
                                    chunk.text,
                                    self.embedding_model,
                                    chunk.embedded_text_hash,
                                    self.dimensions,
                                    vectors[chunk.embedded_text_hash],
                                ),
                            )
        except Exception as error:
            raise KnowledgeRepositoryError("pgvector Knowledge sync failed") from error

    def search(
        self,
        query_text: str,
        *,
        candidates: Sequence[SemanticSearchCandidate],
        limit: int,
    ) -> Tuple[SemanticSearchHit, ...]:
        if not query_text.strip():
            raise ContractViolation("semantic Knowledge query must be non-empty")
        if not 1 <= limit <= 500:
            raise ContractViolation("semantic Knowledge limit must be between 1 and 500")
        if not candidates:
            return ()
        if len(candidates) > 500:
            raise ContractViolation("semantic Knowledge candidate budget exceeded")
        identities = [
            {
                "reference_document_id": item.reference_document_id,
                "content_hash": item.content_hash,
            }
            for item in candidates
        ]
        if len({item["reference_document_id"] for item in identities}) != len(identities):
            raise ContractViolation("semantic Knowledge candidates must be unique")
        payload = json.dumps(identities, sort_keys=True)
        vector_literal = self.query_vector(
            query_text,
            has_vectors=lambda: bool(
                self._fetch(
                    """
                    SELECT 1
                    FROM operational_knowledge_chunks AS chunk
                    JOIN jsonb_to_recordset(%s::jsonb) AS candidate(
                        reference_document_id TEXT, content_hash TEXT
                    ) USING (reference_document_id, content_hash)
                    WHERE chunk.embedding_model = %s
                      AND chunk.embedding_dimensions = %s
                    LIMIT 1
                    """,
                    (payload, self.embedding_model, self.dimensions),
                )
            ),
        )
        if vector_literal is None:
            return ()
        try:
            with _connection(self._connection_factory) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        WITH candidate_documents AS (
                            SELECT reference_document_id, content_hash
                            FROM jsonb_to_recordset(%s::jsonb) AS candidate(
                                reference_document_id TEXT,
                                content_hash TEXT
                            )
                        )
                        SELECT chunk.reference_document_id,
                               chunk.content_hash,
                               MAX(1 - (chunk.embedding <=> %s::vector)) AS score
                        FROM operational_knowledge_chunks AS chunk
                        JOIN candidate_documents AS candidate
                          ON candidate.reference_document_id = chunk.reference_document_id
                         AND candidate.content_hash = chunk.content_hash
                        WHERE chunk.embedding_model = %s
                          AND chunk.embedding_dimensions = %s
                        GROUP BY chunk.reference_document_id, chunk.content_hash
                        ORDER BY score DESC, chunk.reference_document_id
                        LIMIT %s
                        """,
                        (
                            payload,
                            vector_literal,
                            self.embedding_model,
                            self.dimensions,
                            limit,
                        ),
                    )
                    rows = cursor.fetchall()
        except Exception as error:
            raise KnowledgeRepositoryError("pgvector Knowledge search failed") from error
        return tuple(
            SemanticSearchHit(
                reference_document_id=str(row[0]),
                content_hash=str(row[1]),
                score=float(row[2]),
                cosine=max(-1.0, min(1.0, float(row[2]))),
            )
            for row in rows
        )


def _vector_literal(vector: Sequence[float], dimensions: int) -> str:
    validate_vector(vector, dimensions)
    return "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
