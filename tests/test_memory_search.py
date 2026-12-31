"""Indexed Viewer memory search against an isolated PostgreSQL schema."""

import os
import unittest
from unittest.mock import Mock
from uuid import uuid4

from incident_platform.errors import KnowledgeRepositoryError
from incident_platform.postgresql import apply_migrations
from incident_platform.viewer_extensions import ViewerExtensions


@unittest.skipUnless(os.getenv("POSTGRES_TEST_DSN"), "requires POSTGRES_TEST_DSN")
class MemorySearchTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"memory_search_{uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.admin = admin
        self.connect = lambda: psycopg.connect(dsn, options=f"-c search_path={schema},public")
        apply_migrations(self.connect)

    def insert(self, key, title, content, *, service="api", status="approved", future=False):
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO incident_memories
                    (incident_id, reference_document_id, revision, review_status,
                     cluster_id, namespace, service, occurred_at, reviewed_at, title,
                     content, content_hash, document)
                VALUES (%s, %s, 1, %s, 'local', 'prod', %s, '2025-01-01',
                        CASE WHEN %s THEN CURRENT_TIMESTAMP + interval '1 day'
                             ELSE '2025-01-02' END,
                        %s, %s, %s, jsonb_build_object('incident_id', %s::text))
                """,
                (key, f"ref-{key}", status, service, future, title, content,
                 "sha256:" + "a" * 64, key),
            )

    def search(self, query, embedder=None, limit=20):
        viewer = ViewerExtensions(self.connect, embedder)
        return [
            row["incident_id"]
            for row in viewer.search_memory("local", "prod", "api", query, limit)["matches"]
        ]

    def test_literal_scoring_short_queries_and_scope(self):
        self.insert("title", "연결장애 POOL_%", "retry only")
        self.insert("content", "Network", "연결장애 pool_%")
        self.insert("false-positive", "연결장", "poolABC")
        self.insert("retired", "연결장애 Pool_%", "retry", status="retired")
        self.insert("draft", "연결장애 Pool_%", "retry", status="draft")
        self.insert("other-service", "연결장애 Pool_%", "retry", service="worker")
        self.insert("future-review", "연결장애 Pool_%", "retry", future=True)

        for term in ("결장애", "결장", "애", "pool_%", "%", "_%", "POOL_% pool_%"):
            with self.subTest(term=term):
                expected = ["title", "content"]
                if term == "결장":
                    expected.insert(0, "false-positive")
                self.assertEqual(self.search(term), expected)
        self.assertEqual(self.search("pool_%", limit=1), ["title"])
        self.assertEqual(self.search("  "), [])

        with self.connect() as connection:
            connection.execute(
                "UPDATE incident_memories SET review_status = 'retired' WHERE incident_id = 'title'"
            )
            connection.execute(
                "UPDATE incident_memories SET content = 'restored' WHERE incident_id = 'content'"
            )
        self.assertEqual(self.search("pool_%"), [])
        self.assertEqual(self.search("restore"), ["content"])

    def test_optional_reranking_and_fallback(self):
        self.insert("title", "pool error", "retry")
        self.insert("content", "Network", "pool error")
        self.insert("retired", "pool error", "retry", status="retired")
        expected = ["title", "content"]
        embedder = Mock()
        vector_available = self.admin.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')"
        ).fetchone()[0]
        if not vector_available:
            self.assertEqual(self.search("pool", embedder=embedder), expected)
            embedder.embed.assert_not_called()
            return

        self.admin.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
        embedder.embed.side_effect = KnowledgeRepositoryError("local Ollama unavailable")
        self.assertEqual(self.search("pool", embedder=embedder), expected)
        embedder.embed.assert_called_once()
        embedder.embed.side_effect = None
        embedder.embed.return_value = ((1.0, 0.0), (0.0, 1.0), (1.0, 0.0))
        self.assertEqual(self.search("pool", embedder=embedder, limit=1), ["content"])
        self.assertEqual(
            embedder.embed.call_args.args[0], ["pool", "pool error\nretry", "Network\npool error"]
        )
        embedder.embed.return_value = ((1.0, 0.0), (0.0, 1.0), (1.0,))
        self.assertEqual(self.search("pool", embedder=embedder), expected)

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO incident_memories (
                    incident_id, reference_document_id, revision, review_status,
                    cluster_id, namespace, service, occurred_at, reviewed_at, title,
                    content, content_hash, document
                )
                SELECT 'extra-' || n, 'extra-ref-' || n, 1, 'approved',
                       'local', 'prod', 'api', '2025-01-01', '2025-01-02',
                       'pool', repeat('a', 1500), 'sha256:' || repeat('a', 64),
                       jsonb_build_object('incident_id', 'extra-' || n)
                FROM generate_series(1, 22) AS n
                """
            )
        embedder.embed.return_value = ((1.0, 0.0),) * 16
        lexical = self.search("pool")
        self.assertEqual(len(lexical), 20)
        self.assertEqual(self.search("pool", embedder=embedder), lexical)
        self.assertEqual(len(embedder.embed.call_args.args[0]), 16)
        self.assertTrue(all(len(text) <= 1201 for text in embedder.embed.call_args.args[0]))
