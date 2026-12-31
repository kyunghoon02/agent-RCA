import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import score_retrieval_lab as score


def write_rows(path, rows):
    path.write_text("".join(score.dump(row) + "\n" for row in rows), encoding="utf-8")


class CharacterEncoding:
    def encode_ordinary(self, text):
        return text


class RetrievalLabTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "out"
        self.runs = self.root / "runs.jsonl"
        self.docs = [{"id": "a", "text": "복구", "cause": "cause-a"},
                     {"id": "b", "text": "other", "cause": "cause-b"}]
        self.queries = [
            {"id": str(i), "text": f"질문 {i}", "kind": f"k{i // 20}",
             "relevant": ["a"] if i < 60 else [], "cause": "cause-a" if i < 60 else None}
            for i in range(80)
        ]
        self.rows = [
            {"id": query["id"], "method": method, "ms": 10 * index,
             "ids": ["b", "a"] if query["cause"] else [],
             "embedded": method != "lexical"}
            for query in self.queries for index, method in enumerate(score.METHODS)
        ]
        write_rows(self.root / "docs.jsonl", self.docs)
        write_rows(self.root / "queries.jsonl", self.queries)
        write_rows(self.runs, self.rows)

    def report(self):
        return json.loads((self.out / "summary.json").read_text(encoding="utf-8"))

    def test_metrics_and_byte_reproducibility_after_input_reordering(self):
        with patch.object(score, "offline_encoding", return_value=CharacterEncoding()):
            score.run(self.root, self.runs, self.out)
            vector = self.report()["methods"]["vector"]
            self.assertEqual(vector["Hit@1"], 0)
            self.assertEqual(vector["Hit@3"], 1)
            self.assertEqual(vector["MRR@3"], 0.5)
            self.assertEqual(vector["p95_ms"], 10)
            self.assertEqual(vector["negative_result_rate"], 0)
            self.assertEqual(vector["query_embedding_calls"], 80)
            self.assertEqual(vector["document_index_tokens"], 7)
            self.assertEqual(vector["query_embedding_tokens"], sum(len(q["text"]) for q in self.queries))
            self.assertGreater(vector["llm_prompt_tokens"], vector["query_embedding_tokens"])
            self.assertIsNone(vector["by_kind"]["k3"]["Hit@3"])
            original = {path.name: path.read_bytes() for path in self.out.iterdir()}
            write_rows(self.root / "queries.jsonl", reversed(self.queries))
            write_rows(self.root / "docs.jsonl", reversed(self.docs))
            write_rows(self.runs, reversed(self.rows))
            score.run(self.root, self.runs, self.out)
            self.assertEqual(original, {path.name: path.read_bytes() for path in self.out.iterdir()})

    @patch.object(score, "offline_encoding", return_value=None)
    def test_blind_rotation_and_prediction_scoring(self, _encoding):
        score.run(self.root, self.runs, self.out)
        predictions = self.root / "predictions"
        predictions.mkdir()
        text_sets, all_ids = [], set()
        for number in range(1, 5):
            rows = [row for _, row in score.read_rows(self.out / f"blind{number}.jsonl")]
            self.assertEqual(len(rows), 24)
            self.assertTrue(all(set(row) == {"id", "text", "docs"} for row in rows))
            ids = {row["id"] for row in rows}
            self.assertEqual(len(ids), 24)
            self.assertTrue(all_ids.isdisjoint(ids))
            all_ids.update(ids)
            text_sets.append({row["text"] for row in rows})
            write_rows(predictions / f"pred{number}.jsonl", [
                {"id": row["id"], "cause": "cause-a"} for row in reversed(rows)
            ])
        self.assertTrue(all(texts == text_sets[0] for texts in text_sets))
        score.run(self.root, self.runs, self.out, predictions)
        self.assertIsNone(self.report()["methods"]["lexical"]["llm_prompt_tokens"])
        for counts in self.report()["predictions"].values():
            self.assertEqual(counts["positive_correct"], 18)
            self.assertEqual(counts["negative_false_positive"], 6)
        write_rows(predictions / "pred4.jsonl", [])
        with self.assertRaisesRegex(ValueError, "missing 24"):
            score.run(self.root, self.runs, self.out, predictions)

    def test_incomplete_and_duplicate_runs_are_rejected(self):
        write_rows(self.runs, self.rows[:-1])
        with self.assertRaisesRegex(ValueError, "missing query/method"):
            score.run(self.root, self.runs, self.out)
        write_rows(self.runs, [*self.rows, self.rows[0]])
        with self.assertRaisesRegex(ValueError, "duplicate query/method"):
            score.run(self.root, self.runs, self.out)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
