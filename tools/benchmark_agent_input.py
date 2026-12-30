#!/usr/bin/env python3
"""Measure model-facing RCA JSON on the in-memory OOM fixture, offline.

From the repository root, run with the project's dependencies installed:
PYTHONPATH=src:. python tools/benchmark_agent_input.py --iterations 1000

Sizes refer to the UTF-8 JSON text in messages and tool results. Timings
cover local assembly, validation and serialization of each measured payload.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from dataclasses import replace
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

from incident_platform.agent_rca import (
    AgentInvocation,
    AgentModelRun,
    AgentToolRuntime,
    _agent_input,
    _run_agent_tool,
)
from tests.test_agent_rca import (
    NOW,
    SuccessfulFakeRunner,
    prepared_repository,
    service,
)
from tests.test_fault_localization import LocalizedAbstainingRunner, downstream, latency_payload


def summarize(samples: list[int], payload: str) -> dict:
    # Normalize escaping independently of the production encoder.
    canonical = json.dumps(json.loads(payload), sort_keys=True, ensure_ascii=True)
    return {
        "utf8_bytes": len(payload.encode("utf-8")),
        "median_us": round(median(samples) / 1000, 3),
        "decoded_sha256": hashlib.sha256(canonical.encode("ascii")).hexdigest(),
    }


class MeasuringRunner(SuccessfulFakeRunner):
    def __init__(self, iterations: int):
        super().__init__()
        self.iterations = iterations
        self.measurements = {}

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        self.measurements["fixture"] = self.measure(invocation)
        reference = {
            **invocation.references[0],
            "title": "체크아웃 장애 대응",
            "bounded_excerpt": (
                "체크아웃 컨테이너 종료 사유와 재시작 횟수를 확인합니다."
            ),
        }
        self.measurements["korean_reference_fixture"] = self.measure(
            replace(invocation, references=(reference,))
        )
        return super().run(invocation)

    def measure(
        self, invocation: AgentInvocation, *, tool_runtime: AgentToolRuntime | None = None
    ) -> dict:
        reference = invocation.references[0]
        reference_id = reference["reference_document_id"]
        source = tool_runtime if tool_runtime is not None else invocation.tool_runtime
        candidate_refs = list(source.evidence_id_by_candidate_ref)
        candidate_refs = candidate_refs[:4]
        calls = (
            ("inspect_evidence", {"candidate_refs": candidate_refs}),
            ("inspect_reference", {"reference_document_id": reference_id}),
        )
        names = ("agent_input", "inspect_evidence", "inspect_reference")
        samples: dict[str, list[int]] = {name: [] for name in names}
        payloads: dict[str, str] = {}
        tool_events: list[dict] = []
        for _ in range(self.iterations):
            runtime = replace(
                source,
                reference_by_id={reference_id: reference},
                tool_events=[],
                inspected_evidence_ids=set(),
                inspected_reference_ids=set(),
                attempted_tool_calls=0,
            )
            start = perf_counter_ns()
            payloads["agent_input"] = _agent_input(invocation)
            samples["agent_input"].append(perf_counter_ns() - start)
            for name, arguments in calls:
                start = perf_counter_ns()
                payload, is_error = _run_agent_tool(runtime, name, arguments)
                samples[name].append(perf_counter_ns() - start)
                if is_error:
                    raise RuntimeError(f"Unexpected error from {name}")
                payloads[name] = payload
            tool_events = runtime.tool_events
        if len(tool_events) != len(candidate_refs) + 1 or any(
            event["status"] != "SUCCEEDED" for event in tool_events
        ):
            raise RuntimeError("Fixture did not inspect all requested items")
        return {
            **{name: summarize(samples[name], payloads[name]) for name in names},
            "tool_result_hashes": [event["result_hash"] for event in tool_events],
        }


def sli_measurements(runner: MeasuringRunner) -> dict:
    fixture = downstream.DownstreamCollectionTests()
    with patch.object(downstream, "payload", latency_payload):
        fixture.setUp()
    with patch.object(fixture.worker, "_clock", lambda: fixture.now):
        collected = fixture.worker.process_one()
    if collected["status"] != "PROCESSED":
        raise RuntimeError("SLI fixture did not freeze a Context")
    capture = LocalizedAbstainingRunner()
    service(fixture.incidents, capture).run(
        fixture.incident_id, context_id=collected["context_id"], generated_at=fixture.now
    )
    invocation = capture.invocation
    feature = next(
        item for item in invocation.evidence
        if item["facts"].get("feature_set") == "krca-api-edge-v1"
    )
    # Widen the tool batch with four synthetic edges sharing the collected
    # feature shape. Keep the real fixture's initial localization projection.
    edges = {}
    for suffix in range(1, 5):
        evidence_id = f"{feature['evidence_id']}-{suffix}"
        edge_id = f"frontend-child-{suffix}"
        edges[evidence_id] = {
            **feature,
            "evidence_id": evidence_id,
            "facts": {
                **feature["facts"],
                "edge_id": edge_id,
                "child": {**feature["facts"]["child"], "service": f"child-{suffix}"},
            },
            "provenance": {**feature["provenance"], "locator": f"fixture://{edge_id}"},
        }
    runtime = replace(
        invocation.tool_runtime,
        context_evidence_ids=frozenset(edges),
        evidence_by_id=edges,
        evidence_id_by_candidate_ref={
            f"E{index}": evidence_id for index, evidence_id in enumerate(edges, start=1)
        },
    )
    result = runner.measure(invocation, tool_runtime=runtime)
    def inspect(*, compact: bool):
        fresh = replace(
            runtime, attempted_tool_calls=0, tool_events=[],
            inspected_evidence_ids=set(), inspected_reference_ids=set(),
        )
        body, _ = _run_agent_tool(
            fresh, "inspect_evidence",
            {"candidate_refs": list(runtime.evidence_id_by_candidate_ref)},
            compact_evidence_batch=compact,
        )
        return body, fresh.tool_events

    response, original_audit = inspect(compact=False)
    compact, compact_audit = inspect(compact=True)
    expanded = json.loads(compact)
    shared = expanded.get("shared_evidence_fields", {})
    for item in expanded["results"]:
        item["result"] = {**shared, **item["result"]}
    if expanded["results"] != json.loads(response)["results"] or compact_audit != original_audit:
        raise RuntimeError("Compact evidence changed the inspect results or audit")
    result["experimental_batch_utf8_bytes"] = len(compact.encode("utf-8"))
    fields = Counter(
        (
            key,
            json.dumps(
                {key: value}, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )[1:-1],
        )
        for item in json.loads(response)["results"]
        for key, value in item["result"].items()
    )
    repeated_by_field: Counter[str] = Counter()
    for (key, field), count in fields.items():
        if count > 1:
            repeated_by_field[key] += len(field.encode("utf-8")) * (count - 1)
    result["repeated_identical_top_level_field_bytes"] = repeated_by_field.total()
    result["repeated_bytes_by_field"] = dict(repeated_by_field)
    result["initial_hard_rules_utf8_bytes"] = len(
        json.dumps(
            json.loads(_agent_input(invocation))["hard_rules"], separators=(",", ":")
        ).encode("utf-8")
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=1000)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("--iterations must be positive")
    runner = MeasuringRunner(args.iterations)
    repository, incident_id, context_id = prepared_repository()
    service(repository, runner).run(incident_id, context_id=context_id, generated_at=NOW)
    runner.measurements["sli_fixture_four_edge_tool_batch"] = sli_measurements(runner)
    print(json.dumps({"iterations": args.iterations, **runner.measurements}, indent=2))


if __name__ == "__main__":
    main()
