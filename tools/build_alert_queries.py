"""Build investigation queries from the alert lab's public observations."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from statistics import median


def read_cases(path):
    if path.resolve() != path.parent.parent.resolve() / "public" / path.name:
        raise ValueError("input must be inside the public directory")
    rows = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            case_id = row["case_id"]
            if not isinstance(case_id, str) or not case_id or case_id in rows:
                raise ValueError("invalid or duplicate case ID")
            rows[case_id] = row
    return rows


def alert_route(alert, requests):
    routes = {request["route"] for request in requests}
    mentioned = routes.intersection(re.split(r"\s+", alert))
    if len(mentioned) == 1:
        return mentioned.pop()
    if not mentioned and len(routes) == 1:
        return routes.pop()
    return None


def collect_evidence(requests):
    baseline_samples = defaultdict(list)
    for request in requests:
        if request["outcome"] == "ok":
            for span in request["spans"]:
                if not span["error"] and "self_ms" in span:
                    baseline_samples[span["service"]].append(span["self_ms"])
    # The faster half of successful samples provides a comparison even when
    # latency is the only observed problem and all requests return success.
    baselines = {
        service: median(sorted(samples)[: (len(samples) + 1) // 2])
        for service, samples in baseline_samples.items() if len(samples) >= 3
    }

    support = Counter()
    local_errors = Counter()
    propagated_errors = Counter()
    successful = Counter()
    slow_times = defaultdict(list)
    for request in requests:
        spans = request["spans"]
        parents_with_failed_children = {
            span.get("parent_span_id") for span in spans
            if span["error"] and span.get("parent_span_id")
        }
        failed_here = set()
        propagated_here = set()
        successful_here = set()
        slow_here = {}
        for span in spans:
            service = span["service"]
            if span["error"]:
                if span.get("span_id") in parents_with_failed_children:
                    propagated_here.add(service)
                else:
                    failed_here.add(service)
            elif request["outcome"] == "ok":
                successful_here.add(service)
            baseline = baselines.get(service)
            self_ms = span.get("self_ms")
            if baseline is not None and self_ms is not None:
                if self_ms >= max(3 * baseline, baseline + 10):
                    slow_here[service] = max(self_ms, slow_here.get(service, 0))
        support.update(failed_here.union(slow_here))
        local_errors.update(failed_here)
        propagated_errors.update(propagated_here)
        successful.update(successful_here.difference(slow_here))
        for service, self_ms in slow_here.items():
            slow_times[service].append(self_ms)
    return support, local_errors, propagated_errors, successful, slow_times, baselines


def make_query(case, alert, observations):
    route = alert_route(alert, case["requests"])
    if route is None:
        return f"{alert.rstrip('.')}. No single alert route can be matched to the traces.", None
    requests = [request for request in case["requests"] if request["route"] == route]
    support, errors, propagation, successful, slow_times, baselines = collect_evidence(requests)
    ok = sum(request["outcome"] == "ok" for request in requests)
    summary = f"{alert.rstrip('.')}. {ok}/{len(requests)} sampled {route} requests succeeded."
    if not support:
        return f"{summary} No local span errors or clear self-time increases were observed.", None

    strongest = max(support.values())
    candidates = sorted(service for service, count in support.items() if count == strongest)
    details = []
    for service in candidates[:3]:
        signals = []
        if errors[service]:
            statuses = sorted({
                row["http_status"] for row in observations.get("logs", [])
                if row.get("route") == route and row.get("service") == service
                and row.get("http_status", 0) >= 500
            })
            status_text = f" (HTTP {'/'.join(map(str, statuses))} in route logs)" if statuses else ""
            signals.append(f"errors without failed child spans on {errors[service]} requests{status_text}")
        if slow_times[service]:
            typical_slow = median(slow_times[service])
            signals.append(
                f"self time around {typical_slow:.1f} ms versus {baselines[service]:.1f} ms "
                f"in faster successful samples ({len(slow_times[service])} requests)"
            )
        details.append(
            f"{service} showed {' and '.join(signals)} and appeared healthy on "
            f"{successful[service]} successful requests"
        )
    if propagation:
        propagated = ", ".join(f"{service} ({count})" for service, count in sorted(propagation.items()))
        details.append(f"failed children accompanied errors in {propagated}")
    action = (
        f"Compare affected and successful {route} traces for {candidates[0]}."
        if len(candidates) == 1 else
        f"Compare the {len(candidates)} services with equal evidence across affected {route} traces."
    )
    return f"{summary} {'. '.join(details)}. {action}", candidates[0] if len(candidates) == 1 else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args(argv)
    public = args.root / "public"
    try:
        cases = read_cases(public / "cases.jsonl")
        alerts = read_cases(public / "alerts.jsonl")
        observations = read_cases(public / "observations.jsonl")
        if cases.keys() != alerts.keys() or cases.keys() != observations.keys():
            raise ValueError("public files must contain the same case IDs")
        rows = []
        for case_id, case in cases.items():
            query, service = make_query(case, alerts[case_id]["alert"], observations[case_id])
            rows.append({"id": case_id, "text": query, "project": "shop", "service": service})
        output = args.root / "alert_queries.jsonl"
        if output.is_symlink():
            raise ValueError("invalid output path")
        output.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8",
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        parser.error("could not build queries from public alert-lab files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
