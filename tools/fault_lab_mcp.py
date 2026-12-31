"""Serve only the benchmark's public observations over newline-delimited MCP stdio."""

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

if __package__:
    from .score_fault_lab import jsonl, label, measurement, unique_object
else:
    from score_fault_lab import jsonl, label, measurement, unique_object


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TOOLS = [
    {
        "name": "list_cases",
        "description": "List public case IDs.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_case",
        "description": "Read the observed requests and spans for one public case ID.",
        "inputSchema": {
            "type": "object",
            "properties": {"case_id": {"type": "string"}},
            "required": ["case_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


def project_request(request, where):
    if not isinstance(request, dict):
        raise ValueError(f"{where}: expected a request object")
    outcome = request.get("outcome")
    if outcome not in ("ok", "error"):
        raise ValueError(f"{where}.outcome: expected 'ok' or 'error'")
    spans = request.get("spans")
    if not isinstance(spans, list):
        raise ValueError(f"{where}.spans: expected a span array")
    projected = {
        "outcome": outcome,
        "route": label(request.get("route"), f"{where}.route"),
        "spans": [],
    }
    if "duration_ms" in request:
        projected["duration_ms"] = measurement(request["duration_ms"], f"{where}.duration_ms")
    if type(request.get("cache_hit")) is bool:
        projected["cache_hit"] = request["cache_hit"]
    raw_ids = [
        span.get("span_id") if isinstance(span, dict) else None for span in spans
    ]
    counts = Counter(value for value in raw_ids if isinstance(value, str) and value)
    aliases = {
        value: f"span-{index}"
        for index, value in enumerate(raw_ids, 1)
        if isinstance(value, str) and value and counts[value] == 1
    }
    has_topology = False
    malformed_timing = False
    children = defaultdict(list)
    for span, raw_id in zip(spans, raw_ids):
        if not isinstance(span, dict) or type(span.get("error")) is not bool:
            raise ValueError(f"{where}.spans: each span must supply a boolean error")
        public_span = {
            "service": label(span.get("service"), f"{where}.spans.service"),
            "duration_ms": measurement(span.get("duration_ms"), f"{where}.spans.duration_ms"),
            "error": span["error"],
        }
        if "self_ms" in span:
            public_span["self_ms"] = measurement(span["self_ms"], f"{where}.spans.self_ms")
            if public_span["self_ms"] > public_span["duration_ms"]:
                raise ValueError(f"{where}.spans.self_ms: cannot exceed duration_ms")
        if type(span.get("cache_hit")) is bool:
            public_span["cache_hit"] = span["cache_hit"]
        has_topology |= any(key in span for key in ("span_id", "parent_span_id", "start_ms"))
        span_id = aliases.get(raw_id) if isinstance(raw_id, str) else None
        if span_id is not None:
            public_span["span_id"] = span_id
            parent = span.get("parent_span_id")
            if parent == "" or ("parent_span_id" in span and parent is None):
                public_span["parent_span_id"] = ""
                children[""].append(span_id)
            elif isinstance(parent, str) and parent in aliases:
                public_parent = aliases[parent]
                public_span["parent_span_id"] = public_parent
                children[public_parent].append(span_id)
        if "start_ms" in span:
            try:
                public_span["start_ms"] = measurement(span["start_ms"], f"{where}.spans.start_ms")
            except ValueError:
                malformed_timing = True
        projected["spans"].append(public_span)
    if has_topology or request.get("topology_complete") is True:
        # Every unique span must be reachable from a single explicit root.
        # Disconnected spans include cycles and links to missing parents.
        reachable = list(children[""])
        for span_id in reachable:
            reachable.extend(children[span_id])
        if len(children[""]) != 1 or len(reachable) != len(spans) or malformed_timing:
            projected["topology_complete"] = False
    if request.get("topology_complete") is False:
        projected["topology_complete"] = False
    return projected


def load_observations(path):
    """Build public IDs using observation order independent of private case names."""
    if path.resolve().name.casefold() == "truth.jsonl":
        raise ValueError("the MCP observation input cannot be truth.jsonl")
    observed = []
    seen = set()
    for where, row in jsonl(path):
        case_id = label(row.get("case_id"), f"{where}.case_id")
        if case_id in seen:
            raise ValueError(f"{where}: duplicate observation case ID")
        seen.add(case_id)
        requests = row.get("requests")
        if not isinstance(requests, list):
            raise ValueError(f"{where}.requests: expected a request array")
        public_requests = [project_request(request, where) for request in requests]
        encoded = json.dumps(public_requests, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("ascii")).digest()
        observed.append((digest, case_id, public_requests))
    cases = {}
    aliases = {}
    for index, (_, original_id, requests) in enumerate(
        sorted(observed, key=lambda item: item[0]), 1
    ):
        public_id = f"case-{index:06}"
        cases[public_id] = {"case_id": public_id, "requests": requests}
        aliases[public_id] = original_id
    return cases, aliases


def tool_result(value, *, is_error=False):
    return {
        "content": [{"type": "text", "text": value if is_error else json.dumps(value)}],
        "isError": is_error,
    }


def call_tool(cases, params):
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        return tool_result("Expected an arguments object.", is_error=True)
    if name == "list_cases" and not arguments:
        return tool_result({"case_ids": list(cases)})
    if name == "get_case" and arguments.keys() == {"case_id"}:
        case_id = arguments["case_id"]
        if isinstance(case_id, str) and case_id in cases:
            return tool_result(cases[case_id])
        return tool_result("Unknown public case ID.", is_error=True)
    return tool_result("Unknown tool or invalid arguments.", is_error=True)


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(cases, stdin, stdout):
    initialized = False
    ready = False
    for line in stdin:
        try:
            request = json.loads(line, object_pairs_hook=unique_object)
        except ValueError:
            response = rpc_error(None, -32700, "Parse error")
        else:
            method = request.get("method") if isinstance(request, dict) else None
            request_id = request.get("id") if isinstance(request, dict) else None
            if (
                not isinstance(method, str)
                or request.get("jsonrpc") != "2.0"
                or ("id" in request and type(request_id) not in (int, str))
            ):
                response = rpc_error(None, -32600, "Invalid request")
            elif "id" not in request:
                if method == "notifications/initialized" and initialized:
                    ready = True
                continue
            else:
                params = request.get("params", {})
                result = {}
                response = None
                if not isinstance(params, dict):
                    response = rpc_error(request_id, -32602, "Invalid params")
                elif method == "initialize" and not initialized:
                    version = params.get("protocolVersion")
                    if not isinstance(version, str) or not version:
                        response = rpc_error(request_id, -32602, "Expected protocolVersion")
                    else:
                        initialized = True
                        result = {
                            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "fault-lab", "version": "1.0.0"},
                        }
                elif method == "ping":
                    pass
                elif not ready:
                    response = rpc_error(request_id, -32002, "Server not initialized")
                elif method == "tools/list":
                    result = {"tools": TOOLS}
                elif method == "tools/call":
                    result = call_tool(cases, params)
                else:
                    response = rpc_error(request_id, -32601, "Method not found")
                if response is None:
                    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        stdout.write(json.dumps(response, ensure_ascii=True, allow_nan=False) + "\n")
        stdout.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        cases, _ = load_observations(args.cases)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    serve(cases, sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
