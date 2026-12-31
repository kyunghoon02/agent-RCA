"""Split a blinded shadow study into evaluator packets and join their answers."""

import argparse
from collections import Counter
from pathlib import Path
import random

from tools.alert_grade import (
    PREDICTION_SCHEMA, SHADOW_STUDY_MODES, read_rows, require_same_keys, write_rows,
)


PACKET_NUMBERS = range(1, 10)
ROWS_PER_MODE = 4
CASE_COUNT = len(PACKET_NUMBERS) * ROWS_PER_MODE
BLIND_SCHEMA = {
    "id": str, "entry_sli": dict, "baseline_entry_sli": dict,
    "catalog": dict, "investigation": dict,
}
AUDIT_SCHEMA = {
    "id": str, "case_id": str, "mode": SHADOW_STUDY_MODES.__contains__,
    "events": list, "used_keys": list, "matches_existing_input": lambda value: value is None
    or isinstance(value, bool),
}
ANSWER_SCHEMA = {
    "id": str, **{key: validator for key, validator in PREDICTION_SCHEMA.items()
                  if key != "case_id"},
}


def study_inputs(root):
    blind_path = root / "blind.jsonl"
    blind = read_rows(blind_path, BLIND_SCHEMA, "id")
    audit = read_rows(root / "private" / "shadow-study-audit.jsonl", AUDIT_SCHEMA, "id")
    require_same_keys(blind_path, blind.keys(), audit.keys())
    ids_by_mode = {mode: {} for mode in SHADOW_STUDY_MODES}
    for identifier, row in audit.items():
        case_id = row["case_id"]
        cases = ids_by_mode[row["mode"]]
        if not case_id.strip() or case_id in cases:
            raise ValueError(f"empty or duplicate case ID in {row['mode']}: {case_id!r}")
        cases[case_id] = identifier
    expected_cases = next(iter(ids_by_mode.values())).keys()
    if len(expected_cases) != CASE_COUNT or any(
        cases.keys() != expected_cases for cases in ids_by_mode.values()
    ):
        raise ValueError(f"expected the same {CASE_COUNT} distinct cases in every mode")
    return blind, audit, ids_by_mode


def split(root):
    blind, _, ids_by_mode = study_inputs(root)
    randomizer = random.SystemRandom()
    cases = list(next(iter(ids_by_mode.values())))
    randomizer.shuffle(cases)
    case_groups = [
        cases[start:start + ROWS_PER_MODE] for start in range(0, CASE_COUNT, ROWS_PER_MODE)
    ]
    directory = root / "packets"
    directory.mkdir(exist_ok=True)
    for number in PACKET_NUMBERS:
        # Rotate case groups across modes so each packet gets distinct cases.
        rows = [
            blind[case_ids[case_id]]
            for offset, case_ids in enumerate(ids_by_mode.values())
            for case_id in case_groups[(number - 1 + offset) % len(case_groups)]
        ]
        randomizer.shuffle(rows)
        write_rows(directory / f"{number:02}.jsonl", rows)


def join(root):
    blind, audit, _ = study_inputs(root)
    predictions = {mode: [] for mode in SHADOW_STUDY_MODES}
    seen = set()
    expected_counts = dict.fromkeys(SHADOW_STUDY_MODES, ROWS_PER_MODE)
    for number in PACKET_NUMBERS:
        filename = f"{number:02}.jsonl"
        packet_path = root / "packets" / filename
        packet = read_rows(packet_path, BLIND_SCHEMA, "id")
        if packet.keys() - blind.keys() or packet.keys() & seen:
            raise ValueError(f"{packet_path}: unknown or repeated packet IDs")
        modes = Counter(audit[identifier]["mode"] for identifier in packet)
        cases = {audit[identifier]["case_id"] for identifier in packet}
        if modes != expected_counts or len(cases) != len(packet):
            raise ValueError(f"{packet_path}: expected four rows per mode and distinct cases")
        seen.update(packet)

        answer_path = root / "answers" / filename
        answers = read_rows(answer_path, ANSWER_SCHEMA, "id")
        require_same_keys(answer_path, answers.keys(), packet.keys())
        for identifier, answer in answers.items():
            mapping = audit[identifier]
            predictions[mapping["mode"]].append({
                "case_id": mapping["case_id"],
                **{field: answer[field] for field in PREDICTION_SCHEMA if field != "case_id"},
            })

    directory = root / "pred"
    directory.mkdir(exist_ok=True)
    for mode, rows in predictions.items():
        write_rows(directory / f"{mode}.jsonl", rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("split", "join"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        action = split if args.action == "split" else join
        action(args.root)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
