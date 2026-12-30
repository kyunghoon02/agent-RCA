#!/usr/bin/env python3
"""Sync approved Git documents or reviewed past Incidents into pgvector.

Only new and changed text is embedded, so repeating a sync costs no request. The
model runs on this machine unless KNOWLEDGE_EMBEDDING_PROVIDER names openai.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path
from typing import Iterable, Sequence

from dotenv import load_dotenv

from incident_platform.embeddings import embedding_provider_from_environment
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.knowledge import (
    GitReferenceDocumentRepository,
    ReferenceDocument,
)
from incident_platform.postgresql import (
    apply_migrations,
    connection_factory_from_environment,
)
from incident_platform.vector_knowledge import (
    PostgreSQLVectorKnowledgeIndex,
    apply_vector_migrations,
)


ROOT = Path(__file__).resolve().parents[1]


def sync(
    index: PostgreSQLVectorKnowledgeIndex,
    pages: Iterable[Sequence[ReferenceDocument]],
) -> dict[str, int]:
    totals: Counter[str] = Counter()
    for page in pages:
        result = index.sync_documents(page)
        totals.update(
            documents=result.documents,
            unchanged_documents=result.unchanged_documents,
            chunks=result.chunks,
            embedded_chunks=result.embedded_chunks,
            reused_chunks=result.reused_chunks,
        )
    return {
        name: totals[name]
        for name in (
            "documents",
            "unchanged_documents",
            "chunks",
            "embedded_chunks",
            "reused_chunks",
        )
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", choices=("git", "incident-memory", "all"), default="git"
    )
    source = parser.parse_args(argv).source
    load_dotenv(ROOT / ".env")
    try:
        connection_factory = connection_factory_from_environment(
            os.environ, application_name="agent-rca-knowledge-sync"
        )
        provider = embedding_provider_from_environment(os.environ)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    index = PostgreSQLVectorKnowledgeIndex(connection_factory, provider)
    output: dict[str, object] = {
        "applied_vector_migrations": apply_vector_migrations(connection_factory),
        "embedding_model": provider.model_name,
        "dimensions": provider.dimensions,
    }
    if source in {"git", "all"}:
        documents = GitReferenceDocumentRepository().list_documents(limit=500)
        output.update(sync(index, [documents]))
    if source in {"incident-memory", "all"}:
        apply_migrations(connection_factory)
        memory = PostgreSQLIncidentMemoryRepository(connection_factory)
        output["incident_memory"] = {
            **sync(index, memory.approved_documents()),
            "pruned_chunks": memory.prune_vectors(),
        }
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
