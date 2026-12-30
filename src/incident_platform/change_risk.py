"""Read-only preflight using scoped Discovery observations and reviewed incidents."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from .discovery import (
    EDGE_FIELDS,
    SCOPE_FIELDS,
    STALE_AFTER,
    DiscoveryRepository,
    DiscoveryScope,
    bounded_text,
)
from .incident_memory import _SCOPE_SQL, _scope_parameters
from .knowledge import PastIncidentScope
from .postgresql import ConnectionFactory, _connection

MAX_GRAPH_BATCHES = 256
MAX_NEIGHBORS_PER_DIRECTION = 24
MAX_INCIDENT_CANDIDATES = 128
MAX_CASES = 5
INCIDENT_LOOKBACK = timedelta(days=365)
FRESH_STATES = {"FIRST_SEEN", "ACTIVE"}
TOKEN = re.compile(r"[^\W_]{3,}", re.UNICODE)
STOP_WORDS = frozenset("and are for from has into the this was were with after before change".split())


@dataclass(frozen=True)
class PlannedChange:
    scope: DiscoveryScope
    service: str
    operation: str | None
    summary: str

    @classmethod
    def parse(cls, value: object) -> PlannedChange:
        if not isinstance(value, dict) or value.keys() != {"scope", "service", "operation", "summary"}:
            raise ValueError("expected scope, service, operation and summary")
        scope = value["scope"]
        if not isinstance(scope, dict) or scope.keys() != set(SCOPE_FIELDS):
            raise ValueError("expected environment, cluster_id and namespace in scope")
        operation = value["operation"]
        return cls(
            DiscoveryScope(*(scope[key] for key in SCOPE_FIELDS)),
            bounded_text(value["service"], 100),
            bounded_text(operation, 160) if operation is not None else None,
            bounded_text(value["summary"], 2000),
        )


class _GraphBudgetExceeded(Exception):
    pass


class _BoundedDiscoveryRepository(DiscoveryRepository):
    @staticmethod
    def _events(cursor, scope, end, start=None):
        # Only edges observed within Discovery's freshness window can be
        # eligible. Retirements after those observations are in this window.
        start = max(start or end - STALE_AFTER, end - STALE_AFTER)
        cursor.execute(
            """SELECT observed_at, kind, body FROM discovery_batches
               WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                 AND observed_at <= %s
                 AND observed_at >= %s
               ORDER BY observed_at, kind, batch_id
               LIMIT %s""",
            (*scope.values, end, start, MAX_GRAPH_BATCHES + 1),
        )
        events = cursor.fetchall()
        if len(events) > MAX_GRAPH_BATCHES:
            raise _GraphBudgetExceeded
        return events


class _ReadSnapshot:
    """Let DiscoveryRepository borrow a transaction without closing it."""

    def __init__(self, connection):
        self._connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def cursor(self):
        return self._connection.cursor()


def _walk(edges, change, depth, *, upstream):
    first, second = (2, 0) if upstream else (0, 2)
    adjacency = defaultdict(list)
    for edge in edges:
        key = tuple(edge[field] for field in EDGE_FIELDS)
        adjacency[key[first:first + 2]].append((key[second:second + 2], edge))

    roots = sorted(
        vertex for vertex in adjacency
        if vertex[0] == change.service and change.operation in (None, vertex[1])
    )
    seen = set(roots)
    queue = deque((root, []) for root in roots)
    neighbors = []
    while queue:
        vertex, path = queue.popleft()
        for neighbor, edge in adjacency[vertex]:
            if neighbor in seen:
                continue
            if len(path) == depth or len(neighbors) == MAX_NEIGHBORS_PER_DIRECTION:
                return neighbors, True
            seen.add(neighbor)
            next_path = [*path, {
                **{field: edge[field] for field in EDGE_FIELDS},
                "last_seen": edge["last_observed_at"].isoformat(),
            }]
            neighbors.append({
                "service": neighbor[0], "operation": neighbor[1],
                "distance": len(next_path), "path_from_change": next_path,
            })
            queue.append((neighbor, next_path))
    return neighbors, False


def _terms(value: str) -> set[str]:
    return set(TOKEN.findall(value.casefold())) - STOP_WORDS


def _incident_cases(cursor, change, services, as_of):
    scope = PastIncidentScope(
        cluster_id=change.scope.cluster_id, namespace=change.scope.namespace,
        services=tuple(sorted(services)), incident_id="",
        triggered_at=as_of, frozen_at=as_of,
    )
    cursor.execute(
        f"""SELECT memory.incident_id, memory.reference_document_id, memory.revision,
                   memory.service, memory.occurred_at, memory.title,
                   memory.document ->> 'confirmed_cause', memory.content
            FROM incident_memories AS memory
            JOIN incident_memory_revisions AS revision
              ON (revision.incident_id, revision.revision) = (memory.incident_id, memory.revision)
            WHERE {_SCOPE_SQL} AND memory.occurred_at >= %s
              AND revision.changed_at <= %s AND revision.action <> 'RETRACTED'
            ORDER BY memory.occurred_at DESC, memory.incident_id
            LIMIT %s""",
        (*_scope_parameters(scope), as_of - INCIDENT_LOOKBACK, as_of,
         MAX_INCIDENT_CANDIDATES + 1),
    )
    rows = cursor.fetchall()
    query_terms = _terms(change.summary)
    operation_terms = _terms(change.operation or "")
    matches = []
    candidates = rows[:MAX_INCIDENT_CANDIDATES]
    for incident_id, reference_id, revision, service, occurred, title, cause, content in candidates:
        terms = _terms(content)
        shared = query_terms & terms
        if not shared:
            continue
        matches.append((len(shared), service == change.service, bool(operation_terms & terms), {
            "incident_id": incident_id, "reference_document_id": reference_id,
            "revision": revision, "service": service, "occurred_at": occurred.isoformat(),
            "title": title, "historical_confirmed_cause": cause,
            "shared_summary_terms": sorted(shared),
        }))
    matches.sort(key=lambda match: match[:3], reverse=True)
    return (
        [match[3] for match in matches[:MAX_CASES]],
        len(candidates),
        len(rows) > MAX_INCIDENT_CANDIDATES,
    )


def assess_change(
    connect: ConnectionFactory, change: PlannedChange, as_of: datetime, *, depth: int = 2,
) -> dict:
    if not 1 <= depth <= 4:
        raise ValueError("depth must be between 1 and 4")
    if as_of.utcoffset() != timedelta(0):
        raise ValueError("as_of must be a UTC timestamp")
    if as_of < datetime.min.replace(tzinfo=timezone.utc) + INCIDENT_LOOKBACK:
        raise ValueError("as_of precedes the supported lookback range")

    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '3000ms'")
        try:
            graph = _BoundedDiscoveryRepository(lambda: _ReadSnapshot(connection)).graph(
                change.scope, as_of,
            )
        except _GraphBudgetExceeded:
            graph = None
        edges = [edge for edge in graph["edges"] if edge["state"] in FRESH_STATES] if graph else []
        upstream, upstream_limited = _walk(edges, change, depth, upstream=True)
        downstream, downstream_limited = _walk(edges, change, depth, upstream=False)
        graph_limited = graph is None or upstream_limited or downstream_limited
        target_observed = bool(graph and any(
            api["state"] in FRESH_STATES and api["service"] == change.service
            and change.operation in (None, api["operation"])
            for api in graph["apis"]
        ))
        services = {change.service, *(item["service"] for item in upstream + downstream)}
        cases, candidates, incidents_limited = _incident_cases(cursor, change, services, as_of)

    gaps = []
    if graph is None:
        gaps.append("graph_batch_limit")
    elif not target_observed:
        gaps.append("target_has_no_fresh_observations")
    if upstream_limited or downstream_limited:
        gaps.append("dependency_traversal_limit")
    if not candidates:
        gaps.append("no_eligible_incident_history")
    if incidents_limited:
        gaps.append("incident_candidate_limit")

    checks = ["Verify the changed operation and monitor its error rate and latency during rollout."]
    if upstream:
        checks.append("Smoke-test the observed callers through the changed operation.")
    if downstream:
        checks.append("Check timeout, retry, and capacity budgets for the observed downstream calls.")
    if cases:
        checks.append("Review the matched cases and verify whether their failure mechanisms apply to this change.")
    if gaps:
        checks.append("Review the reported evidence gaps before relying on this assessment.")

    return {
        "change": asdict(change), "as_of": as_of.isoformat(),
        "assessment": "review_recommended" if cases or upstream or downstream else (
            "insufficient_evidence" if gaps else "no_signal_found"
        ),
        "evidence_gaps": gaps,
        "impact": {
            "target_observed": target_observed, "upstream_callers": upstream,
            "downstream_dependencies": downstream, "limited": graph_limited,
        },
        "incident_scope": {
            "cluster_id": change.scope.cluster_id,
            "namespace": change.scope.namespace,
            "environment_available": False,
        },
        "incident_candidates_examined": candidates,
        "similar_incidents": cases,
        "recommended_checks": checks,
        "limits": {
            "depth": depth, "neighbors_per_direction": MAX_NEIGHBORS_PER_DIRECTION,
            "graph_batches": MAX_GRAPH_BATCHES, "graph_window_seconds": int(STALE_AFTER.total_seconds()),
            "incident_lookback_days": INCIDENT_LOOKBACK.days,
            "incident_candidates": MAX_INCIDENT_CANDIDATES, "cases": MAX_CASES,
        },
    }
