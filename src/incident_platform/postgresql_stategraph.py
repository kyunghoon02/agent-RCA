"""PostgreSQL adapter for the temporal StateGraph ports.

The interval, merge and traversal rules live only in
``InMemoryStateGraphRepository``. This adapter loads the rows an operation can
touch into one, runs the operation there and stores the records that changed, so
a rule cannot behave differently in production than in the reference repository.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from .errors import ContractViolation
from .evidence import EvidenceWindow
from .postgresql import ConnectionFactory, _connection, _json
from .stategraph import (
    EntityIdentity,
    EntityLookup,
    GraphLocalization,
    IncidentHistoryPin,
    InMemoryStateGraphRepository,
    InvestigationScope,
    StateGraphPruneResult,
    StateGraphReconciliationResult,
    StateGraphReconciliationScope,
    StateGraphRetentionPolicy,
    _build_reconciliation_plan,
    _format_time,
    _group_graph_records,
    _parse_time,
)


# One lock for every graph write. The worker and the inventory reconciler write
# rarely, and a load-apply-store cycle must not interleave with another.
_WRITE_LOCK_KEY = 7_203_118_442


class PostgreSQLStateGraphRepository:
    """Transaction-safe PostgreSQL implementation of StateGraph and history Ports."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        retention_policy: Optional[StateGraphRetentionPolicy] = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._retention_policy = retention_policy or StateGraphRetentionPolicy()

    # --- StateGraphRepository -------------------------------------------------------

    def ingest(self, records: Sequence[Mapping[str, Any]]) -> None:
        grouped = _group_graph_records(records)
        with self._writing() as cursor:
            stored = _Slice()
            _load_ingest_targets(cursor, stored, grouped)
            graph = stored.repository()
            graph.ingest(records)
            _store_changes(cursor, stored, graph)

    def find_entities(self, lookup: EntityLookup) -> Tuple[Mapping[str, Any], ...]:
        with self._reading() as cursor:
            found = _Slice()
            found.add_entities(
                _documents(
                    cursor,
                    """
                    SELECT document FROM stategraph_entities
                    WHERE cluster_id = %s AND namespace = %s AND name = %s
                    """,
                    (lookup.cluster_id, lookup.namespace, lookup.name),
                )
            )
            entity_ids = list(found.entities)
            # An Entity whose snapshots all lie outside the window must not match,
            # so its latest snapshot is loaded even when it is outside.
            _load_latest_snapshots(cursor, found, entity_ids)
            _load_window_snapshots(cursor, found, entity_ids, lookup.window)
        return found.repository().find_entities(lookup)

    def find_state_paths(self, scope: InvestigationScope) -> GraphLocalization:
        with self._reading() as cursor:
            cursor.execute(
                """
                SELECT count(*) FROM stategraph_entities
                WHERE cardinality(%(domains)s::text[]) = 0
                   OR domain = ANY(%(domains)s::text[])
                """,
                {"domains": list(scope.domains)},
            )
            candidate_count = int(cursor.fetchone()[0])
            found = _Slice()
            _load_neighborhood(cursor, found, scope)
        localization = found.repository().find_state_paths(scope)
        return replace(localization, candidate_entities_before=candidate_count)

    # --- StateGraphReconciliationRepository -----------------------------------------

    def reconcile_projection(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        scope: StateGraphReconciliationScope,
        observed_at: datetime,
    ) -> StateGraphReconciliationResult:
        """Atomically ingest one complete set and close disappeared intervals."""

        plan = _build_reconciliation_plan(records, scope, observed_at)
        with self._writing() as cursor:
            stored = _Slice()
            stored.add_entities(
                _documents(
                    cursor,
                    """
                    SELECT document FROM stategraph_entities
                    WHERE cluster_id = %s AND namespace = %s
                      AND entity_type = ANY(%s::text[])
                    """,
                    (
                        scope.cluster_id,
                        scope.namespace,
                        list(scope.managed_entity_types),
                    ),
                )
            )
            managed = list(stored.entities)
            _load_latest_snapshots(cursor, stored, managed)
            stored.add_relations(
                _documents(
                    cursor,
                    """
                    SELECT document FROM stategraph_relations
                    WHERE source_entity_id = ANY(%s::text[]) AND valid_to IS NULL
                    """,
                    (managed,),
                )
            )
            _load_ingest_targets(cursor, stored, plan.grouped)
            graph = stored.repository()
            result = graph.reconcile_projection(
                records, scope=scope, observed_at=observed_at
            )
            _store_changes(cursor, stored, graph)
        return result

    # --- StateGraphHistoryRepository ------------------------------------------------

    def pin_incident_history(
        self,
        scope: InvestigationScope,
        entity_ids: Sequence[str],
        *,
        pinned_at: datetime,
    ) -> IncidentHistoryPin:
        pinned = _parse_time(_format_time(pinned_at), "IncidentHistoryPin.pinned_at")
        canonical_ids = tuple(sorted(dict.fromkeys(entity_ids)))
        if not canonical_ids:
            raise ContractViolation("Incident history pin requires at least one Entity")
        if any(not entity_id.startswith("ent-") for entity_id in canonical_ids):
            raise ContractViolation("Incident history pin contains an invalid Entity ID")
        expires_at = pinned + self._retention_policy.incident_pinned_history
        with self._writing() as cursor:
            cursor.execute(
                """
                SELECT entity_id FROM stategraph_entities
                WHERE entity_id = ANY(%s::text[])
                """,
                (list(canonical_ids),),
            )
            missing = sorted(set(canonical_ids) - {row[0] for row in cursor.fetchall()})
            if missing:
                raise ContractViolation(
                    "Incident history pin references unknown Entities: "
                    + ", ".join(missing)
                )
            cursor.execute(
                """
                INSERT INTO stategraph_history_pins AS pin (
                    incident_id, window_start, window_end, pinned_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (incident_id) DO UPDATE SET
                    window_start = LEAST(pin.window_start, EXCLUDED.window_start),
                    window_end = GREATEST(pin.window_end, EXCLUDED.window_end),
                    pinned_at = LEAST(pin.pinned_at, EXCLUDED.pinned_at),
                    expires_at = GREATEST(pin.expires_at, EXCLUDED.expires_at)
                """,
                (scope.incident_id, *_bounds(scope.window), pinned, expires_at),
            )
            cursor.execute(
                """
                INSERT INTO stategraph_history_pin_entities (incident_id, entity_id)
                SELECT %s, unnest(%s::text[])
                ON CONFLICT DO NOTHING
                """,
                (scope.incident_id, list(canonical_ids)),
            )
        return IncidentHistoryPin(
            incident_id=scope.incident_id,
            entity_ids=canonical_ids,
            window=scope.window,
            pinned_at=pinned,
            expires_at=expires_at,
        )

    def prune_history(
        self,
        *,
        now: datetime,
        batch_size: int = 1000,
    ) -> StateGraphPruneResult:
        now_utc = _parse_time(_format_time(now), "StateGraphPrune.now")
        if not 1 <= batch_size <= 10_000:
            raise ValueError("StateGraph prune batch_size must be between 1 and 10000")
        parameters = {
            "now": now_utc,
            "cutoff": now_utc - self._retention_policy.ordinary_history,
            "batch_size": batch_size,
        }
        with self._writing() as cursor:
            deleted = []
            for statement in _PRUNE_STATEMENTS:
                cursor.execute(statement, parameters)
                deleted.append(int(cursor.rowcount))
        return StateGraphPruneResult(*deleted)

    @contextmanager
    def _writing(self) -> Iterator[Any]:
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", (_WRITE_LOCK_KEY,))
                yield cursor

    @contextmanager
    def _reading(self) -> Iterator[Any]:
        with _connection(self._connection_factory) as connection:
            with connection.cursor() as cursor:
                # Several statements must see one state of the graph.
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                yield cursor


