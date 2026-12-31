"""Run a blind alert evaluation against disposable loopback HTTP services."""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
from random import Random
from threading import Thread
from time import perf_counter_ns, sleep
from uuid import UUID


ENTRY = "/api/items"
BACKGROUND = "/api/preview"
BACKENDS = ("catalog", "storage", "policy", "profile")
SERVICES = ("gateway", *BACKENDS)
NS_PER_MS = 1_000_000


@dataclass(frozen=True)
class Scenario:
    services: tuple[str, ...]
    cause: str
    function: str
    mechanism: str
    recovery: str
    # (service, HTTP status, local delay in seconds)
    effects: tuple[tuple[str, int, float], ...] = ()
    transient: bool = False


SCENARIOS = (
    Scenario(("catalog",), "Catalog capacity rejection", "lookup_items",
             "Catalog rejects item lookups with HTTP 503 before resolving items.",
             "Restore catalog lookup capacity.", (("catalog", 503, 0),)),
    Scenario(("storage",), "Storage capacity rejection", "read_items",
             "Storage rejects item reads with HTTP 503 and catalog propagates the failure.",
             "Restore storage read capacity.", (("storage", 503, 0),)),
    Scenario(("policy",), "Policy evaluator unavailable", "evaluate_access",
             "Policy returns HTTP 503 and gateway rejects the item request.",
             "Restore an available policy evaluator.", (("policy", 503, 0),)),
    Scenario(("catalog",), "Catalog lookup delay", "lookup_items",
             "Catalog adds local wait before issuing an otherwise successful storage read.",
             "Remove catalog lookup wait.", (("catalog", 200, .12),)),
    Scenario(("storage",), "Storage read delay", "read_items",
             "Storage waits locally before serving item reads, increasing catalog and gateway duration.",
             "Remove storage read wait.", (("storage", 200, .12),)),
    Scenario(("policy",), "Slow access evaluation", "evaluate_access",
             "Policy waits locally while evaluating access for item requests.",
             "Remove the policy evaluation wait.", (("policy", 200, .12),)),
    Scenario(("gateway",), "Gateway response processing delay", "serve_items",
             "Gateway waits locally before forwarding the successful item response.",
             "Remove the gateway response wait.", (("gateway", 200, .12),)),
    Scenario(("catalog", "policy"), "Concurrent dependency failures", "serve_items",
             "Both branches independently fail on the same observed requests, so their individual necessity is unresolved by this window.",
             "Restore both dependencies and repeat requests with one dependency recovered at a time.",
             (("catalog", 503, 0), ("policy", 503, 0))),
    Scenario(("storage",), "Transient storage overload", "read_items",
             "A single item read receives HTTP 503 from storage and subsequent reads succeed.",
             "Confirm the recovery with successful storage reads.", (("storage", 503, 0),), True),
    Scenario((), "No sustained item degradation", "serve_items",
             "Item requests complete normally while preview traffic encounters an unrelated error.",
             "No item-path mitigation is indicated."),
    Scenario(("catalog",), "Catalog response generation error", "lookup_items",
             "Catalog returns HTTP 500 after a successful downstream storage read.",
             "Restore successful catalog response generation.", (("catalog", 500, 0),)),
    Scenario(("storage",), "Intermittent slow storage read", "read_items",
             "A single item read waits locally in storage before succeeding.",
             "Confirm that later storage reads remain within the latency objective.",
             (("storage", 200, .12),), True),
)


HISTORY = (
    "An item listing incident last quarter produced upstream 503 responses. Per-hop status showed catalog returning immediately without opening a storage connection. A capacity rollout restored reads.",
    "Storefront browsing became slow after a data backfill. Storage read duration rose while catalog processing time held steady. Reducing backfill concurrency restored latency.",
    "Policy evaluation timed out after a rule release. The item route recovered after the old evaluator pool resumed serving requests.",
    "A preview endpoint generated many errors during a profile rebuild. The item route remained normal throughout and the preview owner handled the incident separately.",
    "An item listing latency report coincided with a routing rollout. Backend traces were stable, while gateway serialization time rose sharply on large responses.",
    "A single brief storage failure cleared during client retries. The incident owner verified successful reads before closing the page.",
    "A notification worker stalled after a credentials rotation. Restarting the worker with newly mounted credentials cleared the queue.",
    "A reporting export transaction exhausted its connection pool. Reducing export concurrency restored invoice generation.",
    "Two backend pools returned errors during a maintenance overlap. Independent probes after one pool recovered showed that clients still failed until the second pool returned.",
    "Catalog returned 500 for a subset of records. Downstream storage responded successfully, and a rollback of the response encoder cleared the errors.",
    "A regional DNS change affected document links while the application API remained healthy. Reverting the resolver configuration fixed link access.",
    "A dashboard showed elevated latency after a collector upgrade. A units mismatch in the query inflated displayed values without a change in request timings.",
)


def opaque_id(rng):
    return UUID(int=rng.getrandbits(128), version=4).hex


def get(port, route, headers):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    start = perf_counter_ns()
    try:
        connection.request("GET", route, headers=headers)
        response = connection.getresponse()
        body = json.loads(response.read())
        return response.status, body, perf_counter_ns() - start
    finally:
        connection.close()


