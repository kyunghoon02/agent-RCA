"""Bounded ingestion and valid-time API discovery, separate from RCA evidence."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import UUID

from .critical_paths import PRUNED_BODY_SHA256, normalized_body_sha256, parse_critical_paths
from .postgresql import ConnectionFactory, _connection

MAX_ITEMS = 1000
CHECKPOINT_BATCHES = 256
STALE_AFTER = timedelta(hours=1)
SCOPE_FIELDS = ("environment", "cluster_id", "namespace")
API_FIELDS = ("service", "operation")
EDGE_FIELDS = ("source_service", "source_operation", "target_service", "target_operation")
SOURCES = ("openapi", "routes", "protobuf", "compose", "kubernetes")


class BatchConflict(ValueError):
    """A batch ID was reused for different content in the same scope."""


def bounded_text(value: Any, maximum: int) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or not value.strip()
        or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)
    ):
        raise ValueError("invalid text field")
    value.encode("utf-8")
    return value


@dataclass(frozen=True)
class DiscoveryScope:
    environment: str
    cluster_id: str
    namespace: str

    def __post_init__(self) -> None:
        for value in self.values:
            bounded_text(value, 100)

    @property
    def values(self) -> tuple[str, str, str]:
        return (self.environment, self.cluster_id, self.namespace)


def utc_time(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        value,
    ):
        raise ValueError("expected a UTC RFC3339 timestamp (microsecond precision)")
    return datetime.fromisoformat(value)


def _fields(value: Any, fields: tuple[str, ...]) -> None:
    if not isinstance(value, dict) or value.keys() != set(fields):
        raise ValueError("unexpected or missing object fields")


def _items(value: Any) -> list:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise ValueError("expected an array of at most 1000 items")
    return value


def _identity(row: dict, fields: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        bounded_text(row[key], 100 if key.endswith("service") else 160)
        for key in fields
    )


def _count(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("count must be a positive 64-bit integer")
    return value


@dataclass(frozen=True)
class DiscoveryBatch:
    scope: DiscoveryScope
    batch_id: UUID
    observed_at: datetime
    kind: str
    body: dict


def parse_batch(value: Any, *, declared: bool = False) -> DiscoveryBatch:
    common = (*SCOPE_FIELDS, "batch_id", "observed_at")
    fields = (
        ("service", "version", "source", "complete", "operations")
        if declared
        else ("apis", "edges")
    )
    if not declared and isinstance(value, dict) and "critical_paths" in value:
        fields = (*fields, "critical_paths")
    _fields(value, (*common, *fields))
    scope = DiscoveryScope(*(value[field] for field in SCOPE_FIELDS))
    batch_id = UUID(bounded_text(value["batch_id"], 36))
    observed_at = utc_time(value["observed_at"])
    if declared:
        source = value["source"]
        complete = value["complete"]
        if source not in SOURCES or type(complete) is not bool:
            raise ValueError("invalid declaration source or completeness")
        if complete and source != "routes":
            raise ValueError("only aggregate routes declarations can be complete")
        operations = [
            bounded_text(operation, 160) for operation in _items(value["operations"])
        ]
        if len(operations) != len(set(operations)):
            raise ValueError("duplicate declared operation")
        return DiscoveryBatch(scope, batch_id, observed_at, "declared", {
            "service": bounded_text(value["service"], 100),
            "version": bounded_text(value["version"], 160),
            "source": source,
            "complete": complete,
            "operations": sorted(operations),
        })

    apis = {}
    for api in _items(value["apis"]):
        _fields(api, (*API_FIELDS, "count"))
        identity = _identity(api, API_FIELDS)
        if identity in apis:
            raise ValueError("duplicate API")
        apis[identity] = _count(api["count"])

    edges = {}
    for edge in _items(value["edges"]):
        _fields(edge, (*EDGE_FIELDS, "count", "trace_count"))
        identity = _identity(edge, EDGE_FIELDS)
        if identity in edges or identity[:2] not in apis or identity[2:] not in apis:
            raise ValueError("duplicate edge or missing API endpoint")
        count, traces = _count(edge["count"]), _count(edge["trace_count"])
        if traces > count:
            raise ValueError("trace_count exceeds count")
        edges[identity] = (count, traces)
    body = {
        "apis": [[*key, count] for key, count in sorted(apis.items())],
        "edges": [[*key, *counts] for key, counts in sorted(edges.items())],
    }
    if "critical_paths" in value:
        paths = parse_critical_paths(value["critical_paths"], apis.keys())
        if paths:
            body["critical_paths"] = paths
    return DiscoveryBatch(scope, batch_id, observed_at, "observed", body)


class DiscoveryRepository:
    def __init__(self, connect: ConnectionFactory):
        self._connect = connect

    def ingest(self, batch: DiscoveryBatch) -> bool:
        """Insert one event atomically. Return False for an identical retry."""
        if PRUNED_BODY_SHA256 in batch.body:
            raise ValueError("reserved discovery batch body field")
        key = (*batch.scope.values, batch.batch_id)
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            self._lock_scope(cursor, batch.scope)
            cursor.execute(
                """INSERT INTO discovery_batches (
                       environment, cluster_id, namespace, batch_id, observed_at, kind, body
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT DO NOTHING RETURNING batch_id""",
                (*key, batch.observed_at, batch.kind, json.dumps(batch.body)),
            )
            if cursor.fetchone() is not None:
                self._checkpoint(cursor, batch.scope, batch)
                return True
            cursor.execute(
                """SELECT observed_at, kind, body FROM discovery_batches
                   WHERE (environment, cluster_id, namespace, batch_id) = (%s,%s,%s,%s)""",
                key,
            )
            observed_at, kind, body = cursor.fetchone()
            if PRUNED_BODY_SHA256 in body:
                body_matches = body[PRUNED_BODY_SHA256] == normalized_body_sha256(batch.body)
            else:
                body_matches = body == batch.body
            if (observed_at, kind) != (batch.observed_at, batch.kind) or not body_matches:
                raise BatchConflict("batch ID already used for different content")
            return False

    def backfill_checkpoints(self, scope: DiscoveryScope) -> None:
        """Build checkpoints for a scope already populated before the migration."""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            self._lock_scope(cursor, scope)
            self._checkpoint(cursor, scope)

    @staticmethod
    def _lock_scope(cursor, scope: DiscoveryScope) -> None:
        # Hold the lock until both the raw event and checkpoints commit.
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (json.dumps(("discovery", *scope.values)),),
        )

    @staticmethod
    def _checkpoint(cursor, discovery_scope: DiscoveryScope, batch: DiscoveryBatch | None = None) -> None:
        scope = discovery_scope.values
        if batch is not None:
            cursor.execute(
                """DELETE FROM discovery_checkpoints
                   WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                     AND (observed_at, kind, batch_id) >= (%s,%s,%s)""",
                (*scope, batch.observed_at, batch.kind, batch.batch_id),
            )
        cursor.execute(
            """SELECT observed_at, kind, batch_id FROM discovery_checkpoints
               WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
               ORDER BY observed_at DESC, kind DESC, batch_id DESC LIMIT 1""",
            scope,
        )
        boundary = cursor.fetchone() or ()
        state = None
        while True:
            after = "AND (observed_at, kind, batch_id) > (%s,%s,%s)" if boundary else ""
            cursor.execute(
                f"""SELECT observed_at, kind, batch_id FROM discovery_batches
                    WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                    {after}
                    ORDER BY observed_at, kind, batch_id
                    OFFSET %s LIMIT 1""",
                (*scope, *boundary, CHECKPOINT_BATCHES - 1),
            )
            next_boundary = cursor.fetchone()
            if next_boundary is None:
                return
            if state is None:
                if boundary:
                    cursor.execute(
                        """SELECT state FROM discovery_checkpoints
                           WHERE (environment, cluster_id, namespace, observed_at, kind, batch_id)
                                 = (%s,%s,%s,%s,%s,%s)""",
                        (*scope, *boundary),
                    )
                    state = _decode_state(cursor.fetchone()[0], boundary[0])
                else:
                    state = _GraphState()
            cursor.execute(
                f"""SELECT observed_at, kind, body FROM discovery_batches
                    WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                    {after} AND (observed_at, kind, batch_id) <= (%s,%s,%s)
                    ORDER BY observed_at, kind, batch_id""",
                (*scope, *boundary, *next_boundary),
            )
            for event in cursor.fetchall():
                state.apply(*event)
            cursor.execute(
                """INSERT INTO discovery_checkpoints (
                       environment, cluster_id, namespace, observed_at, kind, batch_id, state
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (*scope, *next_boundary, state.encode()),
            )
            boundary = next_boundary

    def graph(self, scope: DiscoveryScope, as_of: datetime) -> dict:
        return self._graphs(scope, (as_of,))[0]

    def diff(self, scope: DiscoveryScope, start: datetime, end: datetime) -> dict:
        if start > end:
            raise ValueError("diff start must precede end")
        return graph_diff(*self._graphs(scope, (start, end)))

    def _graphs(self, scope: DiscoveryScope, times: tuple[datetime, ...]) -> list[dict]:
        # One statement gives both endpoints and their checkpoint/tail pairs the same snapshot.
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT endpoint, replay.observed_at, replay.kind, replay.body, replay.is_checkpoint
                   FROM unnest(%s::timestamptz[]) WITH ORDINALITY AS requested(as_of, endpoint)
                   LEFT JOIN LATERAL (
                       SELECT observed_at, kind, batch_id, state FROM discovery_checkpoints
                       WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                         AND observed_at <= requested.as_of
                       ORDER BY observed_at DESC, kind DESC, batch_id DESC LIMIT 1
                   ) AS checkpoint ON true
                   CROSS JOIN LATERAL (
                       SELECT checkpoint.observed_at, checkpoint.kind, checkpoint.batch_id,
                              checkpoint.state AS body, true AS is_checkpoint
                       WHERE checkpoint.batch_id IS NOT NULL
                       UNION ALL
                       SELECT observed_at, kind, batch_id, body, false FROM discovery_batches
                       WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                         AND observed_at <= requested.as_of
                         AND (observed_at, kind, batch_id) >
                             (COALESCE(checkpoint.observed_at, '-infinity'),
                              COALESCE(checkpoint.kind, ''),
                              COALESCE(checkpoint.batch_id, '00000000-0000-0000-0000-000000000000'))
                   ) AS replay
                   ORDER BY endpoint, replay.observed_at, replay.kind, replay.batch_id""",
                (list(times), *scope.values, *scope.values),
            )
            states = [_GraphState() for _ in times]
            for endpoint, at, kind, body, is_checkpoint in cursor.fetchall():
                if is_checkpoint:
                    states[endpoint - 1] = _decode_state(body, at)
                else:
                    states[endpoint - 1].apply(at, kind, body)
        return [state.graph(at) for state, at in zip(states, times)]

    @staticmethod
    def _events(cursor, scope: DiscoveryScope, end: datetime, start=None) -> list:
        cursor.execute(
            """SELECT observed_at, kind, body FROM discovery_batches
               WHERE (environment, cluster_id, namespace) = (%s,%s,%s)
                 AND observed_at <= %s AND observed_at >= COALESCE(%s::timestamptz, '-infinity')
               ORDER BY observed_at, kind, batch_id""",
            (*scope.values, end, start),
        )
        return cursor.fetchall()

    def incident_selection(
        self, incident_id: str, scope: DiscoveryScope, profile_id: str,
        start: datetime, end: datetime | None,
        select_edges: Callable[[list[dict]], list],
    ) -> list:
        """Freeze candidates across work retries and both KRCA stages."""
        key = (incident_id, *scope.values, profile_id)
        query = """SELECT dependencies FROM discovery_incident_selections
                   WHERE (incident_id, environment, cluster_id, namespace, profile_id)
                     = (%s,%s,%s,%s,%s)"""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(query, key)
            existing = cursor.fetchone()
            if existing is not None:
                return existing[0]
            if end is None or end < start:
                return []
            graph = _graph(self._events(cursor, scope, end, start), end)
            selection = select_edges(graph["edges"])
            cursor.execute(
                """INSERT INTO discovery_incident_selections (
                       incident_id, environment, cluster_id, namespace, profile_id, dependencies
                   ) VALUES (%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT DO NOTHING""",
                (*key, json.dumps(selection)),
            )
            cursor.execute(query, key)
            return cursor.fetchone()[0]


def _transition(item: dict, status: str, at: datetime) -> None:
    if item["state"] == status and item["history"]:
        return
    if item["history"]:
        if item["history"][-1]["since"] == at:
            item["history"].pop()
        else:
            item["history"][-1]["until"] = at
    item["state"] = status
    item["history"].append({"state": status, "since": at, "until": None})


def _identity_record(table: dict, key: tuple, fields: tuple) -> dict:
    return table.setdefault(key, {
        **dict(zip(fields, key)),
        "state": "UNOBSERVED", "history": [], "count": 0,
        "first_observed_at": None, "last_observed_at": None, "observations": 0,
    })


def _expire(item: dict, at: datetime) -> None:
    last = item["last_observed_at"]
    if item["state"] in {"FIRST_SEEN", "ACTIVE"} and last is not None:
        if at - last >= STALE_AFTER:
            _transition(item, "STALE", last + STALE_AFTER)


def _observe(item: dict, at: datetime, count: int) -> None:
    _expire(item, at)
    if item["state"] in {"UNOBSERVED", "RETIRED"}:
        _transition(item, "FIRST_SEEN", at)
    elif item["state"] in {"FIRST_SEEN", "STALE"}:
        _transition(item, "ACTIVE", at)
    if item["first_observed_at"] is None:
        item["first_observed_at"] = at
    item["last_observed_at"] = at
    item["observations"] += 1
    item["count"] += count


class _GraphState:
    """Unfinalized reducer state at a precise position in the event ordering."""

    def __init__(self) -> None:
        self.apis = {}
        self.edges = {}
        self.declarations = {}
        self.authoritative_routes = {}

    def apply(self, at: datetime, kind: str, body: dict) -> None:
        apis, edges = self.apis, self.edges
        declarations, authoritative_routes = self.declarations, self.authoritative_routes
        if kind == "observed":
            for service, operation, count in body["apis"]:
                item = _identity_record(apis, (service, operation), API_FIELDS)
                _observe(item, at, count)
            for *key, count, traces in body["edges"]:
                item = _identity_record(edges, tuple(key), EDGE_FIELDS)
                _observe(item, at, count)
                item["trace_count"] = item.get("trace_count", 0) + traces
            return

        service, source, version = (body[name] for name in ("service", "source", "version"))
        operations = set(body["operations"])
        service_declarations = declarations.setdefault(service, {})
        if body["complete"]:
            # Complete routes are the producer's aggregate across active versions.
            authoritative_routes[service] = operations
            for key in tuple(service_declarations):
                if key[0] == "routes":
                    del service_declarations[key]
            for (name, operation), item in apis.items():
                if name == service and operation not in operations:
                    _expire(item, at)
                    _transition(item, "RETIRED", at)
            for key, item in edges.items():
                if ((key[0] == service and key[1] not in operations)
                        or (key[2] == service and key[3] not in operations)):
                    _expire(item, at)
                    _transition(item, "RETIRED", at)
        service_declarations[source, version] = operations
        for operation in operations:
            item = _identity_record(apis, (service, operation), API_FIELDS)
            if (item["state"] == "RETIRED" and body["complete"]) or not item["history"]:
                _transition(item, "UNOBSERVED", at)

    def encode(self) -> str:
        return json.dumps([
            list(self.apis.values()),
            list(self.edges.values()),
            [
                (service, source, version, sorted(operations))
                for service, values in self.declarations.items()
                for (source, version), operations in values.items()
            ],
            {service: sorted(operations) for service, operations in self.authoritative_routes.items()},
        ], default=datetime.isoformat)

    def graph(self, as_of: datetime) -> dict:
        apis, edges = self.apis, self.edges
        declarations, authoritative_routes = self.declarations, self.authoritative_routes
        for (service, operation), item in apis.items():
            _expire(item, as_of)
            item["registered_in"] = [
                {"source": source, "version": version}
                for (source, version), operations in sorted(declarations.get(service, {}).items())
                if operation in operations
            ]
            routes = authoritative_routes.get(service)
            item["unregistered"] = (
                not item["registered_in"] if routes is None else operation not in routes
            )
            item["unobserved"] = item["state"] == "UNOBSERVED"
        for item in edges.values():
            _expire(item, as_of)
        return {
            "as_of": as_of, "apis": [apis[key] for key in sorted(apis)],
            "edges": [edges[key] for key in sorted(edges)],
        }


def _decode_state(content: list, at: datetime) -> _GraphState:
    def timestamp(value):
        return datetime.fromisoformat(value).astimezone(at.tzinfo) if value is not None else None

    state = _GraphState()
    apis, edges, declarations, routes = content
    for items, table, fields in ((apis, state.apis, API_FIELDS), (edges, state.edges, EDGE_FIELDS)):
        for item in items:
            item["first_observed_at"] = timestamp(item["first_observed_at"])
            item["last_observed_at"] = timestamp(item["last_observed_at"])
            for transition in item["history"]:
                transition["since"] = timestamp(transition["since"])
                transition["until"] = timestamp(transition["until"])
            table[tuple(item[field] for field in fields)] = item
    for service, source, version, operations in declarations:
        state.declarations.setdefault(service, {})[source, version] = set(operations)
    state.authoritative_routes = {service: set(operations) for service, operations in routes.items()}
    return state


def _graph(events: list, as_of: datetime) -> dict:
    state = _GraphState()
    for at, kind, body in events:
        if at > as_of:
            break
        state.apply(at, kind, body)
    return state.graph(as_of)


def graph_diff(before: dict, after: dict) -> dict:
    result = {"from": before["as_of"], "to": after["as_of"]}
    for collection, fields in (("apis", API_FIELDS), ("edges", EDGE_FIELDS)):
        old = {tuple(item[field] for field in fields): item for item in before[collection]}
        changes = {"new": [], "removed": [], "changed": [], "unregistered": [], "unobserved": []}
        for item in after[collection]:
            key = tuple(item[field] for field in fields)
            prior = old.get(key)
            if item["state"] == "RETIRED":
                if prior is None or prior["state"] != "RETIRED":
                    changes["removed"].append(item)
                continue
            if prior is None or prior["state"] == "RETIRED":
                changes["new"].append(item)
            elif prior != item:
                changes["changed"].append(item)
            for status in ("unregistered", "unobserved"):
                if item.get(status):
                    changes[status].append(item)
        result[collection] = changes
    return result
