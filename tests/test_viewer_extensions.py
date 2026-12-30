"""Wire contracts for the four PostgreSQL-backed Viewer extensions."""

import json
import os
import unittest
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4
from wsgiref.simple_server import make_server

from incident_platform.postgresql import apply_migrations
from tools.run_incident_viewer import ViewerRuntimeConfig, build_application


TOKEN = "viewer-extensions-test-token"
PASSWORD = "viewer-local-integration-password"
INCIDENT = "inc-viewer-contract"
MEMORY = "/api/v1/memory/search"
GRAPH = "/api/v1/discovery/graph"
DIFF = "/api/v1/discovery/diff"
RECOVERY = f"/api/v1/incidents/{INCIDENT}/recovery"
SCOPE = {"cluster_id": "test", "namespace": "app"}
DISCOVERY = {**SCOPE, "environment": "prod"}
BEFORE = "2025-01-01T00:00:00Z"
AFTER = "2025-01-01T01:10:00+01:00"


@unittest.skipUnless(os.getenv("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class PostgreSQLViewerExtensionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.types.json import Jsonb

        dsn = os.environ["POSTGRES_TEST_DSN"]
        name = "viewer_contract_" + uuid4().hex
        identifier = sql.Identifier(name)
        admin = psycopg.connect(dsn, autocommit=True)
        cls.addClassCleanup(admin.close)
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            identifier, sql.Literal(PASSWORD)
        ))
        cls.addClassCleanup(admin.execute, sql.SQL("DROP ROLE {}").format(identifier))
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        cls.addClassCleanup(
            admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(identifier)
        )
        admin.execute(sql.SQL("ALTER ROLE {} SET search_path TO {}").format(identifier, identifier))

        def connect():
            return psycopg.connect(dsn, options=f"-c search_path={name}")

        apply_migrations(connect)
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(identifier, identifier))
        admin.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(
            identifier, identifier
        ))

        with connect() as db:
            for key, namespace, service, status, title, content in (
                ("title", "app", "checkout", "approved", "Pool timeout", "pool"),
                ("content", "app", "checkout", "approved", "Request failure", "pool timeout"),
                ("other", "app", "checkout", "approved", "Unrelated", "unrelated"),
                ("retired", "app", "checkout", "retired", "Pool timeout", "pool"),
                ("draft", "app", "checkout", "draft", "Pool timeout", "pool"),
                ("namespace", "elsewhere", "checkout", "approved", "Pool timeout", "pool"),
                ("service", "app", "payments", "approved", "Pool timeout", "pool"),
            ):
                db.execute(
                    """INSERT INTO incident_memories VALUES
                       (%s, %s, 1, %s, 'test', %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (key, f"ref-{key}", status, namespace, service, BEFORE, AFTER,
                     title, content, "sha256:" + "a" * 64, Jsonb({"incident_id": key})),
                )
            db.execute(
                """INSERT INTO incidents VALUES
                   (%s, 'viewer-fixture', 'OPEN', %s, %s, %s, '{}'::jsonb),
                   ('inc-viewer-empty', 'viewer-empty', 'OPEN', %s, %s, %s, '{}'::jsonb)""",
                (INCIDENT, BEFORE, BEFORE, BEFORE, BEFORE, BEFORE, BEFORE),
            )
            for action_id, performed_at, retracted_at, verdict in (
                ("action-1", BEFORE, None, "NOT_RECOVERED"),
                ("action-2", AFTER, None, "RECOVERED"),
                ("action-3", AFTER, AFTER, "NOT_RECOVERED"),
            ):
                db.execute(
                    "INSERT INTO recovery_actions VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (action_id, INCIDENT, performed_at, performed_at, Jsonb({"action_id": action_id}),
                     retracted_at, "operator" if retracted_at else None,
                     "superseded" if retracted_at else None),
                )
                db.execute(
                    """INSERT INTO recovery_verifications (action_id, state, available_at, completed_at)
                       VALUES (%s, 'COMPLETED', %s, %s)""",
                    (action_id, performed_at, performed_at),
                )
                db.execute(
                    """INSERT INTO recovery_checks (action_id, verdict, checked_at, document)
                       VALUES (%s, %s, %s, %s)""",
                    (action_id, verdict, performed_at, Jsonb({"verdict": verdict})),
                )
            db.execute(
                """INSERT INTO discovery_batches VALUES
                   ('prod','test','app',%s,%s,'observed',%s)""",
                (uuid4(), AFTER, Jsonb({
                    "apis": [["checkout", "GET /", 1], ["db", "query", 1], ["other", "GET /", 1]],
                    "edges": [["checkout", "GET /", "db", "query", 1, 1]],
                })),
            )

        settings = conninfo_to_dict(dsn)
        cls.config = ViewerRuntimeConfig(
            TOKEN, 8 * 1024 * 1024, settings.get("host", "localhost"),
            int(settings.get("port", 5432)), admin.info.dbname, name, PASSWORD,
        )
        cls.server = cls.start_server(cls.config)

    @classmethod
    def start_server(cls, config):
        server = make_server("127.0.0.1", 0, build_application(config))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(server.shutdown)
        return server

    def get(self, path, *, params=None, token=TOKEN, method="GET", server=None):
        server = server or self.server
        if params is not None:
            path += "?" + urlencode(params)
        request = Request(
            f"http://127.0.0.1:{server.server_port}{path}", method=method,
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return response.status, json.load(response)

    def test_memory_ranks_and_filters_current_cases(self):
        params = {**SCOPE, "service": "checkout", "query": "pool timeout"}
        status, body = self.get(MEMORY, params=params)
        self.assertEqual(status, 200)
        self.assertEqual([row["incident_id"] for row in body["matches"]], ["title", "content"])
        self.assertEqual(self.get(MEMORY, params={**params, "limit": 1})[1]["matches"], body["matches"][:1])
        self.assertEqual(self.get(MEMORY, params={**params, "query": "%"})[1]["matches"], [])

    def test_discovery_returns_as_of_and_filtered_diff(self):
        params = {**DISCOVERY, "service": "checkout"}
        self.assertEqual(self.get(GRAPH, params={**params, "as_of": BEFORE})[1]["edges"], [])
        status, graph = self.get(GRAPH, params={**params, "as_of": AFTER})
        self.assertEqual(status, 200)
        self.assertEqual(graph["as_of"], "2025-01-01T00:10:00Z")
        self.assertEqual([api["service"] for api in graph["apis"]], ["checkout", "db"])
        self.assertEqual(graph["edges"][0]["target_service"], "db")
        status, diff = self.get(DIFF, params={**params, "start": BEFORE, "end": AFTER})
        self.assertEqual(status, 200)
        self.assertEqual(diff["edges"]["new"], graph["edges"])
        self.assertEqual(diff["apis"]["new"], graph["apis"])
        self.assertEqual(self.get(DIFF, params={**params, "start": AFTER, "end": BEFORE})[0], 400)

    def test_recovery_distinguishes_unknown_and_ignores_retracted_verdict(self):
        status, body = self.get(RECOVERY)
        self.assertEqual(status, 200)
        self.assertTrue(body["recovered"])
        self.assertEqual(body["verdict"], "RECOVERED")
        self.assertEqual(len(body["history"]), 3)
        self.assertEqual(body["history"][0]["verification"]["checks"][0]["verdict"], "NOT_RECOVERED")
        self.assertIsNotNone(body["history"][-1]["retraction"])
        self.assertIsNone(self.get("/api/v1/incidents/inc-viewer-empty/recovery")[1]["recovered"])
        self.assertEqual(self.get("/api/v1/incidents/inc-viewer-missing/recovery")[0], 404)

    def test_transport_rejects_invalid_requests_before_querying(self):
        for path in (GRAPH, DIFF, MEMORY, RECOVERY):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, token="bad")[0], 401)
                self.assertEqual(self.get(path, method="POST")[0], 405)
        for query in ("", "x=y", "cluster_id=a&cluster_id=b", "query=%GG", "query=%FF"):
            self.assertEqual(self.get(f"{MEMORY}?{query}")[0], 400)
        self.assertEqual(self.get(RECOVERY + "?limit=1")[0], 400)
        params = {**SCOPE, "service": "checkout"}
        for query, limit in (("x", 0), ("x", 21), (" ", 5), ("a" * 257, 5)):
            self.assertEqual(self.get(MEMORY, params={**params, "query": query, "limit": limit})[0], 400)
        self.assertEqual(self.get(GRAPH, params={**DISCOVERY, "as_of": "2025-01-01"})[0], 400)

    def test_success_body_is_subject_to_existing_size_limit(self):
        from dataclasses import replace

        server = self.start_server(replace(self.config, max_response_bytes=1024))
        self.assertEqual(
            self.get(DIFF, params={**DISCOVERY, "start": BEFORE, "end": AFTER}, server=server)[0],
            413,
        )
