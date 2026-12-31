"""Score fault-lab JSONL answers offline against a private truth file."""

import argparse
import json
import math
from itertools import combinations
from pathlib import Path
from statistics import mean


MEASUREMENTS = {
    "elapsed_ms": False,
    "input_tokens": True,
    "output_tokens": True,
    "cost_usd": False,
    "external_calls": True,
}


class ScoringRows(dict):
    """Keep the original service-only mapping available to existing callers."""

    def __init__(self, rows=()):
        super().__init__(rows)
        self.details = {}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def jsonl(path):
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            where = f"{path}:{number}"
            try:
                row = json.loads(line, object_pairs_hook=unique_object)
                if not isinstance(row, dict):
                    raise ValueError("expected a JSON object")
                yield where, row
            except ValueError as error:
                raise ValueError(f"{where}: {error}") from error


def label(value, where):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{where}: expected a nonempty string with no surrounding whitespace")
    return value


def measurement(value, where, *, integer=False):
    valid = type(value) is int if integer else type(value) in (int, float)
    if not valid or value < 0 or (type(value) is float and not math.isfinite(value)):
        raise ValueError(f"{where}: expected a finite nonnegative {'integer' if integer else 'number'}")
    return value


def services(value, where):
    if not isinstance(value, list):
        raise ValueError(f"{where}: expected a service array")
    names = {label(name, where) for name in value}
    if len(names) != len(value):
        raise ValueError(f"{where}: duplicate service")
    return names


def optional_label(row, key, where):
    value = row.get(key)
    return label(value, f"{where}.{key}") if value is not None else None


def code_locations(value, where):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{where}: expected a code location array")
    locations = []
    for index, item in enumerate(value):
        location = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{location}: expected an object")
        path = label(item.get("path"), f"{location}.path").replace("\\", "/")
        line = item.get("line")
        if line is not None and measurement(line, f"{location}.line", integer=True) == 0:
            raise ValueError(f"{location}.line: expected a positive integer")
        function = optional_label(item, "function", location)
        locations.append((path, line, function))
    return locations


def load_truth(path):
    truth = ScoringRows()
    for where, row in jsonl(path):
        case_id = label(row.get("case_id"), f"{where}.case_id")
        if case_id in truth:
            raise ValueError(f"{where}: duplicate truth case {case_id!r}")
        truth[case_id] = services(row.get("services"), f"{where}.services")
        truth.details[case_id] = {
            "cause": optional_label(row, "cause", where),
            "code_locations": code_locations(row.get("code_locations"), f"{where}.code_locations"),
            "recovery_outcome": optional_label(row, "recovery_outcome", where),
        }
    if not truth:
        raise ValueError("truth must contain at least one case")
    return truth


def load_answers(paths, truth, aliases=None, answers=None):
    if answers is None:
        answers = {}
    for path in paths:
        for where, row in jsonl(path):
            case_id = label(row.get("case_id"), f"{where}.case_id")
            if aliases is not None:
                if case_id not in aliases:
                    raise ValueError(f"{where}: unknown MCP case {case_id!r}")
                case_id = aliases[case_id]
            if case_id not in truth:
                raise ValueError(f"{where}: unknown truth case {case_id!r}")
            method = label(row.get("method"), f"{where}.method")
            by_case = answers.setdefault(method, ScoringRows())
            if not isinstance(by_case, ScoringRows):
                by_case = answers[method] = ScoringRows(by_case)
            if case_id in by_case:
                raise ValueError(f"{where}: duplicate answer for {method!r}, {case_id!r}")
            groups = row.get("ranked_services")
            if not isinstance(groups, list):
                raise ValueError(f"{where}.ranked_services: expected an array of rank groups")
            ranked = []
            seen = set()
            for group in groups:
                names = services(group, f"{where}.ranked_services")
                if not names or seen & names:
                    raise ValueError(f"{where}.ranked_services: empty rank or service repeated across ranks")
                seen.update(names)
                ranked.append(names)
            confirmed = services(row.get("confirmed_services"), f"{where}.confirmed_services")
            measurements = {
                key: measurement(row[key], f"{where}.{key}", integer=integer)
                for key, integer in MEASUREMENTS.items()
                if row.get(key) is not None
            }
            detected = row.get("detected")
            if detected is not None and type(detected) is not bool:
                raise ValueError(f"{where}.detected: expected a boolean")
            details = {
                "detected": detected,
                "predicted_cause": optional_label(row, "predicted_cause", where),
                "confirmed_cause": optional_label(row, "confirmed_cause", where),
                "code_locations": code_locations(row.get("code_locations"), f"{where}.code_locations"),
                "recovery_outcome": optional_label(row, "recovery_outcome", where),
            }
            by_case[case_id] = (ranked, confirmed, measurements)
            by_case.details[case_id] = details
    return answers


