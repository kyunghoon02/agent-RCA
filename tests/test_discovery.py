"""Contract and real PostgreSQL tests for temporal discovery ingestion."""

import io
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from incident_platform.discovery import (
    BatchConflict, DiscoveryRepository, DiscoveryScope, _graph, graph_diff, parse_batch,
)
from incident_platform.postgresql import apply_migrations
from tools.run_discovery import DiscoveryApplication

SCOPE = DiscoveryScope("production", "single-host", "app")
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
TOKEN = "test-token-" * 4


def at(minute):
    return START + timedelta(minutes=minute)


def base(minute):
    return {
        **SCOPE.__dict__, "batch_id": str(uuid4()), "observed_at": at(minute).isoformat(),
    }


def observation(minute):
    return {
        **base(minute),
        "apis": [
            {"service": "app-server", "operation": "GET /orders", "count": 3},
            {"service": "pay", "operation": "POST /pay", "count": 2},
        ],
        "edges": [{
            "source_service": "app-server", "source_operation": "GET /orders",
            "target_service": "pay", "target_operation": "POST /pay",
            "count": 2, "trace_count": 1,
        }],
    }


def declaration(minute, operations, complete=False, source="routes"):
    return {
        **base(minute), "service": "pay", "version": "v1", "source": source,
        "complete": complete, "operations": operations,
    }


def request(app, payload, path="/v1/discovery/batches", token=TOKEN):
    body = json.dumps(payload).encode()
    response = {}
    result = app({
        "REQUEST_METHOD": "POST", "PATH_INFO": path, "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)), "HTTP_AUTHORIZATION": "Bearer " + token,
        "wsgi.input": io.BytesIO(body),
    }, lambda status, headers: response.update(status=int(status.split()[0])))
    return response["status"], json.loads(b"".join(result))


class DiscoveryContractTest(unittest.TestCase):
    def test_rejects_invalid_batches(self):
        bad = observation(0)
        bad["apis"].pop()
        with self.assertRaises(ValueError):
            parse_batch(bad)
        bad = observation(0)
        bad["edges"][0]["trace_count"] = True
        with self.assertRaises(ValueError):
            parse_batch(bad)
        bad = observation(0)
        bad["observed_at"] = "2026-01-01T00:00:00+01:00"
        with self.assertRaises(ValueError):
            parse_batch(bad)
        with self.assertRaises(ValueError):
            parse_batch(declaration(0, [], True, "openapi"), declared=True)