# In the order of StateGraphPruneResult: a row goes only after what refers to it.
_PRUNE_STATEMENTS = (
    """
    DELETE FROM stategraph_history_pins WHERE incident_id IN (
        SELECT incident_id FROM stategraph_history_pins
        WHERE expires_at <= %(now)s
        ORDER BY expires_at LIMIT %(batch_size)s
    )
    """,
    """
    DELETE FROM stategraph_snapshots WHERE snapshot_id IN (
        SELECT item.snapshot_id FROM stategraph_snapshots AS item
        WHERE item.valid_to < %(cutoff)s
          AND NOT EXISTS (
            SELECT 1 FROM stategraph_history_pins AS pin
            JOIN stategraph_history_pin_entities AS held USING (incident_id)
            WHERE held.entity_id = item.entity_id AND pin.expires_at > %(now)s
              AND pin.window_start <= item.valid_to
              AND pin.window_end >= item.valid_from
          )
        ORDER BY item.valid_to LIMIT %(batch_size)s
    )
    """,
    """
    DELETE FROM stategraph_relations WHERE relation_id IN (
        SELECT item.relation_id FROM stategraph_relations AS item
        WHERE item.valid_to < %(cutoff)s
          AND NOT EXISTS (
            SELECT 1 FROM stategraph_history_pins AS pin
            JOIN stategraph_history_pin_entities AS source USING (incident_id)
            JOIN stategraph_history_pin_entities AS destination USING (incident_id)
            WHERE source.entity_id = item.source_entity_id
              AND destination.entity_id = item.destination_entity_id
              AND pin.expires_at > %(now)s
              AND pin.window_start <= item.valid_to
              AND pin.window_end >= item.valid_from
          )
        ORDER BY item.valid_to LIMIT %(batch_size)s
    )
    """,
    """
    DELETE FROM stategraph_events WHERE event_id IN (
        SELECT item.event_id FROM stategraph_events AS item
        WHERE item.last_seen_at < %(cutoff)s
          AND NOT EXISTS (
            SELECT 1 FROM stategraph_history_pins AS pin
            JOIN stategraph_history_pin_entities AS held USING (incident_id)
            WHERE held.entity_id = item.entity_id AND pin.expires_at > %(now)s
              AND pin.window_start <= item.last_seen_at
              AND pin.window_end >= item.first_seen_at
          )
        ORDER BY item.last_seen_at LIMIT %(batch_size)s
    )
    """,
    """
    DELETE FROM stategraph_entities WHERE entity_id IN (
        SELECT item.entity_id FROM stategraph_entities AS item
        WHERE item.last_seen_at < %(cutoff)s
          AND NOT EXISTS (SELECT 1 FROM stategraph_snapshots AS used
                          WHERE used.entity_id = item.entity_id)
          AND NOT EXISTS (SELECT 1 FROM stategraph_events AS used
                          WHERE used.entity_id = item.entity_id)
          AND NOT EXISTS (SELECT 1 FROM stategraph_history_pin_entities AS used
                          WHERE used.entity_id = item.entity_id)
          AND NOT EXISTS (SELECT 1 FROM stategraph_relations AS used
                          WHERE used.source_entity_id = item.entity_id)
          AND NOT EXISTS (SELECT 1 FROM stategraph_relations AS used
                          WHERE used.destination_entity_id = item.entity_id)
        ORDER BY item.last_seen_at LIMIT %(batch_size)s
    )
    """,
)