def rate(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
    }


def top_three_services(ranked):
    selected = set()
    for group in ranked:
        if len(selected) + len(group) > 3:
            break
        selected.update(group)
    return selected


def exact_label(actual, predicted):
    return predicted == actual if actual is not None else None


def location_outcome(actual, predicted, coordinate):
    labels = {(row[0], row[coordinate]) for row in actual if row[coordinate] is not None}
    guesses = {(row[0], row[coordinate]) for row in predicted if row[coordinate] is not None}
    return labels == guesses if labels else None, bool(guesses)


def case_outcome(actual, labels, answer, details):
    ranked, confirmed, measurements = answer
    predicted_cause = details.get("predicted_cause")
    confirmed_cause = details.get("confirmed_cause")
    detected = details.get("detected")
    if detected is None and (ranked or confirmed or predicted_cause or confirmed_cause
                             or details.get("code_locations")):
        detected = True
    cause = labels.get("cause") if actual else None
    recovery = details.get("recovery_outcome")
    locations = labels.get("code_locations", [])
    predicted_locations = details.get("code_locations", [])
    paths = {path for path, _, _ in locations}
    predicted_paths = {path for path, _, _ in predicted_locations}
    line, line_attempt = location_outcome(locations, predicted_locations, 1)
    function, function_attempt = location_outcome(locations, predicted_locations, 2)
    cause_false_confirmation = None
    if confirmed_cause is not None:
        cause_false_confirmation = True if not actual else (
            confirmed_cause != cause if cause is not None else None
        )
    return {
        "detected": detected,
        "detection_correct": bool(detected) == bool(actual),
        "top1_exact": bool(ranked and actual == ranked[0]) if actual else None,
        "top3": actual <= top_three_services(ranked) if actual else None,
        "predicted_cause_exact": exact_label(cause, predicted_cause),
        "predicted_cause_attempt": predicted_cause is not None,
        "confirmed_cause_exact": exact_label(cause, confirmed_cause),
        "confirmed_cause_attempt": confirmed_cause is not None,
        "false_cause_confirmation": cause_false_confirmation,
        "false_service_confirmation": bool(confirmed - actual) if confirmed else None,
        "code_path_exact": paths == predicted_paths if paths else None,
        "code_path_attempt": bool(predicted_paths),
        "code_line_exact": line,
        "code_line_attempt": line_attempt,
        "code_function_exact": function,
        "code_function_attempt": function_attempt,
        "recovery_outcome_exact": exact_label(labels.get("recovery_outcome"), recovery),
        "recovery_outcome_attempt": recovery is not None,
        "measurements": measurements,
    }


def optional_outcomes(outcomes, field):
    eligible = [row for row in outcomes if row[f"{field}_exact"] is not None]
    attempts = sum(row[f"{field}_attempt"] for row in eligible)
    return {
        "exact": rate(sum(row[f"{field}_exact"] for row in eligible), len(eligible)),
        "coverage": rate(attempts, len(eligible)),
        "abstention_count": len(eligible) - attempts,
    }


PAIRED_METRICS = (
    "detection_correct", "top1_exact", "top3", "predicted_cause_exact",
    "confirmed_cause_exact", "code_path_exact", "code_line_exact", "code_function_exact",
    "recovery_outcome_exact",
)


def paired_outcomes(outcomes, case_ids):
    methods = sorted(outcomes)
    shared = set.intersection(*(set(outcomes[method]) for method in methods))
    pairs = []
    for left, right in combinations(methods, 2):
        common = sorted(outcomes[left].keys() & outcomes[right].keys(), key=case_ids.get)
        comparisons = {}
        for field in PAIRED_METRICS:
            counts = {"both_correct": 0, "left_only": 0, "right_only": 0, "neither_correct": 0}
            buckets = {
                (True, True): "both_correct", (True, False): "left_only",
                (False, True): "right_only", (False, False): "neither_correct",
            }
            for case_id in common:
                values = outcomes[left][case_id][field], outcomes[right][case_id][field]
                if None not in values:
                    counts[buckets[values]] += 1
            comparisons[field] = counts
        pairs.append({
            "left": left, "right": right,
            "case_ids": [case_ids[case_id] for case_id in common],
            "outcomes": comparisons,
        })
    return {
        "common_case_count": len(shared),
        "common_case_ids": sorted(case_ids[case_id] for case_id in shared),
        "cases": [
            {"case_id": case_ids[case_id],
             "methods": {method: outcomes[method][case_id] for method in methods
                         if case_id in outcomes[method]}}
            for case_id in sorted(set().union(*outcomes.values()), key=case_ids.get)
        ],
        "pairs": pairs,
    }


