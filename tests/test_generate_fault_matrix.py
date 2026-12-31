"""Contract and coverage checks for the synthetic fault matrix."""

import contextlib
import io
import json
import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from evaluation.fault_lab import generate_matrix as matrix
from tools.analyze_fault_lab import predict, read_cases
from tools.score_fault_lab import load_answers, load_truth, score


class FaultMatrixTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = matrix.generate(7721)

    def test_full_factorial_strata_and_blind_schema(self):
        strata = Counter()
        ids = set()
        signatures = set()
        for observation, truth, manifest in self.cases:
            case_id = observation["case_id"]
            self.assertRegex(case_id, re.compile(r"^[0-9a-f]{32}$"))
            self.assertNotIn(case_id, ids)
            ids.add(case_id)
            self.assertEqual(case_id, truth["case_id"])
            self.assertEqual(case_id, manifest["case_id"])
            self.assertEqual(set(observation), {"case_id", "requests"})
            self.assertEqual(set(truth), {"case_id", "services"})

            family = manifest["family"]
            strata[family, manifest["topology"], manifest["profile"]] += 1
            expected_roots = (
                0 if family in matrix.CONTROLS else
                2 if family in {"two_route_faults", "shared_route_faults"} else 1
            )
            self.assertEqual(len(truth["services"]), expected_roots)

            # Remove all IDs, names and exact timings before checking diversity.
            signature = Counter()
            for request in observation["requests"]:
                self.assertLessEqual(set(request), {
                    "route", "duration_ms", "outcome", "spans", "topology_complete",
                })
                signature[
                    request["outcome"], request["duration_ms"] >= 250,
                    tuple(sorted(span["error"] for span in request["spans"])),
                ] += 1
                for span in request["spans"]:
                    self.assertLessEqual(set(span), {
                        "service", "span_id", "parent_span_id", "start_ms",
                        "duration_ms", "error", "self_ms",
                    })
            signatures.add(tuple(sorted(signature.items())))
        self.assertEqual(len(strata), 168)
        self.assertEqual(set(strata.values()), {1})
        self.assertEqual(len(signatures), len(ids))
        self.assertGreaterEqual(sum(bool(truth["services"]) for _, truth, _ in self.cases), 100)

    def test_trace_geometry_and_missingness(self):
        incomplete = missing_self = 0
        for observation, _, manifest in self.cases:
            for request in observation["requests"]:
                by_id = {span["span_id"]: span for span in request["spans"]}
                self.assertEqual(len(by_id), len(request["spans"]))
                complete = request.get("topology_complete", True)
                incomplete += not complete
                if complete:
                    self.assertEqual(sum(not span["parent_span_id"] for span in by_id.values()), 1)
                for span in by_id.values():
                    self.assertGreaterEqual(span["start_ms"], 0)
                    self.assertLessEqual(
                        span["start_ms"] + span["duration_ms"], request["duration_ms"] + 0.002,
                    )
                    missing_self += "self_ms" not in span
                    self.assertLessEqual(span.get("self_ms", 0), span["duration_ms"])
                    if manifest["profile"] != "partial":
                        self.assertTrue(complete)
                        self.assertIn("self_ms", span)
                    parent_id = span["parent_span_id"]
                    if not parent_id:
                        self.assertEqual(span["start_ms"], 0)
                    elif parent_id in by_id:
                        parent = by_id[parent_id]
                        self.assertGreaterEqual(span["start_ms"], parent["start_ms"])
                        self.assertLessEqual(
                            span["start_ms"] + span["duration_ms"],
                            parent["start_ms"] + parent["duration_ms"] + 0.002,
                        )
                    else:
                        self.assertFalse(complete)
        self.assertGreater(incomplete, 0)
        self.assertGreater(missing_self, 0)

    def test_reproducible_files_and_offline_scoring(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for suffix in ("a", "b"):
                matrix.main([
                    "--seed", "7721",
                    "--public-dir", str(root / f"public-{suffix}"),
                    "--private-dir", str(root / f"private-{suffix}"),
                ])
            for layer, filename in (
                ("public", "observations.jsonl"), ("private", "truth.jsonl"),
                ("private", "manifest.jsonl"),
            ):
                self.assertEqual(
                    (root / f"{layer}-a" / filename).read_bytes(),
                    (root / f"{layer}-b" / filename).read_bytes(),
                )
            self.assertEqual({file.name for file in (root / "public-a").iterdir()}, {"observations.jsonl"})
            cases = read_cases(root / "public-a" / "observations.jsonl")
            truth = load_truth(root / "private-a" / "truth.jsonl")
            self.assertEqual(cases.keys(), truth.keys())
            path = root / "answers.jsonl"
            with path.open("w", encoding="utf-8") as answers:
                for case_id, requests in cases.items():
                    for row in predict(case_id, requests, 250.0):
                        answers.write(json.dumps(row) + "\n")
            report = score(truth, load_answers([path], truth))
            self.assertEqual(report["case_count"], 168)
            for method in ("sli_baseline", "agent_rca"):
                results = report["methods"][method]
                self.assertEqual(results["coverage"]["value"], 1)
                self.assertEqual(results["top1_exact"]["denominator"], 108)
                self.assertEqual(results["normal_false_positive_rate"]["denominator"], 60)
                self.assertGreater(results["normal_false_positive_rate"]["numerator"], 0)

    def test_private_directory_cannot_be_served_with_public_files(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            matrix.main(["--seed", "1", "--public-dir", "out", "--private-dir", "out/private"])
        self.assertEqual(error.exception.code, 2)

    def test_controls_include_distinct_misleading_signals(self):
        for case, truth, strata in self.cases:
            if strata["profile"] != "full" or truth["services"]:
                continue
            family = strata["family"]
            requests = case["requests"]
            if family == "quiet":
                self.assertTrue(all(request["outcome"] == "ok" for request in requests))
                self.assertTrue(all(request["duration_ms"] < 250 for request in requests))
            if family == "expensive_route":
                self.assertTrue(any(request["duration_ms"] >= 250 for request in requests))
                self.assertTrue(all(request["outcome"] == "ok" for request in requests))
            if family == "recovered_error":
                self.assertTrue(any(span["error"] for request in requests for span in request["spans"]))
                self.assertTrue(all(request["outcome"] == "ok" for request in requests))
            if family == "expected_rejection":
                self.assertTrue(any(request["outcome"] == "error" for request in requests))


if __name__ == "__main__":
    unittest.main()
