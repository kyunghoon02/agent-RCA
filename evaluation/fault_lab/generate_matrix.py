"""Generate synthetic blind observations and private fault labels (no live dependencies).

The public file is blinded by schema and randomized naming and order. Keep the
seed and private directory with the evaluator for a held-out run.
"""

from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path
from random import Random

# Edges of the two route trees. Siblings run concurrently unless stated otherwise.
TOPOLOGIES = {
    "chain": (((0, 1), (1, 2), (2, 3)), ((0, 1), (1, 4))),
    "serial_fanout": (((0, 1), (0, 2), (2, 3)), ((0, 2), (0, 4))),
    "parallel_fanout": (((0, 1), (0, 2), (0, 3)), ((0, 1), (0, 4))),
    "nested_fanout": (((0, 1), (1, 2), (1, 3)), ((0, 4), (4, 2))),
}
MECHANISMS = (
    "intermittent_error", "burst_error", "slow_work", "tail_latency",
    "deadline_error", "fallback_latency", "silent_error",
    "two_route_faults", "shared_route_faults",
)
PROFILES = ("full", "background_noise", "partial")
CONTROLS = ("quiet", "expensive_route", "recovered_error", "expected_rejection", "traffic_spike")


def opaque_id(rng):
    return f"{rng.getrandbits(128):032x}"


def plan_faults(rng, family, routes):
    primary = {child for _, child in routes[0]}
    secondary = {child for _, child in routes[1]}
    if family in CONTROLS:
        return {}
    if family == "two_route_faults":
        return {
            rng.choice(sorted(primary - secondary)): "intermittent_error",
            rng.choice(sorted(secondary - primary)): "slow_work",
        }
    if family == "shared_route_faults":
        first, second = rng.sample(sorted(primary), 2)
        return {first: "fallback_latency", second: "burst_error"}
    return {rng.choice([0, *sorted(primary)]): family}


def fault_effect(rng, mechanism, index, phase, intensity):
    """Return extra local work, span error and whether the failure escapes."""
    if mechanism == "burst_error":
        active = phase <= index % 19 < phase + 7 and rng.random() < 0.88
    elif mechanism == "tail_latency":
        active = rng.random() < 0.23
    else:
        active = rng.random() < intensity
    if not active:
        return 0, False, False
    if mechanism == "silent_error":
        return rng.uniform(0, 14), False, True
    if mechanism == "intermittent_error" or mechanism == "burst_error":
        return rng.uniform(0, 24), True, True
    if mechanism == "deadline_error":
        return rng.uniform(290, 510), True, True
    if mechanism == "fallback_latency":
        return rng.uniform(220, 380), True, False
    return rng.uniform(245, 570), False, False


