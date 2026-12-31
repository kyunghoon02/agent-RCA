"""Run the local lab or inspect mode-scoped evidence without a model."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import time

from .dataset import generate, read_rows


MODES = ("monitoring", "existing", "rag", "guided")
DEFAULT_BUDGET = 4


def symptom(entry):
    pace = "slow" if entry["p95_ms"] >= 100 else "fast"
    outcome = "errors" if entry["errors"] else "success"
    return f"{pace}_{outcome}"


def scope_call(audit, operation, callback, **fields):
    start = time.perf_counter()
    try:
        return callback()
    finally:
        audit.append({"operation": operation, "elapsed_ms": (time.perf_counter() - start) * 1000, **fields})


def inspect_case(alert, evidence, mode, budget, history):
    audit = []
    result = {"alert": alert, "operator_evidence": evidence, "audit": audit}
    memory = None
    if mode in {"rag", "guided"}:
        symptom_key = symptom(alert["entry_sli"])
        record = scope_call(audit, "history_lookup", lambda: next(
            (row for row in history if row["symptom"] == symptom_key), None,
        ), symptom=symptom_key)
        if mode == "rag":
            result["history"] = [] if record is None else [{"id": record["id"], "text": record["text"]}]
        else:
            memory = [] if record is None else [
                key for key in record["checks"] if key in evidence["catalog"]
            ]
            result["check_hints"] = memory

    if mode != "monitoring":
        from incident_platform.active_investigation import investigate

        def probe(key):
            def read():
                rows = evidence["catalog"][key]
                return scope_call(audit, "probe", lambda: rows, key=key, rows=len(rows))
            return read

        options = {} if memory is None else {"memory_keys": memory}
        result["investigation"] = scope_call(
            audit, "investigate",
            lambda: investigate(
                service=evidence["service"],
                start=datetime.fromisoformat(evidence["start"]),
                end=datetime.fromisoformat(evidence["end"]),
                probes={key: probe(key) for key in evidence["catalog"]},
                max_probes=budget,
                **options,
            ),
            budget=budget,
        )
    return result


def inspect(root, case, mode, budget, batch=None):
    alerts = read_rows(root / "public" / "alerts.jsonl")
    if batch is not None:
        batches = {row["batch_id"]: set(row["case_ids"])
                   for row in read_rows(root / "public" / "batches.jsonl")}
        if batch not in batches:
            raise ValueError(f"unknown batch ID: {batch}")
        alerts = [row for row in alerts if row["case_id"] in batches[batch]]
    elif case != "all":
        alerts = [row for row in alerts if row["case_id"] == case]
        if not alerts:
            raise ValueError(f"unknown case ID: {case}")
    evidence = {row["case_id"]: row for row in read_rows(root / "operator" / "observations.jsonl")}
    history = read_rows(root / "operator" / "history.jsonl") if mode in {"rag", "guided"} else []
    return [inspect_case(alert, evidence[alert["case_id"]], mode, budget, history) for alert in alerts]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    generation = subparsers.add_parser("generate")
    generation.add_argument("--output", type=Path, required=True)
    generation.add_argument("--seed", type=int, default=41)
    inspection = subparsers.add_parser("inspect")
    inspection.add_argument("--root", type=Path, required=True)
    selection = inspection.add_mutually_exclusive_group()
    selection.add_argument("--case", default="all")
    selection.add_argument("--batch")
    inspection.add_argument("--mode", choices=MODES, required=True)
    inspection.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    try:
        if args.action == "generate":
            generate(args.output, args.seed)
        else:
            if args.budget < 0:
                raise ValueError("budget must be nonnegative")
            print(json.dumps(inspect(args.root, args.case, args.mode, args.budget, args.batch)))
    except subprocess.CalledProcessError as error:
        parser.error(f"Docker command failed: {error.stderr.strip()}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
