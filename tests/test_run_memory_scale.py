import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from tools import run_memory_scale as scale


def row(doc_id, project="p", service="s"):
    return dict(id=doc_id, text=f"text {doc_id}", project=project, service=service, verified=True)


class MemoryScaleTests(unittest.TestCase):
    def test_public_input_uses_case_id_and_requires_boolean_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alerts.jsonl"
            path.write_text(json.dumps({
                **row("unused"), "case_id": "case1", "verified": "true", "label": "private",
            }), encoding="utf-8")
            (record,) = scale.read_rows(path, history=True, alerts=True)
        self.assertEqual(record, {**row("case1"), "text": "text unused", "verified": False})

    def test_sql_scopes_candidates_before_limiting_exact_rankings(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("match",)]
        index = scale.Index(db, [], {})
        query = dict(id="q", text="Timeout api-42 timeout", project="p", service="s")

        self.assertEqual(index.keyword(100, query), ["match"])
        keyword_sql, keyword_args = db.execute.call_args.args
        self.assertIn("ts_rank", keyword_sql)
        self.assertEqual(keyword_args, ("'api-42' | 'timeout'", 100, "p", "s", scale.DEPTH))

        self.assertEqual(index.vector(100, query, [1.0]), ["match"])
        vector_sql, vector_args = db.execute.call_args.args
        self.assertIn("ORDER BY embedding <=>", vector_sql)
        self.assertEqual(vector_args, (100, "p", "s", "[1.0]", scale.DEPTH))
        for sql in (keyword_sql, vector_sql):
            self.assertIn("WHERE ordinal < %s AND project = %s AND service = %s AND verified IS TRUE",
                          sql)
            self.assertLess(sql.index("WHERE"), sql.index("LIMIT"))

    def test_benchmark_uses_prefixes_fuses_ranks_and_exports_alert_hits(self):
        docs = [(0, row("a")), (99, row("b")), (100, row("c")), (999, row("d"))]
        index = Mock()
        index.keyword.side_effect = lambda size, _: [
            doc["id"] for ordinal, doc in docs if ordinal < size
        ]
        index.vector.side_effect = lambda size, *_: list(reversed(index.keyword(size, None)))
        assess = Mock(side_effect=lambda _, text, **kwargs: SimpleNamespace(
            decision={"text a": "reject", "text b": "review"}.get(text, "accept")
        ))
        query = row("q")
        alert = row("alert")
        results, retrieval = io.StringIO(), io.StringIO()

        timings = scale.benchmark(
            index, docs, [query], [alert], scale.METHODS,
            {query["text"]: [1], alert["text"]: [2]}, assess, results, retrieval,
        )

        records = {
            (r["id"], r["size"], r["method"]): r
            for r in map(json.loads, results.getvalue().splitlines())
        }
        self.assertEqual(len(records), 24)
        self.assertEqual(records["q", 0, "keyword"]["raw"], [])
        self.assertEqual(records["q", 100, "keyword"]["raw"], ["a", "b"])
        self.assertEqual(records["q", 100, "keyword"]["gated"], [])
        self.assertEqual(records["q", 5000, "keyword"]["raw"], ["a", "b", "c"])
        self.assertEqual(records["q", 5000, "keyword"]["candidates"], ["a", "b", "c", "d"])
        self.assertEqual(records["q", 5000, "keyword"]["gated"], ["c", "d"])
        self.assertEqual(records["q", 5000, "hybrid"]["raw"], ["a", "d", "b"])
        self.assertEqual(records["q", 5000, "hybrid"]["candidates"], ["a", "d", "b", "c"])
        self.assertEqual(records["q", 5000, "hybrid"]["gated"], ["d", "c"])
        self.assertEqual(timings[5000]["hybrid"]["rows"], 2)
        self.assertEqual(assess.call_args.kwargs, {"service": "s", "verified": True})
        exported = list(map(json.loads, retrieval.getvalue().splitlines()))
        self.assertEqual([r["method"] for r in exported], list(scale.METHODS))
        self.assertTrue(all(r["case_id"] == "alert" for r in exported))
        self.assertEqual(exported[0]["hits"], [
            {"id": "c", "text": "text c"}, {"id": "d", "text": "text d"},
        ])
        self.assertTrue(all(call.args[0] > 0 for call in index.keyword.call_args_list))

    def test_null_service_alert_skips_ranking_and_assessment(self):
        index, assess = Mock(), Mock()
        results, retrieval = io.StringIO(), io.StringIO()
        alert = row("alert", service=None)
        scale.benchmark(index, [(0, row("doc", service=None))], [], [alert],
                        scale.METHODS, {}, assess, results, retrieval)
        index.keyword.assert_not_called()
        index.vector.assert_not_called()
        assess.assert_not_called()
        for record in map(json.loads, results.getvalue().splitlines()):
            self.assertEqual([record[key] for key in ("candidates", "raw", "gated")], [[], [], []])
        self.assertEqual(list(map(json.loads, retrieval.getvalue().splitlines())), [
            dict(case_id="alert", method=method, hits=[]) for method in scale.METHODS
        ])

    def test_null_service_is_allowed_only_for_alert_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.jsonl"
            path.write_text(json.dumps(row("alert", service=None)), encoding="utf-8")
            self.assertIsNone(scale.read_rows(path, alerts=True)[0]["service"])
            for options in ({}, {"history": True}):
                with self.subTest(options=options):
                    with self.assertRaisesRegex(ValueError, "nonempty string fields"):
                        scale.read_rows(path, **options)

    def test_full_cli_skips_embeddings_for_null_service_alert(self):
        db, driver = MagicMock(), MagicMock()
        driver.connect.return_value.__enter__.return_value = db
        relevance = SimpleNamespace(assess=Mock())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, record in (
                ("history.jsonl", row("doc")),
                ("queries.jsonl", row("other", service="other")),
                ("alert_queries.jsonl", {**row("unused", service=None), "case_id": "alert"}),
            ):
                (root / name).write_text(json.dumps(record), encoding="utf-8")
            with (
                patch.dict(sys.modules, {"psycopg": driver, "incident_platform.relevance": relevance}),
                patch.dict(scale.os.environ, {"PGVECTOR_TEST_DSN": "mock"}),
                patch.object(sys, "argv", ["runner", "--root", directory, "--allow-openai"]),
                patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
                patch.object(scale, "SIZES", (0, 1)),
                patch.object(scale, "embeddings", wraps=scale.embeddings) as embed,
            ):
                scale.main()
                self.assertEqual(json.loads(stdout.getvalue())["api_usage"]["requests"], 0)
                self.assertEqual(embed.call_args.args[1], [])
            hits = (root / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(list(map(json.loads, hits)), [
                dict(case_id="alert", method=method, hits=[]) for method in scale.METHODS
            ])

    def test_gate_uses_absolute_cosine_only_when_vectors_are_supplied(self):
        query = row("q")
        doc = row("d")
        assess = Mock(return_value=SimpleNamespace(decision="review"))
        scale.gate(query, ["d"], {"d": doc}, assess)
        self.assertNotIn("semantic_cosine", assess.call_args.kwargs)
        vectors = {query["text"]: [3.0, 4.0], doc["text"]: [2.0, 0.0]}
        scale.gate(query, ["d"], {"d": doc}, assess, vectors=vectors)
        self.assertAlmostEqual(assess.call_args.kwargs["semantic_cosine"], 0.6)

    def test_gate_examines_at_most_ten_and_preserves_ranking(self):
        ranking = [str(n) for n in range(11)]
        docs = {key: row(key) for key in ranking}
        assess = Mock(side_effect=lambda _, text, **kw: SimpleNamespace(
            decision="accept" if text in ("text 8", "text 10") else "review"
        ))
        self.assertEqual(scale.gate(row("q"), ranking, docs, assess), ["8"])
        self.assertEqual(assess.call_count, 10)

    def test_cache_resumes_completed_batches_and_tracks_reported_usage(self):
        client = MagicMock()
        create = client.__enter__.return_value.embeddings.create
        response = SimpleNamespace(
            data=[SimpleNamespace(index=1, embedding=[2]), SimpleNamespace(index=0, embedding=[1])],
            usage=SimpleNamespace(prompt_tokens=17, total_tokens=19),
        )
        create.side_effect = [response, RuntimeError("interrupted")]
        factory = Mock(return_value=client)
        with tempfile.TemporaryDirectory() as directory, patch.object(scale, "BATCH", 2):
            path = Path(directory) / "cache.sqlite3"
            with scale.closing(sqlite3.connect(path)) as cache:
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    scale.embeddings(cache, ["a", "b", "a", "c"], factory)
            with scale.closing(sqlite3.connect(path)) as cache:
                create.side_effect = None
                create.return_value = SimpleNamespace(
                    data=[SimpleNamespace(index=0, embedding=[3])],
                    usage=SimpleNamespace(prompt_tokens=7, total_tokens=8),
                )
                vectors, usage = scale.embeddings(cache, ["a", "b", "a", "c"], factory)
                self.assertEqual(vectors, {"a": [1], "b": [2], "c": [3]})
                self.assertEqual(usage, dict(requests=1, inputs=1, prompt_tokens=7, total_tokens=8))
                create.assert_called_with(model=scale.MODEL, input=["c"])
                factory.reset_mock()
                _, usage = scale.embeddings(cache, ["a", "b", "c"], factory)
                factory.assert_not_called()
                self.assertTrue(all(value == 0 for value in usage.values()))

    def test_openai_opt_in_is_required_before_reading_inputs(self):
        with (
            patch.object(scale.sys, "argv", ["runner", "--root", "."]),
            patch.object(scale.sys, "stderr", new_callable=io.StringIO) as stderr,
            patch.object(scale, "read_rows") as reader,
            self.assertRaises(SystemExit) as error,
        ):
            scale.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--allow-openai is required", stderr.getvalue())
        reader.assert_not_called()

    def test_keyword_cli_keeps_history_ordinals_and_skips_other_scopes(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [("match",)]
        driver = MagicMock()
        driver.connect.return_value.__enter__.return_value = db
        relevance = SimpleNamespace(assess=Mock(return_value=SimpleNamespace(decision="accept")))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = {
                "history.jsonl": [
                    row("wrong-project", project="other"),
                    row("wrong-service", service="other"),
                    {**row("unverified"), "verified": False},
                    row("match"),
                ],
                "queries.jsonl": [row("q")],
                "alert_queries.jsonl": [{**row("unused"), "case_id": "case"}],
            }
            for name, rows in inputs.items():
                (root / name).write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            with (
                patch.dict(sys.modules, {"psycopg": driver, "incident_platform.relevance": relevance}),
                patch.dict(scale.os.environ, {"PGVECTOR_TEST_DSN": "mock"}),
                patch.object(sys, "argv", ["runner", "--root", directory, "--keyword-only"]),
                patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
                patch.object(scale, "SIZES", (0, 1, 3, 4)),
                patch.object(scale, "embeddings") as embed,
            ):
                scale.main()
                embed.assert_not_called()
                self.assertEqual(json.loads(stdout.getvalue())["api_usage"]["total_tokens"], 0)
            records = (root / "results.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(records), 8)
            self.assertTrue(all(not json.loads(line)["raw"] for line in records[:6]))
            self.assertEqual(json.loads(records[-1])["gated"], ["match"])
            self.assertEqual(json.loads((root / "retrieval.jsonl").read_text(encoding="utf-8")), {
                "case_id": "case", "method": "keyword", "hits": [{"id": "match", "text": "text match"}],
            })
            inserted = db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
            self.assertEqual([entry[:2] for entry in inserted], [(3, "match")])


if __name__ == "__main__":
    unittest.main()