def simulate_request(
    rng, *, edges, route, route_index, topology, family, profile,
    services, faults, base_cost, index, phase, intensity, ambient_node,
):
    children = {}
    for parent, child in edges:
        children.setdefault(parent, []).append(child)
    spans = []
    noisy = profile != "full"
    busy = noisy and (index % 13 < 4 or rng.random() < 0.09)
    shared_delay = rng.uniform(28, 105) if busy else 0

    def visit(node, parent_id, start_ms):
        span_id = opaque_id(rng)
        own = base_cost[node] * rng.uniform(0.65, 1.55)
        if node == ambient_node:
            own += shared_delay
        if family == "expensive_route" and route_index == 0 and node == edges[-1][1]:
            own += rng.uniform(210, 345)
        if family == "traffic_spike" and index % 23 < 8:
            own += rng.uniform(45, 115)
        local_error = False
        escaped = False
        if node in faults:
            extra, local_error, escaped = fault_effect(rng, faults[node], index, phase, intensity)
            own += extra
        elif node == ambient_node and (family == "recovered_error" or noisy):
            local_error = rng.random() < (0.34 if family == "recovered_error" else 0.12)
            if local_error:
                own += rng.uniform(30, 160)
        if family == "expected_rejection" and node == 0 and rng.random() < 0.33:
            # HTTP client rejection is visible as an error outcome, but is expected traffic.
            local_error = escaped = True

        child_time = 0.0
        span = {"service": services[node], "span_id": span_id, "parent_span_id": parent_id}
        spans.append(span)
        # A fail-fast call may avoid its downstream calls. A sampled trace still
        # describes a complete topology for the calls that actually executed.
        if not escaped or rng.random() < 0.45:
            for child in children.get(node, ()):
                offset = child_time if topology == "serial_fanout" else 0.0
                duration, child_error = visit(child, span_id, start_ms + own / 2 + offset)
                child_time = max(child_time, offset + duration)
                escaped |= child_error

        duration = own + child_time
        span.update(
            start_ms=round(start_ms, 3),
            duration_ms=round(duration, 3),
            error=local_error or (escaped and rng.random() < 0.85),
        )
        if profile != "partial" or rng.random() >= 0.30:
            span["self_ms"] = round(own, 3)
        return duration, escaped

    duration, escaped = visit(0, "", 0.0)
    observed = spans
    if profile == "partial":
        observed = [span for span in spans if rng.random() >= 0.16]
    rng.shuffle(observed)
    request = {
        "route": route,
        "duration_ms": round(duration, 3),
        "outcome": "error" if escaped else "ok",
        "spans": observed,
    }
    if len(observed) != len(spans):
        request["topology_complete"] = False
    return request


def create_case(rng, family, topology, profile):
    routes = TOPOLOGIES[topology]
    services = [f"svc-{opaque_id(rng)[:10]}" for _ in range(5)]
    route_names = [f"/v1/{opaque_id(rng)[:10]}" for _ in routes]
    faults = plan_faults(rng, family, routes)
    base_cost = [rng.uniform(4, 34) for _ in services]
    phase = rng.randrange(10)
    intensity = rng.uniform(0.28, 0.55)
    ambient_node = rng.choice(sorted({0, *(child for _, child in routes[0])}))
    route_mix = rng.uniform(0.49, 0.66)
    requests = []
    for index in range(rng.randrange(84, 121)):
        route_index = int(rng.random() >= route_mix)
        requests.append(simulate_request(
            rng, edges=routes[route_index], route=route_names[route_index],
            route_index=route_index, topology=topology, family=family,
            profile=profile, services=services, faults=faults, base_cost=base_cost,
            index=index, phase=phase, intensity=intensity, ambient_node=ambient_node,
        ))

    # Keep acquisition order so burst and traffic-spike episodes remain observable.
    case_id = opaque_id(rng)
    roots = sorted(services[node] for node in faults)
    observed = {span["service"] for request in requests for span in request["spans"]}
    if not set(roots) <= observed:
        raise ValueError("a fault service was never observed")
    return (
        {"case_id": case_id, "requests": requests},
        {"case_id": case_id, "services": roots},
        {"case_id": case_id, "family": family, "topology": topology, "profile": profile},
    )


def generate(seed):
    """Return aligned observations, truth and private per-case strata."""
    rng = Random(seed)
    designs = list(product((*MECHANISMS, *CONTROLS), TOPOLOGIES, PROFILES))
    rng.shuffle(designs)
    return [create_case(rng, *design) for design in designs]


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--public-dir", required=True, type=Path)
    parser.add_argument("--private-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    public_dir = args.public_dir.resolve()
    private_dir = args.private_dir.resolve()
    if public_dir == private_dir or public_dir in private_dir.parents:
        parser.error("private directory must be outside the public directory")
    cases = generate(args.seed)
    public_dir.mkdir(parents=True, exist_ok=True)
    private_dir.mkdir(parents=True, exist_ok=True)
    observations, truth, manifest = zip(*cases)
    write_jsonl(public_dir / "observations.jsonl", observations)
    write_jsonl(private_dir / "truth.jsonl", truth)
    write_jsonl(private_dir / "manifest.jsonl", manifest)


if __name__ == "__main__":
    main()
