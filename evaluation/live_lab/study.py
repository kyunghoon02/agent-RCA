"""Blind live-lab study. Run with src on PYTHONPATH from the repository root.

python -m evaluation.live_lab.study --root DIR alerts
python -m evaluation.live_lab.study --root DIR inspect --case ID --mode rca --tool metrics
python -m evaluation.live_lab.study --root DIR inspect --case ID --mode active
python -m evaluation.live_lab.study --root DIR inspect --case ID --mode integrated

cases.jsonl rows contain case_id, environment (mono, msa or k8s), alert and
observations. Each observation is an object under its tool name. Metrics use
services[name] fields request_rate, error_rate and latency_ms. Run a metrics
inspection to obtain the ranking in rca or memory mode. Memory, active and integrated
require the separate live_lab.history lookup to be prepared.
Alerts include the static deployment catalog shared by all study modes.
Memory refreshes at the first matching audit prefix with at least two distinct
usable tool reads. Active refreshes when observed signals can match history and
the investigator can still probe. Integrated applies the product eligibility
policy to the initial alert and projects the investigation into a report update.

Use a fresh root per repetition. audit.sqlite3 enforces four reads per case
and mode across processes. Keep raw snapshots outside evaluators' access.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys

from incident_platform import report_update
from incident_platform.active_investigation import investigate
from incident_platform.investigation_policy import needs_investigation
from incident_platform.krca import APIEdgeSignal, APIRef, KRCADrilldownLocalizer, KRCADrilldownPolicy

MODES = ("gpt", "rca", "memory", "active", "integrated")
BUDGET = 4
PROTOCOL = "2024-11-05"
ALERT_FIELDS = ("service", "operation", "error_rate", "latency_ms", "request_rate")
SIGNALS = {"logs": "error_count", "traces": "error_rate",
           "locks": "lock_wait_ms", "pods": "unavailable"}
TOOLS = ("metrics", *SIGNALS)

# Keep these names aligned with compose.yaml, observability.yaml and
# k8s/workloads.yaml. Internal operation ownership comes from app/main.py.
OBSERVABILITY_SERVICES = ("prometheus", "tempo", "loki")
DISTRIBUTED_SERVICES = ("gateway", "orders", "profile", "db", "cache")
DEPLOYMENT_CATALOG = {
    "mono": {
        "services": ("monolith", "db", *OBSERVABILITY_SERVICES),
        "internal_operations": {"profile": "monolith"},
    },
    "msa": {
        "services": (*DISTRIBUTED_SERVICES, *OBSERVABILITY_SERVICES),
        "internal_operations": {},
    },
    "k8s": {
        "services": (*DISTRIBUTED_SERVICES, *OBSERVABILITY_SERVICES),
        "internal_operations": {},
    },
}


class StudyError(Exception):
    pass


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def _cases(root):
    cases = {}
    with (root / "cases.jsonl").open(encoding="utf-8") as source:
        for line in source:
            case = json.loads(line)
            case_id = case["case_id"]
            if not isinstance(case_id, str) or not case_id or case_id in cases:
                raise StudyError("case IDs must be unique nonempty strings")
            environment = case["environment"]
            if not isinstance(environment, str) or environment not in DEPLOYMENT_CATALOG:
                raise StudyError("unknown case environment")
            alert = case["alert"]
            case["alert"] = {
                "service": alert["service"], "operation": alert["operation"],
                **{key: alert.get(key) for key in ALERT_FIELDS[2:]},
            }
            cases[case_id] = case
    return cases


def _audit(root, case_id, mode, tool=None):
    with closing(sqlite3.connect(root / "audit.sqlite3")) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY, case_id TEXT NOT NULL, mode TEXT NOT NULL, tool TEXT NOT NULL
        )""")
        db.execute("BEGIN IMMEDIATE")
        used = db.execute(
            "SELECT count(*) FROM calls WHERE case_id = ? AND mode = ?", (case_id, mode),
        ).fetchone()[0]
        if tool is None:
            return used
        if used >= BUDGET:
            raise StudyError("tool budget exhausted")
        db.execute("INSERT INTO calls (case_id, mode, tool) VALUES (?, ?, ?)",
                   (case_id, mode, tool))
        return used + 1


