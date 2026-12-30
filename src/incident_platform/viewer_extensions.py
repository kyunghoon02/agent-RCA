"""Read-only PostgreSQL queries for Viewer memory, discovery and recovery."""

from __future__ import annotations

from datetime import datetime, timezone

from .discovery import DiscoveryRepository, DiscoveryScope
from .errors import ContractViolation
from .postgresql import ConnectionFactory, _connection
from .postgresql_recovery import PostgreSQLRecoveryRepository


class ViewerExtensions:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect
        self._discovery = DiscoveryRepository(connect)
        self._recovery = PostgreSQLRecoveryRepository(connect)

    def search_memory(
        self, cluster_id: str, namespace: str, service: str, query: str, limit: int
    ) -> dict:
        # Literal substring matching keeps wildcard syntax out of the query and
        # works with operator text in languages without a PostgreSQL dictionary.
        terms = list(dict.fromkeys(query.lower().split()))
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT memory.document, memory.reference_document_id, memory.revision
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
                  AND ranking.score > 0
                ORDER BY ranking.score DESC, memory.occurred_at DESC, memory.incident_id
                LIMIT %s
                """,
                (terms, cluster_id, namespace, service, limit),
            )
            return {
                "matches": [
                    {**document, "reference_document_id": reference_id, "revision": revision}
                    for document, reference_id, revision in cursor.fetchall()
                ]
            }

    def discovery_graph(
        self, scope: DiscoveryScope, as_of: datetime, service: str | None
    ) -> dict:
        graph = self._discovery.graph(scope, as_of)
        apis, edges = _adjacent(graph["apis"], graph["edges"], service)
        return {**graph, "apis": apis, "edges": edges}

    def discovery_diff(
        self, scope: DiscoveryScope, start: datetime, end: datetime, service: str | None
    ) -> dict:
        diff = self._discovery.diff(scope, start, end)
        if service is not None:
            for category, apis in diff["apis"].items():
                edges = diff["edges"][category]
                diff["apis"][category], diff["edges"][category] = _adjacent(
                    apis, edges, service
                )
        return diff

    def recovery(self, incident_id: str) -> dict:
        try:
            history = self._recovery.history(incident_id)
        except ContractViolation as error:
            # history raises this when its incident existence check fails.
            raise KeyError(incident_id) from error
        latest = next(
            (item for item in reversed(history) if item["retraction"] is None), None
        )
        verdict = latest["verification"]["verdict"] if latest else None
        recovered = {"RECOVERED": True, "NOT_RECOVERED": False}.get(verdict)
        return {
            "incident_id": incident_id,
            "history": history,
            "verdict": verdict,
            "recovered": recovered,
        }


def _adjacent(apis: list, edges: list, service: str | None) -> tuple[list, list]:
    if service is None:
        return apis, edges
    adjacent_edges = [
        edge for edge in edges if service in (edge["source_service"], edge["target_service"])
    ]
    endpoints = {
        (edge[f"{side}_service"], edge[f"{side}_operation"])
        for edge in adjacent_edges for side in ("source", "target")
    }
    return [
        api for api in apis
        if api["service"] == service or (api["service"], api["operation"]) in endpoints
    ], adjacent_edges


def encode_viewer_timestamp(value: object) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    raise TypeError(f"Unexpected Viewer JSON type: {type(value).__name__}")
