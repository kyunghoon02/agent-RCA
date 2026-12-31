"""Local checkout Incident Memory. Run with PYTHONPATH=src and python -m
evaluation.live_lab.history prepare or cleanup from the repository root.
"""

from __future__ import annotations

import argparse
import math
import random
import subprocess
import time
from datetime import datetime, timezone
from itertools import product

import psycopg

from incident_platform.embeddings import OllamaEmbeddingProvider
from incident_platform.errors import KnowledgeRepositoryError
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.knowledge import PastIncidentScope
from incident_platform.postgresql import ReusableConnectionFactory, apply_migrations
from incident_platform.vector_knowledge import PostgreSQLVectorKnowledgeIndex, apply_vector_migrations
from tools.generate_memory_scale import FILLER_EVENTS, REGIONS, WINDOWS

CONTAINER = "agent-rca-live-lab-history-18133"
OWNER_LABEL = "org.agent-rca.live-lab=incident-memory"
IMAGE = "pgvector/pgvector:pg17"
DATABASE = "live_lab_history"
ENVIRONMENTS = ("mono", "msa", "k8s")
SERVICES = ("monolith", "gateway")
NAMESPACE = "live-lab-history"
RESULT_LIMIT = 5
CHECKOUT_PREFIX = "Checkout: "
CHECKOUT_CASES = (
    ("elevated error rate and elevated latency", "An address validation vendor timed out.",
     "Disabled optional address normalization."),
    ("elevated error rate and elevated latency", "A new tax rule contended on a shared cache lock.",
     "Rolled back the new tax rule."),
    ("elevated error rate and elevated latency", "An inventory reconciliation job saturated storage.",
     "Rescheduled reconciliation outside the checkout peak."),
    ("elevated error rate", "A certificate rotation omitted an intermediate certificate.",
     "Installed the complete certificate chain."),
    ("elevated error rate", "A discount rule rejected valid postal codes.",
     "Restored the previous discount rule."),
    ("elevated latency", "A rate quote cache expired simultaneously across workers.",
     "Spread the expiry times across workers."),
    ("elevated latency", "The carrier switched to a slower quote endpoint.",
     "Restored the previous carrier endpoint."),
    ("low request rate", "A storefront release hid the checkout button on mobile.",
     "Rolled back the storefront release."),
    ("low request rate", "A maintenance banner discouraged shoppers from proceeding.",
     "Removed the outdated maintenance banner."),
)


def _connect():
    return psycopg.connect(
        host="127.0.0.1", hostaddr="127.0.0.1", port=18133, dbname=DATABASE,
        user=DATABASE, password=DATABASE, connect_timeout=3,
    )


def _docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=45,
    )
    return result.stdout.strip()


def _owned_container() -> str:
    container_id = _docker("ps", "-aq", "--no-trunc", "--filter", f"name=^/{CONTAINER}$")
    if container_id:
        owned = _docker("ps", "-aq", "--no-trunc", "--filter", f"id={container_id}",
                        "--filter", f"label={OWNER_LABEL}")
        if owned != container_id:
            raise RuntimeError(f"Container {CONTAINER} lacks the live lab ownership label")
    return container_id


def cleanup() -> None:
    container_id = _owned_container()
    if container_id:
        _docker("rm", "-fv", container_id)


def _records():
    rng = random.Random(18133)
    population = list(product(FILLER_EVENTS, WINDOWS, REGIONS))
    for environment, service in product(ENVIRONMENTS, SERVICES):
        rows = [
            (f"{title} {window} in the {region} region", title, fix, "approved")
            for (title, fix), window, region in rng.sample(population, 800)
        ]
        for index, (symptoms, cause, action) in enumerate(CHECKOUT_CASES):
            rows.append((f"{CHECKOUT_PREFIX}{symptoms} ({index + 1})", cause, action, "approved"))
        rows.append((
            f"{CHECKOUT_PREFIX}elevated error rate and elevated latency (awaiting review)",
            "A draft attributed the symptoms to a stale client configuration.",
            "Reproduce the proposed explanation.", "draft",
        ))
        for index, (title, cause, action, status) in enumerate(rows):
            yield {
                "schema_version": "1.0.0",
                "incident_id": f"live-history-{environment}-{service}-{index:04d}",
                "cluster_id": environment,
                "namespace": NAMESPACE,
                "service": service,
                "occurred_at": "2025-03-01T00:00:00Z",
                "reviewed_at": "2025-03-02T00:00:00Z",
                "reviewed_by": "synthetic-lab-reviewer",
                "review_status": status,
                "title": title,
                "symptoms": [title],
                "confirmed_cause": cause,
                "actions": [{
                    "description": action,
                    "result": "succeeded" if status == "approved" else "partial",
                }],
                "outcome": "resolved" if status == "approved" else "unresolved",
            }