def _tools(environment):
    return TOOLS if environment == "k8s" else TOOLS[:-1]


def _observation(tool, payload):
    if tool != "logs" or "services" not in payload:
        return payload
    services = {}
    for service, row in payload["services"].items():
        if "errors" not in row:
            services[service] = row
            continue
        groups = {}
        for error in row["errors"]:
            key = json.dumps(error, sort_keys=True)
            if key not in groups:
                groups[key] = {**error, "occurrences": 0}
            groups[key]["occurrences"] += 1
        services[service] = {**row, "errors": list(groups.values())}
    return {**payload, "services": services}


def _serve(root, case_id, mode, case):
    tools = _tools(case["environment"])
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                "serverInfo": {"name": "live-lab-snapshot", "version": "1.0"},
            }
        elif method == "tools/list":
            response["result"] = {"tools": [
                {"name": name, "description": f"Read the {name} snapshot",
                 "inputSchema": {"type": "object", "additionalProperties": False}}
                for name in tools
            ]}
        elif method == "tools/call":
            params = request.get("params", {})
            tool = params.get("name")
            if tool not in tools or params.get("arguments", {}) != {}:
                response["error"] = {"code": -32602, "message": "invalid tool or arguments"}
            else:
                try:
                    used = _audit(root, case_id, mode, tool)
                    payload = encode(_observation(tool, case["observations"].get(tool, {})))
                    response["result"] = {
                        "content": [{"type": "text", "text": payload}], "_meta": {"used": used},
                    }
                except StudyError as error:
                    response["result"] = {
                        "isError": True, "content": [{"type": "text", "text": str(error)}],
                    }
        else:
            response["error"] = {"code": -32601, "message": "unknown method"}
        print(encode(response), flush=True)


class SnapshotClient:
    def __init__(self, process):
        self.process = process
        self.counter = 0
        self._request("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "live-lab-study", "version": "1.0"},
        })
        self._send({"method": "notifications/initialized"})
        self.tools = {row["name"] for row in self._request("tools/list")["tools"]}

    def _send(self, request):
        self.process.stdin.write(encode({"jsonrpc": "2.0", **request}) + "\n")
        self.process.stdin.flush()

    def _request(self, method, params=None):
        self.counter += 1
        self._send({"id": self.counter, "method": method, "params": params or {}})
        line = self.process.stdout.readline()
        if not line:
            raise StudyError("snapshot MCP server closed its output")
        response = json.loads(line)
        if response.get("id") != self.counter:
            raise StudyError("snapshot MCP response ID mismatch")
        if "error" in response:
            raise StudyError(response["error"]["message"])
        return response["result"]

    def fetch(self, tool):
        if tool not in self.tools:
            raise StudyError(f"tool unavailable: {tool}")
        result = self._request("tools/call", {"name": tool, "arguments": {}})
        payload = result["content"][0]["text"]
        if result.get("isError", False):
            raise StudyError(payload)
        self.used = result["_meta"]["used"]
        return json.loads(payload)


