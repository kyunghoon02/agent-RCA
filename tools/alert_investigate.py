"""Query public alert-investigation evidence and append invocation metadata."""

import argparse
import json
import sys
from pathlib import Path
from time import perf_counter

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tools.build_alert_queries import make_query
from tools.fault_lab_agent_mcp import analyze, service_metrics
from tools.fault_lab_mcp import project_request
from tools.score_fault_lab import jsonl


RAW_TOOLS = ("metrics", "logs", "changes")
MEMORY_MODES = ("keyword", "vector", "hybrid")
MODES = ("monitoring", "rca", *MEMORY_MODES)
TOOLS = (*RAW_TOOLS, "traces", "service_metrics", "analyze", "memory")
LATENCY_THRESHOLD_MS = 150
TRACE_SAMPLE_SIZE = 3
TRACE_SPAN_LIMIT = 10


def case_rows(path, *, method=None):
    if path.resolve().name.casefold() == "truth.jsonl":
        raise ValueError("invalid input path")
    rows = {}
    for _, row in jsonl(path):
        if method is not None and row.get("method") != method:
            continue
        case_id = row["case_id"]
        if not isinstance(case_id, str) or not case_id or case_id in rows:
            raise ValueError("invalid or duplicate case ID")
        rows[case_id] = row
    return rows


def sample_traces(requests, service):
    matching = [
        request for request in requests
        if service is None or any(span["service"] == service for span in request["spans"])
    ]
    return {
        "request_count": len(matching),
        "samples": [
            {**request, "span_count": len(request["spans"]), "spans": request["spans"][:TRACE_SPAN_LIMIT]}
            for request in matching[:TRACE_SAMPLE_SIZE]
        ],
    }


def query(tool, case, observation, retrieval, service, batch):
    if tool in RAW_TOOLS:
        return [row for row in observation[tool] if service is None or row["service"] == service]
    if tool == "memory":
        return [{"id": hit["id"], "text": hit["text"]} for hit in retrieval.get("hits", [])]

    requests = [project_request(request, "public case") for request in case["requests"]]
    if tool == "traces":
        return sample_traces(requests, service)
    if tool == "service_metrics":
        result = service_metrics(requests)
        if service is not None:
            result["services"] = {name: row for name, row in result["services"].items() if name == service}
        return result

    result = analyze(requests, LATENCY_THRESHOLD_MS, service)
    if batch and service is None:
        return {"ranked_services": result["ranked_services"], "confirmed_services": result["confirmed_services"]}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--mode", required=True, choices=MODES)
    parser.add_argument("--case", required=True, help="Public case ID or 'all' for a compact JSON array.")
    parser.add_argument("--tool", required=True, choices=TOOLS)
    parser.add_argument("--service", help="Filter observations or inspect a service in Agent-RCA.")
    parser.add_argument("--guidance", action="store_true", help="Include guidance from public evidence in RCA and memory modes.")
    args = parser.parse_args(argv)

    started = perf_counter()
    selected = []
    stdout = ""
    error = None
    batch = args.case == "all"
    try:
        if args.tool == "analyze" and args.mode == "monitoring":
            raise ValueError("tool unavailable")
        if args.tool == "memory" and args.mode not in MEMORY_MODES:
            raise ValueError("tool unavailable")
        if args.guidance and args.mode == "monitoring":
            raise ValueError("guidance unavailable")
        public = args.root / "public"
        cases = case_rows(public / "cases.jsonl")
        selected = list(cases) if batch else [args.case] if args.case in cases else []
        if not batch and not selected:
            raise ValueError("unknown case")
        alerts = case_rows(public / "alerts.jsonl")
        observations = (
            case_rows(public / "observations.jsonl") if args.tool in RAW_TOOLS or args.guidance else {}
        )
        retrieval = (
            case_rows(args.root / "retrieval.jsonl", method=args.mode) if args.tool == "memory" else {}
        )
        results = []
        for case_id in selected:
            alert = alerts[case_id]["alert"]
            if not isinstance(alert, str):
                raise ValueError("invalid alert")
            result = query(
                args.tool, cases[case_id], observations.get(case_id, {}), retrieval.get(case_id, {}),
                args.service, batch,
            )
            record = {"case_id": case_id, "alert": alert, args.tool: result}
            if args.guidance:
                from incident_platform.common_guidance import suggest

                text, _ = make_query(cases[case_id], alert, observations[case_id])
                record["guidance"] = suggest(text)
            results.append(record)
        stdout = json.dumps(results if batch else results[0], separators=(",", ":"))
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        error = "tool unavailable, unknown case ID, or invalid investigation input"

    audit = {
        "case_ids": selected,
        "tool": args.tool,
        "duration_ms": (perf_counter() - started) * 1000,
        "output_chars": len(stdout),
    }
    try:
        audit_path = args.root / f"{args.mode}.audit.jsonl"
        if audit_path.resolve().parent != args.root.resolve() or audit_path.is_symlink():
            raise ValueError("invalid audit path")
        with audit_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(audit) + "\n")
    except (OSError, ValueError):
        parser.error("could not append the investigation audit")
    if error:
        parser.error(error)
    print(stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
