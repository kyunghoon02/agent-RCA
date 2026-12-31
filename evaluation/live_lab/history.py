"""Local checkout Incident Memory. Run with PYTHONPATH=src and python -m
evaluation.live_lab.history prepare or cleanup from the repository root.
"""

from __future__ import annotations

import argparse
import math
import random
import subprocess
import time
from dataclasses import dataclass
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

from .probes import DEPENDENCIES, OPERATIONS, SERVICES as PROBE_SERVICES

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


@dataclass(frozen=True)
class ReviewedCase:
    title: str
    cause: str
    action: str
    signals: frozenset[str]
    suggested_tools: tuple[str, ...]


REVIEWED_CASES = (
    ReviewedCase(
        "Checkout: SQLSTATE 55P03 during a database lock wait",
        "An administrative update held a row lock while checkout reserved stock.",
        "Split the administrative update into short transactions.",
        frozenset({"sqlstate 55p03", "database lock wait"}),
        ("locks", "logs", "traces"),
    ),
    ReviewedCase(
        "Checkout: SQLSTATE 57014 during database queries",
        "A reconciliation query exhausted the statement budget after a stale query plan.",
        "Refreshed table statistics and separated reconciliation from checkout.",
        frozenset({"sqlstate 57014", "db timeout"}),
        ("logs", "traces", "locks"),
    ),
    ReviewedCase(
        "Checkout: SQLSTATE 40P01 when updating stock",
        "Two stock writers acquired rows in opposite order.",
        "Changed both writers to acquire rows in a consistent order.",
        frozenset({"sqlstate 40p01"}),
        ("logs", "locks"),
    ),
    ReviewedCase(
        "Checkout: SQLSTATE 53300 at the database pool",
        "A batch worker exhausted the database connection budget.",
        "Reserved connections for checkout and limited the batch pool.",
        frozenset({"sqlstate 53300"}),
        ("logs", "metrics"),
    ),
    ReviewedCase(
        "Checkout: profile timeout and profile trace latency",
        "A preference lookup waited for a saturated profile worker pool.",
        "Limited concurrent preference refreshes and isolated checkout workers.",
        frozenset({"profile timeout", "profile trace latency"}),
        ("traces", "metrics", "logs"),
    ),
    ReviewedCase(
        "Checkout: profile upstream 503 with profile relative error increase",
        "A bad readiness configuration left too few profile workers serving.",
        "Restored the previous readiness configuration.",
        frozenset({"profile upstream 503", "profile relative error increase"}),
        ("metrics", "logs", "pods"),
    ),
    ReviewedCase(
        "Checkout: orders timeout and orders trace latency",
        "A fulfillment estimate exhausted the orders worker queue.",
        "Moved estimate refreshes out of the request path.",
        frozenset({"orders timeout", "orders trace latency"}),
        ("traces", "metrics", "logs"),
    ),
    ReviewedCase(
        "Checkout: orders upstream 503 with orders relative error increase",
        "Orders returned 503 when a new worker limit rejected concurrent work.",
        "Reverted the worker limit after reviewing request concurrency.",
        frozenset({"orders upstream 503", "orders relative error increase"}),
        ("metrics", "logs", "pods"),
    ),
    ReviewedCase(
        "Checkout: cache timeout and cache trace latency",
        "Simultaneous cache expiry made checkout wait on cache refreshes.",
        "Staggered expiry and bounded refresh concurrency.",
        frozenset({"cache timeout", "cache trace latency"}),
        ("traces", "logs", "metrics"),
    ),
)
CASES_BY_TITLE = {case.title: case for case in REVIEWED_CASES}
REVIEWED_SIGNALS = frozenset().union(*(case.signals for case in REVIEWED_CASES))


def _connect():
    return psycopg.connect(
        host="127.0.0.1", hostaddr="127.0.0.1", port=18133, dbname=DATABASE,
        user=DATABASE, password=DATABASE, connect_timeout=3,
        options="-c statement_timeout=5000",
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
        rows.extend((case.title, case.cause, case.action, "approved") for case in REVIEWED_CASES)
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
    # Only cases with reviewed retrieval signals need embeddings.
    checkout = [
        document for page in repository.approved_documents() for document in page
        if document.metadata["title"] in CASES_BY_TITLE
    ]
    try:
        index.sync_documents(checkout)
    except KnowledgeRepositoryError:
        return count, "keyword (local embedding unavailable)"
    return count, "local-ollama-pgvector"


def _has_active_sli(alert: dict) -> bool:
    metrics = [alert.get(key) for key in ("error_rate", "latency_ms", "request_rate")]
    if any(
        type(value) not in (float, int) or not 0 <= value < math.inf
        for value in metrics
    ):
        return False
    error_rate, latency_ms, request_rate = metrics
    return error_rate <= 1 and request_rate > 0 and (
        error_rate >= 0.05 or latency_ms >= 500 or request_rate < 1
    )


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value, limit):
    return value[:limit] if isinstance(value, list) else ()


def _number(value, maximum=math.inf):
    if type(value) in (int, float) and 0 <= value <= maximum and value < math.inf:
        return value
    return 0


