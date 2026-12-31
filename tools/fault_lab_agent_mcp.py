"""Serve public fault-lab observations, monitoring, and optional Agent-RCA over MCP stdio."""

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tools import fault_lab_mcp as public


def read_only_tool(name, description, *fields):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {field: {"type": "string"} for field in fields},
            "required": list(fields),
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    }


ANALYSIS_TOOLS = [
    read_only_tool("analyze_case", "Rank observed services and explain the ranking.", "case_id"),
    read_only_tool(
        "inspect_service", "Compare paired route metrics and counterevidence for a service.",
        "case_id", "service",
    ),
]
MONITORING_TOOL = read_only_tool(
    "service_metrics",
    "Summarize route requests and service spans by request outcome with nearest-rank latency percentiles.",
    "case_id",
)
PUBLIC_CALL = public.call_tool


def latency_percentiles(samples):
    values = sorted(samples)
    return {
        "samples": len(values),
        **{
            f"p{percentile}": values[math.ceil(len(values) * percentile / 100) - 1] if values else None
            for percentile in (50, 95, 99)
        },
    }


def observed_metrics(observations, *, spans=False):
    metrics = {
        "span_count" if spans else "request_count": len(observations),
        "error_count": sum(row["error"] if spans else row["outcome"] == "error" for row in observations),
        "cache_hits": sum(row.get("cache_hit") is True for row in observations),
        "cache_misses": sum(row.get("cache_hit") is False for row in observations),
        "duration_ms": latency_percentiles(row["duration_ms"] for row in observations if "duration_ms" in row),
    }
    if spans:
        metrics["self_ms"] = latency_percentiles(row["self_ms"] for row in observations if "self_ms" in row)
    return metrics


def service_metrics(requests):
    routes = defaultdict(list)
    services = defaultdict(list)
    for request in requests:
        routes[request["route"]].append(request)
        request_services = defaultdict(list)
        for span in request["spans"]:
            request_services[span["service"]].append(span)
        for name, spans in request_services.items():
            services[name].append((request["outcome"], spans))

    def span_metrics(request_spans):
        return {
            "request_count": len(request_spans),
            **observed_metrics([span for _, spans in request_spans for span in spans], spans=True),
        }

    return {
        "routes": {
            route: {
                **observed_metrics(rows),
                "by_outcome": {
                    outcome: observed_metrics([row for row in rows if row["outcome"] == outcome])
                    for outcome in ("ok", "error")
                },
            }
            for route, rows in sorted(routes.items())
        },
        "services": {
            name: {
                **span_metrics(rows),
                "by_outcome": {
                    outcome: span_metrics([row for row in rows if row[0] == outcome])
                    for outcome in ("ok", "error")
                },
            }
            for name, rows in sorted(services.items())
        },
    }


def optional_segments(requests, threshold):
    try:
        from incident_platform.request_segments import compare_segments
    except ModuleNotFoundError as error:
        if error.name != "incident_platform.request_segments":
            raise
        return {}
    segment_requests = [
        {**request, "segments": {"cache_hit": request["cache_hit"]}}
        if type(request.get("cache_hit")) is bool else request
        for request in requests
    ]
    return {"segments": compare_segments(segment_requests, latency_threshold_ms=threshold)}


