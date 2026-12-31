"""Bounded read-only probes for the isolated live evaluation lab."""

import argparse
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

SERVICES = {
    "mono": ("monolith",),
    "msa": ("gateway", "orders", "profile"),
    "k8s": ("gateway", "orders", "profile"),
}
PORTS = {"metrics": 18190, "logs": 18110, "traces": 18120}
MSA_COMPOSE_SERVICES = (*SERVICES["msa"], "db", "cache", "prometheus", "loki", "tempo")
TOOLS = ("metrics", "logs", "traces", "locks", "pods")
TIMEOUT = 5
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(ProxyHandler({}), _NoRedirects())


def _get(tool, path, params=None):
    url = f"http://127.0.0.1:{PORTS[tool]}{path}"
    if params:
        url += "?" + urlencode(params)
    with HTTP.open(url, timeout=TIMEOUT) as response:
        payload = response.read(MAX_RESPONSE_BYTES + 1)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("response too large")
    return json.loads(payload)


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite telemetry")
    return number


def _container_states():
    states = dict.fromkeys(MSA_COMPOSE_SERVICES, "unknown")
    try:
        response = subprocess.run([
            "docker", "container", "ls", "--all",
            "--filter", "label=com.docker.compose.project=rca-live",
            "--filter", "label=com.docker.compose.oneoff=False",
            "--format", '{{.Label "com.docker.compose.service"}}\t{{.State}}',
        ], capture_output=True, check=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return states

    seen = set()
    for line in response.stdout.splitlines():
        service, _, state = line.partition("\t")
        if service in states:
            if service not in seen:
                states[service] = {"running": "running", "exited": "stopped"}.get(state, "unknown")
            else:
                states[service] = "unknown"
            seen.add(service)
    return states


def _metrics(services, start, end):
    selector = "|".join(services)
    window = max(1, math.ceil(end - start))
    requests = f'live_requests_total{{service=~"{selector}"}}'
    errors = f'live_requests_total{{service=~"{selector}",status=~"5.."}}'
    buckets = f'live_request_duration_seconds_bucket{{service=~"{selector}"}}'
    total = f"sum by (service) (rate({requests}[{window}s]))"
    queries = {
        "request_rate": total,
        "error_rate": f"sum by (service) (rate({errors}[{window}s])) / ({total} > 0)",
        "latency_ms": f"1000 * histogram_quantile(0.95, sum by (service, le) (rate({buckets}[{window}s])))",
    }
    result = {service: dict.fromkeys(queries) for service in services}
    for field, expression in queries.items():
        data = _get("metrics", "/api/v1/query", {"query": expression, "time": end})
        for item in data["data"]["result"]:
            service = item["metric"].get("service")
            if service in result:
                try:
                    value = max(0.0, _number(item["value"][1]))
                except (TypeError, ValueError):
                    continue
                result[service][field] = min(1.0, value) if field == "error_rate" else value
    for values in result.values():
        values["missing"] = [field for field in queries if values[field] is None]
    return {"services": result}


DEPENDENCIES = ("db", "cache", "profile", "orders")
OPERATIONS = ("/checkout", "GET /checkout", "GET orders/checkout", "GET profile/checkout", *DEPENDENCIES)
ERROR_LEVELS = ("error", "exception", "critical", "fatal", "panic")
ERROR_TYPES = (
    "timeout", "http_error", "item_missing", "LockNotAvailable", "QueryCanceled",
    "OperationalError", "ConnectionException", "ConnectionError", "TimeoutError",
    "ConnectError", "ReadError", "WriteError", "RemoteProtocolError",
    "TooManyConnections", "DeadlockDetected", "SerializationFailure",
)


def _http_status(value):
    if type(value) is int and 100 <= value <= 599:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-5][0-9]{2}", value):
        return int(value)
    return None


def _failure(fields):
    result = {}
    for field, allowed in (("dependency", DEPENDENCIES), ("error", ERROR_TYPES)):
        if fields.get(field) in allowed:
            result[field] = fields[field]
    sqlstate = fields.get("sqlstate")
    if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
        result["sqlstate"] = sqlstate
    upstream_status = _http_status(fields.get("upstream_status"))
    if upstream_status is not None:
        result["upstream_status"] = upstream_status
    return result


