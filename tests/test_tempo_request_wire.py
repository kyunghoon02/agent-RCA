"""Run with RUN_TEMPO_REQUEST_WIRE=1 and a local Linux Docker engine."""
import json
import os
import subprocess
import time
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch
from uuid import uuid4

from incident_platform.request_differential import compare_requests
from incident_platform.request_samples import collect_requests


IMAGE = "grafana/tempo:2.9.0"
TENANT = "request-wire"
ROUTE = "/orders/{id}"
SERVICES = ["orders", "inventory"]
PER_OUTCOME = 6
CONFIG = Path(__file__).resolve().parent / "fixtures" / "tempo-request" / "tempo.yaml"


def docker(*args, timeout=15):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=timeout,
    ).stdout.strip()


def string_attrs(**values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def resource_span(service, span):
    return {
        "resource": {"attributes": string_attrs(**{
            "service.name": service,
            "k8s.cluster.name": "wire",
            "k8s.namespace.name": "shop",
            "deployment.environment.name": "test",
        })},
        "scopeSpans": [{"scope": {"name": "request-wire"}, "spans": [span]}],
    }


def request_trace(trace_id, start_ns, failed, index):
    root_id = "0000000000000001"
    status = 503 if failed else 200
    # Exercise both TraceQL outcome paths with some roots using only HTTP status.
    code = (2 if failed else 1) if index % 2 else 0
    attributes = string_attrs(**{"http.route": ROUTE})
    if not code:
        attributes.append({
            "key": "http.response.status_code", "value": {"intValue": str(status)},
        })
    root = {
        "traceId": trace_id, "spanId": root_id, "name": "GET /orders/{id}", "kind": 2,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(start_ns + 100_000_000),
        "status": {"code": code},
        "attributes": attributes,
    }
    child = {
        "traceId": trace_id, "spanId": "0000000000000002", "parentSpanId": root_id,
        "name": "reserve", "kind": 2, "status": {"code": 2 if failed else 1},
        "startTimeUnixNano": str(start_ns + 10_000_000),
        "endTimeUnixNano": str(start_ns + 40_000_000),
    }
    return [resource_span(SERVICES[0], root), resource_span(SERVICES[1], child)]


@unittest.skipUnless(os.getenv("RUN_TEMPO_REQUEST_WIRE") == "1", "requires opt-in local Docker")
class TempoRequestWireTests(unittest.TestCase):
    def setUp(self):
        name = f"rca-tempo-wire-{uuid4().hex}"
        self.addCleanup(self.remove_container, name)
        try:
            docker(
                "run", "--detach", "--rm", "--name", name,
                "--publish", "127.0.0.1::3200", "--publish", "127.0.0.1::4318",
                "--mount", f"type=bind,source={CONFIG},target=/etc/tempo.yaml,readonly",
                IMAGE, "-config.file=/etc/tempo.yaml", timeout=180,
            )
        except subprocess.CalledProcessError as exc:
            self.fail(f"Docker could not launch Tempo: {exc.stderr}")
        self.api = "http://" + docker("port", name, "3200/tcp")
        self.otlp = "http://" + docker("port", name, "4318/tcp")
        self.opener = build_opener(ProxyHandler({}))
        try:
            self.wait_for(lambda: self.read(self.api + "/ready") == b"ready\n")
        except AssertionError as exc:
            self.fail(f"{exc}\nTempo logs:\n{docker('logs', name)}")

    @staticmethod
    def remove_container(name):
        try:
            docker("rm", "--force", name)
        except subprocess.CalledProcessError as exc:
            if "No such container" not in exc.stderr:
                raise

    @staticmethod
    def wait_for(check):
        deadline = time.monotonic() + 60
        last = None
        while time.monotonic() < deadline:
            try:
                last = check()
                if last is True:
                    return
            except (URLError, TimeoutError) as exc:
                last = exc
            time.sleep(0.25)
        raise AssertionError(f"Tempo did not become ready for the check: {last!r}")

    def read(self, url, data=None):
        headers = {"X-Scope-OrgID": TENANT, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        with self.opener.open(Request(url, data=data, headers=headers), timeout=2) as response:
            return response.read()

    def test_otlp_http_to_request_differential(self):
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=1)
        end = now + timedelta(minutes=1)
        start_ns = time.time_ns() - 2_000_000_000
        resources = []
        trace_ids = set()
        for failed in (False, True):
            for index in range(PER_OUTCOME):
                # Leading-zero IDs exercise Tempo's search ID canonicalization.
                trace_id = "00" + uuid4().hex[2:] if index == 0 else "a" + uuid4().hex[1:]
                trace_ids.add(trace_id)
                resources.extend(request_trace(trace_id, start_ns, failed, index))
        receipt = json.loads(self.read(
            self.otlp + "/v1/traces", json.dumps({"resourceSpans": resources}).encode(),
        ))
        self.assertEqual(int(receipt.get("partialSuccess", {}).get("rejectedSpans", 0)), 0)

        query = urlencode({
            "q": '{ resource.service.name = "orders" && span:kind = server }',
            "start": int(start.timestamp()), "end": int(end.timestamp()) + 1, "limit": 16,
        })
        search_ids = set()

        def all_visible():
            data = json.loads(self.read(self.api + "/api/search?" + query))
            search_ids.clear()
            search_ids.update(row["traceID"] for row in data.get("traces") or [])
            return len(search_ids) == len(trace_ids)

        self.wait_for(all_visible)
        self.assertEqual({value.zfill(32) for value in search_ids}, trace_ids)
        wire = json.loads(self.read(self.api + "/api/traces/" + min(trace_ids)))
        batches = wire.get("batches", wire.get("resourceSpans", []))
        self.assertEqual(len(batches), 2, wire)
        wire_spans = [span for batch in batches for scope in batch["scopeSpans"]
                      for span in scope["spans"]]
        self.assertEqual(len(wire_spans), 2)
        self.assertTrue(all(isinstance(span["traceId"], str) for span in wire_spans))

        config = {
            "cluster_id": "wire", "namespace": "shop", "environment": "test",
            "investigation": {"differential": {"enabled": True, "max_traces": 16}},
            "deep_probes": {"enabled": True, "tenant": TENANT, "services": {
                "orders": {"path": {ROUTE: "order"}},
            }},
        }
        with patch.dict(os.environ, {"RCA_DEEP_TEMPO_URL": self.api}):
            samples = collect_requests(
                config, entrypoint=SERVICES[0], services=SERVICES, start=start, end=end,
            )
        self.assertEqual(
            Counter(sample["outcome"] for sample in samples),
            {"ok": PER_OUTCOME, "error": PER_OUTCOME},
            f"Tempo search IDs: {sorted(search_ids)}; trace JSON: {wire_spans}",
        )
        for sample in samples:
            self.assertEqual(sample["route"], "order")
            self.assertEqual(sample["duration_ms"], 100)
            failed = sample["outcome"] == "error"
            self.assertEqual(sample["spans"], [
                {"service": "orders", "duration_ms": 100, "self_ms": 70, "error": failed},
                {"service": "inventory", "duration_ms": 30, "self_ms": 30, "error": failed},
            ])
        result = compare_requests(samples, services=SERVICES, min_samples=PER_OUTCOME)
        for service in SERVICES:
            self.assertEqual(result[service]["error"]["status"], "positive", result)