def score(truth, answers, expected_methods=(), *, allow_missing=False, case_ids=None):
    methods = set(answers) | set(expected_methods)
    if not methods:
        raise ValueError("no answer methods supplied")
    results = {}
    outcomes = {}
    case_ids = case_ids if case_ids is not None else {case_id: case_id for case_id in truth}
    truth_details = getattr(truth, "details", {})
    total_faulty = sum(bool(actual) for actual in truth.values())
    for method in sorted(methods):
        by_case = answers.get(method, {})
        details = getattr(by_case, "details", {})
        missing = sorted(truth.keys() - by_case.keys())
        if missing and not allow_missing:
            raise ValueError(f"{method}: missing {len(missing)} case(s): {', '.join(missing)}")
        top1 = top3 = faulty = normal = normal_false_positive = 0
        faulty_predictions = 0
        wrong_confirmed = confirmed_cases = 0
        measured = {key: [] for key in MEASUREMENTS}
        method_outcomes = outcomes[method] = {}
        for case_id, (ranked, confirmed, measurements) in by_case.items():
            actual = truth[case_id]
            method_outcomes[case_id] = case_outcome(
                actual, truth_details.get(case_id, {}), by_case[case_id], details.get(case_id, {})
            )
            if actual:
                faulty += 1
                faulty_predictions += bool(ranked)
                top1 += bool(ranked and actual == ranked[0])
                top3 += actual <= top_three_services(ranked)
            else:
                normal += 1
                normal_false_positive += bool(ranked or confirmed)
            confirmed_cases += bool(confirmed)
            wrong_confirmed += bool(confirmed - actual)
            for key, value in measurements.items():
                measured[key].append(value)
        rows = list(method_outcomes.values())
        detected_faults = sum(bool(row["detected"]) for case_id, row in method_outcomes.items()
                              if truth[case_id])
        detected_controls = sum(bool(row["detected"]) for case_id, row in method_outcomes.items()
                                if not truth[case_id])
        known_detections = sum(row["detected"] is not None for row in rows)
        false_cause_confirmations = [row["false_cause_confirmation"] for row in rows
                                     if row["false_cause_confirmation"] is not None]
        results[method] = {
            "coverage": rate(len(by_case), len(truth)),
            "faulty_prediction_coverage": rate(faulty_predictions, total_faulty),
            "faulty_abstention_count": faulty - faulty_predictions,
            "confirmation_coverage": rate(confirmed_cases, len(by_case)),
            "top1_exact": rate(top1, faulty),
            "top3": rate(top3, faulty),
            "false_confirmation_rate": rate(wrong_confirmed, confirmed_cases),
            "normal_false_positive_rate": rate(normal_false_positive, normal),
            "detection": {
                "recall": rate(detected_faults, faulty),
                "false_positive_rate": rate(detected_controls, normal),
                "accuracy": rate(sum(row["detection_correct"] for row in rows), len(rows)),
                "coverage": rate(known_detections, len(rows)),
                "abstention_count": len(rows) - known_detections,
            },
            "cause": {
                "prediction": optional_outcomes(rows, "predicted_cause"),
                "confirmation": optional_outcomes(rows, "confirmed_cause"),
                "false_confirmation_rate": rate(
                    sum(false_cause_confirmations), len(false_cause_confirmations)
                ),
                "confirmation_count": sum(row["confirmed_cause_attempt"] for row in rows),
            },
            "code_location": {
                "path": optional_outcomes(rows, "code_path"),
                "line": optional_outcomes(rows, "code_line"),
                "function": optional_outcomes(rows, "code_function"),
            },
            "recovery": optional_outcomes(rows, "recovery_outcome"),
            "missing_case_ids": missing,
            "measurements": {
                key: {
                    "mean": mean(values) if values else None,
                    "measured": len(values),
                    "denominator": len(by_case),
                }
                for key, values in measured.items()
            },
        }
    return {
        "case_count": len(truth), "methods": results,
        "paired_outcomes": paired_outcomes(outcomes, case_ids),
    }


def pooled_route_duration_coverage_by_truth_cohort(cases, aliases, truth):
    """Count measured durations pooled across cases in each truth cohort."""
    routes = {}
    for public_id, case in cases.items():
        cohort = "faulty" if truth[aliases[public_id]] else "normal"
        for request in case["requests"]:
            sample = routes.setdefault(request["route"], {"normal": 0, "faulty": 0})
            sample[cohort] += "duration_ms" in request
    return {
        route: {
            **sample,
            "both_truth_cohorts_have_at_least_five": min(sample.values()) >= 5,
        }
        for route, sample in sorted(routes.items())
    }