def _logs(services, start, end):
    selector = "|".join(services)
    result = {service: {"error_count": 0, "errors": []} for service in services}
    data = _get("logs", "/loki/api/v1/query_range", {
        "query": f'{{service_name=~"{selector}"}}',
        "start": int(start * 1_000_000_000),
        "end": int(end * 1_000_000_000),
        "limit": 200,
    })
    for stream in data["data"]["result"]:
        service = stream["stream"].get("service_name")
        if service not in result:
            continue
        for _, line in stream["values"]:
            try:
                fields = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(fields, dict):
                continue
            level = fields.get("level")
            level = level.lower() if isinstance(level, str) else None
            status = _http_status(fields.get("status"))
            if level not in ERROR_LEVELS and (status is None or status < 400):
                continue
            summary = _failure(fields)
            if level in ERROR_LEVELS:
                summary["level"] = level
            if status is not None:
                summary["status"] = status
            operation = fields.get("operation", fields.get("route"))
            if operation in OPERATIONS:
                summary["operation"] = operation
            failures = fields.get("failures")
            if isinstance(failures, list):
                summary["failures"] = [
                    safe for failure in failures[:len(DEPENDENCIES)]
                    if isinstance(failure, dict) and (safe := _failure(failure))
                ]
            result[service]["error_count"] += 1
            result[service]["errors"].append(summary)
    return {"services": result}


def _span_totals():
    return {"span_count": 0, "error_count": 0, "max_duration_ms": 0.0}


def _add_span(totals, duration_ms, is_error):
    totals["span_count"] += 1
    totals["error_count"] += is_error
    totals["max_duration_ms"] = max(totals["max_duration_ms"], duration_ms)


def _traces(services, start, end):
    result = {
        service: {**_span_totals(), "operations": {}}
        for service in services
    }
    selector = "|".join(services)
    search = _get("traces", "/api/search", {
        "q": f'{{ resource.service.name =~ "{selector}" }}',
        "start": max(1, math.floor(start)), "end": math.ceil(end), "limit": 12,
    })
    trace_ids = dict.fromkeys(item["traceID"] for item in search.get("traces", ()))
    start_ns, end_ns = int(start * 1_000_000_000), int(end * 1_000_000_000)
    for trace_id in list(trace_ids)[:12]:
        if not re.fullmatch(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}", trace_id):
            continue
        trace = _get("traces", f"/api/traces/{trace_id}")
        for batch in trace.get("batches", trace.get("resourceSpans", ())):
            service = next((
                attr["value"].get("stringValue")
                for attr in batch.get("resource", {}).get("attributes", ())
                if attr["key"] == "service.name"
            ), None)
            if service not in result:
                continue
            summary = result[service]
            for scope in batch.get("scopeSpans", batch.get("instrumentationLibrarySpans", ())):
                for span in scope.get("spans", ()):
                    started = int(span["startTimeUnixNano"])
                    ended = int(span["endTimeUnixNano"])
                    if not start_ns <= started <= ended <= end_ns:
                        continue
                    is_error = span.get("status", {}).get("code") in (2, "2", "STATUS_CODE_ERROR")
                    duration_ms = (ended - started) / 1_000_000
                    _add_span(summary, duration_ms, is_error)
                    name = span.get("name")
                    operation = name if name in OPERATIONS else "other"
                    operations = summary["operations"]
                    if operation not in operations:
                        operations[operation] = _span_totals()
                    _add_span(operations[operation], duration_ms, is_error)
    return {"services": result}


LOCK_SQL = """
SELECT waiter.pid, holder.pid, waiter.wait_event_type, waiter.wait_event,
       GREATEST(0, EXTRACT(EPOCH FROM statement_timestamp() - waiting.waitstart)),
       waiter.query, holder.query, waiter.state, holder.state,
       waiter.xact_start IS NOT NULL, holder.xact_start IS NOT NULL
FROM pg_stat_activity AS waiter
CROSS JOIN LATERAL unnest(pg_blocking_pids(waiter.pid)) AS blocker(pid)
JOIN pg_stat_activity AS holder ON holder.pid = blocker.pid
LEFT JOIN LATERAL (
    SELECT min(waitstart) AS waitstart FROM pg_locks WHERE pid = waiter.pid AND NOT granted
) AS waiting ON TRUE
WHERE waiter.datname = current_database() AND holder.datname = current_database()
ORDER BY waiting.waitstart, waiter.pid, holder.pid
LIMIT 20
"""