class _Slice:
    """The stored records one operation needs, by ID."""

    def __init__(self) -> None:
        self.entities: Dict[str, Dict[str, Any]] = {}
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.relations: Dict[str, Dict[str, Any]] = {}
        self.events: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def of(cls, graph: InMemoryStateGraphRepository) -> "_Slice":
        found = cls()
        found.add_entities(graph.list_entities())
        for entity_id in found.entities:
            found.add_snapshots(graph.list_snapshots(entity_id))
        found.add_relations(graph.list_relations())
        found.add_events(graph.list_events())
        return found

    def add_entities(self, items: Iterable[Dict[str, Any]]) -> None:
        self.entities.update((item["entity_id"], item) for item in items)

    def add_snapshots(self, items: Iterable[Dict[str, Any]]) -> None:
        self.snapshots.update((item["snapshot_id"], item) for item in items)

    def add_relations(self, items: Iterable[Dict[str, Any]]) -> None:
        self.relations.update((item["relation_id"], item) for item in items)

    def add_events(self, items: Iterable[Dict[str, Any]]) -> None:
        self.events.update((item["event_id"], item) for item in items)

    def in_domain(self, entity_id: str, scope: InvestigationScope) -> bool:
        entity = self.entities.get(entity_id)
        return entity is not None and (
            not scope.domains or entity["domain"] in scope.domains
        )

    def repository(self) -> InMemoryStateGraphRepository:
        return InMemoryStateGraphRepository.from_stored(
            entities=self.entities.values(),
            snapshots=self.snapshots.values(),
            relations=self.relations.values(),
            events=self.events.values(),
        )


# --- Loading ------------------------------------------------------------------------


def _documents(cursor: Any, statement: str, parameters: Any) -> List[Dict[str, Any]]:
    cursor.execute(statement, parameters)
    return [row[0] for row in cursor.fetchall()]


def _load_entities(cursor: Any, found: _Slice, entity_ids: Iterable[str]) -> None:
    wanted = sorted(set(entity_ids) - set(found.entities))
    if wanted:
        found.add_entities(
            _documents(
                cursor,
                """
                SELECT document FROM stategraph_entities
                WHERE entity_id = ANY(%s::text[])
                """,
                (wanted,),
            )
        )


