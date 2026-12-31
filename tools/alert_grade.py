"""Prepare blinded alert evaluations and summarize human grades.

prepare --root DIR reads private/truth.jsonl and pred/<mode>.jsonl,
then writes grading.jsonl and private/grading-map.jsonl.
Each prediction file must cover exactly the cases in truth.jsonl.
Give the grader only grading.jsonl. For each answer, the grader returns
one grades.jsonl row with its id and boolean service, function, mechanism,
cause, and recovery fields.

summarize --root DIR joins grades.jsonl to the private map and prints
one JSON object keyed by mode to stdout. It does not read predictions again.
Correct field counts use positive cases (nonempty truth services). A control
false positive means the prediction named a service. Abstentions and wrong
confirmed causes are counted across all cases, using confidence and the
grader's cause boolean.
Pass --guided to both commands to use monitoring, existing, rag, and guided.
Pass --shadow-study to both commands to use existing, shadow, and guided.
Both modes also report positive_abstentions (positive cases only) and
confirmed (all cases).
Both commands exit 2 on invalid input. All files use UTF-8 JSON Lines.
"""

import argparse
import json
from pathlib import Path
import random
import uuid


MODES = ("monitoring", "rca", "keyword", "vector", "hybrid")
GUIDED_MODES = ("monitoring", "existing", "rag", "guided")
SHADOW_STUDY_MODES = ("existing", "shadow", "guided")
FIELDS = ("service", "function", "mechanism", "cause", "recovery")
CONFIDENCES = ("confirmed", "suspected", "abstain")


def is_services(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


TRUTH_SCHEMA = {
    "case_id": str, "services": is_services, **dict.fromkeys(FIELDS[1:], str),
}
PREDICTION_SCHEMA = {
    "case_id": str, **dict.fromkeys(FIELDS, str),
    "confidence": CONFIDENCES.__contains__, "evidence": str,
}
GRADE_SCHEMA = {"id": str, **dict.fromkeys(FIELDS, bool)}
MAP_SCHEMA = {
    "id": str, "case_id": str, "mode": str,
    "positive": bool, "service": str, "confidence": CONFIDENCES.__contains__,
}


def unique_object(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError(f"duplicate JSON property {key!r}")
        row[key] = value
    return row


def read_rows(path, schema, key):
    rows = {}
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            try:
                row = json.loads(line, object_pairs_hook=unique_object)
                if not isinstance(row, dict) or row.keys() != schema.keys():
                    raise ValueError(f"expected exactly these fields: {', '.join(schema)}")
                for field, validator in schema.items():
                    value = row[field]
                    valid = isinstance(value, validator) if isinstance(validator, type) else validator(value)
                    if not valid:
                        raise ValueError(f"invalid {field!r}")
                identifier = row[key]
                if not identifier.strip():
                    raise ValueError(f"empty {key!r}")
                if identifier in rows:
                    raise ValueError(f"duplicate {key} {identifier!r}")
                rows[identifier] = row
            except ValueError as error:
                raise ValueError(f"{path}:{number}: {error}") from error
    if not rows:
        raise ValueError(f"{path}: expected at least one row")
    return rows


def require_same_keys(path, actual, expected):
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        raise ValueError(f"{path}: missing IDs {missing!r}, unexpected IDs {extra!r}")


def write_rows(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as target:
        for row in rows:
            target.write(json.dumps(row, ensure_ascii=False) + "\n")


def study_modes(guided, shadow_study):
    if guided and shadow_study:
        raise ValueError("guided and shadow_study are mutually exclusive")
    if shadow_study:
        return SHADOW_STUDY_MODES
    return GUIDED_MODES if guided else MODES


def prepare(root, *, guided=False, shadow_study=False):
    truth = read_rows(root / "private" / "truth.jsonl", TRUTH_SCHEMA, "case_id")
    predictions = {}
    modes = study_modes(guided, shadow_study)
    for mode in modes:
        path = root / "pred" / f"{mode}.jsonl"
        predictions[mode] = read_rows(path, PREDICTION_SCHEMA, "case_id")
        require_same_keys(path, predictions[mode].keys(), truth.keys())

    randomizer = random.SystemRandom()
    groups = []
    mapping = []
    for case_id, case in truth.items():
        answers = []
        for mode, rows in predictions.items():
            prediction = rows[case_id]
            answer_id = uuid.uuid4().hex
            answers.append({"id": answer_id, **prediction})
            mapping.append({
                "id": answer_id,
                "case_id": case_id,
                "mode": mode,
                "positive": bool(case["services"]),
                "service": prediction["service"],
                "confidence": prediction["confidence"],
            })
        randomizer.shuffle(answers)
        groups.append({"truth": case, "answers": answers})

    write_rows(root / "private" / "grading-map.jsonl", mapping)
    write_rows(root / "grading.jsonl", groups)


def summarize(root, *, guided=False, shadow_study=False):
    selected_modes = study_modes(guided, shadow_study)
    extended_counts = guided or shadow_study
    expected_modes = set(selected_modes)
    path = root / "private" / "grading-map.jsonl"
    mapping = read_rows(path, {**MAP_SCHEMA, "mode": expected_modes.__contains__}, "id")
    case_modes = {}
    for row in mapping.values():
        modes = case_modes.setdefault(row["case_id"], {})
        if row["mode"] in modes:
            raise ValueError(f"{path}: duplicate mode {row['mode']!r} for case {row['case_id']!r}")
        modes[row["mode"]] = row["positive"]
    for case_id, modes in case_modes.items():
        require_same_keys(f"{path}: case {case_id!r}", modes.keys(), expected_modes)
        if len(set(modes.values())) != 1:
            raise ValueError(f"{path}: inconsistent positive status for case {case_id!r}")

    grades_path = root / "grades.jsonl"
    grades = read_rows(grades_path, GRADE_SCHEMA, "id")
    require_same_keys(grades_path, grades.keys(), mapping.keys())
    summary = {
        mode: {
            "positive_cases": 0,
            "control_cases": 0,
            "correct": dict.fromkeys(FIELDS, 0),
            "abstentions": 0,
            "wrong_confirmed_causes": 0,
            "control_false_positives": 0,
            **({"positive_abstentions": 0, "confirmed": 0} if extended_counts else {}),
        }
        for mode in selected_modes
    }
    for answer_id, row in mapping.items():
        stats = summary[row["mode"]]
        grade = grades[answer_id]
        if row["positive"]:
            stats["positive_cases"] += 1
            for field in FIELDS:
                stats["correct"][field] += grade[field]
        else:
            stats["control_cases"] += 1
            stats["control_false_positives"] += bool(row["service"])
        stats["abstentions"] += row["confidence"] == "abstain"
        stats["wrong_confirmed_causes"] += row["confidence"] == "confirmed" and not grade["cause"]
        if extended_counts:
            stats["positive_abstentions"] += row["positive"] and row["confidence"] == "abstain"
            stats["confirmed"] += row["confidence"] == "confirmed"
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("prepare", "Write the blind packet and private ID map"),
        ("summarize", "Print per-mode counts as JSON"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--root", required=True, type=Path)
        study = command.add_mutually_exclusive_group()
        study.add_argument("--guided", action="store_true", help="Use the four guided evaluation modes")
        study.add_argument("--shadow-study", action="store_true", help="Use existing, shadow, and guided")
    args = parser.parse_args(argv)
    try:
        options = {"guided": args.guided, "shadow_study": args.shadow_study}
        if args.command == "prepare":
            prepare(args.root, **options)
        else:
            print(json.dumps(summarize(args.root, **options), indent=2))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