def _wait_for_database() -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            with _connect():
                return
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def _seed() -> int:
    # A separate session holds the lock until migrations and seeding finish.
    with _connect() as lock:
        lock.execute("SELECT pg_advisory_lock(18133)")
        lock.commit()
        apply_migrations(_connect)
        apply_vector_migrations(_connect)
        existing = {row[0] for row in lock.execute("SELECT incident_id FROM incident_memories")}
        connections = ReusableConnectionFactory(_connect)
        try:
            repository = PostgreSQLIncidentMemoryRepository(connections)
            for record in _records():
                if record["incident_id"] not in existing:
                    repository.record(record)
        finally:
            connections.close()
        return lock.execute("SELECT count(*) FROM incident_memories").fetchone()[0]


def prepare() -> tuple[int, str]:
    container_id = _owned_container()
    if container_id:
        _docker("start", container_id)
    else:
        _docker(
            "run", "-d", "--pull=never", "--name", CONTAINER, "--label", OWNER_LABEL,
            "-p", "127.0.0.1:18133:5432",
            "-e", f"POSTGRES_USER={DATABASE}", "-e", f"POSTGRES_PASSWORD={DATABASE}",
            "-e", f"POSTGRES_DB={DATABASE}", IMAGE,
        )
    _wait_for_database()
    count = _seed()
    index = PostgreSQLVectorKnowledgeIndex(_connect, OllamaEmbeddingProvider())
    repository = PostgreSQLIncidentMemoryRepository(_connect)
    # Only checkout records can pass the symptom screen. Background corpus rows
    # remain searchable in PostgreSQL and need no embeddings.
    checkout = [
        document for page in repository.approved_documents() for document in page
        if document.metadata["title"].startswith(CHECKOUT_PREFIX)
    ]
    try:
        index.sync_documents(checkout)
    except KnowledgeRepositoryError:
        return count, "keyword (local embedding unavailable)"
    return count, "local-ollama-pgvector"


def _alert_terms(alert: dict) -> tuple[str, ...]:
    metrics = [alert.get(key) for key in ("error_rate", "latency_ms", "request_rate")]
    if any(
        type(value) not in (float, int) or not 0 <= value < math.inf
        for value in metrics
    ):
        return ()
    error_rate, latency_ms, request_rate = metrics
    if error_rate > 1 or request_rate == 0:
        return ()
    return tuple(
        term for active, term in (
            (error_rate >= 0.05, "elevated error rate"),
            (latency_ms >= 500, "elevated latency"),
            (request_rate < 1, "low request rate"),
        ) if active
    )


def lookup(alert: dict, environment: str) -> list[dict]:
    """Return up to five historical references using the public alert alone.

    The lab's symptom rules are 5% errors, 500 ms latency, and positive traffic
    below 1 request/sec. Every active symptom must appear in a case title.
    Zero traffic yields no reference because request SLIs are unsupported.
    """
    service = alert.get("service")
    if environment not in ENVIRONMENTS or service not in SERVICES or alert.get("operation") != "checkout":
        return []
    terms = _alert_terms(alert)
    if not terms:
        return []
    now = datetime.now(timezone.utc)
    scope = PastIncidentScope("", environment, NAMESPACE, (service,), now, now)
    index = PostgreSQLVectorKnowledgeIndex(_connect, OllamaEmbeddingProvider())
    repository = PostgreSQLIncidentMemoryRepository(_connect, vector_index=index)
    mode = "keyword"
    neighbours = ()
    try:
        neighbours = repository.semantic_neighbours(
            f"Checkout symptoms: {', '.join(terms)}.", scope=scope, limit=40,
        )
        if neighbours:
            mode = "local-ollama-pgvector"
    except KnowledgeRepositoryError:
        # Retry through the actual keyword repository. Database failures still
        # surface if the keyword query cannot run.
        pass
    documents = repository.find_documents(scope, query_terms=terms, include_ids=neighbours, limit=50)
    matching = [
        document for document in documents
        if scope.admits(document.metadata)
        and document.metadata["title"].startswith(CHECKOUT_PREFIX)
        and all(term in document.metadata["title"] for term in terms)
    ]
    semantic_rank = {reference_id: rank for rank, reference_id in enumerate(neighbours)}
    matching.sort(key=lambda document: semantic_rank.get(
        document.metadata["reference_document_id"], len(neighbours),
    ))
    return [
        {
            **document.metadata["past_incident"],
            "reference_document_id": document.metadata["reference_document_id"],
            "title": document.metadata["title"],
            "content": document.content,
            "search_mode": mode,
            "is_evidence": False,
        }
        for document in matching[:RESULT_LIMIT]
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "cleanup"))
    if parser.parse_args().command == "cleanup":
        cleanup()
        print("Live lab Incident Memory removed.")
    else:
        count, mode = prepare()
        print(f"Live lab Incident Memory ready: {count} records; search={mode}.")


if __name__ == "__main__":
    main()