def analyze(requests, threshold, service=None):
    from incident_platform.request_differential import compare_requests, rerank_services
    from tools.analyze_fault_lab import baseline_counts, differential_rows, grouped_services

    # Missing request latency is ineligible for a latency cohort or prior.
    projected_requests = requests
    requests = [{"duration_ms": -1, **request} for request in projected_requests]
    services = sorted({span["service"] for request in requests for span in request["spans"]})
    if service is not None and service not in services:
        return None

    comparisons = compare_requests(requests, services=services, latency_threshold_ms=threshold)
    counts = baseline_counts(requests, threshold)
    groups = grouped_services(
        [{"service": name} for name in services], lambda row: -counts[row["service"]],
    )
    priors = [
        {"service": name, "rank": rank}
        for rank, group in enumerate(groups, 1)
        for name in group
    ]
    rows = rerank_services(priors, comparisons)
    if service is None:
        retained = differential_rows(requests, threshold)
        included = {row["service"] for row in retained}
        return {
            "ranked_services": grouped_services(retained, lambda row: row["rank"]),
            "confirmed_services": [],
            **optional_segments(projected_requests, threshold),
            "services": [
                {
                    **row,
                    "included": row["service"] in included,
                    "cohort_status": {
                        cohort: comparisons[row["service"]][cohort]["status"]
                        for cohort in ("error", "latency")
                    },
                    "propagation": comparisons[row["service"]].get("propagation", {}),
                }
                for row in rows
            ],
        }

    # compare_requests emits routes in first-occurrence order within each cohort.
    error_routes = dict.fromkeys(request["route"] for request in requests)
    latency_routes = dict.fromkeys(
        request["route"] for request in requests
        if request["outcome"] == "ok" and request["duration_ms"] >= 0
    )
    comparison = comparisons[service]
    cohorts = {}
    for cohort, route_names in (("error", error_routes), ("latency", latency_routes)):
        summary = comparison[cohort]
        cohorts[cohort] = {
            **summary,
            "routes": [
                {"route": route, **metrics}
                for route, metrics in zip(route_names, summary["routes"], strict=True)
            ],
        }
    row = next(row for row in rows if row["service"] == service)
    return {**row, **cohorts, "propagation": comparison.get("propagation", {})}


def dispatcher(threshold, tools, audit):
    schemas = {tool["name"]: tool for tool in tools}
    analysis_names = {tool["name"] for tool in ANALYSIS_TOOLS}

    def call(cases, params):
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in schemas:
            return public.tool_result("Unknown tool or invalid arguments.", is_error=True)
        fields = schemas[name]["inputSchema"].get("required", [])
        if (
            not isinstance(arguments, dict)
            or arguments.keys() != set(fields)
            or any(not isinstance(value, str) for value in arguments.values())
        ):
            return public.tool_result("Unknown tool or invalid arguments.", is_error=True)
        case_id = arguments.get("case_id")
        if case_id is not None and case_id not in cases:
            return public.tool_result("Unknown public case ID.", is_error=True)
        if name in analysis_names:
            value = analyze(cases[case_id]["requests"], threshold, arguments.get("service"))
            if value is None:
                return public.tool_result("Unknown observed service.", is_error=True)
            result = public.tool_result({"case_id": case_id, **value})
        elif name == "service_metrics":
            value = service_metrics(cases[case_id]["requests"])
            result = public.tool_result({"case_id": case_id, **value})
        else:
            result = PUBLIC_CALL(cases, params)
        audit.write(json.dumps({"tool": name, **arguments}) + "\n")
        audit.flush()
        return result

    return call


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--latency-threshold-ms", type=float, default=150)
    arm = parser.add_mutually_exclusive_group()
    arm.add_argument("--with-agent-rca", action="store_true")
    arm.add_argument("--with-monitoring", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.latency_threshold_ms) or args.latency_threshold_ms < 0:
        parser.error("--latency-threshold-ms must be finite and nonnegative")
    try:
        cases, _ = public.load_observations(args.cases)
    except (OSError, ValueError):
        parser.error("Unable to load public observations from --cases.")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    # Install the benchmark dispatch only in this standalone server process.
    tools = [*public.TOOLS]
    if args.with_agent_rca or args.with_monitoring:
        tools.append(MONITORING_TOOL)
    if args.with_agent_rca:
        tools.extend(ANALYSIS_TOOLS)
    public.TOOLS = tools
    public.call_tool = dispatcher(args.latency_threshold_ms, tools, sys.stderr)
    public.serve(cases, sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