@unittest.skipUnless(os.getenv("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class PostgreSQLDiscoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = "discovery_contract_" + uuid4().hex
        cls.admin = psycopg.connect(dsn, autocommit=True)
        cls.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cls.addClassCleanup(cls.admin.close)
        cls.addClassCleanup(
            cls.admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
        )
        cls.schema = schema
        cls.connect = staticmethod(
            lambda: psycopg.connect(dsn, options=f"-c search_path={schema}")
        )
        apply_migrations(cls.connect)

    def setUp(self):
        with self.connect() as connection:
            connection.execute("TRUNCATE discovery_batches, discovery_incident_selections, discovery_checkpoints")
        self.repository = DiscoveryRepository(self.connect)
        self.app = DiscoveryApplication(self.repository, SCOPE, TOKEN)

    def test_validated_wsgi_retry_conflict_scope_and_atomicity(self):
        batch = observation(0)
        self.assertEqual(request(self.app, batch, token="bad")[0], 401)
        self.assertEqual(request(self.app, {**batch, "namespace": "other"})[0], 403)
        bad = deepcopy(batch)
        bad["edges"][0]["target_service"] = "not-in-apis"
        self.assertEqual(request(self.app, bad)[0], 400)
        self.assertEqual(self.repository.graph(SCOPE, at(0))["apis"], [])
        self.assertEqual(request(self.app, batch)[0], 201)
        batch["apis"].reverse()
        self.assertEqual(request(self.app, batch)[0], 200)
        batch["apis"][0]["count"] += 1
        self.assertEqual(request(self.app, batch)[0], 409)
        self.assertEqual(self.repository.graph(SCOPE, at(0))["edges"][0]["observations"], 1)
        self.assertEqual(
            request(self.app, declaration(1, ["POST /pay"]), "/v1/discovery/declarations")[0],
            201,
        )


    def test_wsgi_entrypoint_serves_http_using_postgresql(self):
        from threading import Thread
        from unittest.mock import patch
        from urllib.request import Request, urlopen
        from wsgiref.simple_server import make_server

        from tools import run_discovery

        # Fresh lazy wrapper exercises the public application's initialization.
        app = run_discovery.LazyDiscoveryApplication()
        settings = {
            "DISCOVERY_TOKEN": TOKEN, "DISCOVERY_ENVIRONMENT": SCOPE.environment,
            "DISCOVERY_CLUSTER_ID": SCOPE.cluster_id, "DISCOVERY_NAMESPACE": SCOPE.namespace,
        }
        with patch.dict(os.environ, settings), patch.object(
            run_discovery, "connection_factory", return_value=self.connect
        ), make_server("127.0.0.1", 0, app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                batch = observation(4)
                req = Request(
                    f"http://127.0.0.1:{server.server_port}/v1/discovery/batches",
                    data=json.dumps(batch).encode(),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN},
                )
                with urlopen(req, timeout=5) as response:
                    self.assertEqual(response.status, 201)
                    self.assertEqual(json.load(response)["batch_id"], batch["batch_id"])
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(len(self.repository.graph(SCOPE, at(4))["edges"]), 1)

    def test_concurrent_retries_and_out_of_order_lifecycle(self):
        first, second, reappearance = [parse_batch(observation(minute)) for minute in (1, 2, 91)]
        self.repository.ingest(reappearance)
        self.repository.ingest(second)
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(self.repository.ingest, [first] * 12)), 1)
        for minute, operations, complete, source in (
            (0, ["POST /pay", "GET /unused"], False, "openapi"),
            (80, [], False, "routes"),
            (90, [], True, "routes"),
        ):
            self.repository.ingest(parse_batch(
                declaration(minute, operations, complete, source), declared=True
            ))
        edge = self.repository.graph(SCOPE, at(92))["edges"][0]
        self.assertEqual([row["state"] for row in edge["history"]],
                         ["FIRST_SEEN", "ACTIVE", "STALE", "RETIRED", "FIRST_SEEN"])
        self.assertEqual([row["since"] for row in edge["history"]], [at(m) for m in (1, 2, 62, 90, 91)])
        self.assertEqual(edge["count"], 6)
        self.assertEqual(edge["trace_count"], 3)
        self.assertEqual(self.repository.graph(SCOPE, at(89))["edges"][0]["state"], "STALE")
        difference = self.repository.diff(SCOPE, at(2), at(90))
        self.assertEqual(len(difference["edges"]["removed"]), 1)
        self.assertEqual(len(difference["apis"]["removed"]), 2)
        self.assertEqual(len(self.repository.diff(SCOPE, at(90), at(92))["edges"]["new"]), 1)
        self.assertEqual(len(self.repository.diff(SCOPE, at(0), at(2))["apis"]["unobserved"]), 1)
        conflict = deepcopy(first.body)
        conflict["edges"][0][-1] += 1
        with self.assertRaises(BatchConflict):
            self.repository.ingest(type(first)(first.scope, first.batch_id, first.observed_at, first.kind, conflict))

    @patch("incident_platform.discovery.CHECKPOINT_BATCHES", 4)
    def test_checkpoints_match_replay_with_legacy_data_and_read_only_role(self):
        import psycopg
        from psycopg import sql

        initial = [parse_batch(observation(minute)) for minute in (0, 1, 2, 3, 4, 5, 80, 100, 101)]
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO discovery_batches VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                [
                    (*batch.scope.values, batch.batch_id, batch.observed_at, batch.kind, json.dumps(batch.body))
                    for batch in initial
                ],
            )

        viewer_role = sql.Identifier("discovery_viewer_" + uuid4().hex)
        schema = sql.Identifier(self.schema)
        self.admin.execute(sql.SQL("CREATE ROLE {}").format(viewer_role))
        self.addCleanup(self.admin.execute, sql.SQL("DROP ROLE {}").format(viewer_role))
        self.addCleanup(self.admin.execute, sql.SQL("DROP OWNED BY {}").format(viewer_role))
        self.admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, viewer_role))
        self.admin.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, viewer_role))

        def connect_viewer():
            connection = psycopg.connect(
                os.environ["POSTGRES_TEST_DSN"],
                options=f"-c search_path={self.schema} -c default_transaction_read_only=on",
            )
            connection.execute(sql.SQL("SET ROLE {}").format(viewer_role))
            return connection

        viewer = DiscoveryRepository(connect_viewer)
        self.assertEqual(viewer.graph(SCOPE, at(5))["edges"][0]["observations"], 6)
        self.repository.backfill_checkpoints(SCOPE)
        self.repository.backfill_checkpoints(SCOPE)
        with self.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM discovery_checkpoints").fetchone()[0], 2)

        insertions = [
            parse_batch(declaration(3, [], True), declared=True),
            parse_batch(declaration(78, [], True), declared=True),
            parse_batch(declaration(81, ["POST /pay"], True), declared=True),
            parse_batch(observation(3)),
            parse_batch(observation(80)),
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(self.repository.ingest, insertions * 2)), len(insertions))

        with self.connect() as connection, connection.cursor() as cursor:
            events = self.repository._events(cursor, SCOPE, at(200))
            self.assertEqual(connection.execute("SELECT count(*) FROM discovery_checkpoints").fetchone()[0], 3)

        self.assertEqual(viewer.graph(SCOPE, at(79))["edges"][0]["state"], "RETIRED")
        self.assertEqual(viewer.graph(SCOPE, at(80))["edges"][0]["state"], "ACTIVE")
        for start, end in ((-1, 3), (3, 4), (4, 77), (77, 79), (79, 81), (81, 101), (101, 200)):
            before, after = _graph(events, at(start)), _graph(events, at(end))
            self.assertEqual(viewer.graph(SCOPE, at(start)), before)
            self.assertEqual(viewer.graph(SCOPE, at(end)), after)
            self.assertEqual(viewer.diff(SCOPE, at(start), at(end)), graph_diff(before, after))

    def test_worker_selection_uses_window_and_scope_then_freezes(self):
        incident = "inc-discovery-test"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO incidents VALUES (%s,%s,'COLLECTING',%s,%s,%s,'{}')
                   ON CONFLICT DO NOTHING""",
                (incident, incident, at(10), at(10), at(10)),
            )
        self.repository.ingest(parse_batch(observation(0)))
        self.repository.ingest(parse_batch(observation(51)))
        elsewhere = {**observation(10), "namespace": "elsewhere"}
        self.repository.ingest(parse_batch(elsewhere))
        available = self.repository.incident_selection(
            incident, SCOPE, "candidate", at(5), at(50), lambda edges: edges
        )
        self.assertEqual(available, [])
        self.repository.ingest(parse_batch(observation(10)))
        self.assertEqual(self.repository.incident_selection(
            incident, SCOPE, "candidate", at(5), at(50), lambda edges: ["changed"]
        ), [])
        self.assertEqual(self.repository.incident_selection(
            incident, SCOPE, "newer", at(5), at(50),
            lambda edges: [[edge["target_service"], edge["count"]] for edge in edges],
        ), [["pay", 2]])


    def test_discovered_dependency_runs_through_real_krca_pipeline(self):
        from dataclasses import replace
        from unittest.mock import patch

        from incident_platform.discovery_krca import KRCADiscovery
        from incident_platform.incidents import AlertmanagerIngestionService
        from tests import test_sli_rca_pipeline as pipeline

        fixture = pipeline.SLIRCAPipelineTests()
        fixture.reset()
        incident = AlertmanagerIngestionService(fixture.incidents).ingest(
            pipeline.alert_payload(pipeline.ERROR_ALERT), received_at=pipeline.NOW
        )[0].incident
        fixture.incident_id = incident["incident_id"]
        scope = DiscoveryScope("production", "bookstore-prod", "bookstore")
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO incidents VALUES (%s,%s,'COLLECTING',%s,%s,%s,'{}')
                   ON CONFLICT DO NOTHING""",
                (fixture.incident_id, fixture.incident_id, at(10), at(10), at(10)),
            )
            connection.execute(
                "DELETE FROM discovery_incident_selections WHERE incident_id = %s",
                (fixture.incident_id,),
            )
        configured_profile = fixture.adapter.profile("place-order")
        static_profile = replace(
            configured_profile, dependencies=configured_profile.dependencies[:1],
            resource_names=("storefront", "orders"),
        )
        for scope_override, observed in (
            (scope, pipeline.FIRED_AT - timedelta(minutes=1)),
            (scope, pipeline.NOW + timedelta(seconds=1)),
            (replace(scope, namespace="foreign"), pipeline.FIRED_AT),
        ):
            edges = configured_profile.dependencies[1:]
            # Only the payment edge occurs inside the worker's scope and window.
            edge = edges[0] if observed < pipeline.FIRED_AT else edges[1]
            self.repository.ingest(parse_batch({
                **scope_override.__dict__, "batch_id": str(uuid4()),
                "observed_at": observed.isoformat(),
                "apis": [
                    {"service": api.service, "operation": api.operation, "count": 2}
                    for api in (edge.parent, edge.child)
                ],
                "edges": [{
                    "source_service": edge.parent.service,
                    "source_operation": edge.parent.operation,
                    "target_service": edge.child.service,
                    "target_operation": edge.child.operation,
                    "count": 2, "trace_count": 2,
                }],
            }))
        worker = fixture.build_worker(
            pipeline.failing("storefront", "orders", "payments"),
            now=pipeline.NOW, oom_service=None,
        )
        discovery = KRCADiscovery(
            self.repository, scope, fixture.adapter, max_depth=4, max_services=10
        )
        worker._discovery = discovery
        worker._collection._discovery = discovery
        fixture.collection_work.enqueue(fixture.incident_id, available_at=pipeline.NOW)
        with patch.object(pipeline.incident_runtime, "_selected_krca_profile", return_value=static_profile):
            self.assertEqual(worker.process_one()["status"], "PROCESSED")
            fixture.localization_work.enqueue(fixture.incident_id, available_at=pipeline.NOW)
            localized = worker.process_one()
            self.assertEqual(localized["status"], "PROCESSED", localized)
        evidence = [
            item["facts"]["edge_id"] for item in fixture.incidents.list_evidence(fixture.incident_id)
            if "edge_id" in item["facts"]
        ]
        self.assertIn("storefront-orders", evidence)
        self.assertEqual(len([edge_id for edge_id in evidence if edge_id.startswith("discovery-")]), 1)
        _, report = fixture.analyze(localized)
        fixture.assert_no_proof(report)