PG_STATES = (
    "active", "idle", "idle in transaction", "idle in transaction (aborted)",
    "fastpath function call", "disabled",
)
SQL_TOKENS = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|"""
    r"(\$(?:[a-z_][a-z_0-9]*)?\$).*?\1|[a-z_][a-z_0-9$]*|[^\s]",
    re.IGNORECASE | re.DOTALL,
)
LOCK_CLAUSE = re.compile(r"\bFOR (NO KEY UPDATE|KEY SHARE|UPDATE|SHARE)\b")


def _query_kind(query):
    tokens = []
    for match in SQL_TOKENS.finditer(query or ""):
        token = match[0]
        if not token.startswith(("--", "/*")):
            tokens.append(token.upper() if token[0].isalpha() else "?")
        if token == ";":
            break
    if not tokens:
        return "unknown"
    command = tokens[0]
    if command == "SELECT":
        lock = LOCK_CLAUSE.search(" ".join(tokens))
        return f"SELECT FOR {lock[1]}" if lock else "SELECT"
    if command in ("UPDATE", "INSERT", "DELETE", "WITH", "SET", "BEGIN", "COMMIT", "ROLLBACK"):
        return command
    return "other"


def _locks():
    import psycopg

    with psycopg.connect(
        host="127.0.0.1", port=18132, user="lab", password="isolated-lab",
        dbname="lab", connect_timeout=TIMEOUT,
    ) as connection:
        connection.read_only = True
        connection.execute("SET LOCAL statement_timeout = '3s'")
        rows = connection.execute(LOCK_SQL).fetchall()
    return {"waits": [
        {"waiter_pid": waiter, "holder_pid": holder, "wait_event_type": event_type,
         "wait_event": event, "wait_seconds": float(seconds),
         "waiter_query_kind": _query_kind(waiter_query),
         "holder_query_kind": _query_kind(holder_query),
         "waiter_state": waiter_state if waiter_state in PG_STATES else "unknown",
         "holder_state": holder_state if holder_state in PG_STATES else "unknown",
         "waiter_in_transaction": waiter_in_transaction,
         "holder_in_transaction": holder_in_transaction}
        for (waiter, holder, event_type, event, seconds, waiter_query, holder_query,
             waiter_state, holder_state, waiter_in_transaction, holder_in_transaction) in rows
    ]}


def _pods():
    kubeconfig = Path(tempfile.gettempdir()) / "rca-live-lab" / "kubeconfig"
    if not kubeconfig.is_file():
        raise FileNotFoundError
    response = subprocess.run([
        "kubectl", "--kubeconfig", str(kubeconfig), "--context", "kind-rca-live-lab",
        "--namespace", "rca-live", "--request-timeout=4s", "get", "pods", "-o", "json",
    ], capture_output=True, check=True, timeout=TIMEOUT)
    items = json.loads(response.stdout)["items"]
    pods = []
    for item in sorted(items, key=lambda pod: pod["metadata"]["name"])[:30]:
        status = item.get("status", {})
        pods.append({
            "name": item["metadata"]["name"],
            "phase": status.get("phase", "Unknown"),
            "ready": any(condition["type"] == "Ready" and condition["status"] == "True"
                         for condition in status.get("conditions", ())),
            "restart_count": sum(container.get("restartCount", 0)
                                 for container in status.get("containerStatuses", ())),
        })
    return {"pods": pods}


def query(tool: str, environment: str, start: float, end: float) -> dict:
    """Query a fixed lab endpoint. Locks and pods are current snapshots."""
    if tool not in TOOLS or not isinstance(environment, str) or environment not in SERVICES:
        return {"error": "invalid tool or environment"}
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start < end <= 253402300799):
        return {"error": "invalid time window"}
    if tool == "pods" and environment != "k8s":
        return {"error": "pods requires k8s"}
    try:
        if tool == "locks":
            return _locks()
        if tool == "pods":
            return _pods()
        handler = {"metrics": _metrics, "logs": _logs, "traces": _traces}[tool]
        result = handler(SERVICES[environment], start, end)
        if tool == "metrics" and environment == "msa":
            result["container_states"] = _container_states()
        return result
    except Exception:
        # Backend exceptions can contain credentials, commands, and raw telemetry.
        return {"error": f"{tool} backend unavailable or returned invalid data"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=TOOLS)
    parser.add_argument("environment", choices=SERVICES)
    parser.add_argument("start", type=float)
    parser.add_argument("end", type=float)
    args = parser.parse_args()
    result = query(args.tool, args.environment, args.start, args.end)
    print(json.dumps(result))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