def case_route_duration_coverage(cases, latency_threshold_ms=None):
    """Count measured requests within each public case and route."""
    report = {}
    for case_id, case in sorted(cases.items()):
        routes = {}
        for request in case["requests"]:
            sample = routes.setdefault(request["route"], {"ok": 0, "error": 0})
            if latency_threshold_ms is not None:
                sample.setdefault("ok_fast", 0)
                sample.setdefault("ok_slow", 0)
            if "duration_ms" not in request:
                continue
            outcome = request["outcome"]
            sample[outcome] += 1
            if latency_threshold_ms is not None and outcome == "ok":
                bucket = "ok_slow" if request["duration_ms"] >= latency_threshold_ms else "ok_fast"
                sample[bucket] += 1
        for sample in routes.values():
            sample["ok_and_error_have_at_least_five"] = min(sample["ok"], sample["error"]) >= 5
            if latency_threshold_ms is not None:
                sample["ok_fast_and_slow_have_at_least_five"] = (
                    min(sample["ok_fast"], sample["ok_slow"]) >= 5
                )
        report[case_id] = routes
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Top1 requires an exact first-rank match. Top3 requires every true service "
            "within three service slots, excluding any tie group that crosses the cutoff. "
            "Both use answered faulty cases. Faulty prediction coverage counts nonempty rankings "
            "over all faulty cases. Faulty abstentions are submitted empty rankings. False "
            "confirmation uses cases with any confirmation and counts any wrong service. "
            "Normal false positives count any ranked or confirmed service on answered normal cases. "
            "Detection uses explicit detected when supplied and otherwise derives positive detections "
            "from diagnostic claims. An abstention raises no alert. "
            "Optional truth fields: cause (faulty cases), code_locations (array of objects with path "
            "and optional positive line and function), recovery_outcome (string). "
            "Optional answers: detected, predicted_cause, confirmed_cause, code_locations, "
            "recovery_outcome. Labels compare exactly. Line and function each compare the complete "
            "set of path-coordinate pairs. Optional outcome coverage and exact rates use answered "
            "cases with applicable truth. Paired outcomes compare methods on shared answered cases. "
            "Missing measurements remain unmeasured. "
            "Pooled route counts describe measured duration availability across truth cohorts. "
            "Per-case route counts show whether each request cohort has at least five measured durations. "
            "Example: python tools/score_fault_lab.py --truth truth.jsonl --cases observations.jsonl "
            "--mcp-answers answers.jsonl --latency-threshold-ms 150"
        ),
    )
    parser.add_argument("--truth", required=True, type=Path)
    parser.add_argument("--answers", action="append", default=[], type=Path,
                        help="JSONL with private case IDs, repeatable")
    parser.add_argument("--mcp-answers", "--public-answers", action="append", default=[], type=Path,
                        help="JSONL with public case IDs for any method, repeatable")
    parser.add_argument("--cases", type=Path, help="same observation file used by the MCP server")
    parser.add_argument("--latency-threshold-ms", type=float,
                        help="split measured ok requests per case and route at this threshold "
                             "(slow at or above the threshold, requires --cases)")
    parser.add_argument("--method", action="append", default=[],
                        help="explicitly expect a method, even if it has no answers")
    parser.add_argument("--allow-missing", action="store_true",
                        help="report missing cases and use answered cases for outcome metrics")
    args = parser.parse_args(argv)
    if args.mcp_answers and not args.cases:
        parser.error("--mcp-answers requires --cases")
    if args.latency_threshold_ms is not None and not args.cases:
        parser.error("--latency-threshold-ms requires --cases")
    try:
        if args.latency_threshold_ms is not None:
            measurement(args.latency_threshold_ms, "--latency-threshold-ms")
        truth = load_truth(args.truth)
        answers = load_answers(args.answers, truth)
        case_ids = None
        if args.cases:
            if __package__:
                from .fault_lab_mcp import load_observations
            else:
                from fault_lab_mcp import load_observations
            cases, aliases = load_observations(args.cases)
            if set(aliases.values()) != truth.keys():
                raise ValueError("observation and truth case IDs differ")
            load_answers(args.mcp_answers, truth, aliases, answers)
            case_ids = {private: public for public, private in aliases.items()}
        report = score(truth, answers, args.method, allow_missing=args.allow_missing, case_ids=case_ids)
        if args.cases:
            report["pooled_route_duration_coverage_by_truth_cohort"] = (
                pooled_route_duration_coverage_by_truth_cohort(cases, aliases, truth)
            )
            report["case_route_duration_coverage"] = case_route_duration_coverage(
                cases, args.latency_threshold_ms
            )
            if args.latency_threshold_ms is not None:
                report["latency_threshold_ms"] = args.latency_threshold_ms
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False))
    except (OSError, ValueError, OverflowError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
