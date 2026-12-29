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
    _resolution_identity,
    stable_graph_id,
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
            _load_relations(
                cursor,
                stored,
                "source_entity_id = ANY(%s::text[]) AND valid_to IS NULL",
                (managed,),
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
                # After waiting for the lock, a statement must see what was committed.
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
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
    DELETE FROM stategraph_snapshots WHERE interval_id IN (
        SELECT item.interval_id FROM stategraph_snapshots AS item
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
    DELETE FROM stategraph_relations WHERE interval_id IN (
        SELECT item.interval_id FROM stategraph_relations AS item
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
    """The stored records one operation needs.

    Intervals are held by the key that orders them, so a restored history has the
    order in which it was recorded.
    """

    def __init__(self) -> None:
        self.entities: Dict[str, Dict[str, Any]] = {}
        self.snapshots: Dict[int, Dict[str, Any]] = {}
        self.relations: Dict[int, Dict[str, Any]] = {}
        self.events: Dict[str, Dict[str, Any]] = {}

    def add_entities(self, items: Iterable[Dict[str, Any]]) -> None:
        self.entities.update((item["entity_id"], item) for item in items)

    def in_domain(self, entity_id: str, scope: InvestigationScope) -> bool:
        entity = self.entities.get(entity_id)
        return entity is not None and (
            not scope.domains or entity["domain"] in scope.domains
        )

    def repository(self) -> InMemoryStateGraphRepository:
        return InMemoryStateGraphRepository.from_stored(
            entities=self.entities.values(),
            snapshots=(self.snapshots[key] for key in sorted(self.snapshots)),
            relations=(self.relations[key] for key in sorted(self.relations)),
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
    cursor.execute(
        """
        SELECT latest.interval_id, latest.document
        FROM unnest(%s::text[]) AS wanted (entity_id)
        CROSS JOIN LATERAL (
            SELECT interval_id, document FROM stategraph_snapshots AS item
            WHERE item.entity_id = wanted.entity_id
            ORDER BY item.interval_id DESC LIMIT 1
        ) AS latest
        """,
        (list(entity_ids),),
    )
    found.snapshots.update(cursor.fetchall())


def _load_window_snapshots(
    cursor: Any, found: _Slice, entity_ids: Sequence[str], window: EvidenceWindow
) -> None:
    start, end = _bounds(window)
    cursor.execute(
        """
        SELECT interval_id, document FROM stategraph_snapshots
        WHERE entity_id = ANY(%s::text[]) AND valid_from <= %s
          AND (valid_to IS NULL OR valid_to >= %s)
        """,
        (list(entity_ids), end, start),
    )
    found.snapshots.update(cursor.fetchall())


def _load_relations(
    cursor: Any, found: _Slice, condition: str, parameters: Any
) -> List[Dict[str, Any]]:
    cursor.execute(
        f"SELECT interval_id, document FROM stategraph_relations WHERE {condition}",
        parameters,
    )
    rows = cursor.fetchall()
    found.relations.update(rows)
    return [document for _, document in rows]


def _load_latest_relations(
    cursor: Any, found: _Slice, relation_keys: Iterable[str]
) -> None:
    cursor.execute(
        """
        SELECT latest.interval_id, latest.document
        FROM unnest(%s::text[]) AS wanted (relation_key)
        CROSS JOIN LATERAL (
            SELECT interval_id, document FROM stategraph_relations AS item
            WHERE item.relation_key = wanted.relation_key
            ORDER BY item.interval_id DESC LIMIT 1
        ) AS latest
        """,
        (sorted(set(relation_keys)),),
    )
    found.relations.update(cursor.fetchall())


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
    _load_latest_relations(
        cursor,
        found,
        [
            *_resolution_keys([*found.entities.values(), *grouped["entity"]]),
            *(item["relation_key"] for item in grouped["relation_interval"]),
        ],
    )
    found.events.update(
        _events(
            cursor, "event_id = ANY(%s::text[])",
            ([item["event_id"] for item in grouped["event_aggregate"]],),
        )
    )


def _resolution_keys(entities: Iterable[Mapping[str, Any]]) -> List[str]:
    """Return the key of every placeholder link the rules may write."""

    by_coordinates: Dict[Any, Dict[str, set]] = {}
    for item in entities:
        columns = _entity_columns(item)
        identity_type = columns.pop("identity_type")
        if identity_type in {"kubernetes-placeholder", "kubernetes-resource"}:
            group = by_coordinates.setdefault(tuple(columns.items()), {})
            group.setdefault(str(identity_type), set()).add(item["entity_id"])
    return [
        stable_graph_id("relkey", _resolution_identity(placeholder, resource))
        for group in by_coordinates.values()
        for placeholder in group.get("kubernetes-placeholder", ())
        for resource in group.get("kubernetes-resource", ())
    ]


def _load_neighborhood(cursor: Any, found: _Slice, scope: InvestigationScope) -> None:
    """Load whole breadth-first levels until the scope's budget must stop."""

    start, end = _bounds(scope.window)
    _load_entities(cursor, found, scope.seed_entity_ids)
    reached = {key for key in scope.seed_entity_ids if found.in_domain(key, scope)}
    frontier = set(reached)
    for _ in range(scope.max_depth):
        if not frontier or len(reached) >= scope.max_entities:
            break
        relations = _load_relations(
            cursor,
            found,
            """
            (source_entity_id = ANY(%(frontier)s::text[])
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
    found.events.update(
        _events(
            cursor,
            "entity_id = ANY(%s::text[]) AND first_seen_at <= %s AND last_seen_at >= %s",
            (entity_ids, end, start),
        )
    )
    # Recent changes count relations of every type between the reached Entities.
    _load_relations(
        cursor,
        found,
        """
        source_entity_id = ANY(%s::text[]) AND destination_entity_id = ANY(%s::text[])
        AND valid_from BETWEEN %s AND %s
        """,
        (entity_ids, entity_ids, start, end),
    )


def _events(
    cursor: Any, condition: str, parameters: Any
) -> List[Tuple[str, Dict[str, Any]]]:
    cursor.execute(
        f"SELECT event_id, document FROM stategraph_events WHERE {condition}",
        parameters,
    )
    return cursor.fetchall()


# --- Storing ------------------------------------------------------------------------


def _store_changes(
    cursor: Any, stored: _Slice, graph: InMemoryStateGraphRepository
) -> None:
    entities = graph.list_entities()
    for item in entities:
        if stored.entities.get(item["entity_id"]) == item:
            continue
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
                item["entity_id"],
                item["domain"],
                columns["entity_type"],
                columns["identity_type"],
                columns["name"],
                columns["cluster_id"],
                columns["namespace"],
                columns["api_version"],
                _time(item["last_seen_at"]),
                _json(item),
            ),
        )
    snapshots = [
        item
        for entity in entities
        for item in graph.list_snapshots(entity["entity_id"])
    ]
    _store_intervals(
        cursor,
        "stategraph_snapshots",
        ("entity_id",),
        stored.snapshots,
        snapshots,
    )
    _store_intervals(
        cursor,
        "stategraph_relations",
        (
            "relation_key",
            "relation_type",
            "reference_key",
            "source_entity_id",
            "destination_entity_id",
        ),
        stored.relations,
        graph.list_relations(),
    )
    for item in graph.list_events():
        if stored.events.get(item["event_id"]) == item:
            continue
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
                item["event_id"],
                item["entity_id"],
                _time(item["first_seen_at"]),
                _time(item["last_seen_at"]),
                _json(item),
            ),
        )


def _store_intervals(
    cursor: Any,
    table: str,
    columns: Tuple[str, ...],
    stored: Mapping[int, Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
) -> None:
    """Match each history with its stored rows by position.

    Ingest changes only the last interval of a history or appends to it, so the
    stored rows are always the first ones and keep their order. ``columns[0]``
    names the history an interval belongs to.
    """

    rows: Dict[str, List[int]] = {}
    for interval_id in sorted(stored):
        rows.setdefault(stored[interval_id][columns[0]], []).append(interval_id)
    positions: Dict[str, int] = {}
    for item in current:
        history = item[columns[0]]
        position = positions.get(history, 0)
        positions[history] = position + 1
        valid_to = None if item["valid_to"] is None else _time(item["valid_to"])
        if position < len(rows.get(history, ())):
            interval_id = rows[history][position]
            if stored[interval_id] != item:
                cursor.execute(
                    f"UPDATE {table} SET valid_to = %s, document = %s::jsonb "
                    "WHERE interval_id = %s",
                    (valid_to, _json(item), interval_id),
                )
            continue
        cursor.execute(
            f"INSERT INTO {table} ({', '.join(columns)}, valid_from, valid_to, document) "
            f"VALUES ({'%s, ' * len(columns)}%s, %s, %s::jsonb)",
            (
                *(item[column] for column in columns),
                _time(item["valid_from"]),
                valid_to,
                _json(item),
            ),
        )


def _entity_columns(entity: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    identity = EntityIdentity.from_contract(entity["identity"])
    columns = {
        "entity_type": entity["entity_type"],
        "identity_type": identity.identity_type,
        "name": entity["name"],
    }
    for name in ("cluster_id", "namespace", "api_version"):
        value = identity.keys.get(name) or entity["scope"].get(name)
        # An external Entity may describe its scope with something else than text,
        # which no lookup can ask for.
        columns[name] = value if isinstance(value, str) else None
    return columns


def _time(value: str) -> datetime:
    # PostgreSQL rounds digits below a microsecond and Python drops them, so a row
    # is always selected by the time the rules compare.
    return _parse_time(value, "timestamp")


def _bounds(window: EvidenceWindow) -> Tuple[datetime, datetime]:
    return _time(window.start), _time(window.end)
