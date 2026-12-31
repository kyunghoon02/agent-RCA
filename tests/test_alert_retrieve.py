import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from tools import alert_retrieve as alert


class AlertRetrieveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "public").mkdir()
        self.write("history.jsonl", [
            {"id": doc_id, "text": f"history {doc_id}"} for doc_id in "abcde"
        ])
        self.write("public/alerts.jsonl", [
            {"case_id": case_id, "alert": "HTTP 502", "cause": "private-label"}
            for case_id in ("one", "two")
        ])
        self.write("public/observations.jsonl", [
            {"case_id": case_id, "logs": [{"service": "checkout", "message": "timeout"}],
             "metrics": [], "changes": [], "expected": "private-label"}
            for case_id in ("two", "one")
        ])

    def write(self, name, rows):
        (self.root / name).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )

    def test_query_is_bounded_and_represents_each_observation_group(self):
        observations = {
            "logs": [{"service": "frontend", "body": "a" * 4000}] * 100,
            "metrics": [{"service": "api", "value": 90}],
            "changes": [{"service": "db", "version": "v2"}],
            "cause": "private-label",
        }
        query = alert.query_text("http 502", observations)
        for value in ("http 502", "frontend", "api", "db", "90", "v2"):
            self.assertIn(value, query)
        self.assertNotIn("private-label", query)
        self.assertLessEqual(len(query), 2180)

    def test_real_lab_rankings_are_reused_with_one_embedding_per_unique_input(self):
        def respond(**kwargs):
            return SimpleNamespace(
                data=[SimpleNamespace(index=i, embedding=[1.0] * 1536)
                      for i in reversed(range(len(kwargs["input"])))],
                usage=SimpleNamespace(prompt_tokens=17, total_tokens=17),
            )

        client = Mock()
        client.embeddings.create.side_effect = respond
        constructor = Mock(return_value=client)
        with patch.dict("sys.modules", {"openai": SimpleNamespace(OpenAI=constructor)}):
            meter = alert.CachedEmbeddings()

        connection = MagicMock()
        connection.execute.return_value.fetchall.side_effect = [
            [("b", 0.8), ("a", 0.3), ("d", 0.2), ("e", 0.1)],
            [("c",), ("a",), ("e",), ("b",)],
            [("b", 0.8), ("a", 0.3), ("d", 0.2), ("e", 0.1)],
            [("c",), ("a",), ("e",), ("b",)],
        ] * 2
        rows, measurements = alert.retrieve(self.root, connection, meter)

        constructor.assert_called_once_with(timeout=300.0, max_retries=0)
        calls = client.embeddings.create.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].kwargs["model"], "text-embedding-3-small")
        (query,) = calls[1].kwargs["input"]
        self.assertIn("checkout", query)
        self.assertNotIn("private-label", query)
        self.assertIn("checkout", connection.execute.call_args_list[1].args[1][0])
        self.assertIn("<=>", connection.execute.call_args_list[2].args[0])
        self.assertEqual(
            [(row["case_id"], row["method"], [hit["id"] for hit in row["hits"]])
             for row in rows],
            [(case_id, method, ids) for case_id in ("one", "two") for method, ids in (
                ("keyword", ["b", "a", "d"]),
                ("vector", ["c", "a", "e"]),
                ("hybrid", ["a", "b", "e"]),
            )],
        )
        self.assertEqual(rows[0]["hits"][0], {"id": "b", "text": "history b"})
        self.assertEqual(measurements["index_embedding"]["prompt_tokens"], 17)
        self.assertEqual(measurements["query_embedding"]["total_tokens"], 17)
        self.assertEqual(measurements["query_embedding"]["requests"], 1)
        self.assertGreaterEqual(measurements["query_embedding"]["api_ms"], 0)
        self.assertTrue(all(row["search_ms"] >= 0 for row in measurements["searches"]))

    def test_keyword_cli_writes_outputs_without_openai_or_vector_column(self):
        psycopg = MagicMock()
        connection = psycopg.connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.return_value = [("a", 1.0)]
        with (
            patch.dict("sys.modules", {"psycopg": psycopg}),
            patch.dict(os.environ, {"PGVECTOR_TEST_DSN": "mock"}),
            patch.object(alert, "CachedEmbeddings") as embeddings,
        ):
            alert.main(["--root", str(self.root), "--keyword-only"])
        embeddings.assert_not_called()
        psycopg.connect.assert_called_once_with("mock")
        self.assertNotIn("embedding", connection.execute.call_args_list[0].args[0])
        rows = list(alert.read_jsonl(self.root / "retrieval.jsonl"))
        self.assertEqual([row["method"] for row in rows], ["keyword", "keyword"])
        measurements = json.loads(
            (self.root / "retrieval_measurements.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(measurements["model"])
        self.assertEqual(measurements["query_embedding"], {})


if __name__ == "__main__":
    unittest.main()
