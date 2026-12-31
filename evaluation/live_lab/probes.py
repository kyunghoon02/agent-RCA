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
    result = {service: dict.fromkeys(queries, 0.0) for service in services}
    for field, expression in queries.items():
        data = _get("metrics", "/api/v1/query", {"query": expression, "time": end})
        for item in data["data"]["result"]:
            service = item["metric"].get("service")
            if service in result:
                try:
                    value = max(0.0, _number(item["value"][1]))
                except ValueError:
                    continue
                result[service][field] = min(1.0, value) if field == "error_rate" else value
    return {"services": result}


def _logs(services, start, end):
    selector = "|".join(services)
    result = {service: {"error_count": 0} for service in services}
    data = _get("logs", "/loki/api/v1/query_range", {
        "query": f'{{service_name=~"{selector}"}} |~ "(?i)(error|exception|fatal|panic)"',
        "start": int(start * 1_000_000_000),
        "end": int(end * 1_000_000_000),
        "limit": 200,
    })
    for stream in data["data"]["result"]:
        service = stream["stream"].get("service_name")
        if service in result:
            result[service]["error_count"] += len(stream["values"])
    return {"services": result}


def _traces(services, start, end):
    result = {
        service: {"span_count": 0, "error_count": 0, "max_duration_ms": 0.0}
        for service in services
    }
    selector = "|".join(services)
    search = _get("traces", "/api/search", {
        "q": f'{{ resource.service.name =~ "{selector}" }}',
        "start": max(1, math.floor(start)), "end": math.ceil(end), "limit": 12,
    })
    trace_ids = dict.fromkeys(item["traceID"] for item in search.get("traces", ()))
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
                    if ended < start * 1e9 or started > end * 1e9:
                        continue
                    summary["span_count"] += 1
                    if span.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR"):
                        summary["error_count"] += 1
                    duration_ms = max(0, ended - started) / 1_000_000
                    summary["max_duration_ms"] = max(summary["max_duration_ms"], duration_ms)
    return {"services": result}


LOCK_SQL = """
SELECT waiter.pid, holder.pid, waiter.wait_event_type, waiter.wait_event,
       GREATEST(0, EXTRACT(EPOCH FROM statement_timestamp() - waiting.waitstart))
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
         "wait_event": event, "wait_seconds": float(seconds)}
        for waiter, holder, event_type, event, seconds in rows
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
        return handler(SERVICES[environment], start, end)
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