def rank_services(alert, metrics):
    """Rank aggregate latency proxies through the product KRCA localizer.

    Single-window scalars cannot supply baselines, p-values, correlations or
    real call edges. The proxy models each observed non-entrypoint service
    as one candidate edge with relative latency as its only available feature.
    """
    source = APIRef(alert["service"], alert["operation"])
    latencies = {
        name: row["latency_ms"] for name, row in metrics.get("services", {}).items()
        if name != source.service and type(row.get("latency_ms")) in (int, float)
        and math.isfinite(row["latency_ms"]) and row["latency_ms"] > 0
    }
    if not latencies:
        return []
    scale = max(latencies.values())
    signals = (
        APIEdgeSignal(
            parent=source, child=APIRef(name, source.operation),
            failure_rate_correlation=0, failure_rate_p_value=1,
            latency_anomaly=value / scale, latency_fluctuation_contribution=0,
            latency_correlation=0, evidence_ids=(f"ev-snapshot-{index}",),
        )
        for index, (name, value) in enumerate(latencies.items())
    )
    localizer = KRCADrilldownLocalizer(policy=KRCADrilldownPolicy(propagation_threshold=0))
    return [
        {"service": row.api.service, "score": row.score}
        for row in localizer.localize(source, signals).top_services
    ]


def _lookup(alert, environment, *, observations=None):
    from .history import lookup

    return lookup(alert, environment, observations=observations)


def _snapshot_memory(root, case_id, case, used):
    """Use the first matching prefix within this caller's audited reads."""
    from .history import lookup_ready

    with closing(sqlite3.connect(root / "audit.sqlite3")) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS memory_lookups (
            case_id TEXT NOT NULL, stage INTEGER NOT NULL, result TEXT NOT NULL,
            PRIMARY KEY (case_id, stage)
        )""")
        db.execute("BEGIN IMMEDIATE")
        tools = db.execute(
            """SELECT tool FROM calls WHERE case_id = ? AND mode = 'memory'
               ORDER BY id LIMIT ?""",
            (case_id, used),
        )
        observed = {}
        stages = (None,)
        for (tool,) in tools:
            payload = case["observations"].get(tool, {})
            if tool in observed or not payload or "error" in payload:
                continue
            observed[tool] = _observation(tool, payload)
            if len(observed) >= 2 and lookup_ready(
                case["alert"], case["environment"], observations=observed,
            ):
                stages = (None, observed)
                break

        for stage, observations in enumerate(stages):
            cached = db.execute(
                "SELECT result FROM memory_lookups WHERE case_id = ? AND stage = ?",
                (case_id, stage),
            ).fetchone()
            if cached is not None:
                result = json.loads(cached[0])
                continue
            result = _lookup(case["alert"], case["environment"], observations=observations)
            db.execute("INSERT INTO memory_lookups VALUES (?, ?, ?)", (case_id, stage, encode(result)))
        return result


def _number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _initial_report(case_id, alert):
    """Map the public alert to the product's initial SLI report contract."""
    error_rate = alert.get("error_rate")
    latency = alert.get("latency_ms")
    traffic = alert.get("request_rate")
    valid_error = _number(error_rate) and error_rate <= 1
    valid_latency = _number(latency)
    kind = "latency"
    if valid_error and error_rate >= 0.05:
        status, kind = "DEGRADED", "failure_rate"
    elif valid_latency and latency >= 500:
        status = "DEGRADED"
    elif valid_error and valid_latency and _number(traffic) and traffic > 0:
        status = "NOT_DEGRADED"
    else:
        status = "INSUFFICIENT_DATA"
    return {
        "report_id": f"rpt-{case_id}",
        "root_cause": None,
        "sli_assessment": {
            "entrypoint": {"service": alert["service"]},
            "sli_kind": kind,
            "impact": {"status": status, "kind": kind},
        },
    }


def _probe_value(name, payload, service):
    """Extract a measured value or return None for unavailable observations."""
    if "error" in payload:
        return None
    if name == "locks":
        waits = payload.get("waits")
        if not isinstance(waits, list):
            return None
        seconds = [wait.get("wait_seconds") for wait in waits]
        if all(map(_number, seconds)):
            return 1000 * max(seconds, default=0)
        return None
    if name == "pods":
        pods = [
            row for row in payload.get("pods", [])
            if row.get("name", "").startswith(f"{service}-") and type(row.get("ready")) is bool
        ]
        return int(any(not row["ready"] for row in pods)) if pods else None
    row = payload.get("services", {}).get(service, {})
    errors = row.get("error_count")
    if not _number(errors):
        return None
    if name == "logs":
        return errors
    spans = row.get("span_count")
    if _number(spans) and 0 < spans and errors <= spans:
        return errors / spans
    return None


