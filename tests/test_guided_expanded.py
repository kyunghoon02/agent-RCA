"""Generation and privacy contracts for the expanded guided lab."""

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from evaluation.guided_lab.dataset import HISTORY, SCENARIOS, expanded_scenarios, generate, read_rows


class ExpandedGuidedLabTests(unittest.TestCase):
    def test_added_scenarios_use_distinct_unmasked_fault_combinations(self):
        added = list(expanded_scenarios())
        options = [frozenset(scenario.options.items()) for scenario in added]
        self.assertEqual(len(set(options)), len(added))
        self.assertTrue(set(options).isdisjoint(frozenset(row.options.items()) for row in SCENARIOS))
        self.assertEqual(Counter(bool(row.services) for row in added), {True: 24, False: 3})
        for scenario in added:
            with self.subTest(options=scenario.options):
                self.assertFalse(scenario.options.get("pool") and scenario.options.get("lock"))
                self.assertFalse(scenario.options.get("slow") and scenario.options.get("missing_name"))

    def test_generate_collects_each_window_and_keeps_metadata_private(self):
        row = dict.fromkeys((
            "pool_utilization", "pool_queued", "pool_wait_ms", "db_sqlstate",
            "db_duration_ms", "http_ms", "http_timeout", "dns_nxdomain",
            "cpu_throttle", "duration_ms", "memory_utilization",
            "memory_anon_growth_bytes", "entry_ms",
        ), 0)
        row["status"] = 200
        window = (datetime.now(UTC), 1, [row])
        dependencies = MagicMock()
        dependencies.return_value.__enter__.return_value = ("connect", "worker")
        with (
            TemporaryDirectory() as temp,
            patch("evaluation.guided_lab.dataset.dependencies", dependencies),
            patch("evaluation.guided_lab.dataset.collect", return_value=window) as collect,
        ):
            root = Path(temp) / "expanded"
            generate(root, 41, expanded=True)
            self.assertEqual(collect.call_count, 72)
            self.assertTrue(all(not call.kwargs for call in collect.call_args_list[::2]))
            expected = [*SCENARIOS, *expanded_scenarios()]
            self.assertCountEqual(
                [call.kwargs for call in collect.call_args_list[1::2]],
                [scenario.options for scenario in expected],
            )
            truth = read_rows(root / "private" / "truth.jsonl")
            metadata = read_rows(root / "private" / "metadata.jsonl")
            observations = read_rows(root / "operator" / "observations.jsonl")
            alerts = read_rows(root / "public" / "alerts.jsonl")
            batches = read_rows(root / "public" / "batches.jsonl")
            self.assertEqual(read_rows(root / "operator" / "history.jsonl"), list(HISTORY))
            original = Path(temp) / "original"
            generate(original, 41)
            original_truth = read_rows(original / "private" / "truth.jsonl")
            self.assertFalse((original / "private" / "metadata.jsonl").exists())

        self.assertEqual(Counter(bool(row["services"]) for row in truth), {True: 32, False: 4})
        self.assertEqual(Counter(row["origin"] for row in metadata), {"original": 9, "added": 27})
        ids = {row["case_id"] for row in truth}
        self.assertEqual(len(ids), 36)
        self.assertCountEqual([case for batch in batches for case in batch["case_ids"]], ids)
        for rows in (metadata, observations, alerts):
            self.assertCountEqual([row["case_id"] for row in rows], ids)
        self.assertTrue(all(set(row) == {"case_id", "entry_sli"} for row in alerts))
        original_ids = {row["case_id"] for row in metadata if row["origin"] == "original"}
        self.assertCountEqual(
            [{key: value for key, value in row.items() if key != "case_id"} for row in original_truth],
            [
                {key: value for key, value in row.items() if key != "case_id"}
                for row in truth if row["case_id"] in original_ids
            ],
        )
        by_case = {row["case_id"]: row for row in observations}
        for row in metadata:
            catalog = by_case[row["case_id"]]["catalog"]
            self.assertEqual(
                {key.partition(":")[0] for key, values in catalog.items() if not values},
                set(row["omitted_subjects"]),
            )