def _failure_signals(failure, service):
    dependency = failure.get("dependency")
    if dependency not in DEPENDENCIES:
        dependency = service if service in DEPENDENCIES else None
    error = failure.get("error")
    sqlstate = failure.get("sqlstate")
    if isinstance(sqlstate, str) and len(sqlstate) == 5:
        yield f"sqlstate {sqlstate.lower()}"
    if dependency is None:
        return
    if error in ("timeout", "TimeoutError"):
        yield f"{dependency} timeout"
    status = failure.get("upstream_status")
    if type(status) is int and 500 <= status <= 599:
        yield f"{dependency} upstream {status}"


def _observed_signals(observations, environment, service):
    allowed_services = PROBE_SERVICES[environment]
    payload = _mapping(observations)
    logs = _mapping(_mapping(payload.get("logs")).get("services"))
    traces = _mapping(_mapping(payload.get("traces")).get("services"))
    metrics = _mapping(_mapping(payload.get("metrics")).get("services"))
    signals = set()
    ingress = _mapping(metrics.get(service))
    ingress_error = _number(ingress.get("error_rate"), 1)
    for name in allowed_services:
        errors = _mapping(logs.get(name)).get("errors")
        for entry in _items(errors, 200):
            entry = _mapping(entry)
            if entry.get("operation") is not None and entry["operation"] not in OPERATIONS:
                continue
            signals.update(_failure_signals(entry, name))
            for failure in _items(entry.get("failures"), len(DEPENDENCIES)):
                signals.update(_failure_signals(_mapping(failure), name))

        operations = _mapping(_mapping(traces.get(name)).get("operations"))
        for operation in OPERATIONS:
            dependency = operation if operation in DEPENDENCIES else name
            if dependency not in DEPENDENCIES:
                continue
            spans = _mapping(operations.get(operation))
            duration = _number(spans.get("max_duration_ms"))
            if _number(spans.get("span_count")) and duration >= 500:
                signals.add(f"{dependency} trace latency")

        values = _mapping(metrics.get(name))
        error_rate = _number(values.get("error_rate"), 1)
        if (
            name != service and _number(ingress.get("request_rate")) > 0
            and _number(values.get("request_rate")) > 0
            and type(ingress.get("error_rate")) in (int, float)
            and 0 <= ingress["error_rate"] <= 1
            and error_rate >= max(0.10, ingress_error * 2)
            and error_rate - ingress_error >= 0.10
        ):
            signals.add(f"{name} relative error increase")

    waits = map(_mapping, _items(_mapping(payload.get("locks")).get("waits"), 20))
    if any(
        wait.get("wait_event_type") == "Lock" and _number(wait.get("wait_seconds")) > 0
        for wait in waits
    ):
        signals.add("database lock wait")
    return tuple(sorted(signals & REVIEWED_SIGNALS))


def _lookup_terms(alert: dict, environment: str, observations) -> tuple[str, ...]:
    service = alert.get("service")
    if environment not in ENVIRONMENTS or service not in SERVICES or alert.get("operation") != "checkout":
        return ()
    if not _has_active_sli(alert):
        return ()
    return _observed_signals(observations, environment, service)


def lookup_ready(alert: dict, environment: str, *, observations=None) -> bool:
    """Check whether observed signals can match a reviewed analogue without retrieval."""
    return bool(_lookup_terms(alert, environment, observations))


def lookup(alert: dict, environment: str, *, observations=None) -> list[dict]:
    """Look up reviewed analogues using only structured signals already observed."""
    terms = _lookup_terms(alert, environment, observations)
    if not terms:
        return []
    now = datetime.now(timezone.utc)
    scope = PastIncidentScope("", environment, NAMESPACE, (alert["service"],), now, now)
    index = PostgreSQLVectorKnowledgeIndex(_connect, OllamaEmbeddingProvider(timeout_seconds=3))
    repository = PostgreSQLIncidentMemoryRepository(_connect, vector_index=index)
    neighbours = ()
    try:
        neighbours = repository.semantic_neighbours(
            f"Checkout observations: {', '.join(terms)}.", scope=scope, limit=20,
        )
    except KnowledgeRepositoryError:
        # Retry through the actual keyword repository. Database failures still
        # surface if the keyword query cannot run.
        pass
    documents = repository.find_documents(scope, query_terms=terms, include_ids=neighbours, limit=40)
    semantic_rank = {reference_id: rank for rank, reference_id in enumerate(neighbours)}
    matching = []
    for document in documents:
        case = CASES_BY_TITLE.get(document.metadata["title"])
        if case is None or document.metadata.get("review_status") != "approved":
            continue
        if not scope.admits(document.metadata):
            continue
        matches = tuple(term for term in terms if term in case.signals)
        if not matches:
            continue
        reference_id = document.metadata["reference_document_id"]
        rank = semantic_rank.get(reference_id, len(neighbours))
        matching.append((-len(matches), rank, {
            **document.metadata["past_incident"],
            "reference_document_id": reference_id,
            "title": case.title,
            "content": document.content,
            "search_mode": "local-ollama-pgvector" if reference_id in semantic_rank else "keyword",
            "suggested_tools": [
                tool for tool in case.suggested_tools if tool != "pods" or environment == "k8s"
            ],
            "match_reason": f"Observed signals also documented in this case: {', '.join(matches)}.",
            "is_evidence": False,
        }))
    matching.sort(key=lambda hit: hit[:2])
    return [result for _, _, result in matching[:RESULT_LIMIT]]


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
