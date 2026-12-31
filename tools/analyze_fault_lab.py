#!/usr/bin/env python3
"""Rank services from blind request observations and emit predictions as JSONL."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from sys import float_info
from time import perf_counter

from incident_platform.errors import ContractViolation, KnowledgeRepositoryError
from incident_platform.evidence import parse_time
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.knowledge import PastIncidentScope
from incident_platform.request_differential import compare_requests, rerank_services


def nonnegative(value):
    return type(value) in (int, float) and 0 <= value <= float_info.max


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def read_cases(path):
    cases = {}
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
                case_id = case["case_id"]
                requests = case["requests"]
                if not nonblank(case_id) or case_id in cases:
                    raise ValueError("blank or duplicate case_id")
                if not isinstance(requests, list):
                    raise ValueError("requests must be an array")
                for request in requests:
                    if (
                        request["outcome"] not in ("ok", "error")
                        or not nonblank(request["route"])
                        or not nonnegative(request["duration_ms"])
                        or not isinstance(request["spans"], list)
                    ):
                        raise ValueError("invalid request")
                    for span in request["spans"]:
                        duration = span["duration_ms"]
                        if (
                            not nonblank(span["service"])
                            or not nonnegative(duration)
                            or type(span["error"]) is not bool
                            or ("self_ms" in span and (
                                not nonnegative(span["self_ms"]) or span["self_ms"] > duration
                            ))
                        ):
                            raise ValueError("invalid span")
                cases[case_id] = requests
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"line {line_number}: {error}") from error
    return cases


def baseline_counts(requests, threshold):
    """Count affected requests in which each service shows the matching symptom."""
    counts = Counter()
    for request in requests:
        if request["outcome"] == "error":
            counts.update({span["service"] for span in request["spans"] if span["error"]})
        elif request["duration_ms"] >= threshold:
            counts.update({
                span["service"] for span in request["spans"]
                if span["duration_ms"] >= threshold
            })
    return counts


def grouped_services(rows, priority):
    ordered = sorted(rows, key=lambda row: (priority(row), row["service"]))
    return [[row["service"] for row in group] for _, group in groupby(ordered, priority)]


def differential_rows(requests, threshold):
    counts = baseline_counts(requests, threshold)
    services = sorted({span["service"] for request in requests for span in request["spans"]})
    baseline_groups = grouped_services(
        [{"service": service} for service in services], lambda row: -counts[row["service"]],
    )
    priors = [
        {"service": service, "rank": rank}
        for rank, group in enumerate(baseline_groups, 1)
        for service in group
    ]
    differential = compare_requests(requests, services=services, latency_threshold_ms=threshold)
    return [
        row for row in rerank_services(priors, differential)
        if (
            row["ranking"]["status"] != "counterevidence"
            and all(cohort["status"] != "mixed" for cohort in differential[row["service"]].values())
            and (row["ranking"]["status"] == "supported" or counts[row["service"]])
        )
    ]


class ReviewedMemory:
    """Read a dedicated, immutable historical database using the production search."""

    def __init__(self, dsn, cluster, namespace, cutoff, evaluation_ids):
        self.dsn = dsn
        self.cluster = cluster
        self.namespace = namespace
        self.cutoff = cutoff
        self.evaluation_ids = list(evaluation_ids)
        self.repository = PostgreSQLIncidentMemoryRepository(self.connect)

    def connect(self):
        import psycopg

        try:
            connection = psycopg.connect(self.dsn, connect_timeout=5)
        except psycopg.Error:
            raise KnowledgeRepositoryError("cannot connect to historical corpus") from None
        try:
            connection.read_only = True
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM incident_memories WHERE incident_id = ANY(%s) LIMIT 1",
                    (self.evaluation_ids,),
                )
                if cursor.fetchone():
                    raise ValueError("historical corpus overlaps the evaluation IDs")
        except psycopg.Error:
            connection.close()
            raise KnowledgeRepositoryError("cannot check historical corpus isolation") from None
        except BaseException:
            connection.close()
            raise
        return connection

    def rank(self, rows):
        supported = [row for row in rows if row["ranking"]["status"] == "supported"]
        counts = Counter(row["rank"] for row in supported)
        tied = [row for row in supported if counts[row["rank"]] >= 2]
        if not tied:
            return grouped_services(rows, lambda row: row["rank"]), 0, [], []

        symptoms = {
            row["service"]: {
                signal["reason"].removesuffix("_request_difference")
                for signal in row["ranking"]["adjustments"]
                if signal["reason"].endswith("_request_difference")
            }
            for row in tied
        }
        query_terms = sorted(set().union(*symptoms.values()))
        scope = PastIncidentScope(
            "", self.cluster, self.namespace, tuple(sorted(symptoms)),
            self.cutoff, self.cutoff,
        )
        try:
            documents = self.repository.find_documents(
                scope, query_terms=query_terms, include_ids=(), limit=10,
            )
        except KnowledgeRepositoryError as error:
            if isinstance(error.__cause__, ValueError):
                raise error.__cause__ from None
            raise
        historical = set()
        retrieved = set()
        for document in documents:
            service = document.metadata["past_incident"]["service"]
            retrieved.add(service)
            words = set(re.findall(r"\b\w+\b", document.content.casefold()))
            if words & symptoms.get(service, set()):
                historical.add(service)
        matched_ranks = {row["rank"] for row in tied if row["service"] in historical}
        # Split only the supported candidates in each affected rank. Other
        # candidates stay in their original rank group.
        demoted = {
            row["service"] for row in tied
            if row["rank"] in matched_ranks and row["service"] not in historical
        }
        ranked = grouped_services(rows, lambda row: (row["rank"], row["service"] in demoted))
        return ranked, 1, sorted(retrieved), sorted(historical)


def predict(case_id, requests, threshold, memory=None):
    start = perf_counter()
    counts = baseline_counts(requests, threshold)
    baseline = grouped_services(
        [{"service": service} for service in counts], lambda row: -counts[row["service"]],
    )
    yield prediction(case_id, "sli_baseline", baseline, start, 0)

    start = perf_counter()
    rows = differential_rows(requests, threshold)
    yield prediction(case_id, "agent_rca", grouped_services(rows, lambda row: row["rank"]), start, 0)

    if memory is not None:
        start = perf_counter()
        ranked, lookups, retrieved, matched = memory.rank(differential_rows(requests, threshold))
        yield {
            **prediction(case_id, "agent_rca_memory", ranked, start, lookups),
            "history_retrieved_services": retrieved,
            "history_matched_services": matched,
        }


def prediction(case_id, method, ranked, start, lookups):
    return {
        "case_id": case_id, "method": method, "ranked_services": ranked,
        "confirmed_services": [], "elapsed_ms": (perf_counter() - start) * 1000,
        "cost_usd": 0, "external_calls": lookups,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Baseline counts error requests with a service error and slow OK requests "
            "with a service span at/above the same cutoff. Production SLI path ranking "
            "requires time series and topology absent from this input. Agent-RCA reranks "
            "the baseline with same-route error and self-time cohorts (five per arm, "
            "80% metric coverage). Negative and mixed signals withhold the service. "
            "Normal cases produce empty ranks. Associations never confirm a cause. "
            "Memory only breaks ties among supported services using up to 10 approved "
            "same-scope lexical results. Supply a separate frozen pre-evaluation corpus "
            "with no evaluation examples, including renamed copies, and record each "
            "past incident with its actual service name in the service field. Set "
            "FAULT_LAB_HISTORY_DSN to its DSN and supply all three history options. "
            "Elapsed time includes inference and lookup, excluding input/output. "
            "External calls count logical database searches. No models are called "
            "and the reported cost is model/API cost only."
        ),
    )
    parser.add_argument("cases", type=Path, help="blind cases JSONL file")
    parser.add_argument("--latency-threshold-ms", type=float, default=250.0)
    parser.add_argument("--history-cluster")
    parser.add_argument("--history-namespace")
    parser.add_argument("--history-cutoff", help="UTC timestamp of the pre-evaluation freeze")
    args = parser.parse_args(argv)
    if not nonnegative(args.latency_threshold_ms):
        parser.error("--latency-threshold-ms must be finite and nonnegative")
    history = (args.history_cluster, args.history_namespace, args.history_cutoff)
    memory = None
    try:
        cases = read_cases(args.cases)
        if any(value is not None for value in history):
            dsn = os.environ.get("FAULT_LAB_HISTORY_DSN")
            if not dsn or not all(map(nonblank, history)):
                parser.error("history requires all three history options and FAULT_LAB_HISTORY_DSN")
            cutoff = parse_time(args.history_cutoff, "history cutoff")
            if cutoff >= datetime.now(timezone.utc):
                parser.error("--history-cutoff must be in the past")
            memory = ReviewedMemory(dsn, args.history_cluster, args.history_namespace, cutoff, cases)
            memory.connect().close()
        for case_id, requests in cases.items():
            for row in predict(case_id, requests, args.latency_threshold_ms, memory):
                print(json.dumps(row))
    except (ContractViolation, ImportError, KnowledgeRepositoryError, OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