def _load_latest_snapshots(
    cursor: Any, found: _Slice, entity_ids: Sequence[str]
) -> None:
    found.add_snapshots(
        _documents(
            cursor,
            """
            SELECT DISTINCT ON (entity_id) document FROM stategraph_snapshots
            WHERE entity_id = ANY(%s::text[])
            ORDER BY entity_id, valid_from DESC, valid_to DESC NULLS FIRST, snapshot_id DESC
            """,
            (list(entity_ids),),
        )
    )


def _load_window_snapshots(
    cursor: Any, found: _Slice, entity_ids: Sequence[str], window: EvidenceWindow
) -> None:
    start, end = _bounds(window)
    found.add_snapshots(
        _documents(
            cursor,
            """
            SELECT document FROM stategraph_snapshots
            WHERE entity_id = ANY(%s::text[]) AND valid_from <= %s
              AND (valid_to IS NULL OR valid_to >= %s)
            """,
            (list(entity_ids), end, start),
        )
    )


def _load_ingest_targets(
    cursor: Any, found: _Slice, grouped: Mapping[str, Sequence[Mapping[str, Any]]]
) -> None:
    """Load every stored record that ingesting ``grouped`` reads or changes."""

    entity_ids = {
        item["entity_id"]
        for kind in ("entity", "snapshot_interval", "event_aggregate")
        for item in grouped[kind]
    }
    for item in grouped["relation_interval"]:
        entity_ids.update((item["source_entity_id"], item["destination_entity_id"]))
    _load_entities(cursor, found, entity_ids)

    # A Kubernetes resource and a placeholder with the same coordinates are linked
    # when either of them is written.
    coordinates = [_entity_columns(item) for item in grouped["entity"]]
    found.add_entities(
        _documents(
            cursor,
            """
            SELECT stored.document FROM stategraph_entities AS stored
            WHERE stored.identity_type IN
                  ('kubernetes-resource', 'kubernetes-placeholder')
              AND (stored.cluster_id, stored.namespace, stored.name,
                   stored.api_version, stored.entity_type) IN (
                SELECT * FROM unnest(
                    %s::text[], %s::text[], %s::text[], %s::text[], %s::text[]
                )
              )
            """,
            tuple(
                [item[column] for item in coordinates]
                for column in (
                    "cluster_id",
                    "namespace",
                    "name",
                    "api_version",
                    "entity_type",
                )
            ),
        )
    )
    _load_latest_snapshots(
        cursor, found, [item["entity_id"] for item in grouped["snapshot_interval"]]
    )
    found.add_relations(
        _documents(
            cursor,
            """
            SELECT DISTINCT ON (relation_key) document FROM stategraph_relations
            WHERE relation_key = ANY(%s::text[])
               OR (relation_type = 'RESOLVES_TO' AND source_entity_id = ANY(%s::text[]))
            ORDER BY relation_key, valid_from DESC, valid_to DESC NULLS FIRST, relation_id DESC
            """,
            (
                [item["relation_key"] for item in grouped["relation_interval"]],
                list(found.entities),
            ),
        )
    )
    found.add_events(
        _documents(
            cursor,
            "SELECT document FROM stategraph_events WHERE event_id = ANY(%s::text[])",
            ([item["event_id"] for item in grouped["event_aggregate"]],),
        )
    )


