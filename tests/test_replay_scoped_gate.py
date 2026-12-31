import json
from pathlib import Path
import tempfile
import unittest

from tools import replay_scoped_gate as replay
from tools.score_retrieval_lab import METHODS


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class ScopedGateTests(unittest.TestCase):
    def test_scope_frequency_and_token_matching(self):
        documents = {
            f"a{i}": replay.service_and_identifiers(
                f"checkout queue.v2 queue.v2 plain 123 {'worker-7' if i < 5 else ''}"
            )
            for i in range(6)
        }
        documents["b"] = replay.service_and_identifiers("billing worker-7")
        gate = replay.ScopedGate(documents)
        self.assertEqual(gate.route("checkout WORKER-7", ["a0"]), "skip_vector")
        self.assertEqual(gate.route("checkout queue.v2 plain 123", ["a0"]), "no_distinctive_overlap")
        self.assertEqual(gate.route("checkout worker-70", ["a0"]), "no_distinctive_overlap")
        self.assertEqual(gate.route("checkout worker-7", ["a5", "a0"]), "no_distinctive_overlap")
        self.assertEqual(gate.route("checkout worker-7", ["b", "a0"]), "different_service")
        self.assertEqual(gate.route("checkout worker-7", []), "empty_lexical")

    def test_json_report_scores_replay_and_fallback_by_kind(self):
        docs = [
            {"id": "a", "text": "checkout event.v2", "cause": "a"},
            {"id": "b", "text": "checkout fallback", "cause": "b"},
        ]
        queries = [
            {"id": "loss", "text": "checkout event.v2", "kind": "exact", "cause": "b", "relevant": ["b"]},
            {"id": "negative", "text": "checkout event.v2", "kind": "negative", "cause": None, "relevant": []},
            {"id": "fallback", "text": "checkout failure", "kind": "mixed", "cause": "b", "relevant": ["b"]},
        ]
        rows = [
            {"id": query["id"], "method": method, "ms": 5, "embedded": method != "lexical",
             "ids": ["a"] if method == "lexical" else ([] if query["cause"] is None else ["b"])}
            for query in queries for method in METHODS
        ]
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            runs = data / "runs.jsonl"
            output = data / "out" / "report.json"
            write_rows(data / "docs.jsonl", docs)
            write_rows(data / "queries.jsonl", queries)
            write_rows(runs, rows)
            replay.main(["--data", str(data), "--runs", str(runs), "--output", str(output)])
            report = json.loads(output.read_text(encoding="utf-8"))

        overall = report["overall"]
        self.assertEqual(overall["vector_skips"], 2)
        self.assertEqual(overall["hybrid_fallbacks"], 1)
        self.assertEqual(overall["query_embeddings_avoided_vs_hybrid"], 2)
        for depth in (1, 3):
            self.assertEqual(overall[f"Hit@{depth}"], 0.5)
            self.assertEqual(overall[f"hybrid_Hit@{depth}"], 1)
            self.assertEqual(overall[f"losses_vs_hybrid@{depth}"], 1)
        negative = report["by_kind"]["negative"]
        self.assertEqual(negative["negative_gate_accepts"], 1)
        self.assertEqual(negative["negative_false_positives"], 1)
        self.assertEqual(negative["hybrid_negative_false_positives"], 0)
        self.assertIsNone(negative["Hit@1"])
