"""Prepare a blinded live-lab packet and summarize human grades.

Run python -m evaluation.live_lab.grade prepare --root DIR and give the
grader only DIR/grading.jsonl. The packet includes case observations, truth
and shuffled answers. Prediction text is copied verbatim, so source hints
inside that text can still reveal a mode.

The grader returns DIR/grades.jsonl with one row per answer id, the five
boolean fields from tools.alert_grade, and three integers. cause_hits counts
exactly matched causes, cause_total is 0 for a control and 1 or 2 for an
incident, and unobservable counts truth causes that cannot be identified
from the case observations. Repeat the same total and unobservable count
for every answer to a case.

Run python -m evaluation.live_lab.grade summarize --root DIR to print JSON.
Pass --include-integrated to both commands to include pred/integrated.jsonl
as a fifth mode.
Full accuracy requires the cause boolean and every truth cause to match.
Partial accuracy divides total hits by total truth causes. Both include
unobservable causes in their denominators and report null when undefined.
A control false positive names a service. A wrong confirmation declares
confirmed confidence without a full match, including on controls.
"""

import argparse
import json
from pathlib import Path
import random
import uuid

from tools import alert_grade


MODES = ("gpt", "rca", "memory", "active")
INTEGRATED_MODES = (*MODES, "integrated")
ENVIRONMENTS = ("mono", "msa", "k8s")
CASE_SCHEMA = {
    "case_id": str,
    "environment": ENVIRONMENTS.__contains__,
    "alert": lambda value: isinstance(value, (str, dict)),
    "observations": lambda value: isinstance(value, (str, list, dict)),
}


def nonnegative_integer(value):
    return type(value) is int and value >= 0


GRADE_SCHEMA = {
    **alert_grade.GRADE_SCHEMA,
    **dict.fromkeys(("cause_hits", "cause_total", "unobservable"), nonnegative_integer),
}


def prepare(root, *, include_integrated=False):
    modes = INTEGRATED_MODES if include_integrated else MODES
    cases = alert_grade.read_rows(root / "cases.jsonl", CASE_SCHEMA, "case_id")
    truth_path = root / "private" / "truth.jsonl"
    truth = alert_grade.read_rows(truth_path, alert_grade.TRUTH_SCHEMA, "case_id")
    alert_grade.require_same_keys(truth_path, truth.keys(), cases.keys())
    predictions = {}
    for mode in modes:
        path = root / "pred" / f"{mode}.jsonl"
        predictions[mode] = alert_grade.read_rows(path, alert_grade.PREDICTION_SCHEMA, "case_id")
        alert_grade.require_same_keys(path, predictions[mode].keys(), cases.keys())

    randomizer = random.SystemRandom()
    groups = []
    mapping = []
    for case_id, case in cases.items():
        answers = []
        for mode, rows in predictions.items():
            prediction = rows[case_id]
            answer_id = uuid.uuid4().hex
            answers.append({"id": answer_id, **prediction})
            mapping.append({
                "id": answer_id,
                "case_id": case_id,
                "mode": mode,
                "positive": bool(truth[case_id]["services"]),
                "service": prediction["service"],
                "confidence": prediction["confidence"],
            })
        randomizer.shuffle(answers)
        groups.append({**case, "truth": truth[case_id], "answers": answers})
    alert_grade.write_rows(root / "private" / "grading-map.jsonl", mapping)
    alert_grade.write_rows(root / "grading.jsonl", groups)


def summarize(root, *, include_integrated=False):
    expected_modes = INTEGRATED_MODES if include_integrated else MODES
    cases = alert_grade.read_rows(root / "cases.jsonl", CASE_SCHEMA, "case_id")
    map_path = root / "private" / "grading-map.jsonl"
    map_schema = {**alert_grade.MAP_SCHEMA, "mode": expected_modes.__contains__}
    mapping = alert_grade.read_rows(map_path, map_schema, "id")
    grades_path = root / "grades.jsonl"
    grades = alert_grade.read_rows(grades_path, GRADE_SCHEMA, "id")
    alert_grade.require_same_keys(grades_path, grades.keys(), mapping.keys())
    case_modes = {}
    case_totals = {}
    for answer_id, row in mapping.items():
        case_id = row["case_id"]
        modes = case_modes.setdefault(case_id, set())
        if row["mode"] in modes:
            raise ValueError(f"{map_path}: duplicate mode {row['mode']!r} for case {case_id!r}")
        modes.add(row["mode"])
        grade = grades[answer_id]
        total = grade["cause_total"]
        unobservable = grade["unobservable"]
        if total not in ((1, 2) if row["positive"] else (0,)):
            raise ValueError(f"{grades_path}: invalid cause_total for answer {answer_id!r}")
        if grade["cause_hits"] > total or unobservable > total:
            raise ValueError(f"{grades_path}: cause_hits or unobservable exceeds cause_total for {answer_id!r}")
        if case_totals.setdefault(case_id, (total, unobservable)) != (total, unobservable):
            raise ValueError(f"{grades_path}: inconsistent cause totals for case {case_id!r}")
    alert_grade.require_same_keys(map_path, case_modes.keys(), cases.keys())
    for case_id, modes in case_modes.items():
        alert_grade.require_same_keys(f"{map_path}: case {case_id!r}", modes, set(expected_modes))

    summary = {mode: {} for mode in expected_modes}
    for answer_id, row in mapping.items():
        grade = grades[answer_id]
        environment = cases[row["case_id"]]["environment"]
        stats = summary[row["mode"]].setdefault(environment, {
            "positive_cases": 0,
            "control_cases": 0,
            "correct": dict.fromkeys(alert_grade.FIELDS, 0),
            "full_cause_matches": 0,
            "cause_hits": 0,
            "cause_total": 0,
            "unobservable": 0,
            "control_false_positives": 0,
            "abstentions": 0,
            "wrong_confirmed_causes": 0,
        })
        full_match = grade["cause"] and grade["cause_hits"] == grade["cause_total"]
        if row["positive"]:
            stats["positive_cases"] += 1
            for field in alert_grade.FIELDS:
                stats["correct"][field] += grade[field]
            stats["full_cause_matches"] += full_match
        else:
            stats["control_cases"] += 1
            stats["control_false_positives"] += bool(row["service"])
        stats["cause_hits"] += grade["cause_hits"]
        stats["cause_total"] += grade["cause_total"]
        stats["unobservable"] += grade["unobservable"]
        stats["abstentions"] += row["confidence"] == "abstain"
        stats["wrong_confirmed_causes"] += row["confidence"] == "confirmed" and not full_match
    for environments in summary.values():
        for stats in environments.values():
            positives = stats["positive_cases"]
            total = stats["cause_total"]
            stats["full_cause_accuracy"] = stats["full_cause_matches"] / positives if positives else None
            stats["partial_cause_accuracy"] = stats["cause_hits"] / total if total else None
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("prepare", "summarize"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--include-integrated", action="store_true", help="include the integrated fifth mode")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare(args.root, include_integrated=args.include_integrated)
        else:
            print(json.dumps(summarize(args.root, include_integrated=args.include_integrated), indent=2))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
