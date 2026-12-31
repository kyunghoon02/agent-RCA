"""Query the fault-lab benchmark via an MCP stdio subprocess."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

if __package__:
    from .fault_lab_mcp import PROTOCOL_VERSIONS
else:
    from fault_lab_mcp import PROTOCOL_VERSIONS


class Client:
    def __init__(self, process):
        self.process = process
        self.request_id = 0

    def send(self, method, params, *, notify=False):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.request_id += 1
            request["id"] = self.request_id
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        if notify:
            return None
        line = self.process.stdout.readline()
        if not line:
            raise ValueError("MCP server closed its output.")
        reply = json.loads(line)
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != self.request_id:
            raise ValueError("Unexpected MCP response.")
        if "error" in reply:
            raise ValueError(reply["error"]["message"])
        return reply["result"]

    def initialize(self):
        reply = self.send("initialize", {
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": {"name": "query-fault-lab", "version": "1.0.0"},
        })
        if reply.get("protocolVersion") not in PROTOCOL_VERSIONS:
            raise ValueError("Unsupported MCP protocol version.")
        self.send("notifications/initialized", {}, notify=True)

    def call(self, name, **arguments):
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        payload = result["content"][0]["text"]
        if result.get("isError"):
            raise ValueError(payload)
        return json.loads(payload)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--latency-threshold-ms", type=float, default=150)
    arm = parser.add_mutually_exclusive_group()
    arm.add_argument("--with-agent-rca", action="store_true")
    arm.add_argument("--with-monitoring", action="store_true")
    parser.add_argument("--tool", required=True, choices=(
        "list_cases", "get_case", "service_metrics", "analyze_case", "inspect_service",
    ))
    case = parser.add_mutually_exclusive_group()
    case.add_argument("--case-id")
    case.add_argument("--all", action="store_true", help="Emit one JSON line per public case.")
    parser.add_argument("--service")
    args = parser.parse_args(argv)
    if args.all and args.tool not in ("get_case", "service_metrics", "analyze_case"):
        parser.error("--all requires get_case, service_metrics, or analyze_case")
    if args.tool == "list_cases" and args.case_id is not None:
        parser.error("list_cases takes no case ID")
    if args.tool != "list_cases" and args.case_id is None and not args.all:
        parser.error("supply --case-id or --all")
    if (args.tool == "inspect_service") != (args.service is not None):
        parser.error("--service is required for inspect_service and only valid for that tool")

    cmd = [
        sys.executable, str(Path(__file__).with_name("fault_lab_agent_mcp.py")),
        "--cases", str(args.cases), "--latency-threshold-ms", str(args.latency_threshold_ms),
    ]
    if args.with_agent_rca:
        cmd.append("--with-agent-rca")
    if args.with_monitoring:
        cmd.append("--with-monitoring")
    try:
        with subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        ) as process:
            client = Client(process)
            client.initialize()
            if args.all:
                for case_id in client.call("list_cases")["case_ids"]:
                    print(json.dumps(client.call(args.tool, case_id=case_id)))
            else:
                arguments = {
                    key: value for key, value in
                    (("case_id", args.case_id), ("service", args.service)) if value is not None
                }
                print(json.dumps(client.call(args.tool, **arguments)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
