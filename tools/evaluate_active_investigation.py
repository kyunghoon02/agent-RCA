#!/usr/bin/env python3
"""Collect blind observations, run the investigator, and score fixed labels."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Condition, Event
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
TRUTH = ROOT / "evaluation" / "active_investigation" / "ground_truth.json"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(minutes=5)
AT = (START + timedelta(minutes=2)).isoformat()
SERVICE = "service-a"
TIMEOUT = 0.05
HYPOTHESIS_LEVELS = {"highly_likely", "likely", "suspected"}
LEGACY_NORMAL_CONTROLS = {"run-02", "run-04"}


def _pool_samples(inject):
    pool = BoundedSemaphore(1)
    occupied = pool.acquire(blocking=False) if inject else False
    try:
        start = perf_counter()
        acquired = pool.acquire(timeout=TIMEOUT)
        elapsed_ms = (perf_counter() - start) * 1000
        if acquired:
            pool.release()
    finally:
        if occupied:
            pool.release()
    if occupied != inject or acquired == inject or (inject and elapsed_ms < TIMEOUT * 500):
        raise RuntimeError("Pool acquisition did not match experiment conditions")
    return [
        ("utilization", "capacity-monitor", float(occupied), 0.25),
        ("wait_ms", "request-monitor", elapsed_ms, 1.0),
        ("timeout_rate", "request-monitor", float(not acquired), 0.0),
    ]


def _threaded_pool_samples(inject):
    capacity = Condition()
    holder_ready = Event()
    release_holder = Event()
    occupied = 0
    queue_depth = 0

    def hold_capacity():
        nonlocal occupied
        with capacity:
            occupied += 1
        holder_ready.set()
        release_holder.wait()
        with capacity:
            occupied -= 1
            capacity.notify()

    def request():
        nonlocal occupied, queue_depth
        with capacity:
            start = perf_counter()
            utilization = float(occupied)
            if occupied:
                queue_depth += 1
                try:
                    observed_depth = queue_depth
                    acquired = capacity.wait_for(lambda: occupied == 0, timeout=TIMEOUT)
                finally:
                    queue_depth -= 1
            else:
                observed_depth = queue_depth
                acquired = True
            if acquired:
                occupied += 1
            elapsed_ms = (perf_counter() - start) * 1000
            if acquired:
                occupied -= 1
                capacity.notify()
            return utilization, observed_depth, elapsed_ms, acquired

    with ThreadPoolExecutor(max_workers=2) as executor:
        holder = executor.submit(hold_capacity) if inject else None
        try:
            if holder is not None and not holder_ready.wait(timeout=5):
                raise RuntimeError("Pool holder did not acquire capacity")
            utilization, observed_depth, elapsed_ms, acquired = executor.submit(request).result()
        finally:
            release_holder.set()
        if holder is not None:
            holder.result()
    if acquired == inject or observed_depth != int(inject):
        raise RuntimeError("Threaded pool acquisition did not match experiment conditions")
    return [
        ("utilization", "capacity-monitor", utilization, 0.25),
        ("queue_depth", "capacity-monitor", observed_depth, 0.0),
        ("wait_ms", "request-monitor", elapsed_ms, 1.0),
        ("timeout_rate", "request-monitor", float(not acquired), 0.0),
    ]


def _sql_samples(inject):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "sample.sqlite3"
        owner = sqlite3.connect(path)
        client = sqlite3.connect(path, timeout=TIMEOUT)
        try:
            owner.execute("CREATE TABLE samples (value INTEGER)")
            if inject:
                owner.execute("BEGIN IMMEDIATE")
            start = perf_counter()
            busy = False
            try:
                client.execute("INSERT INTO samples VALUES (1)")
                client.commit()
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                busy = True
            elapsed_ms = (perf_counter() - start) * 1000
            rows = owner.execute("SELECT count(*) FROM samples").fetchone()[0]
        finally:
            client.close()
            owner.close()
    if busy != inject or rows != int(not inject) or (busy and elapsed_ms < TIMEOUT * 500):
        raise RuntimeError("SQLite write did not match experiment conditions")
    return [
        ("latency_ms", "request-monitor", elapsed_ms, 5.0),
        ("error_rate", "request-monitor", float(busy), 0.0),
        ("lock_conflict", "sqlite", int(busy), 0),
    ]


def _observations(samples):
    return [
        {
            "evidence_id": f"sample-{index:03d}",
            "service": SERVICE,
            "subject": subject[0] if subject else "component-a",
            "signal": signal,
            "source": source,
            "at": AT,
            "value": value,
            "baseline": baseline,
        }
        for index, (signal, source, value, baseline, *subject) in enumerate(samples, 1)
    ]


def collect_cases():
    return [
        ("run-01", "local", _observations(_pool_samples(True))),
        ("run-02", "local", _observations(_pool_samples(False))),
        ("run-03", "local", _observations(_sql_samples(True))),
        ("run-04", "local", _observations(_sql_samples(False))),
        ("run-05", "synthetic", _observations([
            ("error_rate", "request-monitor", 0.4, 0.01),
            ("latency_ms", "request-monitor", 5.0, 5.0),
        ])),
        ("run-06", "synthetic", _observations([
            ("wait_ms", "request-monitor", 100.0, 1.0),
            ("timeout_rate", "edge-monitor", 0.5, 0.01),
        ])),
        ("run-07", "synthetic", _observations([
            ("utilization", "monitor-a", 1.0, 0.2),
            ("utilization", "monitor-b", 0.2, 0.2),
            ("wait_ms", "request-monitor", 1.0, 1.0),
            ("timeout_rate", "request-monitor", 0.0, 0.0),
        ])),
        ("run-08", "synthetic", _observations([
            ("utilization", "capacity-monitor", 1.0, 0.25),
            ("wait_ms", "request-monitor", 100.0, 1.0),
            ("timeout_rate", "edge-monitor", 0.5, 0.01),
            ("change", "change-monitor", 1.0, 0.0, "component-b"),
            ("change", "change-monitor", 1.0, 0.0, "component-c"),
        ])),
        ("run-09", "extended_local", _observations(_threaded_pool_samples(True))),
        ("run-10", "extended_local", _observations(_threaded_pool_samples(False))),
        ("run-11", "extended_synthetic", _observations([
            ("lock_conflict", "sqlite", 0, 0),
            ("latency_ms", "request-monitor", 120.0, 5.0),
            ("error_rate", "request-monitor", 0.4, 0.01),
        ])),
        ("run-12", "extended_synthetic", _observations([
            ("utilization", "capacity-monitor", 0.95, 0.25),
            ("queue_depth", "capacity-monitor", 0.01, 0.0),
            ("wait_ms", "request-monitor", 1.01, 1.0),
            ("timeout_rate", "request-monitor", 0.0, 0.0),
        ])),
    ]


def _probes(observations):
    groups = {}
    for item in observations:
        key = f"{item['subject']}:{item['signal']}"
        groups.setdefault(key, []).append(item)
    return {key: lambda samples=samples: deepcopy(samples) for key, samples in sorted(groups.items())}


def _ratio(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
    }


def _identity(finding):
    return finding["family"], finding["subject"], finding["role"]


def _score_case(case_id, provenance, label, findings):
    expected = {tuple(cause) for cause in label["causes"]}
    confirmed = {_identity(item) for item in findings if item["level"] == "confirmed"}
    hypotheses = {_identity(item) for item in findings if item["level"] in HYPOTHESIS_LEVELS}
    return {
        "case_id": case_id,
        "provenance": provenance,
        "label": label["label"],
        "expected_causes": label["causes"],
        "normal_control": label.get("normal_control", case_id in LEGACY_NORMAL_CONTROLS),
        "findings": findings,
        "expected": len(expected),
        "confirmed": len(confirmed),
        "correct_confirmed": len(confirmed & expected),
        "false_confirmed": len(confirmed - expected),
        "hypothesis_hits": len((hypotheses - confirmed) & expected),
    }


def _summarize(rows):
    correct = sum(row["correct_confirmed"] for row in rows)
    confirmed = sum(row["confirmed"] for row in rows)
    expected = sum(row["expected"] for row in rows)
    normal_controls = [row for row in rows if row["normal_control"]]
    return {
        "cases": len(rows),
        "confirmed_precision": _ratio(correct, confirmed),
        "confirmed_coverage": _ratio(correct, expected),
        "false_confirmation_cases": _ratio(sum(row["false_confirmed"] > 0 for row in rows), len(rows)),
        "normal_false_confirmation_cases": _ratio(
            sum(row["false_confirmed"] > 0 for row in normal_controls), len(normal_controls),
        ),
        "false_confirmed_findings": confirmed - correct,
        "abstention_cases": _ratio(sum(row["confirmed"] == 0 for row in rows), len(rows)),
        "hypothesis_hits_without_matching_confirmation": _ratio(
            sum(row["hypothesis_hits"] for row in rows), expected - correct,
        ),
    }


def evaluate(investigator=None, *, truth_path=TRUTH):
    cases = collect_cases()
    if investigator is None:
        from incident_platform.active_investigation import investigate

        investigator = investigate
    predictions = {
        case_id: deepcopy(investigator(service=SERVICE, start=START, end=END, probes=_probes(samples)))
        for case_id, _, samples in cases
    }

    truth = json.loads(truth_path.read_text(encoding="utf-8"))
    if truth.keys() != predictions.keys():
        raise ValueError("Ground truth and observation case IDs differ")
    results = [
        _score_case(case_id, provenance, truth[case_id], predictions[case_id]["findings"])
        for case_id, provenance, _ in cases
    ]
    return {
        "summary": {
            provenance: _summarize([row for row in results if row["provenance"] == provenance])
            for provenance in ("local", "synthetic", "extended_local", "extended_synthetic")
        },
        "cases": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write the JSON report to a file instead of stdout")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "src"))
    report = json.dumps(evaluate(), indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf-8")
    else:
        print(report)


if __name__ == "__main__":
    main()
