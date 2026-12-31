"""Generate opaque cases and serialize observations separately from grading truth."""

from dataclasses import dataclass
from datetime import timedelta
from itertools import combinations
import json
import math
import random

from .lab import collect, dependencies


SERVICE = "entry"


@dataclass(frozen=True)
class Scenario:
    options: dict
    services: tuple[str, ...]
    function: str
    mechanism: str
    cause: str
    recovery: str
    omit: tuple[str, ...] = ()


SCENARIOS = (
    Scenario({"pool": True}, ("entry",), "Acquire database connection", "Pool exhaustion",
             "All four PostgreSQL sessions were leased", "Return the held connections"),
    Scenario({"slow": True}, ("profile",), "Fetch profile", "Downstream request timeout",
             "Profile response exceeded the caller timeout", "Remove downstream delay"),
    Scenario({"lock": True}, ("postgres",), "Read item with a row lock", "Row lock contention",
             "A separate transaction held FOR UPDATE on the requested row", "End the blocking transaction"),
    Scenario({"resource": "cpu"}, ("worker",), "Compute job digest", "CPU throttling",
             "Bounded compute work hit the worker CPU quota", "Reduce per-request compute"),
    Scenario({"resource": "memory"}, ("worker",), "Prepare job buffer", "Memory pressure",
             "Touched worker buffers raised cgroup memory utilization during allocation",
             "Reduce or reuse the per-request buffer"),
    Scenario({"missing_name": True}, ("resolver",), "Resolve profile", "DNS NXDOMAIN",
             "The offline resolver returned NXDOMAIN for the profile name", "Restore the profile record"),
    Scenario({"pool": True, "slow": True}, ("entry", "profile"), "Acquire connection and fetch profile",
             "Pool exhaustion and downstream request timeout",
             "All PostgreSQL sessions were held while the downstream exceeded its timeout",
             "Return held connections and remove downstream delay"),
    Scenario({"surge": True}, (), "", "", "", ""),
    Scenario({"missing_name": True}, ("resolver",), "Resolve profile", "DNS NXDOMAIN",
             "The offline resolver returned NXDOMAIN for the profile name", "Restore the profile record",
             omit=("resolver",)),
)


def expanded_scenarios():
    pool, slow, lock, cpu, memory, dns, legacy_compound, *_ = SCENARIOS
    faults = (pool, slow, lock, cpu, memory, dns)
    # A full pool prevents queries from reaching PostgreSQL. NXDOMAIN prevents
    # the HTTP call. Neither combination can demonstrate both failure modes.
    masked_pairs = ({"pool", "lock"}, {"slow", "missing_name"})
    omissions = {
        (1, 2): ("profile",),
        (0, 4, 5): ("resolver",),
        (2, 3, 4): ("worker-memory",),
        (1, 3, 4): ("worker",),
        (2, 3, 5): ("postgres",),
        (0, 1, 3): ("pool",),
    }
    for size in (2, 3):
        for indices in combinations(range(len(faults)), size):
            components = [faults[index] for index in indices]
            options = {key: value for fault in components for key, value in fault.options.items()}
            if options == legacy_compound.options or any(pair <= options.keys() for pair in masked_pairs):
                continue
            if cpu in components and memory in components:
                options["resource"] = "cpu-memory"
            yield Scenario(
                options,
                tuple(dict.fromkeys(service for fault in components for service in fault.services)),
                " and ".join(fault.function for fault in components),
                " and ".join(fault.mechanism for fault in components),
                "; ".join(fault.cause for fault in components),
                "; ".join(fault.recovery for fault in components),
                omit=omissions.get(indices, ()),
            )

    yield Scenario({"concurrency": 1, "sample_count": 8}, (), "", "", "", "")
    yield Scenario({"slow": 0.025}, (), "", "", "", "")
    yield Scenario({"concurrency": 3, "sample_count": 15, "slow": 0.025}, (), "", "", "", "")


def write_rows(path, rows):
    with path.open("x", encoding="utf-8", newline="\n") as target:
        for row in rows:
            target.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_rows(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source]


def p95(values):
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None


def ratio(requests, test):
    return sum(test(row) for row in requests) / len(requests)


def entry_sli(window):
    _, duration, requests = window
    return {
        "samples": len(requests),
        "errors": sum(row["status"] >= 500 for row in requests),
        "p95_ms": p95([row["entry_ms"] for row in requests]),
        "requests_per_second": len(requests) / duration,
    }


def measurements(window):
    _, _, requests = window
    sli = entry_sli(window)
    profile_requests = [row for row in requests if row["http_ms"] is not None]
    return {
        "entry:request_rate": (sli["requests_per_second"], "entry-client"),
        "entry:latency_ms": (sli["p95_ms"], "entry-client"),
        "entry:error_rate": (sli["errors"] / sli["samples"], "entry-client"),
        "pool:utilization": (max(row["pool_utilization"] for row in requests), "pool-leases"),
        "pool:queue_depth": (max(row["pool_queued"] for row in requests), "acquisition-queue"),
        "pool:wait_ms": (p95([row["pool_wait_ms"] for row in requests]), "acquisition-timer"),
        "postgres:lock_conflict": (int(any(row["db_sqlstate"] == "55P03" for row in requests)), "postgres-sqlstate"),
        "postgres:duration_ms": (p95([row["db_duration_ms"] for row in requests if row["db_duration_ms"] is not None]), "statement-timer"),
        "profile:timeout_rate": (
            ratio(profile_requests, lambda row: row["http_timeout"]) if profile_requests else None,
            "http-client-status",
        ),
        "profile:latency_ms": (p95([row["http_ms"] for row in profile_requests]), "http-client-timer"),
        "resolver:unavailable": (int(any(row["dns_nxdomain"] for row in requests)), "dns-wire-rcode"),
        "resolver:error_rate": (ratio(requests, lambda row: row["dns_nxdomain"]), "resolver-caller"),
        "worker:cpu_throttle": (ratio(requests, lambda row: row["cpu_throttle"]), "cgroup-cpu.stat"),
        "worker:duration_ms": (p95([row["duration_ms"] for row in requests]), "worker-timer"),
        "worker-memory:utilization": (max(row["memory_utilization"] for row in requests), "cgroup-memory.current"),
        "worker-memory:duration_ms": (p95([row["duration_ms"] for row in requests]), "worker-timer"),
        "worker-memory:anon_growth_bytes": (
            p95([row["memory_anon_growth_bytes"] for row in requests if "memory_anon_growth_bytes" in row]),
            "cgroup-memory.stat-anon",
        ),
    }


