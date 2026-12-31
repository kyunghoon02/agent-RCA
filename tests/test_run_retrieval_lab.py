import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools import run_retrieval_lab as lab


class RetrievalLabTests(unittest.TestCase):
    def test_truth_fields_do_not_enter_retrieval_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queries.jsonl"
            path.write_text(
                '{"id":"q","text":"query","kind":"negative","relevant":["d"],"cause":"truth"}\n',
                encoding="utf-8",
            )
            self.assertEqual(lab.records(path), [("q", "query")])

    def test_gate_requires_unique_identifier_and_rank_gap(self):
        index = lab.Index.__new__(lab.Index)
        index.document_tokens = {"first": {"http-503", "failure"}}
        index.frequency = {"http-503": 1, "failure": 1}
        self.assertTrue(index.confident({"http-503"}, [("first", 0.9), ("next", 0.5)]))
        self.assertFalse(index.confident({"http-503"}, [("first", 0.9), ("next", 0.8)]))
        self.assertFalse(index.confident({"failure"}, [("first", 0.9)]))
        index.frequency["http-503"] = 2
        self.assertFalse(index.confident({"http-503"}, [("first", 0.9)]))

    def test_benchmark_embeds_each_needed_method_and_fuses_by_rank(self):
        provider = Mock()
        provider.embed.return_value = ((1.0, 0.0),)
        index = Mock()
        index.lexical.return_value = [("b", 0.8), ("a", 0.3), ("d", 0.2)]
        index.vector.return_value = ["c", "a", "e", "b"]
        index.confident.side_effect = [True, False]
        meter = lab.Meter(provider)
        output = io.StringIO()
        timing = lab.benchmark(index, meter, [("q1", "same"), ("q2", "same")], output)
        rows = {(row["id"], row["method"]): row
                for row in map(json.loads, output.getvalue().splitlines())}
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows["q1", "conditional"]["ids"], ["b", "a", "d"])
        self.assertFalse(rows["q1", "conditional"]["embedded"])
        self.assertEqual(rows["q2", "conditional"]["ids"], ["a", "b", "c"])
        self.assertEqual(rows["q2", "conditional"]["ids"], rows["q2", "hybrid"]["ids"])
        self.assertTrue(rows["q2", "conditional"]["embedded"])
        self.assertEqual(rows["q1", "vector"]["ids"], ["c", "a", "e"])
        self.assertEqual(meter.counts, {"requests": 5, "inputs": 5})
        self.assertEqual(timing["lexical"]["rows"], 2)
        self.assertTrue(all(row["ms"] >= 0 for row in rows.values()))

    def test_openai_requires_opt_in_before_provider_construction(self):
        with (
            patch.dict(lab.os.environ, {"KNOWLEDGE_EMBEDDING_PROVIDER": "openai"}, clear=True),
            patch.object(lab.sys, "argv", ["run", "--data", ".", "--output", "results"]),
            patch.object(lab, "embedding_provider_from_environment") as factory,
            patch.object(lab.sys, "stderr", new_callable=io.StringIO) as stderr,
            self.assertRaises(SystemExit) as error,
        ):
            lab.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--allow-openai is required", stderr.getvalue())
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