class Lab:
    def __init__(self, rng):
        self.rng = rng
        self.ports = {}
        self.effects = {}
        self.requests = {}
        self.branch_order = ["catalog", "policy"]
        rng.shuffle(self.branch_order)
        self.delay_scale = rng.uniform(.95, 1.15)

    @contextmanager
    def serve(self, service):
        lab = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                start = perf_counter_ns()
                trace = self.headers["X-Trace"]
                parent = self.headers.get("X-Parent", "")
                span_id = service
                headers = {"X-Trace": trace, "X-Parent": span_id}
                spans = []
                calls_ns = 0
                status, delay = lab.effects[trace].get(service, (200, 0))
                route = self.path

                def call(target):
                    nonlocal calls_ns
                    result, body, elapsed = get(lab.ports[target], route, headers)
                    spans.extend(body["spans"])
                    calls_ns += elapsed
                    return result

                if service == "gateway":
                    targets = lab.branch_order if route == ENTRY else ("profile",)
                    results = [call(target) for target in targets]
                    if status == 200 and any(result >= 500 for result in results):
                        status = 503
                elif service == "catalog":
                    if status != 503:
                        downstream = call("storage")
                        if status == 200:
                            status = downstream
                if service == "profile":
                    sleep(lab.profile_delay_ms / 1000)
                if delay:
                    sleep(delay * lab.delay_scale)
                duration_ns = perf_counter_ns() - start
                spans.append({
                    "service": service,
                    "span_id": span_id,
                    "parent_span_id": parent,
                    "start_ms": (start - lab.requests[trace]) / NS_PER_MS,
                    "duration_ms": duration_ns / NS_PER_MS,
                    "self_ms": max(0, duration_ns - calls_ns) / NS_PER_MS,
                    "error": status >= 500,
                })
                lab.logs.append({
                    "service": service, "request_id": trace, "route": route,
                    "http_status": status, "elapsed_ms": round(duration_ns / NS_PER_MS, 3),
                    "offset_ms": round((start - lab.window_start) / NS_PER_MS, 3),
                })
                body = json.dumps({"spans": spans}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            self.ports[service] = server.server_port
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()

    def request(self, route, effects):
        trace = opaque_id(self.rng)
        self.effects[trace] = effects
        self.requests[trace] = perf_counter_ns()
        try:
            status, body, duration = get(self.ports["gateway"], route, {"X-Trace": trace})
        finally:
            del self.effects[trace], self.requests[trace]
        spans = body["spans"]
        self.rng.shuffle(spans)
        return {"route": route, "outcome": "error" if status >= 500 else "ok",
                "duration_ms": duration / NS_PER_MS, "spans": spans}

    def collect(self, scenario, case_id):
        self.logs = []
        self.window_start = perf_counter_ns()
        self.profile_delay_ms = self.rng.randint(2, 3)
        sample_count = self.rng.randint(15, 19)
        affected = 1 if scenario.transient else self.rng.randint(6, 9)
        effects = {service: (status, delay) for service, status, delay in scenario.effects}
        # The transient request is followed by clean live requests before the window closes.
        item_plan = [effects] * affected + [{} for _ in range(sample_count - affected)]
        if not scenario.transient:
            self.rng.shuffle(item_plan)
        requests = [self.request(ENTRY, modifiers) for modifiers in item_plan]
        preview_plan = [{}, {"profile": (503, 0)}, {}]
        self.rng.shuffle(preview_plan)
        requests.extend(self.request(BACKGROUND, modifiers) for modifiers in preview_plan)
        self.rng.shuffle(requests)
        self.rng.shuffle(self.logs)
        changes = [{"service": "profile", "setting": "worker_delay_ms",
                    "value": self.profile_delay_ms, "offset_ms": 0}]
        entry = [row for row in requests if row["route"] == ENTRY]
        errors = sum(row["outcome"] == "error" for row in entry)
        p95 = percentile95([row["duration_ms"] for row in entry])
        return (
            {"case_id": case_id, "requests": requests},
            {"case_id": case_id, "alert": f"{ENTRY} errors={errors}/{len(entry)} p95={p95:.1f}ms"},
            {"case_id": case_id, "logs": self.logs, "metrics": metrics(self.logs),
             "changes": changes},
            {"case_id": case_id, "services": list(scenario.services), "cause": scenario.cause,
             "function": scenario.function, "mechanism": scenario.mechanism,
             "recovery": scenario.recovery},
        )


def percentile95(values):
    return sorted(values)[ceil(.95 * len(values)) - 1]


def metrics(logs):
    grouped = defaultdict(list)
    for log in logs:
        grouped[log["service"], log["route"]].append(log)
    return [
        {"service": service, "route": route, "requests": len(rows),
         "errors": sum(row["http_status"] >= 500 for row in rows),
         "p95_ms": percentile95([row["elapsed_ms"] for row in rows])}
        for (service, route), rows in sorted(grouped.items())
    ]


def write_rows(output, name, rows):
    path = output / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, allow_nan=False) + "\n")


def run(output, seed=None):
    rng = Random(seed)
    cases = list(SCENARIOS)
    rng.shuffle(cases)
    lab = Lab(rng)
    with ExitStack() as stack:
        for service in SERVICES:
            stack.enter_context(lab.serve(service))
        collected = [lab.collect(scenario, opaque_id(rng)) for scenario in cases]
    paths = ("public/cases.jsonl", "public/alerts.jsonl",
             "public/observations.jsonl", "private/truth.jsonl")
    for path, rows in zip(paths, zip(*collected, strict=True), strict=True):
        rows = list(rows)
        rng.shuffle(rows)
        write_rows(output, path, rows)
    historical_rng = Random(None if seed is None else f"history:{seed}")
    history = [{"id": f"history-{opaque_id(historical_rng)}", "text": item} for item in HISTORY]
    historical_rng.shuffle(history)
    write_rows(output, "history.jsonl", history)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, help="Reproduce the sampling plan, excluding timings.")
    args = parser.parse_args()
    run(args.output, args.seed)


if __name__ == "__main__":
    main()
