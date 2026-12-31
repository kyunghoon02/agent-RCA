"""Run the local lab or inspect mode-scoped evidence without a model."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import random
import subprocess
import time
import uuid

from .dataset import generate, read_rows, write_rows
from tools.alert_grade import SHADOW_STUDY_MODES


MODES = ("monitoring", "existing", "rag", "guided", "shadow")
HISTORY_MODES = {"rag", "guided", "shadow"}
DEFAULT_BUDGET = 4
STUDY_CASES = 36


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
    if mode in HISTORY_MODES:
        symptom_key = symptom(alert["entry_sli"])
        record = scope_call(audit, "history_lookup", lambda: next(
            (row for row in history if row["symptom"] == symptom_key), None,
        ), symptom=symptom_key)
        if mode == "rag":
            result["history"] = [] if record is None else [{"id": record["id"], "text": record["text"]}]
        else:
            recommendations = [] if record is None else [
                key for key in record["checks"] if key in evidence["catalog"]
            ]
            if mode == "guided":
                memory = recommendations
                result["check_hints"] = memory
            audit.append({
                "operation": "history_recommendation",
                "record_id": None if record is None else record["id"],
                "recommended_keys": recommendations,
                "passed_to_investigation": memory is not None,
            })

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
    history = read_rows(root / "operator" / "history.jsonl") if mode in HISTORY_MODES else []
    return [inspect_case(alert, evidence[alert["case_id"]], mode, budget, history) for alert in alerts]


def evaluator_input(result):
    evidence = result["operator_evidence"]
    investigation = result["investigation"]
    return {
        "entry_sli": result["alert"]["entry_sli"],
        "baseline_entry_sli": evidence["baseline_entry_sli"],
        "catalog": {
            key: [{field: row[field] for field in ("evidence_id", "value", "baseline")}
                  for row in rows]
            for key, rows in evidence["catalog"].items()
        },
        "investigation": {
            "steps": [{field: step[field] for field in ("key", "outcome")}
                      for step in investigation["steps"]],
            "findings": investigation["findings"],
            "stop_reason": investigation["stop_reason"],
        },
    }


def export_shadow_study(root, output, budget):
    audit_path = root / "private" / "shadow-study-audit.jsonl"
    if output.resolve() == audit_path.resolve():
        raise ValueError("evaluator output and private audit require different paths")
    for path in (output, audit_path):
        if path.exists():
            raise ValueError(f"output already exists: {path}")
    packet = []
    audit = []
    existing = {}
    for mode in SHADOW_STUDY_MODES:
        results = inspect(root, "all", mode, budget)
        cases = {result["alert"]["case_id"] for result in results}
        if len(results) != STUDY_CASES or len(cases) != STUDY_CASES:
            raise ValueError(f"expected {STUDY_CASES} distinct cases in {mode}")
        if mode != "existing" and cases != existing.keys():
            raise ValueError(f"case IDs differ between existing and {mode}")
        for result in results:
            case_id = result["alert"]["case_id"]
            payload = evaluator_input(result)
            if mode == "existing":
                existing[case_id] = payload
            equivalent = None
            if mode == "shadow":
                equivalent = payload == existing[case_id]
                if not equivalent:
                    raise ValueError(f"existing and shadow evaluator inputs differ for {case_id}")
            row_id = uuid.uuid4().hex
            packet.append({"id": row_id, **payload})
            audit.append({
                "id": row_id, "case_id": case_id, "mode": mode,
                "events": result["audit"],
                "used_keys": result["investigation"].get("memory_guidance", {}).get("used_keys", []),
                "matches_existing_input": equivalent,
            })
    random.SystemRandom().shuffle(packet)
    audit_path.parent.mkdir(exist_ok=True)
    write_rows(audit_path, audit)
    write_rows(output, packet)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    generation = subparsers.add_parser("generate")
    generation.add_argument("--output", type=Path, required=True)
    generation.add_argument("--seed", type=int, default=41)
    generation.add_argument("--expanded", action="store_true")
    inspection = subparsers.add_parser("inspect")
    inspection.add_argument("--root", type=Path, required=True)
    selection = inspection.add_mutually_exclusive_group()
    selection.add_argument("--case", default="all")
    selection.add_argument("--batch")
    inspection.add_argument("--mode", choices=MODES, required=True)
    inspection.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    export = subparsers.add_parser("export-shadow-study")
    export.add_argument("--root", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    try:
        if args.action == "generate":
            options = {"expanded": True} if args.expanded else {}
            generate(args.output, args.seed, **options)
        else:
            if args.budget < 0:
                raise ValueError("budget must be nonnegative")
            if args.action == "export-shadow-study":
                export_shadow_study(args.root, args.output, args.budget)
            else:
                print(json.dumps(inspect(args.root, args.case, args.mode, args.budget, args.batch)))
    except subprocess.CalledProcessError as error:
        parser.error(f"Docker command failed: {error.stderr.strip()}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
