"""Expose the fixed live-lab probes as a read-only stdio MCP server."""

import json
import sys

from evaluation.live_lab.probes import SERVICES, TOOLS, query

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "environment": {"type": "string", "enum": list(SERVICES)},
        "start": {"type": "number", "description": "Window start in Unix seconds"},
        "end": {"type": "number", "description": "Window end in Unix seconds"},
    },
    "required": ["environment", "start", "end"],
    "additionalProperties": False,
}
DESCRIPTIONS = {
    "metrics": "Request rate, 5xx fraction, and p95 latency in milliseconds by service.",
    "logs": "Bounded count of error-like log lines by service.",
    "traces": "Sampled span counts, error counts, and maximum duration by service.",
    "locks": "Current database lock waits with waiter and holder IDs.",
    "pods": "Current lab Kubernetes pod status and readiness.",
}


def _error(response, code, message):
    return {**response, "error": {"code": code, "message": message}}


def dispatch(request):
    response = {"jsonrpc": "2.0", "id": None}
    if not isinstance(request, dict):
        return _error(response, -32600, "Invalid Request")
    response["id"] = request.get("id")
    method = request.get("method")
    if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _error(response, -32600, "Invalid Request")
    if "id" not in request:
        return None
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _error(response, -32602, "Invalid params")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "rca-live-lab", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": DESCRIPTIONS[name], "inputSchema": INPUT_SCHEMA,
             "annotations": {"readOnlyHint": True}}
            for name in TOOLS
        ]}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if name not in TOOLS or not isinstance(args, dict) or args.keys() != set(INPUT_SCHEMA["required"]):
            return _error(response, -32602, "Invalid tool or arguments")
        data = query(name, **args)
        result = {
            "content": [{"type": "text", "text": json.dumps(data)}],
            "isError": "error" in data,
        }
    else:
        return _error(response, -32601, "Method not found")
    return {**response, "result": result}


def main():
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            response = _error({"jsonrpc": "2.0", "id": None}, -32700, "Parse error")
        else:
            response = dispatch(request)
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
