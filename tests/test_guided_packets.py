import tempfile
import unittest
from collections import Counter
from pathlib import Path

from evaluation.guided_lab import packets
from tools.alert_grade import (
    FIELDS, PREDICTION_SCHEMA, SHADOW_STUDY_MODES, prepare, read_rows, write_rows,
)


class GuidedPacketTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        (self.root / "private").mkdir()
        (self.root / "answers").mkdir()
        self.audit = {}
        blind = []
        truth = []
        for index in range(36):
            case_id = f"case-{index}"
            truth.append({
                "case_id": case_id, "services": [],
                **dict.fromkeys(FIELDS[1:], ""),
            })
            for mode in SHADOW_STUDY_MODES:
                identifier = f"row-{len(blind)}"
                blind.append({
                    "id": identifier, "entry_sli": {}, "baseline_entry_sli": {},
                    "catalog": {}, "investigation": {},
                })
                self.audit[identifier] = {
                    "id": identifier, "case_id": case_id, "mode": mode,
                    "events": [], "used_keys": [], "matches_existing_input": None,
                }
        write_rows(self.root / "blind.jsonl", blind)
        write_rows(self.root / "private" / "shadow-study-audit.jsonl", self.audit.values())
        write_rows(self.root / "private" / "truth.jsonl", truth)
        packets.main(["split", "--root", temporary])
        for path in sorted((self.root / "packets").glob("*.jsonl")):
            rows = read_rows(path, packets.BLIND_SCHEMA, "id")
            write_rows(self.root / "answers" / path.name, [
                {"id": identifier, **dict.fromkeys(FIELDS, ""),
                 "confidence": "abstain", "evidence": identifier}
                for identifier in reversed(rows)
            ])

    def test_balanced_blind_packets_and_grader_compatible_join(self):
        paths = sorted((self.root / "packets").glob("*.jsonl"))
        self.assertEqual([path.name for path in paths], [f"{n:02}.jsonl" for n in range(1, 10)])
        all_ids = []
        for path in paths:
            rows = read_rows(path, packets.BLIND_SCHEMA, "id")
            mappings = [self.audit[identifier] for identifier in rows]
            self.assertEqual(len(rows), 12)
            self.assertEqual(len({row["case_id"] for row in mappings}), 12)
            self.assertEqual(Counter(row["mode"] for row in mappings),
                             dict.fromkeys(SHADOW_STUDY_MODES, 4))
            all_ids.extend(rows)
        self.assertCountEqual(all_ids, self.audit.keys())

        packets.main(["join", "--root", str(self.root)])
        for mode in SHADOW_STUDY_MODES:
            predictions = read_rows(self.root / "pred" / f"{mode}.jsonl",
                                    PREDICTION_SCHEMA, "case_id")
            expected = {row["case_id"]: identifier for identifier, row in self.audit.items()
                        if row["mode"] == mode}
            self.assertEqual({key: row["evidence"] for key, row in predictions.items()}, expected)
        prepare(self.root, shadow_study=True)

    def test_invalid_answers_are_rejected_before_predictions_are_written(self):
        path = self.root / "answers" / "09.jsonl"
        rows = list(read_rows(path, packets.ANSWER_SCHEMA, "id").values())
        foreign_id = next(iter(read_rows(
            self.root / "answers" / "01.jsonl", packets.ANSWER_SCHEMA, "id",
        )))
        for invalid, pattern in (
            (rows[:-1], "missing IDs"),
            (rows + rows[:1], "duplicate id"),
            (rows[:-1] + [{**rows[-1], "id": foreign_id}], "unexpected IDs"),
            (rows[:-1] + [{**rows[-1], "cause": False}], "invalid 'cause'"),
            (rows[:-1] + [{**rows[-1], "confidence": "unknown"}], "invalid 'confidence'"),
        ):
            with self.subTest(pattern=pattern):
                write_rows(path, invalid)
                with self.assertRaisesRegex(ValueError, pattern):
                    packets.join(self.root)
                self.assertFalse((self.root / "pred").exists())
