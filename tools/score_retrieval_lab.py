#!/usr/bin/env python3
"""Score a frozen retrieval experiment and generate reproducible blind bundles."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import random
from unittest.mock import patch


METHODS = ("lexical", "vector", "hybrid", "conditional")
SEED = 43127
PROMPT = "Select the supported cause from the choices, or null if unsupported. Return only the JSON cause value.\n"


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def read_rows(path):
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            source = f"{path}:{number}"
            try:
                row = json.loads(line)
            except ValueError as error:
                raise ValueError(f"{source}: {error}") from error
            require(isinstance(row, dict), source, "expected a JSON object")
            yield source, row


def require(condition, source, message):
    if not condition:
        raise ValueError(f"{source}: {message}")


def string(value):
    return isinstance(value, str) and bool(value.strip())


def id_list(value, allowed):
    return (
        isinstance(value, list)
        and all(string(item) and item in allowed for item in value)
        and len(set(value)) == len(value)
    )


def load_corpus(path, docs=None):
    rows = {}
    for source, row in read_rows(path):
        key = row.get("id")
        require(string(key) and key not in rows, source, "invalid or duplicate id")
        require(string(row.get("text")), source, "expected nonempty text")
        require("cause" in row and (row["cause"] is None or string(row["cause"])),
                source, "expected a cause label or null")
        if docs is not None:
            require(string(row.get("kind")), source, "expected nonempty kind")
            relevant = row.get("relevant")
            require(id_list(relevant, docs), source, "invalid relevant document ids")
            require(bool(relevant) == (row["cause"] is not None), source,
                    "only positive queries must have relevant documents")
        rows[key] = row
    require(rows, path, "no rows")
    return dict(sorted(rows.items()))


def load_runs(path, queries, docs):
    runs = {}
    for source, row in read_rows(path):
        query, method = row.get("id"), row.get("method")
        require(string(query) and query in queries and method in METHODS, source,
                "unknown query id or method")
        key = (query, method)
        require(key not in runs, source, "duplicate query/method")
        ids = row.get("ids")
        require(id_list(ids, docs) and len(ids) <= 3, source, "expected up to three unique document ids")
        ms = row.get("ms")
        require(type(ms) in (int, float) and 0 <= ms < math.inf, source,
                "expected finite nonnegative latency")
        require(type(row.get("embedded")) is bool, source, "expected boolean embedded")
        runs[key] = row
    missing = [(query, method) for query in queries for method in METHODS if (query, method) not in runs]
    require(not missing, path, f"missing query/method rows: {missing[:5]} ({len(missing)} total)")
    return runs


def offline_encoding():
    try:
        import tiktoken
        import tiktoken.load
    except ImportError:
        return None

    # tiktoken checks its local cache before calling read_file on a cache miss.
    try:
        with patch.object(tiktoken.load, "read_file", side_effect=OSError("offline tokenizer")):
            return tiktoken.get_encoding("o200k_base")
    except OSError:
        return None


def percentile(ordered, fraction):
    position = (len(ordered) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def blind_row(opaque_id, query, run, docs):
    return {"id": opaque_id, "text": query["text"], "docs": [docs[key]["text"] for key in run["ids"]]}


def build_bundles(groups, queries, runs, docs):
    rng = random.Random(SEED)
    sampled = [rng.sample(group, 6) for group in groups.values()]
    bundles = []
    for bundle in range(4):
        items = []
        for kind_index, group in enumerate(sampled):
            for index, query_id in enumerate(group):
                method = METHODS[(bundle + kind_index + index) % len(METHODS)]
                items.append((query_id, method))
        rng.shuffle(items)
        rows, key = [], {}
        for query_id, method in items:
            opaque_id = f"{rng.getrandbits(128):032x}"
            query = queries[query_id]
            rows.append(blind_row(opaque_id, query, runs[query_id, method], docs))
            key[opaque_id] = (method, query["cause"])
        bundles.append((rows, key))
    return bundles


def measure(query_ids, method, queries, runs, docs, choices, encoding, index_tokens):
    ranks, latencies = [], []
    negative_results = negatives = embedding_calls = query_tokens = prompt_tokens = 0
    for key in query_ids:
        query, run = queries[key], runs[key, method]
        latencies.append(run["ms"])
        embedding_calls += run["embedded"]
        if query["cause"] is None:
            negatives += 1
            negative_results += bool(run["ids"])
        else:
            ranks.append(next((rank for rank, doc in enumerate(run["ids"], 1)
                               if doc in query["relevant"]), 0))
        if encoding is not None:
            if run["embedded"]:
                query_tokens += len(encoding.encode_ordinary(query["text"]))
            payload = blind_row("", query, run, docs)
            del payload["id"]
            payload["choices"] = choices
            prompt_tokens += len(encoding.encode_ordinary(PROMPT + dump(payload)))
    latencies.sort()
    return {
        "queries": len(query_ids), "positives": len(ranks), "negatives": negatives,
        "Hit@1": ratio(ranks.count(1), len(ranks)),
        "Hit@3": ratio(sum(bool(rank) for rank in ranks), len(ranks)),
        "MRR@3": ratio(sum(1 / rank for rank in ranks if rank), len(ranks)),
        "p50_ms": percentile(latencies, 0.50), "p95_ms": percentile(latencies, 0.95),
        "negative_result_rate": ratio(negative_results, negatives),
        "query_embedding_calls": embedding_calls,
        "document_index_embedding_inputs": len(docs) if method != "lexical" else 0,
        "document_index_tokens": index_tokens if method != "lexical" else 0,
        "query_embedding_tokens": query_tokens if encoding is not None or not embedding_calls else None,
        "llm_prompt_tokens": prompt_tokens if encoding is not None else None,
    }


def score_predictions(directory, bundles, choices):
    counts = {method: Counter(positive_correct=0, positive_wrong=0, positive_abstain=0,
                              negative_false_positive=0, negatives=0) for method in METHODS}
    for number, (_, expected) in enumerate(bundles, 1):
        path = directory / f"pred{number}.jsonl"
        seen = set()
        for source, row in read_rows(path):
            key = row.get("id")
            require(string(key) and key in expected and key not in seen, source,
                    "unknown or duplicate blind id")
            require("cause" in row and row["cause"] in choices, source, "unknown cause")
            seen.add(key)
            method, cause = expected[key]
            prediction = row["cause"]
            if cause is None:
                counts[method]["negatives"] += 1
                counts[method]["negative_false_positive"] += prediction is not None
            elif prediction is None:
                counts[method]["positive_abstain"] += 1
            elif prediction == cause:
                counts[method]["positive_correct"] += 1
            else:
                counts[method]["positive_wrong"] += 1
        require(seen == expected.keys(), path, f"missing {len(expected) - len(seen)} prediction(s)")
    return {method: dict(count) for method, count in counts.items()}


def run(data, runs_path, out, predictions=None):
    docs = load_corpus(data / "docs.jsonl")
    queries = load_corpus(data / "queries.jsonl", docs)
    require(len(queries) == 80, data, "expected 80 queries")
    groups = {kind: [] for kind in sorted({query["kind"] for query in queries.values()})}
    for key, query in queries.items():
        groups[query["kind"]].append(key)
    require(len(groups) == 4 and all(len(group) >= 6 for group in groups.values()),
            data, "expected four kinds with at least six queries each")
    runs = load_runs(runs_path, queries, docs)
    labels = {row["cause"] for row in (*docs.values(), *queries.values())}
    choices = [*sorted(labels - {None}), None]
    bundles = build_bundles(groups, queries, runs, docs)
    encoding = offline_encoding()
    index_tokens = None
    if encoding is not None:
        index_tokens = sum(len(encoding.encode_ordinary(doc["text"])) for doc in docs.values())
    summary = {
        "tokenizer": "o200k_base" if encoding is not None else None,
        "prompt_prefix": PROMPT,
        "document_index_scope": "One shared full-corpus estimate per embedding method, repeated across kind rows.",
        "blind_seed": SEED,
        "methods": {},
    }
    for method in METHODS:
        overall = measure(list(queries), method, queries, runs, docs, choices, encoding, index_tokens)
        overall["by_kind"] = {
            kind: measure(keys, method, queries, runs, docs, choices, encoding, index_tokens)
            for kind, keys in groups.items()
        }
        summary["methods"][method] = overall
    if predictions is not None:
        summary["predictions"] = score_predictions(predictions, bundles, choices)

    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_bytes((dump(summary) + "\n").encode("utf-8"))
    (out / "choices.json").write_bytes((dump(choices) + "\n").encode("utf-8"))
    for number, (rows, _) in enumerate(bundles, 1):
        (out / f"blind{number}.jsonl").write_bytes("".join(dump(row) + "\n" for row in rows).encode("utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--runs", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--predictions", type=Path)
    args = parser.parse_args(argv)
    try:
        run(args.data, args.runs, args.out, args.predictions)
    except (ValueError, OSError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