def _active(alert, environment, fetch, *, budget, tool=None, initial_report=None, case_id=None):
    """Select tools through the product investigator within the shared budget.

    Zero is the reference for error rate, readiness failure and lock waits.
    These are zero-reference checks, without a measured historical baseline.
    Log error counts remain unmapped to the gate's rate-based hypotheses.
    Trace error rate represents the highest observed rate on the request path.
    Database measurements retain the database subject. The lab's database
    service is db. The shared timestamp denotes probe input assembly, not
    backend event time.
    """
    from .history import lookup_ready

    calls, observations = [], {}

    def collect(name):
        if len(calls) >= budget:
            raise StudyError("tool budget exhausted")
        calls.append(name)
        payload = fetch(name)
        observations[name] = payload
        return payload

    if tool is not None and tool not in _tools(environment):
        raise StudyError(f"tool unavailable: {tool}")
    if tool not in (None, "metrics") and budget < 2:
        raise StudyError("metrics and the requested tool require two available calls")
    ranking = rank_services(alert, collect("metrics"))
    history = _lookup(alert, environment)
    service = ranking[0]["service"] if ranking else alert["service"]
    anchor = datetime.now(timezone.utc)

    def collect_rows(name, subject, signal):
        payload = collect(name)
        if name == "traces":
            values = (
                _probe_value(name, payload, traced_service)
                for traced_service in payload.get("services", {})
            )
            value = max((value for value in values if value is not None), default=None)
        else:
            value = _probe_value(name, payload, service)
        if value is None:
            return []
        return [{
            "evidence_id": f"ev-live-lab-{name}", "service": service, "subject": subject,
            "signal": signal, "source": name, "at": anchor.isoformat(),
            "value": value, "baseline": 0,
        }]

    keys = {}
    probes = {}
    for name in _tools(environment)[1:]:
        # Kubernetes membership alone is insufficient to spend a probe on
        # pod health. Reserve the default checks for traces, locks and logs.
        if name == "pods" and tool != name and not any(
            name in item.get("suggested_tools", []) for item in history
        ):
            continue
        subject = {"locks": "database", "traces": "request-path"}.get(name, service)
        signal = SIGNALS[name]
        key = f"{subject}:{signal}"
        keys[name] = key
        probes[key] = lambda name=name, subject=subject, signal=signal: collect_rows(name, subject, signal)
    def suggested_keys():
        return list(dict.fromkeys(
            keys[name] for item in history for name in item.get("suggested_tools", [])
            if isinstance(name, str) and name in keys
        ))

    def refresh_ready(_rows):
        return len(observations) > 1 and lookup_ready(alert, environment, observations=observations)

    def refresh(_rows):
        nonlocal history
        history = _lookup(alert, environment, observations=dict(observations))
        return suggested_keys()

    result = investigate(
        service=service, start=anchor, end=anchor, probes=probes,
        max_probes=budget - 1, memory_keys=suggested_keys(), evidence_refresh=refresh,
        evidence_refresh_ready=refresh_ready,
        planner=(lambda state: {"family": "performance",
                                "subject": keys[tool].partition(":")[0],
                                "keys": [keys[tool]]})
        if tool in keys else None,
    )
    attribution = result.get("attribution", {})
    resource_services = {service: service, "database": "db"}
    response = {
        "ranking": ranking, "memory": history, "observations": observations,
        "calls": calls, "call_count": len(calls),
        "investigation": {
            "signals": [
                {field: row[field] for field in ("evidence_id", "subject", "signal", "value", "baseline")}
                for row in result["observations"]
            ],
            "steps": [{field: step[field] for field in ("key", "outcome")} for step in result["steps"]],
            "findings": result["findings"], "stop_reason": result["stop_reason"],
            "attribution": {
                "investigated_service": service,
                "affected_services": [alert["service"]],
                "cause_candidates": [
                    {**candidate, "resource_service": resource_services.get(candidate["resource"])}
                    for candidate in attribution.get("cause_candidates", ())
                ],
            },
        },
    }
    if initial_report is not None:
        impact = initial_report["sli_assessment"]["impact"]
        affected = [alert["service"]] if impact["status"] == "DEGRADED" else []
        report_id = initial_report["report_id"]
        result["selection"] = {
            "service": service, "entrypoint": alert["service"],
            "reason": "unique_leader" if ranking else "entrypoint",
        }
        result["source_report_id"] = report_id
        result["attribution"] = {**attribution, "affected_services": affected}
        response["investigation"]["attribution"]["affected_services"] = affected
        response["initial_status"] = impact["status"]
        response["analysis_update"] = report_update.analysis_update(case_id, report_id, result)
    return response


