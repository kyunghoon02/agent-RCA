"""Run with RUN_TEMPO_REQUEST_WIRE=1 and a local Linux Docker engine."""
import json
import os
import subprocess
import time
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import OpenerDirector, ProxyHandler, Request, build_opener
from unittest.mock import Mock, patch
from uuid import uuid4

from incident_platform.investigation_runtime import _investigate
from incident_platform.request_differential import compare_requests
from incident_platform.request_samples import collect_request_batch, collect_requests
from incident_platform.route_baseline import build_baselines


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


def request_trace(trace_id, start_ns, failed, index, child_ms=30, cache_hit=None):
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
        "endTimeUnixNano": str(start_ns + (child_ms + 70) * 1_000_000),
        "status": {"code": code},
        "attributes": attributes,
    }
    child = {
        "traceId": trace_id, "spanId": "0000000000000002", "parentSpanId": root_id,
        "name": "reserve", "kind": 2, "status": {"code": 2 if failed else 1},
        "startTimeUnixNano": str(start_ns + 10_000_000),
        "endTimeUnixNano": str(start_ns + (child_ms + 10) * 1_000_000),
        "attributes": [{"key": "cache.hit", "value": {
            "boolValue": not failed if cache_hit is None else cache_hit,
        }}],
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

    def ingest_and_wait(self, resources, trace_ids, start, end):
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
        return search_ids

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
        search_ids = self.ingest_and_wait(resources, trace_ids, start, end)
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
            self.assertIs(sample["topology_complete"], True)
            failed = sample["outcome"] == "error"
            self.assertEqual(sample["spans"], [
                {"service": "orders", "duration_ms": 100, "self_ms": 70, "error": failed,
                 "span_id": "s1", "parent_span_id": "", "start_ms": 0},
                {"service": "inventory", "duration_ms": 30, "self_ms": 30, "error": failed,
                 "span_id": "s2", "parent_span_id": "s1", "start_ms": 10, "cache_hit": not failed},
            ])
        result = compare_requests(samples, services=SERVICES, min_samples=PER_OUTCOME)
        for service in SERVICES:
            self.assertEqual(result[service]["error"]["status"], "positive", result)

    def test_successful_otlp_latency_updates_saved_investigation(self):
        self.check_saved_latency()

    def test_historical_threshold_and_segments_update_saved_investigation(self):
        self.check_saved_latency(historical=True)

    def check_saved_latency(self, *, historical=False):
        now = datetime.now(timezone.utc)
        start, end = now - timedelta(minutes=1), now + timedelta(minutes=1)
        start_ns = time.time_ns() - 2_000_000_000
        trace_ids = set()
        resources = []
        for child_ms in (30, 330):
            for index in range(PER_OUTCOME):
                trace_id = uuid4().hex
                trace_ids.add(trace_id)
                resources.extend(request_trace(
                    trace_id, start_ns, False, index, child_ms,
                    cache_hit=child_ms == 30 if historical else None,
                ))
        if historical:
            # These traces are visible to the readiness query but out of scope for collection.
            decoy_id = uuid4().hex
            decoy = request_trace(decoy_id, start_ns, False, 1, 330)
            for resource in decoy:
                resource["resource"]["attributes"].append(
                    {"key": "service.version", "value": {"stringValue": "foreign-version"}},
                )
                for attr in resource["resource"]["attributes"]:
                    if attr["key"] == "k8s.namespace.name":
                        attr["value"]["stringValue"] = "foreign"
            resources.extend(decoy)
            trace_ids.add(decoy_id)
        self.ingest_and_wait(resources, trace_ids, start, end)

        scope = {"cluster_id": "wire", "namespace": "shop", "environment": "test"}
        config = {
            **scope,
            "services": {service: {} for service in SERVICES},
            "multi_service": {"enabled": True},
            "investigation": {
                "differential": {
                    "enabled": True, "max_traces": 16, "latency_threshold_ms": 200,
                    "cost_per_request": 0.5,
                },
                "priority": {"enabled": True, "max_total_cost": 9},
            },
            "deep_probes": {"enabled": True, "tenant": TENANT, "services": {
                "orders": {"path": {ROUTE: "order"}},
            }},
        }
        if historical:
            directory = self.enterContext(TemporaryDirectory())
            path = Path(directory) / "baseline.json"
            historical_at = start - timedelta(days=7)
            baseline_scope = {**scope, "service": "orders"}
            observations = [{
                "scope": baseline_scope, "timestamp": historical_at, "route": "order",
                "outcome": "ok", "duration_ms": duration,
            } for duration in [100] * 18 + [400] * 2]
            artifact = build_baselines(
                observations, scope=baseline_scope, start=historical_at,
                end=historical_at + timedelta(minutes=1),
            )
            path.write_text(json.dumps(artifact), encoding="utf-8")
            config["investigation"]["differential"].update(
                latency_threshold_ms=500,
                route_baselines={"enabled": True, "artifact_path": str(path)},
                segments={"enabled": True},
            )
        entrypoint = {"service": "orders", "operation": "get-order"}
        downstream = {"service": "inventory", "operation": "reserve"}
        incident = {
            "incident_id": "inc-wire-latency", "status": "REPORTED",
            "alert": {"labels": scope},
            "window": {"incident_start": start.isoformat(), "incident_end": end.isoformat()},
        }
        report = {
            "sli_assessment": {
                **scope, "sli_kind": "latency", "entrypoint": entrypoint,
                "impact": {"status": "DEGRADED", "kind": "latency", "onset_at": now.isoformat()},
                "hops": [{**downstream, "status": "ASSOCIATED"}],
            },
            "fault_localization": {
                "method": "sli-association", "status": "TOP_N_READY",
                "alerting_api": entrypoint, "candidates": [{"api": downstream, "rank": 1}],
            },
        }
        history = Mock()
        history.get.return_value = None
        history.prior_keys.return_value = []
        history.prior_proposals.return_value = []
        batches = []
        outgoing = []
        open_request = OpenerDirector.open

        def record_open(opener, request, *args, **kwargs):
            outgoing.append(request)
            return open_request(opener, request, *args, **kwargs)

        def collect(*args, **kwargs):
            batch = collect_request_batch(*args, **kwargs)
            batches.append(batch)
            return batch

        with (
            patch.dict(os.environ, {"RCA_DEEP_TEMPO_URL": self.api, "RCA_DEEP_LOKI_URL": ""}),
            patch.object(OpenerDirector, "open", record_open),
        ):
            _investigate(
                incident, report, config, "http://unused", Mock(), False,
                history_factory=Mock(return_value=history), probe_factory=Mock(return_value={}),
                request_collector=collect,
            )

        self.assertEqual(len(batches), 1)
        batch = batches[0]
        self.assertEqual(batch["status"], "success", batch)
        self.assertEqual(batch["http_requests"], 14)
        self.assertEqual(len(outgoing), 14)
        if historical:
            self.check_scoped_searches(outgoing, start, end, trace_ids - {decoy_id})
        self.assertEqual(Counter(
            (row["outcome"], row["duration_ms"]) for row in batch["requests"]
        ), {("ok", 100): PER_OUTCOME, ("ok", 400): PER_OUTCOME})
        for row in batch["requests"]:
            self.assertEqual(row["route"], "order")
            self.assertIs(row["topology_complete"], True)
            orders_span, inventory_span = row["spans"]
            self.assertEqual(inventory_span["parent_span_id"], orders_span["span_id"])
            self.assertEqual([span["self_ms"] for span in row["spans"]],
                             [70, row["duration_ms"] - 70])

        history.save.assert_called_once()
        saved = history.save.call_args.kwargs
        self.assertEqual({key: value for key, value in saved.items() if key != "result"}, {
            **scope, "incident_id": incident["incident_id"], "service": "orders", "symptom": "latency",
        })
        cross_service = saved["result"]["cross_service"]
        summary = cross_service["differential"]
        self.assertEqual({key: summary[key] for key in ("status", "http_requests", "cost")}, {
            "status": "success", "http_requests": 14, "cost": 7.0,
        })
        inventory, orders = cross_service["services"]
        self.assertEqual((inventory["service"], inventory["rank"]), ("inventory", 1))
        self.assertEqual((orders["service"], orders["rank"]), ("orders", 2))
        self.assertEqual(inventory["differential"]["latency"]["status"], "positive")
        if historical:
            self.check_historical_evidence(summary, inventory["differential"])
        self.assertEqual(orders["differential"]["latency"]["status"], "neutral")
        self.assertEqual(inventory["ranking"]["adjustments"], [
            {"reason": "latency_request_difference", "points": 3},
        ])
        inventory_propagation = inventory["differential"]["propagation"]
        orders_propagation = orders["differential"]["propagation"]
        self.assertIs(inventory_propagation["causality_verified"], False)
        self.assertIs(orders_propagation["causality_verified"], False)
        self.assertEqual(orders_propagation["status"], "possible_relay")
        self.assertEqual(orders_propagation["latency"]["status"], "possible_relay")
        self.assertEqual(orders_propagation["latency"]["downstream"], "inventory")
        self.assertEqual(inventory_propagation["latency"], {
            "status": "estimated",
            "routes": [{
                "status": "estimated",
                "samples": PER_OUTCOME,
                "median_savings_lower_ms": 0,
                "median_savings_upper_ms": 300,
                "median_adjusted_duration_lower_ms": 100,
                "median_adjusted_duration_upper_ms": 400,
                "possibly_below_threshold": PER_OUTCOME,
            }],
        })
        self.assertEqual(orders["ranking"]["adjustments"], [
            {"reason": "possible_propagation", "points": -2},
        ])
        payload = json.dumps(saved)
        for raw_value in (*trace_ids, ROUTE, "GET /orders/{id}", "reserve", "traceId",
                          "foreign-version", "baseline.json", '"order"',
                          "spanId", '"requests"', '"spans"'):
            self.assertNotIn(raw_value, payload)

    def check_scoped_searches(self, outgoing, start, end, trace_ids):
        bounds = {"start": [str(int(start.timestamp()))], "end": [str(int(end.timestamp()) + 1)]}
        paths = [urlsplit(request.full_url) for request in outgoing]
        for request in outgoing:
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("X-scope-orgid"), TENANT)
        for url, operator in zip(paths[:2], ("<", ">=")):
            self.assertEqual(url.path, "/api/search")
            params = parse_qs(url.query)
            query, = params.pop("q")
            self.assertEqual(params, {**bounds, "limit": ["8"], "spss": ["1"]})
            for constraint in (
                'resource.service.name = "orders"', 'resource.k8s.cluster.name = "wire"',
                'resource.k8s.namespace.name = "shop"',
                'resource.deployment.environment.name = "test"', "span:kind = server",
                f'span.http.route = "{ROUTE}" && span:duration {operator} 400000000ns',
            ):
                self.assertIn(constraint, query)
            self.assertNotIn("500000000ns", query)
        self.assertCountEqual(
            [url.path for url in paths[2:]], [f"/api/traces/{trace_id}" for trace_id in trace_ids],
        )
        for url in paths[2:]:
            self.assertEqual(parse_qs(url.query), bounds)

    def check_historical_evidence(self, summary, differential):
        self.assertEqual(summary["route_baseline_status"], "resolved")
        route, = differential["latency"]["routes"]
        self.assertEqual(route["threshold_source"], "historical")
        self.assertEqual(route["latency_threshold_ms"], 400)
        self.assertEqual((route["control_requests"], route["affected_requests"]), (6, 6))
        slo = differential["latency_slo"]
        self.assertEqual(slo["latency_threshold_ms"], 500)
        self.assertEqual(slo["status"], "insufficient")
        slo_route, = slo["routes"]
        self.assertEqual((slo_route["control_requests"], slo_route["affected_requests"]), (12, 0))
        segments = summary["segments"]
        self.assertCountEqual([segment["category"] for segment in segments], ["hit", "miss"])
        for segment in segments:
            hit = segment["category"] == "hit"
            self.assertEqual(segment["status"], "hypothesis")
            self.assertEqual(segment["dimension"], "cache_hit")
            self.assertEqual(segment["cohort"], "slow")
            self.assertEqual(segment["route_index"], 1)
            self.assertEqual((segment["control_observed"], segment["affected_observed"]), (6, 6))
            self.assertEqual((segment["control_exposed"], segment["affected_exposed"]),
                             (6, 0) if hit else (0, 6))
            self.assertEqual(segment["delta"], -1 if hit else 1)
            self.assertLessEqual(segment["adjusted_p_value"], 0.05)
