#!/usr/bin/env python3
"""Compare blind fault-lab rankings using disposable synthetic Incident Memory."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.postgresql import apply_migrations
from incident_platform.vector_knowledge import apply_vector_migrations

TOOLS = Path(__file__).resolve().parent
IMAGE = "pgvector/pgvector@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"
CLUSTER = "comparison-lab"
NAMESPACE = "synthetic-history"
CUTOFF = "2020-02-01T00:00:00Z"
METHODS = ("sli_baseline", "agent_rca", "agent_rca_memory")

# Fixed general operational examples. No evaluation file feeds this corpus.
HISTORY = (
    ("catalog", "Latency during media indexing", "Asset indexing saturated a shared queue.",
     "Moved indexing to a dedicated queue."),
    ("notification", "Error during message delivery", "An invalid template reached the worker.",
     "Restored the last validated template."),
    ("reporting", "Scheduled export unavailable", "The export job was paused after maintenance.",
     "Resumed the export schedule."),
    ("document-preview", "Latency rendering document thumbnails",
     "An oversized document occupied the preview worker.", "Limited document size."),
)

# Repeat the same two incidents and outcomes for every service.
RELATED_HISTORY = tuple(
    (service, title, cause, action)
    for service in ("app", "db", "cache", "network")
    for title, cause, action in (
        ("Request error", "A configuration rollout rejected valid requests.",
         "Restored the previous configuration."),
        ("Request latency", "A scheduled workload contended for processing capacity.",
         "Rescheduled the competing workload."),
    )
)
HISTORY_PROFILES = {"irrelevant": HISTORY, "related": RELATED_HISTORY}


def seed_history(connect, profile):
    repository = PostgreSQLIncidentMemoryRepository(connect)
    for index, (service, title, cause, action) in enumerate(HISTORY_PROFILES[profile], 1):
        repository.record({
            "schema_version": "1.0.0",
            "incident_id": f"inc-comparison-history-{index:04d}",
            "cluster_id": CLUSTER,
            "namespace": NAMESPACE,
            "service": service,
            "occurred_at": "2020-01-01T00:00:00Z",
            "reviewed_at": "2020-01-02T00:00:00Z",
            "reviewed_by": "synthetic-reviewer",
            "review_status": "approved",
            "title": title,
            "symptoms": [title],
            "confirmed_cause": cause,
            "actions": [{"description": action, "result": "succeeded"}],
            "outcome": "resolved",
        })


def docker(args, *, env, stage, timeout=120):
    try:
        result = subprocess.run(
            ["docker", *args], env=env, capture_output=True, text=True,
            check=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(f"Docker failed during {stage}") from None
    return result.stdout.strip()


def wait_for_database(connect, connection_error):
    deadline = monotonic() + 45
    while monotonic() < deadline:
        try:
            with connect() as connection:
                connection.execute("SELECT 1")
            return
        except connection_error:
            sleep(0.25)
    raise RuntimeError("the disposable database did not become ready")


@contextmanager
def frozen_history(profile):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    docker_env = {key: value for key, value in os.environ.items() if key.upper() != "DOCKER_HOST"}
    endpoint = docker(
        ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        env=docker_env, stage="local context discovery",
    )
    if not endpoint.startswith(("unix:///", "npipe:////./pipe/")):
        raise RuntimeError("the comparison requires a local Docker socket")
    # An explicit endpoint keeps subsequent commands on the same engine.
    engine_env = {key: value for key, value in docker_env.items() if key.upper() != "DOCKER_CONTEXT"}
    admin_password = secrets.token_hex(24)
    reader_password = secrets.token_hex(24)
    docker_prefix = ["--host", endpoint]
    container_id = docker(
        [*docker_prefix, "create", "--publish", "127.0.0.1::5432",
         "--env", "POSTGRES_PASSWORD", IMAGE],
        env={**engine_env, "POSTGRES_PASSWORD": admin_password}, stage="container creation",
        timeout=300,
    )
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise RuntimeError("Docker did not return a valid container ID")
    try:
        docker([*docker_prefix, "start", container_id], env=engine_env, stage="container startup")
        address = docker(
            [*docker_prefix, "port", container_id, "5432/tcp"],
            env=engine_env, stage="loopback port discovery",
        )
        match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", address)
        if not match:
            raise RuntimeError("Docker did not publish a single loopback database port")
        connection_options = {
            "host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": match[1],
            "dbname": "postgres", "connect_timeout": 2, "sslmode": "disable",
            "options": "", "gssencmode": "disable",
        }

        def connect():
            return psycopg.connect(**connection_options, user="postgres", password=admin_password)

        try:
            wait_for_database(connect, psycopg.OperationalError)
            apply_migrations(connect)
            apply_vector_migrations(connect)
            seed_history(connect, profile)
            with connect() as connection:
                connection.execute(sql.SQL("CREATE ROLE comparison_reader LOGIN PASSWORD {}").format(
                    sql.Literal(reader_password),
                ))
                connection.execute("ALTER ROLE comparison_reader SET default_transaction_read_only = on")
                connection.execute("GRANT USAGE ON SCHEMA public TO comparison_reader")
                connection.execute("GRANT SELECT ON incident_memories TO comparison_reader")
        except Exception:
            raise RuntimeError("failed to migrate, seed or freeze the disposable database") from None
        yield make_conninfo(**connection_options, user="comparison_reader", password=reader_password)
    finally:
        # Remove the anonymous data volume along with this invocation's exact container.
        docker(
            [*docker_prefix, "rm", "--force", "--volumes", container_id],
            env=engine_env, stage="container cleanup", timeout=30,
        )


def run_tool(script, args, destination, env):
    with destination.open("wb") as output:
        result = subprocess.run(
            [sys.executable, str(TOOLS / script), *map(str, args)],
            stdout=output, stderr=subprocess.PIPE, env=env,
        )
    if result.returncode:
        # Tool diagnostics may contain input data or database configuration.
        raise RuntimeError(f"{script} failed (exit {result.returncode})")


def publish(source, destination):
    with source.open("rb") as content, destination.open("xb") as output:
        shutil.copyfileobj(content, output)


def history_measurements(predictions):
    lookups = 0
    retrieved = {}
    matched = {}
    with predictions.open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            if row["method"] != "agent_rca_memory":
                continue
            lookups += row["external_calls"]
            for counts, field in (
                (retrieved, "history_retrieved_services"),
                (matched, "history_matched_services"),
            ):
                for service in row[field]:
                    counts[service] = counts.get(service, 0) + 1
    return {
        "lookup_count": lookups,
        "retrieved_cases_by_service": retrieved,
        "matched_cases_by_service": matched,
    }


def compare(cases, truth, output_dir, threshold, history_profile="irrelevant"):
    history = HISTORY_PROFILES[history_profile]
    if cases.resolve() == truth.resolve() or (
        cases.exists() and truth.exists() and cases.samefile(truth)
    ):
        raise ValueError("--cases and --truth must be separate files")
    output_dir.mkdir(parents=True, exist_ok=True)
    predictions = output_dir / "predictions.jsonl"
    scores = output_dir / "scores.json"
    if predictions.exists() or scores.exists():
        raise ValueError("output directory already contains comparison artifacts")

    # Ignore inherited database credentials and DSNs, including libpq service settings.
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("PG") and key.upper() != "FAULT_LAB_HISTORY_DSN"
    }
    env["PYTHONPATH"] = str(TOOLS.parent / "src")
    threshold_args = ["--latency-threshold-ms", str(threshold)]
    with tempfile.TemporaryDirectory(dir=output_dir) as stage:
        staged = Path(stage)
        with frozen_history(history_profile) as dsn:
            run_tool("analyze_fault_lab.py", [
                cases, *threshold_args, "--history-cluster", CLUSTER,
                "--history-namespace", NAMESPACE, "--history-cutoff", CUTOFF,
            ], staged / predictions.name, {**env, "FAULT_LAB_HISTORY_DSN": dsn})
        publish(staged / predictions.name, predictions)

        method_args = [arg for method in METHODS for arg in ("--method", method)]
        run_tool("score_fault_lab.py", [
            "--truth", truth, "--answers", staged / predictions.name, "--cases", cases,
            *threshold_args, *method_args,
        ], staged / scores.name, env)
        report = json.loads((staged / scores.name).read_text(encoding="utf-8"))
        report["comparison"] = {
            "conditions": {
                "methods": METHODS,
                "latency_threshold_ms": threshold,
                "memory_eligibility": "at least two supported candidates sharing an original rank",
            },
            "history": {
                "profile": history_profile,
                "source": "fixed synthetic examples independent of the evaluation inputs",
                "record_count": len(history),
                "services": sorted({record[0] for record in history}),
                "cutoff": CUTOFF,
                "image": IMAGE,
                "retrieval": "approved same-scope lexical Incident Memory lookup",
                **history_measurements(staged / predictions.name),
            },
            "denominators": {
                "top1_exact_and_top3": "answered faulty cases",
                "faulty_prediction_coverage": "all faulty cases",
                "normal_false_positive_rate": "answered normal cases",
                "false_confirmation_rate": "cases with at least one confirmation",
                "measurements": "answered cases per method",
            },
            "measurements": {
                "elapsed_ms": "per-case inference including any lookup, excluding setup and file I/O",
                "external_calls": "logical Incident Memory searches, excluding readiness and validation",
                "cost_usd": "model/API cost only; no models are called",
            },
            "limitations": [
                "Offline comparison of supplied request observations with a synthetic historical corpus.",
                "The baseline is a request symptom count and has no SLI time series or topology.",
                "Memory changes tie order only. Corpus scope and service names can yield zero matches.",
                "No confirmation, embedding retrieval, or production impact is evaluated.",
            ],
        }
        (staged / scores.name).write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8",
        )
        publish(staged / scores.name, scores)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Requires local Docker and psycopg. Writes predictions.jsonl and scores.json.",
    )
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--latency-threshold-ms", type=float, default=150.0)
    parser.add_argument("--history-profile", choices=HISTORY_PROFILES, default="irrelevant")
    args = parser.parse_args(argv)
    if not math.isfinite(args.latency_threshold_ms) or args.latency_threshold_ms < 0:
        parser.error("--latency-threshold-ms must be finite and nonnegative")
    try:
        compare(args.cases, args.truth, args.output_dir, args.latency_threshold_ms, args.history_profile)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