def evidence(case_id, baseline, current, omit):
    before = measurements(baseline)
    at, elapsed, _ = current
    catalog = {}
    for index, (key, (value, source)) in enumerate(measurements(current).items()):
        subject, _, signal = key.partition(":")
        prior, _ = before[key]
        catalog[key] = []
        if subject not in omit and value is not None and prior is not None:
            catalog[key].append({
                "evidence_id": f"{case_id}-{index:02}",
                "service": SERVICE, "subject": subject, "signal": signal,
                "source": source, "at": (at + timedelta(seconds=elapsed)).isoformat(),
                "value": value, "baseline": prior,
            })
    return {
        "case_id": case_id, "service": SERVICE,
        "start": at.isoformat(), "end": (at + timedelta(seconds=elapsed)).isoformat(),
        "baseline_start": baseline[0].isoformat(),
        "baseline_end": (baseline[0] + timedelta(seconds=baseline[1])).isoformat(),
        "baseline_entry_sli": entry_sli(baseline),
        "catalog": catalog,
    }


# Prior incidents are fixture narratives, independent of the observed trial
# values. Retrieval sees only entry SLI, and projects the same selected record.
HISTORY = (
    {
        "id": "hist-01", "symptom": "slow_errors",
        "text": "The item entry was slow and returned errors. The prior incident involved an exhausted database pool. Investigators checked acquisition and dependency timings, PostgreSQL lock responses, and pool leases before returning the held sessions.",
        "checks": ["pool:wait_ms", "profile:timeout_rate", "postgres:lock_conflict", "pool:utilization", "pool:queue_depth"],
    },
    {
        "id": "hist-02", "symptom": "fast_errors",
        "text": "In the prior fast-failing item incident the database pool rejected requests. Investigators compared acquisition wait, entry errors, lock responses, and resolver status. Removing a lease leak restored traffic.",
        "checks": ["pool:wait_ms", "entry:error_rate", "postgres:lock_conflict", "resolver:unavailable", "resolver:error_rate"],
    },
    {
        "id": "hist-03", "symptom": "slow_success",
        "text": "An earlier item slowdown followed hot digest computations. Investigators checked cgroup CPU counters, handler duration, memory occupancy, and request rate.",
        "checks": ["worker:cpu_throttle", "worker:duration_ms", "worker-memory:utilization", "worker-memory:duration_ms", "entry:request_rate"],
    },
    {
        "id": "hist-04", "symptom": "fast_success",
        "text": "A previous throughput spike completed successfully. Investigators checked entry throughput alongside queue depth and status.",
        "checks": ["entry:request_rate", "entry:error_rate", "pool:queue_depth", "worker-memory:utilization", "worker-memory:duration_ms"],
    },
)


def generate(output, seed, expanded=False):
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")
    randomizer = random.Random(seed)
    scenarios = [(scenario, "original") for scenario in SCENARIOS]
    if expanded:
        scenarios.extend((scenario, "added") for scenario in expanded_scenarios())
    randomizer.shuffle(scenarios)
    alerts, observations, truths, metadata = [], [], [], []
    with dependencies() as (connect, worker):
        for scenario, origin in scenarios:
            case_id = f"{randomizer.getrandbits(96):024x}"
            baseline = collect(connect, worker)
            current = collect(connect, worker, **scenario.options)
            alerts.append({"case_id": case_id, "entry_sli": entry_sli(current)})
            observations.append(evidence(case_id, baseline, current, scenario.omit))
            truths.append({
                "case_id": case_id, "services": list(scenario.services), "function": scenario.function,
                "mechanism": scenario.mechanism, "cause": scenario.cause, "recovery": scenario.recovery,
            })
            if expanded:
                metadata.append({
                    "case_id": case_id, "origin": origin, "omitted_subjects": list(scenario.omit),
                })
    output.mkdir(parents=True, exist_ok=False)
    for directory in ("public", "operator", "private"):
        (output / directory).mkdir()
    write_rows(output / "public" / "alerts.jsonl", alerts)
    write_rows(output / "public" / "batches.jsonl", [
        {"batch_id": f"{randomizer.getrandbits(64):016x}",
         "case_ids": [alert["case_id"] for alert in alerts[index::4]]}
        for index in range(4)
    ])
    write_rows(output / "operator" / "observations.jsonl", observations)
    write_rows(output / "operator" / "history.jsonl", HISTORY)
    write_rows(output / "private" / "truth.jsonl", truths)
    if expanded:
        write_rows(output / "private" / "metadata.jsonl", metadata)
