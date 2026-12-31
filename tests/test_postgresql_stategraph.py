"""The PostgreSQL StateGraph against its in-memory reference, on a real database."""

from __future__ import annotations

import os
import random
import shutil
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import tests.test_stategraph_reconciliation as reconciliation
import tools.smoke_live_stategraph as smoke
from incident_platform.errors import ContractViolation
from incident_platform.evidence import EvidenceWindow, format_time
from incident_platform.postgresql import (
    DEFAULT_MIGRATIONS_DIR,
    ReusableConnectionFactory,
    apply_migrations,
)
from incident_platform.postgresql_stategraph import (
    PostgreSQLStateGraphRepository,
    _Slice,
    _documents,
    _events,
    _load_relations,
)
from incident_platform.reconciliation import KubernetesStateGraphReconciler
from incident_platform.providers.kubernetes import KubernetesInventoryProvider
from incident_platform.stategraph import (
    EntityIdentity,
    EntityLookup,
    InMemoryStateGraphRepository,
    InvestigationScope,
    StateGraphHistoryRepository,
    StateGraphReconciliationRepository,
    StateGraphReconciliationScope,
    StateGraphRepository,
    _resolution_identity,
    stable_graph_id,
    state_content_hash,
)


UTC = timezone.utc
START = datetime(2026, 8, 12, 1, 0, tzinfo=UTC)
CLUSTER = "stategraph-contract"
NAMESPACE = "shop"
NAMES = ("checkout", "checkout-a", "payment", "payment-b", "cart")
PROJECTOR = "contract-projector"


def at(minute):
    return format_time(START + timedelta(minutes=minute))


def evidence_id(number):
    return f"ev-stategraph-{number:06d}"


def entity(kind, name, first, last, number, *, uid="1", exists=True):
    if kind == "logical":
        identity = EntityIdentity.logical_service(
            cluster_id=CLUSTER, namespace=NAMESPACE, service_name=name
        )
    elif kind == "placeholder":
        identity = EntityIdentity.kubernetes_placeholder(
            cluster_id=CLUSTER, api_version="v1", kind="Pod", namespace=NAMESPACE, name=name
        )
    else:
        identity = EntityIdentity.kubernetes_resource(
            cluster_id=CLUSTER, uid=f"{name}-{uid}"
        )
    logical = kind == "logical"
    scope = {"cluster_id": CLUSTER, "namespace": NAMESPACE}
    return {
        "record_type": "entity",
        "entity_id": identity.entity_id,
        "identity": identity.to_contract(),
        "entity_type": "Service" if logical else "Pod",
        "domain": identity.domain,
        "name": name,
        "scope": scope if logical else {**scope, "api_version": "v1"},
        "external_ref": f"contract://{kind}/{name}/{uid}",
        "exists": exists,
        "first_seen_at": at(first),
        "last_seen_at": at(last),
        "evidence_ids": [evidence_id(number)],
    }


def snapshot(entity_id, state, minute, number):
    content = {"health": state}
    state_hash = state_content_hash(content)
    return {
        "record_type": "snapshot_interval",
        "snapshot_id": stable_graph_id(
            "snap", {"entity": entity_id, "state": state_hash, "at": minute}
        ),
        "entity_id": entity_id,
        "observed_at": at(minute),
        "valid_from": at(minute),
        "valid_to": None,
        "state_hash": state_hash,
        "state": content,
        "evidence_ids": [evidence_id(number)],
    }


def relation(source, destination, minute, number, *, kind="CALLS", suffix="", until=None):
    identity = {
        "source_entity_id": source,
        "relation_type": kind,
        "destination_entity_id": destination,
        "reference_key": f"contract{suffix}",
        "projector": PROJECTOR,
    }
    key = stable_graph_id("relkey", identity)
    return {
        "record_type": "relation_interval",
        "relation_id": stable_graph_id("rel", {"key": key, "at": minute}),
        "relation_key": key,
        **identity,
        "observed_at": at(minute),
        "valid_from": at(minute),
        "valid_to": None if until is None else at(until),
        "evidence_ids": [evidence_id(number)],
    }


def event(entity_id, name, first, last, number):
    return {
        "record_type": "event_aggregate",
        "event_id": stable_graph_id("evt", {"entity": entity_id, "name": name}),
        "entity_id": entity_id,
        "event_type": name,
        "first_seen_at": at(first),
        "last_seen_at": at(last),
        "count": 1 + number % 3,
        "attributes": {"reason": name, "ratio": 0.1},
        "evidence_ids": [evidence_id(number)],
    }


