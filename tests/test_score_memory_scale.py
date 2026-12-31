import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.score_memory_scale import METHODS, SIZES, score


class MemoryScaleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        scope = {"text": "incident", "project": "shop", "service": "cart"}
        history = [dict(scope, id=f"d{i}", verified=i != 1) for i in range(5000)]
        history[2]["service"] = "payment"
        self.write("history.jsonl", history)
        self.write("queries.jsonl", [dict(scope, id=key) for key in ("q", "n", "alert")])
        self.write("alert_queries.jsonl", [dict(scope, case_id="alert", service=None)])
        self.write("private/labels.jsonl", [
            {"id": "q", "relevant": ["d900"], "split": "test", "kind": "positive"},
            {"id": "n", "relevant": [], "split": "test", "kind": "negative"},
        ])
        self.results = []
        for size in SIZES:
            for method in METHODS:
                self.results.extend([
                    {"id": "q", "size": size, "method": method,
                     "candidates": (["d0", "d900"] if size == 1000 else
                                    ["d0", "d3", "d4", "d900"] if size == 5000 else []),
                     "raw": (["d0", "d900"] if size == 1000 else
                             ["d0", "d3", "d4"] if size == 5000 else []),
                     "gated": ["d900"] if size == 5000 else []},
                    {"id": "n", "size": size, "method": method,
                     "candidates": ["d3"] if size else [],
                     "raw": ["d3"] if size else [], "gated": []},
                ])
        self.save_results()

    def write(self, name, rows):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def save_results(self):
        self.write("results.jsonl", self.results)

    def test_cli_scores_prefixes_and_gate(self):
        script = Path(__file__).resolve().parents[1] / "tools" / "score_memory_scale.py"
        result = subprocess.run([sys.executable, str(script), "--root", str(self.root)],
                                capture_output=True, text=True, check=True)
        cells = {(cell["split"], cell["size"], cell["method"]): cell
                 for cell in json.loads(result.stdout)["cells"]}
        self.assertEqual(len(cells), 24)
        empty = cells["test", 0, "keyword"]["raw"]
        self.assertEqual(empty["negatives"], 2)
        self.assertEqual(empty["rejection_rate"], 1)
        self.assertIsNone(empty["hit@1"])
        self.assertIsNone(empty["precision"])
        self.assertEqual(cells["test", 100, "hybrid"]["raw"]["positives"], 0)
        partial = cells["test", 1000, "vector"]
        self.assertEqual(partial["raw"]["hit@1"], 0)
        self.assertEqual(partial["raw"]["hit@3"], 1)
        self.assertAlmostEqual(partial["raw"]["precision"], 1 / 3)
        self.assertEqual(partial["raw"]["rejection_rate"], 0)
        self.assertEqual(partial["gated"]["false_rejects"], 1)
        full = cells["test", 5000, "keyword"]["gated"]
        self.assertEqual(full["hit@1"], 1)
        self.assertEqual(full["precision"], 1)
        self.assertEqual(full["rejection_rate"], 1)
        self.assertEqual(full["false_rejects"], 0)

    def test_invalid_results(self):
        base = self.results[6].copy()
        for changes, message in [
            ({"candidates": ["d100"]}, "allowed document IDs"),
            ({"candidates": ["d0", "d0"]}, "duplicate document ID"),
            ({"candidates": [f"d{i}" for i in range(11)]}, "at most 10 IDs"),
            ({"candidates": ["d0"]}, "first three candidates"),
            ({"gated": ["d0"]}, "order-preserving subset"),
            ({"candidates": ["d0", "d3"], "raw": ["d0", "d3"], "gated": ["d3", "d0"]},
             "order-preserving subset"),
            ({"candidates": ["d0", "d3", "d4", "d5"], "raw": ["d0", "d3", "d4"],
              "gated": ["d0", "d3", "d4", "d5"]}, "at most 3 IDs"),
            ({"candidates": ["d1"], "raw": ["d1"]}, "unverified or out of scope"),
            ({"candidates": ["d0", "d3", "d4", "d2"], "raw": ["d0", "d3", "d4"]},
             "unverified or out of scope"),
            ({"size": False}, "invalid size"),
        ]:
            with self.subTest(changes=changes):
                self.results[6] = dict(base, **changes)
                self.save_results()
                with self.assertRaisesRegex(ValueError, message):
                    score(self.root)

    def test_result_coverage(self):
        row = self.results.pop()
        self.save_results()
        with self.assertRaisesRegex(ValueError, "missing 1 results"):
            score(self.root)
        self.results.extend([row, row])
        self.save_results()
        with self.assertRaisesRegex(ValueError, "duplicate result"):
            score(self.root)

    def test_keyword_only_requires_explicit_mode_and_all_keyword_rows(self):
        self.results = [row for row in self.results if row["method"] == "keyword"]
        self.save_results()
        with self.assertRaisesRegex(ValueError, "missing 16 results"):
            score(self.root)
        script = Path(__file__).resolve().parents[1] / "tools" / "score_memory_scale.py"
        result = subprocess.run(
            [sys.executable, str(script), "--root", str(self.root), "--keyword-only"],
            capture_output=True, text=True, check=True,
        )
        cells = json.loads(result.stdout)["cells"]
        self.assertEqual(len(cells), 8)
        self.assertEqual({cell["method"] for cell in cells}, {"keyword"})
        self.results.pop()
        self.save_results()
        with self.assertRaisesRegex(ValueError, "missing 1 results"):
            score(self.root, keyword_only=True)

    def test_null_service_alert_requires_empty_rankings(self):
        alert = dict(id="alert", size=100, method="keyword", candidates=[], raw=[], gated=[])
        self.results.append(alert)
        self.save_results()
        score(self.root)
        alert.update(candidates=["d0"], raw=["d0"])
        self.save_results()
        with self.assertRaisesRegex(ValueError, "alert without a service must have empty rankings"):
            score(self.root)

    def test_null_service_is_rejected_for_history_and_scoring_queries(self):
        for name in ("history.jsonl", "queries.jsonl"):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_text(encoding="utf-8")
                self.write(name, [dict(id="q", text="incident", project="shop", service=None)])
                with self.assertRaisesRegex(ValueError, "nonempty string fields"):
                    score(self.root)
                path.write_text(original, encoding="utf-8")

    def test_label_coverage(self):
        self.write("private/labels.jsonl", [])
        with self.assertRaisesRegex(ValueError, "labels must cover"):
            score(self.root)


if __name__ == "__main__":
    unittest.main()
