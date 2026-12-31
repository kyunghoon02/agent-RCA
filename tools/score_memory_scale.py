#!/usr/bin/env python3
"""Score memory retrieval with ``python tools/score_memory_scale.py --root DIR``.

Each input is UTF-8 JSON Lines. History rows have id, text, project, service,
and boolean verified. File order defines the nested corpus prefixes. Query rows
have id, text, project, and service. Optional alert_queries.jsonl uses the same
format, also accepts case_id in place of id and null service, and identifies
queries excluded from scoring. Private labels contain id,
relevant (history IDs), split (dev or test), and kind. Results contain id, size,
method, candidates (up to 10), raw (the first three candidates), and gated
(up to three candidates in rank order). Rankings contain distinct history IDs
from verified documents in the query's scope. Alerts with null service have
empty rankings. Pass --keyword-only to score a complete keyword-only run.

The JSON summary contains cells by split, size, and method. Hit rates divide by
positive queries and precision divides by all returned documents. Rejection rate
divides rejected negatives by negatives, and false rejection rate divides empty
positive rankings by positives. Zero denominators produce null. A query is
positive in a cell when any labeled relevant ID occurs in that history prefix.
"""

import argparse
from collections import Counter
from itertools import product
import json
from pathlib import Path


SIZES = (0, 100, 1000, 5000)
METHODS = ("keyword", "vector", "hybrid")
SPLITS = ("dev", "test")
CANDIDATE_LIMIT = 10
RESULT_LIMIT = 3


def require(condition, source, message):
    if not condition:
        raise ValueError(f"{source}: {message}")


def unique_object(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate JSON key")
    return row


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def rows(path):
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            source = f"{path}:{number}"
            try:
                row = json.loads(line, object_pairs_hook=unique_object,
                                 parse_constant=invalid_constant)
            except ValueError as error:
                raise ValueError(f"{source}: {error}") from error
            require(isinstance(row, dict), source, "expected a JSON object")
            yield source, row


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def read_index(path, fields, *, history=False, alerts=False):
    index = {}
    for source, row in rows(path):
        key = row["case_id"] if alerts and "case_id" in row else row.get("id")
        require(nonempty(key) and all(
            nonempty(row.get(field))
            or (alerts and field == "service" and field in row and row[field] is None)
            for field in fields
        ),
                source, "expected nonempty string fields: id, " + ", ".join(fields))
        require(key not in index, source, f"duplicate id {key!r}")
        if history:
            require(type(row.get("verified")) is bool, source, "verified must be boolean")
        index[key] = row
    return index


def validate_ids(ids, allowed, source, field):
    require(isinstance(ids, list) and all(nonempty(item) and item in allowed for item in ids),
            source, f"{field} must be a list of allowed document IDs")
    require(len(ids) == len(set(ids)), source, f"duplicate document ID in {field}")


def read_results(path, queries, alerts, history, prefixes, methods=METHODS):
    results = {}
    for source, row in rows(path):
        key, size, method = row.get("id"), row.get("size"), row.get("method")
        require(nonempty(key) and (key in queries or key in alerts), source, "unknown query ID")
        require(type(size) is int and size in SIZES and method in methods,
                source, "invalid size or method")
        run = key, size, method
        require(run not in results, source, f"duplicate result {run!r}")
        candidates, raw, gated = row.get("candidates"), row.get("raw"), row.get("gated")
        validate_ids(candidates, prefixes[size], source, "candidates")
        validate_ids(raw, prefixes[size], source, "raw")
        validate_ids(gated, prefixes[size], source, "gated")
        require(len(candidates) <= CANDIDATE_LIMIT, source, "candidates must contain at most 10 IDs")
        require(raw == candidates[:RESULT_LIMIT], source, "raw must match the first three candidates")
        require(len(gated) <= RESULT_LIMIT, source, "gated must contain at most 3 IDs")
        kept = set(gated)
        require(gated == [doc for doc in candidates if doc in kept],
                source, "gated must be an order-preserving subset of candidates")
        query = queries[key] if key in queries else alerts[key]
        require(query["service"] is not None or not candidates,
                source, "alert without a service must have empty rankings")
        for doc in candidates:
            item = history[doc]
            require(item["verified"] and item["project"] == query["project"]
                    and item["service"] == query["service"],
                    source, f"candidate document {doc!r} is unverified or out of scope")
        results[run] = row

    missing = [run for run in product(queries, SIZES, methods) if run not in results]
    require(not missing, path, f"missing {len(missing)} results: {missing[:5]}")
    return results


def ratio(count, total):
    return count / total if total else None


def score_rankings(cases, stage):
    counts = Counter()
    for relevant, row in cases:
        ranked = row[stage]
        counts["returned"] += len(ranked)
        counts["relevant_returned"] += sum(doc in relevant for doc in ranked)
        if relevant:
            counts["positive"] += 1
            counts["hit1"] += any(doc in relevant for doc in ranked[:1])
            counts["hit3"] += any(doc in relevant for doc in ranked[:3])
            counts["false_rejects"] += not ranked
        else:
            counts["negative"] += 1
            counts["rejected_negatives"] += not ranked
    return {
        "positives": counts["positive"],
        "negatives": counts["negative"],
        "hit@1": ratio(counts["hit1"], counts["positive"]),
        "hit@3": ratio(counts["hit3"], counts["positive"]),
        "precision": ratio(counts["relevant_returned"], counts["returned"]),
        "returned": counts["returned"],
        "rejected_negatives": counts["rejected_negatives"],
        "rejection_rate": ratio(counts["rejected_negatives"], counts["negative"]),
        "false_rejects": counts["false_rejects"],
        "false_rejection_rate": ratio(counts["false_rejects"], counts["positive"]),
    }


def score(root, *, keyword_only=False):
    fields = ("text", "project", "service")
    history_path = root / "history.jsonl"
    history = read_index(history_path, fields, history=True)
    require(len(history) == SIZES[-1], history_path, f"expected {SIZES[-1]} rows")
    ordered_ids = list(history)
    prefixes = {size: set(ordered_ids[:size]) for size in SIZES}
    queries_path = root / "queries.jsonl"
    queries = read_index(queries_path, fields)
    alerts_path = root / "alert_queries.jsonl"
    alerts = read_index(alerts_path, fields, alerts=True) if alerts_path.exists() else {}
    queries = {key: row for key, row in queries.items() if key not in alerts}
    require(queries, queries_path, "expected at least one scoring query")

    labels_path = root / "private" / "labels.jsonl"
    labels = read_index(labels_path, ("split", "kind"))
    require(queries.keys() <= labels.keys() <= queries.keys() | alerts.keys(),
            labels_path, "labels must cover all scoring queries and use known IDs")
    for key, label in labels.items():
        source = f"{labels_path} ({key})"
        require(label["split"] in SPLITS, source, "invalid split")
        validate_ids(label.get("relevant"), history, source, "relevant")

    methods = ("keyword",) if keyword_only else METHODS
    results = read_results(root / "results.jsonl", queries, alerts, history, prefixes, methods)
    cells = []
    for split, size, method in product(SPLITS, SIZES, methods):
        cases = [(prefixes[size].intersection(labels[key]["relevant"]), results[key, size, method])
                 for key in queries if labels[key]["split"] == split]
        cells.append({"split": split, "size": size, "method": method,
                      "raw": score_rankings(cases, "raw"),
                      "gated": score_rankings(cases, "gated")})
    return {"cells": cells}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--keyword-only", action="store_true")
    args = parser.parse_args()
    try:
        summary = score(args.root, keyword_only=args.keyword_only)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