class InspectableRepository(PostgreSQLStateGraphRepository):
    """Adds the whole-graph reads that only tests need."""

    def dump(self):
        stored = _Slice()
        with self._reading() as cursor:
            stored.add_entities(
                _documents(cursor, "SELECT document FROM stategraph_entities", ())
            )
            cursor.execute("SELECT interval_id, document FROM stategraph_snapshots")
            stored.snapshots.update(cursor.fetchall())
            _load_relations(cursor, stored, "TRUE", ())
            stored.events.update(_events(cursor, "TRUE", ()))
        return stored.repository()

    def get_entity(self, entity_id):
        return self.dump().get_entity(entity_id)

    def list_snapshots(self, entity_id):
        return self.dump().list_snapshots(entity_id)

    def list_relations(self):
        return self.dump().list_relations()


def contents(graph):
    """Every record, with each history in its recorded order."""

    entities = graph.list_entities()
    return {
        "entities": entities,
        "snapshots": [
            item
            for entity in entities
            for item in graph.list_snapshots(entity["entity_id"])
        ],
        "relations": graph.list_relations(),
        "events": graph.list_events(),
    }


class Operations:
    """Random graph traffic, including records the rules must reject."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.number = 0
        self.minute = 0

    def entity(self):
        self.number += 1
        first = max(0, self.minute - self.random.randint(0, 3))
        return entity(
            self.random.choice(("logical", "placeholder", "resource")),
            self.random.choice(NAMES),
            first,
            self.minute,
            self.number,
            uid=self.random.choice("12"),
        )

    def batch(self):
        self.minute += self.random.randint(0, 3)
        entities = [self.entity() for _ in range(self.random.randint(1, 4))]
        ids = [item["entity_id"] for item in entities]
        records = list(entities)
        for _ in range(self.random.randint(0, 4)):
            self.number += 1
            # Now and then an older time, which the interval rules reject.
            minute = max(0, self.minute - self.random.choice((0, 0, 0, 0, 2)))
            kind = self.random.choice(("snapshot", "relation", "relation", "event"))
            if kind == "snapshot":
                records.append(
                    snapshot(
                        self.random.choice(ids),
                        self.random.choice(("healthy", "degraded")),
                        minute,
                        self.number,
                    )
                )
            elif kind == "relation":
                records.append(
                    relation(
                        self.random.choice(ids),
                        self.random.choice(ids),
                        minute,
                        self.number,
                        kind=self.random.choice(("CALLS", "OWNS")),
                        suffix=self.random.choice(("", "@inc-contract-1", "@inc-contract-2")),
                        until=self.random.choice((None, None, minute + 1)),
                    )
                )
            else:
                records.append(
                    event(
                        self.random.choice(ids),
                        self.random.choice(("Timeout", "PROMETHEUS_METRIC_SUMMARY")),
                        minute,
                        self.minute,
                        self.number,
                    )
                )
        return records

    def cycle(self):
        """One complete inventory, from which some Pods have disappeared."""

        self.minute += self.random.randint(1, 3)
        pods = [
            entity("resource", name, self.minute, self.minute, self.number + index)
            for index, name in enumerate(NAMES[:4])
            if index == 0 or self.random.random() < 0.6
        ]
        self.number += len(NAMES)
        records = list(pods)
        for item in pods:
            records.append(
                snapshot(
                    item["entity_id"],
                    self.random.choice(("healthy", "degraded")),
                    self.minute,
                    self.number,
                )
            )
            records.append(
                relation(
                    pods[0]["entity_id"], item["entity_id"], self.minute, self.number,
                    kind="OWNS",
                )
            )
        return records

    def window(self):
        first = self.random.randint(0, self.minute)
        return EvidenceWindow(at(first), at(self.random.randint(first, self.minute)))

    def lookup(self):
        return EntityLookup(
            cluster_id=CLUSTER,
            namespace=NAMESPACE,
            name=self.random.choice(NAMES),
            window=self.window(),
            domains=self.random.choice(((), ("web-service",), ("kubernetes",))),
            include_placeholders=self.random.random() < 0.5,
            limit=self.random.choice((1, 10)),
        )

    def scope(self, entity_ids):
        return InvestigationScope(
            incident_id=self.random.choice(("inc-contract-1", "inc-contract-2")),
            seed_entity_ids=tuple(
                self.random.sample(entity_ids, min(len(entity_ids), self.random.randint(1, 2)))
            ),
            window=self.window(),
            domains=self.random.choice(((), ("web-service",), ("web-service", "kubernetes"))),
            relation_types=self.random.choice(((), ("CALLS",), ("CALLS", "RESOLVES_TO"))),
            max_entities=self.random.choice((1, 2, 3, 5, 40)),
            max_depth=self.random.choice((0, 1, 2, 4)),
            own_incident_relations=self.random.random() < 0.3,
        )


RECONCILIATION_SCOPE = StateGraphReconciliationScope(
    cluster_id=CLUSTER,
    namespace=NAMESPACE,
    resource_names=("checkout", "payment"),
    resource_name_prefixes=("checkout-", "payment-"),
    projector=PROJECTOR,
    managed_entity_types=("Pod",),
    managed_relation_types=("OWNS",),
)


@unittest.skipUnless(
    os.environ.get("POSTGRES_TEST_DSN"),
    "set POSTGRES_TEST_DSN to run the live PostgreSQL StateGraph contract",
)
class PostgreSQLStateGraphTestCase(unittest.TestCase):
    """Isolated in a random schema of an explicitly approved test database."""

    @classmethod
    def setUpClass(cls):
        import psycopg

        dsn = os.environ["POSTGRES_TEST_DSN"]
        cls._schema = f"stategraph_contract_{uuid.uuid4().hex}"
        cls._admin = psycopg.connect(dsn, autocommit=True)
        cls._admin.execute(f"CREATE SCHEMA {cls._schema}")
        cls.connect = staticmethod(
            lambda: psycopg.connect(dsn, options=f"-c search_path={cls._schema}")
        )
        apply_migrations(cls.connect)
        # The worker keeps its connection between operations in the same way.
        cls.connections = ReusableConnectionFactory(cls.connect)

    @classmethod
    def tearDownClass(cls):
        cls.connections.close()
        cls._admin.execute(f"DROP SCHEMA {cls._schema} CASCADE")
        cls._admin.close()

    def setUp(self):
        self._admin.execute(
            f"TRUNCATE {self._schema}.stategraph_entities, "
            f"{self._schema}.stategraph_history_pins CASCADE"
        )
        self.repository = InspectableRepository(self.connections)


class PostgreSQLStateGraphContractTests(PostgreSQLStateGraphTestCase):
    def outcome(self, operation):
        try:
            return operation()
        except ContractViolation as error:
            return f"rejected: {error}"

    def test_random_traffic_matches_the_reference_repository(self):
        rejected = compared = 0
        for seed in range(12):
            self.setUp()
            traffic = Operations(seed)
            reference = InMemoryStateGraphRepository()
            for step in range(40):
                before = contents(reference)
                if traffic.random.random() < 0.25:
                    records = traffic.cycle()
                    observed_at = START + timedelta(minutes=traffic.minute)

                    def operation(graph):
                        return graph.reconcile_projection(
                            records, scope=RECONCILIATION_SCOPE, observed_at=observed_at
                        )
                else:
                    records = traffic.batch()

                    def operation(graph):
                        return graph.ingest(records)

                expected = self.outcome(lambda: operation(reference))
                actual = self.outcome(lambda: operation(self.repository))
                context = f"seed {seed}, step {step}"
                self.assertEqual(actual, expected, context)
                if isinstance(expected, str):
                    rejected += 1
                    # A rejected batch leaves the database as it was.
                    reference = InMemoryStateGraphRepository.from_stored(**before)
                self.assertEqual(
                    contents(self.repository.dump()), contents(reference), context
                )
                lookup = traffic.lookup()
                self.assertEqual(
                    self.repository.find_entities(lookup),
                    reference.find_entities(lookup),
                    context,
                )
                entity_ids = [item["entity_id"] for item in reference.list_entities()]
                for _ in range(3 if entity_ids else 0):
                    scope = traffic.scope(entity_ids)
                    expected = self.outcome(lambda: reference.find_state_paths(scope))
                    self.assertEqual(
                        self.outcome(lambda: self.repository.find_state_paths(scope)),
                        expected,
                        context,
                    )
                    compared += not isinstance(expected, str) and len(expected.paths) > 1
        # The traffic must exercise the rules, not only agree on empty answers.
        self.assertGreater(rejected, 20)
        self.assertGreater(compared, 100)

    def test_repository_implements_every_port(self):
        for port in (
            StateGraphRepository,
            StateGraphHistoryRepository,
            StateGraphReconciliationRepository,
        ):
            self.assertIsInstance(self.repository, port)

    def assert_like_the_reference(self, batches, scopes):
        reference = InMemoryStateGraphRepository()
        for batch in batches:
            reference.ingest(batch)
            self.repository.ingest(batch)
        self.assertEqual(contents(self.repository.dump()), contents(reference))
        for scope in scopes:
            self.assertEqual(
                self.repository.find_state_paths(scope), reference.find_state_paths(scope)
            )

    @staticmethod
    def scope_around(*entity_ids, minutes=(0, 10)):
        return InvestigationScope(
            incident_id="inc-contract-1",
            seed_entity_ids=entity_ids,
            window=EvidenceWindow(at(minutes[0]), at(minutes[1])),
        )

    def test_a_state_that_returns_at_the_same_time_keeps_every_evidence(self):
        service = entity("logical", "cart", 0, 5, 1)
        key = service["entity_id"]
        states = ("healthy", "degraded", "healthy")
        self.assert_like_the_reference(
            [
                (service, snapshot(key, state, 5, number))
                for number, state in enumerate(states, start=10)
            ],
            [self.scope_around(key)],
        )
        stored = self.repository.list_snapshots(key)
        self.assertEqual([item["state"]["health"] for item in stored], list(states))
        self.assertEqual(stored[0]["snapshot_id"], stored[2]["snapshot_id"])

    def test_record_ids_shared_by_two_histories_stay_apart(self):
        first, second = (entity("logical", name, 0, 5, 1) for name in ("cart", "payment"))
        keys = (first["entity_id"], second["entity_id"])
        shared = {
            **snapshot(keys[1], "degraded", 3, 3),
            "snapshot_id": snapshot(keys[0], "healthy", 2, 2)["snapshot_id"],
        }
        call = relation(keys[0], keys[1], 2, 4)
        back = {**relation(keys[1], keys[0], 3, 5), "relation_id": call["relation_id"]}
        self.assert_like_the_reference(
            [
                (first, second, snapshot(keys[0], "healthy", 2, 2), call),
                (first, second, shared, back),
            ],
            [self.scope_around(key) for key in keys],
        )

    def test_times_finer_than_a_microsecond_select_like_the_rules(self):
        first, second = (entity("logical", name, 0, 5, 1) for name in ("cart", "payment"))
        fine = "2026-08-12T01:01:00.0000009Z"
        call = {
            **relation(first["entity_id"], second["entity_id"], 1, 2),
            "observed_at": fine,
            "valid_from": fine,
        }
        self.assert_like_the_reference(
            [(first, second, call)],
            [self.scope_around(first["entity_id"], minutes=(0, 1))],
        )

    def test_a_link_key_already_in_use_is_rejected(self):
        pod, placeholder = (entity(kind, "cart", 0, 5, 1) for kind in ("resource", "placeholder"))
        others = [entity("logical", name, 0, 5, 1) for name in ("cart", "payment")]
        identity = _resolution_identity(placeholder["entity_id"], pod["entity_id"])
        taken = {
            **relation(*(item["entity_id"] for item in others), 1, 2),
            "relation_key": stable_graph_id("relkey", identity),
        }
        reference = InMemoryStateGraphRepository()
        for graph in (reference, self.repository):
            graph.ingest((*others, taken))
            graph.ingest((placeholder,))
            with self.assertRaisesRegex(ContractViolation, "relation_key collision"):
                graph.ingest((pod,))

    def test_an_external_scope_need_not_be_text(self):
        identity = EntityIdentity.external(domain="payments", external_key="gateway")
        self.assert_like_the_reference(
            [
                (
                    {
                        **entity("logical", "gateway", 0, 5, 1),
                        "entity_id": identity.entity_id,
                        "identity": identity.to_contract(),
                        "domain": "payments",
                        "scope": {"namespace": {"region": "eu"}},
                    },
                )
            ],
            [self.scope_around(identity.entity_id)],
        )

    def test_coordinates_must_agree_with_the_identity(self):
        pod = entity("placeholder", "cart", 0, 5, 1)
        for changed in (
            {"entity_type": "Service"},
            {"name": "payment"},
            {"scope": {**pod["scope"], "cluster_id": "another"}},
        ):
            with self.assertRaisesRegex(ContractViolation, "coordinates"):
                self.repository.ingest(({**pod, **changed},))

    def test_concurrent_writers_do_not_lose_evidence(self):
        def write(number):
            self.repository.ingest((entity("logical", "cart", 0, 1, number),))

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(write, range(24)))
        (stored,) = self.repository.dump().list_entities()
        self.assertEqual(
            stored["evidence_ids"], [evidence_id(number) for number in range(24)]
        )

    def test_the_live_smoke_contract_holds_and_cleans_up(self):
        smoke.synthetic_reconciliation_smoke(
            self.repository, self.connect, now=START
        )
        self.assertFalse(any(contents(self.repository.dump()).values()))

    def test_the_live_smoke_reads_the_stored_graph(self):
        service = entity("logical", "cart", 0, 1, 1)
        pod = entity("resource", "cart", 0, 1, 2)
        ids = (service["entity_id"], pod["entity_id"])
        self.repository.ingest(
            (service, pod, snapshot(ids[1], "healthy", 0, 3), relation(*ids, 0, 4))
        )
        scope = {"cluster_id": CLUSTER, "namespace": NAMESPACE}
        self.assertEqual(
            smoke.graph_counts(self.connect, **scope),
            {"entities": 2, "snapshots": 1, "relations": 1},
        )
        self.assertEqual(smoke.logical_service_names(self.connect, **scope), ("cart",))
        self.assertEqual(smoke.relation_types(self.connect, **scope), ("CALLS",))

    def test_a_scope_reads_one_state_while_another_writer_commits(self):
        service, other = (entity("logical", name, 0, 1, 1) for name in ("cart", "payment"))
        self.repository.ingest((service,))
        with self.repository._reading() as cursor:
            cursor.execute("SELECT count(*) FROM stategraph_entities")
            self.assertEqual(cursor.fetchone()[0], 1)
            self.repository.ingest((other,))
            cursor.execute("SELECT count(*) FROM stategraph_entities")
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_pins_keep_history_until_they_expire(self):
        source, destination, unpinned = (
            entity("logical", name, 0, 9, number)
            for number, name in enumerate(("checkout", "payment", "cart"), start=1)
        )
        ids = [item["entity_id"] for item in (source, destination, unpinned)]
        self.repository.ingest(
            (
                source,
                destination,
                unpinned,
                snapshot(ids[0], "degraded", 2, 4),
                snapshot(ids[2], "degraded", 2, 5),
                relation(ids[0], ids[1], 2, 6, until=8),
                relation(ids[0], ids[2], 2, 7, until=8),
                event(ids[1], "Timeout", 4, 5, 8),
                event(ids[2], "Timeout", 4, 5, 9),
            )
        )
        self.repository.ingest(
            (
                source,
                unpinned,
                snapshot(ids[0], "healthy", 6, 10),
                snapshot(ids[2], "healthy", 6, 11),
            )
        )
        scope = InvestigationScope(
            incident_id="inc-contract-1",
            seed_entity_ids=(ids[0],),
            window=EvidenceWindow(at(0), at(10)),
        )
        with self.assertRaisesRegex(ContractViolation, "unknown Entities"):
            self.repository.pin_incident_history(
                scope, (f"ent-{'0' * 24}",), pinned_at=START
            )
        pinned_at = START + timedelta(minutes=11)
        first = self.repository.pin_incident_history(
            scope, (ids[1], ids[0]), pinned_at=pinned_at
        )
        self.assertEqual(first.entity_ids, tuple(sorted(ids[:2])))
        # Pinning again only ever extends what is kept.
        self.repository.pin_incident_history(
            InvestigationScope(
                incident_id="inc-contract-1",
                seed_entity_ids=(ids[0],),
                window=EvidenceWindow(at(9), at(9)),
            ),
            (ids[0],),
            pinned_at=pinned_at - timedelta(minutes=1),
        )

        self.assertEqual(
            self.counts(self.repository.prune_history(now=START + timedelta(hours=71))),
            (0, 0, 0, 0, 0),
        )
        self.assertEqual(
            self.counts(self.repository.prune_history(now=START + timedelta(days=4))),
            (0, 1, 1, 1, 0),
        )
        self.assertEqual(
            self.counts(self.repository.prune_history(now=pinned_at + timedelta(days=30))),
            (1, 1, 1, 1, 1),
        )
        # Open snapshots describe the present and keep their Entities.
        remaining = contents(self.repository.dump())
        self.assertEqual(
            {item["entity_id"] for item in remaining["entities"]}, {ids[0], ids[2]}
        )
        self.assertEqual(len(remaining["snapshots"]), 2)

    def test_prune_is_bounded_by_its_batch_size(self):
        self.repository.ingest(
            [entity("logical", f"service-{index}", 0, 1, index) for index in range(5)]
        )
        later = START + timedelta(days=4)
        self.assertEqual(
            [
                self.repository.prune_history(now=later, batch_size=2).unreferenced_entities
                for _ in range(4)
            ],
            [2, 2, 1, 0],
        )
        for size in (0, 10_001):
            with self.assertRaisesRegex(ValueError, "batch_size"):
                self.repository.prune_history(now=later, batch_size=size)

    @staticmethod
    def counts(result):
        return (
            result.expired_pins,
            result.snapshot_intervals,
            result.relation_intervals,
            result.event_aggregates,
            result.unreferenced_entities,
        )


class MigrationTests(PostgreSQLStateGraphTestCase):
    def schema(self, isolation="read committed"):
        import psycopg

        name = f"stategraph_migration_{uuid.uuid4().hex}"
        self._admin.execute(f"CREATE SCHEMA {name}")
        self.addCleanup(self._admin.execute, f"DROP SCHEMA {name} CASCADE")
        options = (
            f"-c search_path={name} "
            f"-c default_transaction_isolation={isolation.replace(' ', chr(92) + ' ')}"
        )
        return lambda: psycopg.connect(os.environ["POSTGRES_TEST_DSN"], options=options)

    def test_processes_that_start_together_apply_each_migration_once(self):
        for isolation in ("read committed", "repeatable read", "serializable"):
            with self.subTest(default=isolation):
                connect = self.schema(isolation)
                with ThreadPoolExecutor(max_workers=6) as executor:
                    applied = list(
                        executor.map(lambda _: apply_migrations(connect), range(6))
                    )
                self.assertEqual(sorted(map(bool, applied)), [False] * 5 + [True])

    def test_cycles_applied_to_an_earlier_store_are_forgotten(self):
        connect = self.schema()
        with tempfile.TemporaryDirectory() as directory:
            for path in DEFAULT_MIGRATIONS_DIR.glob("00[1-7]_*.sql"):
                shutil.copy(path, directory)
            apply_migrations(connect, Path(directory))
        with connect() as connection:
            connection.execute(
                """
                INSERT INTO stategraph_observation_cycles VALUES (
                    'cycle', 'request', 'scope', 'cluster', 'namespace', 'APPLIED',
                    now(), now(), now(), 1, '{}', '{}'
                )
                """
            )
        self.assertEqual(
            apply_migrations(connect),
            [
                "008_stategraph.sql",
                "009_incident_memory.sql",
                "010_recovery_actions.sql",
                "011_discovery.sql",
                "012_discovery_checkpoints.sql",
                "013_feedback.sql",
                "014_deployment_changes.sql",
                "015_memory_search.sql",
                "016_incident_groups.sql",
                "017_active_investigations.sql",
                "018_investigation_queue.sql",
                "019_investigation_outbox.sql",
            ],
        )
        with connect() as connection:
            (count,) = connection.execute(
                "SELECT count(*) FROM stategraph_observation_cycles"
            ).fetchone()
        self.assertEqual(count, 0)


class PostgreSQLReconcilerTests(PostgreSQLStateGraphTestCase):
    """The inventory reconciler's own expectations, on the persistent adapter."""

    test_intervals = (
        reconciliation.KubernetesStateGraphReconcilerTests.
        test_disappearance_closes_intervals_and_reappearance_opens_new_ones
    )
    test_partial_batch = (
        reconciliation.KubernetesStateGraphReconcilerTests.
        test_partial_provider_batch_cannot_retire_live_graph_state
    )

    def setUp(self):
        super().setUp()
        self.resources = reconciliation.inventory_resources()
        self.client = reconciliation.StaticInventoryClient(self.resources)
        self.observation_repository = (
            reconciliation.InMemoryStateGraphObservationRepository()
        )
        self.reconciler = KubernetesStateGraphReconciler(
            KubernetesInventoryProvider(self.client, cluster_id=reconciliation.CLUSTER_ID),
            self.repository,
            self.observation_repository,
            cluster_id=reconciliation.CLUSTER_ID,
        )


if __name__ == "__main__":
    unittest.main()
