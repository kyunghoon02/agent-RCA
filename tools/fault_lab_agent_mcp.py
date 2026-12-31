"""Serve public fault-lab observations and optional Agent-RCA over MCP stdio."""

import argparse
import json
import math
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tools import fault_lab_mcp as public


def analysis_tool(name, description, *fields):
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
    analysis_tool("analyze_case", "Rank observed services and explain the ranking.", "case_id"),
    analysis_tool(
        "inspect_service", "Compare paired route metrics and counterevidence for a service.",
        "case_id", "service",
    ),
]
SCHEMAS = {tool["name"]: tool for tool in [*public.TOOLS, *ANALYSIS_TOOLS]}
PUBLIC_CALL = public.call_tool


def analyze(requests, threshold, service=None):
    from incident_platform.request_differential import compare_requests, rerank_services
    from tools.analyze_fault_lab import baseline_counts, differential_rows, grouped_services

    # Missing request latency is ineligible for a latency cohort or prior.
    requests = [{"duration_ms": -1, **request} for request in requests]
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


def dispatcher(threshold, enabled, audit):
    analysis_names = {tool["name"] for tool in ANALYSIS_TOOLS} if enabled else set()

    def call(cases, params):
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in SCHEMAS or (
            name in ("analyze_case", "inspect_service") and name not in analysis_names
        ):
            return public.tool_result("Unknown tool or invalid arguments.", is_error=True)
        fields = SCHEMAS[name]["inputSchema"].get("required", [])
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
    parser.add_argument("--with-agent-rca", action="store_true")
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
    if args.with_agent_rca:
        public.TOOLS = [*public.TOOLS, *ANALYSIS_TOOLS]
    public.call_tool = dispatcher(args.latency_threshold_ms, args.with_agent_rca, sys.stderr)
    public.serve(cases, sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
