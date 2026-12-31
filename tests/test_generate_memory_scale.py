"""Contract checks for the synthetic incident retrieval corpus."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


GENERATOR = Path(__file__).resolve().parents[1] / "tools" / "generate_memory_scale.py"
OUTPUTS = ("history.jsonl", "queries.jsonl", "private/labels.jsonl")


class MemoryScaleGeneratorTests(unittest.TestCase):
    def test_seeded_cli_and_benchmark_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder, seed in (("one", 42), ("two", 42), ("different", 7)):
                subprocess.run(
                    [sys.executable, str(GENERATOR), "--root", str(root / folder), "--seed", str(seed)],
                    check=True,
                )
            for output in OUTPUTS:
                self.assertEqual((root / "one" / output).read_bytes(), (root / "two" / output).read_bytes())
            self.assertNotEqual(
                (root / "one" / OUTPUTS[0]).read_bytes(), (root / "different" / OUTPUTS[0]).read_bytes()
            )
            history, queries, labels = [
                [json.loads(line) for line in (root / "one" / output).read_text(encoding="utf-8").splitlines()]
                for output in OUTPUTS
            ]

        self.assertEqual(len(history), 5000)
        self.assertGreaterEqual(len(queries), 160)
        self.assertEqual(len(queries), len(labels))
        self.assertEqual(len(queries), len({row["id"] for row in queries}))
        self.assertEqual(len(queries), len({row["text"] for row in queries}))
        self.assertEqual(len(history), len({row["text"] for row in history}))
        self.assertEqual(len(history), len({row["id"] for row in history}))
        self.assertLess(sum(len(row["text"].split()) for row in history) / len(history), 60)
        self.assertGreater(sum(row["project"] == "shop" for row in history), len(history) / 2)

        scopes = {(row["project"], row["service"]) for row in history}
        for size in (100, 1000, 5000):
            prefix = history[:size]
            self.assertEqual(scopes, {(row["project"], row["service"]) for row in prefix})
            self.assertEqual({True, False}, {row["verified"] for row in prefix})

        early_docs = {row["id"]: row for row in history[:100]}
        labels_by_id = {row["id"]: row for row in labels}
        self.assertEqual(set(labels_by_id), {row["id"] for row in queries})
        splits = {}
        kinds = {}
        for query in queries:
            self.assertEqual(set(query), {"id", "text", "project", "service"})
            label = labels_by_id[query["id"]]
            self.assertEqual(set(label), {"id", "relevant", "split", "kind"})
            kinds.setdefault(label["split"], set()).add(label["kind"])
            scoped_relevant = tuple(label["relevant"])
            if scoped_relevant:
                self.assertEqual(splits.setdefault(scoped_relevant, label["split"]), label["split"])
            for doc_id in scoped_relevant:
                self.assertNotIn(doc_id, query["text"])
                doc = early_docs[doc_id]
                self.assertEqual(set(doc), {"id", "text", "project", "service", "verified"})
                self.assertIs(doc["verified"], True)
                self.assertEqual((query["project"], query["service"]), (doc["project"], doc["service"]))
                self.assertNotEqual(query["text"], doc["text"])
                self.assertTrue(any(
                    row["project"] != doc["project"]
                    and row["service"] == doc["service"]
                    and doc["text"] in row["text"]
                    for row in history[:120]
                ) or any(
                    row["service"] == doc["service"] and not row["verified"]
                    and doc["text"] in row["text"]
                    for row in history[:120]
                ))

        self.assertEqual(set(kinds), {"dev", "test"})
        for split, split_kinds in kinds.items():
            self.assertEqual(split_kinds, {"exact_identifier", "novel", "paraphrase"})
            partition = [row for row in labels if row["split"] == split]
            self.assertGreaterEqual(sum(not row["relevant"] for row in partition) / len(partition), 0.3)
