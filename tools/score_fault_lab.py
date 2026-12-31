"""Score fault-lab JSONL answers offline against a private truth file."""

import argparse
import json
import math
from pathlib import Path
from statistics import mean


MEASUREMENTS = {
    "elapsed_ms": False,
    "input_tokens": True,
    "output_tokens": True,
    "cost_usd": False,
    "external_calls": True,
}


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


def load_truth(path):
    truth = {}
    for where, row in jsonl(path):
        case_id = label(row.get("case_id"), f"{where}.case_id")
        if case_id in truth:
            raise ValueError(f"{where}: duplicate truth case {case_id!r}")
        truth[case_id] = services(row.get("services"), f"{where}.services")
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
            by_case = answers.setdefault(method, {})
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
            by_case[case_id] = (ranked, confirmed, measurements)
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


def score(truth, answers, expected_methods=(), *, allow_missing=False):
    methods = set(answers) | set(expected_methods)
    if not methods:
        raise ValueError("no answer methods supplied")
    results = {}
    total_faulty = sum(bool(actual) for actual in truth.values())
    for method in sorted(methods):
        by_case = answers.get(method, {})
        missing = sorted(truth.keys() - by_case.keys())
        if missing and not allow_missing:
            raise ValueError(f"{method}: missing {len(missing)} case(s): {', '.join(missing)}")
        top1 = top3 = faulty = normal = normal_false_positive = 0
        faulty_predictions = 0
        wrong_confirmed = confirmed_cases = 0
        measured = {key: [] for key in MEASUREMENTS}
        for case_id, (ranked, confirmed, measurements) in by_case.items():
            actual = truth[case_id]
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
        results[method] = {
            "coverage": rate(len(by_case), len(truth)),
            "faulty_prediction_coverage": rate(faulty_predictions, total_faulty),
            "faulty_abstention_count": faulty - faulty_predictions,
            "confirmation_coverage": rate(confirmed_cases, len(by_case)),
            "top1_exact": rate(top1, faulty),
            "top3": rate(top3, faulty),
            "false_confirmation_rate": rate(wrong_confirmed, confirmed_cases),
            "normal_false_positive_rate": rate(normal_false_positive, normal),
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
    return {"case_count": len(truth), "methods": results}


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
            "Pooled route counts describe measured duration availability across truth cohorts. "
            "Per-case route counts show whether each request cohort has at least five measured durations. "
            "Example: python tools/score_fault_lab.py --truth truth.jsonl --cases observations.jsonl "
            "--mcp-answers answers.jsonl --latency-threshold-ms 150"
        ),
    )
    parser.add_argument("--truth", required=True, type=Path)
    parser.add_argument("--answers", action="append", default=[], type=Path,
                        help="JSONL with private case IDs, repeatable")
    parser.add_argument("--mcp-answers", action="append", default=[], type=Path,
                        help="JSONL with public MCP case IDs, repeatable")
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
        if args.cases:
            if __package__:
                from .fault_lab_mcp import load_observations
            else:
                from fault_lab_mcp import load_observations
            cases, aliases = load_observations(args.cases)
            if set(aliases.values()) != truth.keys():
                raise ValueError("observation and truth case IDs differ")
            load_answers(args.mcp_answers, truth, aliases, answers)
        report = score(truth, answers, args.method, allow_missing=args.allow_missing)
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
