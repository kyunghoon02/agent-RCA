"""Bounded ingestion and valid-time API discovery, separate from RCA evidence."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import UUID

from .postgresql import ConnectionFactory, _connection

MAX_ITEMS = 1000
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
    return DiscoveryBatch(scope, batch_id, observed_at, "observed", {
        "apis": [[*key, count] for key, count in sorted(apis.items())],
        "edges": [[*key, *counts] for key, counts in sorted(edges.items())],
    })


class DiscoveryRepository:
    def __init__(self, connect: ConnectionFactory):
        self._connect = connect

    def ingest(self, batch: DiscoveryBatch) -> bool:
        """Insert one event atomically. Return False for an identical retry."""
        key = (*batch.scope.values, batch.batch_id)
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO discovery_batches (
                       environment, cluster_id, namespace, batch_id, observed_at, kind, body
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT DO NOTHING RETURNING batch_id""",
                (*key, batch.observed_at, batch.kind, json.dumps(batch.body)),
            )
            if cursor.fetchone() is not None:
                return True
            cursor.execute(
                """SELECT observed_at, kind, body FROM discovery_batches
                   WHERE (environment, cluster_id, namespace, batch_id) = (%s,%s,%s,%s)""",
                key,
            )
            if cursor.fetchone() != (batch.observed_at, batch.kind, batch.body):
                raise BatchConflict("batch ID already used for different content")
            return False

    def graph(self, scope: DiscoveryScope, as_of: datetime) -> dict:
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            return _graph(self._events(cursor, scope, as_of), as_of)

    def diff(self, scope: DiscoveryScope, start: datetime, end: datetime) -> dict:
        if start > end:
            raise ValueError("diff start must precede end")
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            events = self._events(cursor, scope, end)
        return graph_diff(_graph(events, start), _graph(events, end))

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


def _graph(events: list, as_of: datetime) -> dict:
    apis, edges, declarations, authoritative_routes = {}, {}, {}, {}
    for at, kind, body in events:
        if at > as_of:
            break
        if kind == "observed":
            for service, operation, count in body["apis"]:
                item = _identity_record(apis, (service, operation), API_FIELDS)
                _observe(item, at, count)
            for *key, count, traces in body["edges"]:
                item = _identity_record(edges, tuple(key), EDGE_FIELDS)
                _observe(item, at, count)
                item["trace_count"] = item.get("trace_count", 0) + traces
            continue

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