def _load_neighborhood(cursor: Any, found: _Slice, scope: InvestigationScope) -> None:
    """Load whole breadth-first levels until the scope's budget must stop."""

    start, end = _bounds(scope.window)
    _load_entities(cursor, found, scope.seed_entity_ids)
    reached = {key for key in scope.seed_entity_ids if found.in_domain(key, scope)}
    frontier = set(reached)
    for _ in range(scope.max_depth):
        if not frontier or len(reached) >= scope.max_entities:
            break
        relations = _documents(
            cursor,
            """
            SELECT document FROM stategraph_relations
            WHERE (source_entity_id = ANY(%(frontier)s::text[])
                   OR destination_entity_id = ANY(%(frontier)s::text[]))
              AND (cardinality(%(types)s::text[]) = 0
                   OR relation_type = ANY(%(types)s::text[]))
              AND right(reference_key, length(%(suffix)s::text)) = %(suffix)s::text
              AND valid_from <= %(end)s AND (valid_to IS NULL OR valid_to >= %(start)s)
            """,
            {
                "frontier": sorted(frontier),
                "types": list(scope.relation_types),
                "suffix": scope.relation_reference_suffix,
                "start": start,
                "end": end,
            },
        )
        found.add_relations(relations)
        neighbors = {
            item[side]
            for item in relations
            for side in ("source_entity_id", "destination_entity_id")
        }
        _load_entities(cursor, found, neighbors)
        frontier = {key for key in neighbors - reached if found.in_domain(key, scope)}
        reached |= frontier

    entity_ids = sorted(reached)
    _load_window_snapshots(cursor, found, entity_ids, scope.window)
    found.add_events(
        _documents(
            cursor,
            """
            SELECT document FROM stategraph_events
            WHERE entity_id = ANY(%s::text[]) AND first_seen_at <= %s
              AND last_seen_at >= %s
            """,
            (entity_ids, end, start),
        )
    )
    # Recent changes count relations of every type between the reached Entities.
    found.add_relations(
        _documents(
            cursor,
            """
            SELECT document FROM stategraph_relations
            WHERE source_entity_id = ANY(%s::text[])
              AND destination_entity_id = ANY(%s::text[])
              AND valid_from BETWEEN %s AND %s
            """,
            (entity_ids, entity_ids, start, end),
        )
    )


# --- Storing ------------------------------------------------------------------------


def _store_changes(
    cursor: Any, before: _Slice, graph: InMemoryStateGraphRepository
) -> None:
    after = _Slice.of(graph)
    for key, item in _changed(before.entities, after.entities):
        columns = _entity_columns(item)
        cursor.execute(
            """
            INSERT INTO stategraph_entities (
                entity_id, domain, entity_type, identity_type, name, cluster_id,
                namespace, api_version, last_seen_at, document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (entity_id) DO UPDATE SET
                last_seen_at = EXCLUDED.last_seen_at, document = EXCLUDED.document
            """,
            (
                key,
                item["domain"],
                columns["entity_type"],
                columns["identity_type"],
                columns["name"],
                columns["cluster_id"],
                columns["namespace"],
                columns["api_version"],
                item["last_seen_at"],
                _json(item),
            ),
        )
    for key, item in _changed(before.snapshots, after.snapshots):
        cursor.execute(
            """
            INSERT INTO stategraph_snapshots (
                snapshot_id, entity_id, valid_from, valid_to, document
            ) VALUES (%s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (snapshot_id) DO UPDATE SET
                valid_to = EXCLUDED.valid_to, document = EXCLUDED.document
            """,
            (key, item["entity_id"], item["valid_from"], item["valid_to"], _json(item)),
        )
    for key, item in _changed(before.relations, after.relations):
        cursor.execute(
            """
            INSERT INTO stategraph_relations (
                relation_id, relation_key, relation_type, reference_key,
                source_entity_id, destination_entity_id, valid_from, valid_to, document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (relation_id) DO UPDATE SET
                valid_to = EXCLUDED.valid_to, document = EXCLUDED.document
            """,
            (
                key,
                item["relation_key"],
                item["relation_type"],
                item["reference_key"],
                item["source_entity_id"],
                item["destination_entity_id"],
                item["valid_from"],
                item["valid_to"],
                _json(item),
            ),
        )
    for key, item in _changed(before.events, after.events):
        cursor.execute(
            """
            INSERT INTO stategraph_events (
                event_id, entity_id, first_seen_at, last_seen_at, document
            ) VALUES (%s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (event_id) DO UPDATE SET
                first_seen_at = EXCLUDED.first_seen_at,
                last_seen_at = EXCLUDED.last_seen_at, document = EXCLUDED.document
            """,
            (
                key,
                item["entity_id"],
                item["first_seen_at"],
                item["last_seen_at"],
                _json(item),
            ),
        )


def _changed(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    return ((key, item) for key, item in after.items() if before.get(key) != item)


def _entity_columns(entity: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    identity = EntityIdentity.from_contract(entity["identity"])
    keys, scope = identity.keys, entity["scope"]
    return {
        "entity_type": entity["entity_type"],
        "identity_type": identity.identity_type,
        "name": entity["name"],
        **{
            name: keys.get(name) or scope.get(name)
            for name in ("cluster_id", "namespace", "api_version")
        },
    }


def _bounds(window: EvidenceWindow) -> Tuple[datetime, datetime]:
    return (
        _parse_time(window.start, "window.start"),
        _parse_time(window.end, "window.end"),
    )