def run_live_active(alert, environment, fetch):
    """Investigate a running fault using at most four fetch(tool) calls."""
    return _active(
        {key: alert[key] for key in ALERT_FIELDS}, environment,
        lambda name: _observation(name, fetch(name)), budget=BUDGET,
    )


def _inspect(root, case_id, mode, case, tool):
    if mode not in ("active", "integrated") and tool is None:
        raise StudyError("--tool is required outside active mode")
    used = _audit(root, case_id, mode)
    initial_report = _initial_report(case_id, case["alert"]) if mode == "integrated" else None
    if initial_report is not None and not needs_investigation(initial_report):
        return {
            "case_id": case_id, "mode": mode, "used": used,
            "initial_status": initial_report["sli_assessment"]["impact"]["status"],
            "ranking": [], "memory": [], "observations": {}, "investigation": None,
            "analysis_update": None, "calls": [], "call_count": 0,
        }
    if used >= BUDGET:
        raise StudyError("tool budget exhausted")
    command = [
        sys.executable, "-m", "evaluation.live_lab.study", "--root", str(root),
        "_serve", "--case", case_id, "--mode", mode,
    ]
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
    ) as process:
        try:
            client = SnapshotClient(process)
            if mode in ("active", "integrated"):
                result = _active(case["alert"], case["environment"], client.fetch,
                                 budget=BUDGET - used, tool=tool,
                                 initial_report=initial_report, case_id=case_id)
            else:
                observation = client.fetch(tool)
                result = {"tool": tool, "observation": observation}
                if mode != "gpt" and tool == "metrics":
                    result["ranking"] = rank_services(case["alert"], observation)
                if mode == "memory":
                    result["memory"] = _snapshot_memory(root, case_id, case, client.used)
        finally:
            process.stdin.close()
    return {"case_id": case_id, "mode": mode, "used": _audit(root, case_id, mode), **result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("alerts")
    inspect = commands.add_parser("inspect")
    server = commands.add_parser("_serve")
    for command in (inspect, server):
        command.add_argument("--case", required=True)
        command.add_argument("--mode", choices=MODES, required=True)
    inspect.add_argument("--tool", choices=TOOLS)
    args = parser.parse_args(argv)
    try:
        cases = _cases(args.root)
        if args.command == "alerts":
            for case_id, case in cases.items():
                print(encode({
                    "case_id": case_id,
                    "alert": case["alert"],
                    "deployment_catalog": DEPLOYMENT_CATALOG[case["environment"]],
                }))
        elif args.case not in cases:
            raise StudyError("unknown case ID")
        elif args.command == "_serve":
            _serve(args.root, args.case, args.mode, cases[args.case])
        else:
            print(encode(_inspect(args.root, args.case, args.mode, cases[args.case], args.tool)))
    except (KeyError, OSError, ValueError, StudyError, sqlite3.Error) as error:
        parser.exit(2, f"study: {error}\n")


if __name__ == "__main__":
    main()
