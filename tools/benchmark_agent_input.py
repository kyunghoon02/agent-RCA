#!/usr/bin/env python3
"""Measure model-facing RCA JSON on the in-memory OOM fixture, offline.

From the repository root, run with the project's dependencies installed:
PYTHONPATH=src:. python tools/benchmark_agent_input.py --iterations 1000

Sizes refer to the UTF-8 JSON text in messages and tool results. Timings
cover local assembly, validation and serialization of each measured payload.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from statistics import median
from time import perf_counter_ns

from incident_platform.agent_rca import (
    AgentInvocation,
    AgentModelRun,
    _agent_input,
    _run_agent_tool,
)
from tests.test_agent_rca import (
    NOW,
    SuccessfulFakeRunner,
    prepared_repository,
    service,
)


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

    def measure(self, invocation: AgentInvocation) -> dict:
        reference = invocation.references[0]
        reference_id = reference["reference_document_id"]
        source = invocation.tool_runtime
        candidate_refs = list(source.evidence_id_by_candidate_ref)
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=1000)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("--iterations must be positive")
    runner = MeasuringRunner(args.iterations)
    repository, incident_id, context_id = prepared_repository()
    service(repository, runner).run(incident_id, context_id=context_id, generated_at=NOW)
    print(json.dumps({"iterations": args.iterations, **runner.measurements}, indent=2))


if __name__ == "__main__":
    main()
