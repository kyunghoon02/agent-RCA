"""Measure scoped retrieval and relevance gating on public memory-scale inputs."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from math import fsum, hypot
import os
from pathlib import Path
import sqlite3
import statistics
import sys
from time import perf_counter

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.run_retrieval_lab import DEPTH, fuse, tokens, ts_literal, vector_literal

MODEL = "text-embedding-3-small"
BATCH = 96
SIZES = (0, 100, 1000, 5000)
METHODS = ("keyword", "vector", "hybrid")
CANDIDATE_LIMIT = 10
RESULT_LIMIT = 3


def read_rows(path, *, history=False, alerts=False):
    rows = []
    seen = set()
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            source = json.loads(line)
            row = {key: source[key] for key in ("text", "project", "service")}
            row["id"] = source["case_id" if alerts and "case_id" in source else "id"]
            if any(
                not isinstance(value, str) or not value.strip()
                for key, value in row.items()
                if not (alerts and not history and key == "service" and value is None)
            ):
                raise ValueError(f"{path.name}:{number}: expected nonempty string fields")
            if row["id"] in seen:
                raise ValueError(f"{path.name}:{number}: duplicate ID")
            seen.add(row["id"])
            if history:
                row["verified"] = source["verified"] is True
            rows.append(row)
    return rows


def scope(row):
    return row["project"], row["service"]


def openai_client():
    from openai import OpenAI

    return OpenAI(max_retries=0, timeout=300.0)


def embeddings(cache, texts, make_client=openai_client):
    """Return cached vectors and the provider usage for this invocation."""
    cache.execute(
        """CREATE TABLE IF NOT EXISTS embeddings (
            model TEXT, digest TEXT, vector TEXT, PRIMARY KEY (model, digest)
        )"""
    )
    keys = {body: hashlib.sha256(body.encode("utf-8")).hexdigest() for body in texts}
    vectors = {}
    missing = []
    for body, digest in keys.items():
        row = cache.execute(
            "SELECT vector FROM embeddings WHERE model = ? AND digest = ?", (MODEL, digest)
        ).fetchone()
        if row is None:
            missing.append(body)
        else:
            vectors[body] = json.loads(row[0])

    usage = Counter(requests=0, inputs=0, prompt_tokens=0, total_tokens=0)
    if not missing:
        return vectors, dict(usage)

    with make_client() as client:
        for offset in range(0, len(missing), BATCH):
            batch = missing[offset:offset + BATCH]
            response = client.embeddings.create(model=MODEL, input=batch)
            batch_vectors = sorted(response.data, key=lambda entry: entry.index)
            if [entry.index for entry in batch_vectors] != list(range(len(batch))):
                raise ValueError("OpenAI returned invalid embedding indices")
            usage.update(requests=1, inputs=len(batch), prompt_tokens=response.usage.prompt_tokens,
                         total_tokens=response.usage.total_tokens)
            with cache:
                for body, entry in zip(batch, batch_vectors, strict=True):
                    vectors[body] = entry.embedding
                    cache.execute(
                        "INSERT OR IGNORE INTO embeddings VALUES (?, ?, ?)",
                        (MODEL, keys[body], json.dumps(entry.embedding)),
                    )
    return vectors, dict(usage)


class Index:
    def __init__(self, db, documents, vectors):
        self.db = db
        self.has_vectors = vectors is not None
        vector_column = ", embedding vector(1536)" if self.has_vectors else ""
        db.execute(
            """CREATE TEMP TABLE memory_scale (
                ordinal integer NOT NULL, id text PRIMARY KEY, project text NOT NULL,
                service text NOT NULL, verified boolean NOT NULL, words tsvector NOT NULL
            """ + vector_column + ")"
        )
        rows = []
        for ordinal, doc in documents:
            lexemes = " ".join(map(ts_literal, sorted(set(tokens(doc["text"])))))
            row = (ordinal, doc["id"], *scope(doc), doc["verified"], lexemes)
            if self.has_vectors:
                row += (vector_literal(vectors[doc["text"]]),)
            rows.append(row)
        placeholders = "%s, %s, %s, %s, %s, %s::tsvector"
        if self.has_vectors:
            placeholders += ", %s::vector"
        with db.cursor() as cursor:
            cursor.executemany(f"INSERT INTO pg_temp.memory_scale VALUES ({placeholders})", rows)

    def keyword(self, size, query):
        terms = set(tokens(query["text"]))
        if not terms:
            return []
        rows = self.db.execute(
            """WITH q AS (SELECT %s::tsquery AS value)
            SELECT id FROM pg_temp.memory_scale, q
            WHERE ordinal < %s AND project = %s AND service = %s AND verified IS TRUE
                AND words @@ q.value
            ORDER BY ts_rank(words, q.value) DESC, id COLLATE "C" LIMIT %s""",
            (" | ".join(map(ts_literal, sorted(terms))), size, *scope(query), DEPTH),
        ).fetchall()
        return [doc_id for (doc_id,) in rows]

    def vector(self, size, query, embedding):
        rows = self.db.execute(
            """SELECT id FROM pg_temp.memory_scale
            WHERE ordinal < %s AND project = %s AND service = %s AND verified IS TRUE
            ORDER BY embedding <=> %s::vector, id COLLATE "C" LIMIT %s""",
            (size, *scope(query), vector_literal(embedding), DEPTH),
        ).fetchall()
        return [doc_id for (doc_id,) in rows]


def rank(index, size, query, method, vectors):
    if method == "keyword":
        return index.keyword(size, query)
    vector = index.vector(size, query, vectors[query["text"]])
    if method == "vector":
        return vector
    return fuse(index.keyword(size, query), vector)


def gate(query, ranking, documents, assess, *, vectors=None):
    accepted = []
    query_vector = vectors.get(query["text"]) if vectors is not None else None
    query_norm = hypot(*query_vector) if query_vector else 0.0
    for doc_id in ranking[:CANDIDATE_LIMIT]:
        doc = documents[doc_id]
        evidence = {}
        if query_norm:
            doc_vector = vectors.get(doc["text"])
            doc_norm = hypot(*doc_vector) if doc_vector else 0.0
            if doc_norm:
                dot = fsum(a * b for a, b in zip(query_vector, doc_vector, strict=True))
                evidence["semantic_cosine"] = max(-1.0, min(1.0, dot / (query_norm * doc_norm)))
        judgment = assess(query["text"], doc["text"], service=doc["service"],
                          verified=doc["verified"], **evidence)
        if judgment.decision == "accept":
            accepted.append(doc_id)
            if len(accepted) == RESULT_LIMIT:
                break
    return accepted


def write_row(stream, row):
    stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def benchmark(index, documents, queries, alerts, methods, vectors, assess, results, retrieval):
    by_id = {doc["id"]: doc for _, doc in documents}
    earliest = {}
    for ordinal, doc in documents:
        if doc["verified"]:
            earliest.setdefault(scope(doc), ordinal)

    timings = {}
    for size in SIZES:
        samples = {method: [] for method in methods}
        for is_alert, group in ((False, queries), (True, alerts)):
            for query in group:
                has_candidates = query["service"] is not None and earliest.get(scope(query), size) < size
                for method in methods:
                    started = perf_counter()
                    candidates = (
                        rank(index, size, query, method, vectors)[:CANDIDATE_LIMIT]
                        if has_candidates else []
                    )
                    gated = gate(query, candidates, by_id, assess,
                                 vectors=vectors if method != "keyword" else None)
                    samples[method].append((perf_counter() - started) * 1000)
                    write_row(results, dict(id=query["id"], size=size, method=method,
                                            candidates=candidates, raw=candidates[:RESULT_LIMIT],
                                            gated=gated))
                    if is_alert and size == SIZES[-1]:
                        hits = [{"id": doc_id, "text": by_id[doc_id]["text"]} for doc_id in gated]
                        write_row(retrieval, dict(case_id=query["id"], method=method, hits=hits))
        timings[size] = {
            method: dict(rows=len(times), total_ms=sum(times),
                         median_ms=statistics.median(times) if times else None)
            for method, times in samples.items()
        }
    return timings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--allow-openai", action="store_true")
    parser.add_argument("--keyword-only", action="store_true")
    args = parser.parse_args()
    if not args.keyword_only and not args.allow_openai:
        parser.error("--allow-openai is required unless --keyword-only is set")
    dsn = os.environ.get("PGVECTOR_TEST_DSN")
    if not dsn:
        parser.error("PGVECTOR_TEST_DSN must point to PostgreSQL (with pgvector for vector modes)")

    history = read_rows(args.root / "history.jsonl", history=True)
    if len(history) != SIZES[-1]:
        parser.error(f"history.jsonl must contain {SIZES[-1]} rows")
    queries = read_rows(args.root / "queries.jsonl")
    alert_path = args.root / "alert_queries.jsonl"
    alerts = read_rows(alert_path, alerts=True) if alert_path.exists() else []
    alert_ids = {row["id"] for row in alerts}
    queries = [row for row in queries if row["id"] not in alert_ids]
    query_scopes = {scope(row) for row in queries + alerts if row["service"] is not None}
    documents = [
        (ordinal, row) for ordinal, row in enumerate(history)
        if row["verified"] and scope(row) in query_scopes
    ]

    import psycopg
    from incident_platform.relevance import assess

    methods = ("keyword",) if args.keyword_only else METHODS
    vectors = None
    usage = dict(requests=0, inputs=0, prompt_tokens=0, total_tokens=0)
    embedding_ms = 0.0
    with psycopg.connect(dsn) as db:
        if not args.keyword_only:
            db.execute("SELECT NULL::vector")
            document_scopes = {scope(row) for _, row in documents}
            texts = [row["text"] for _, row in documents]
            texts.extend(row["text"] for row in queries + alerts if scope(row) in document_scopes)
            started = perf_counter()
            with closing(sqlite3.connect(args.root / "embedding_cache.sqlite3")) as cache:
                vectors, usage = embeddings(cache, texts)
            embedding_ms = (perf_counter() - started) * 1000

        started = perf_counter()
        index = Index(db, documents, vectors)
        index_ms = (perf_counter() - started) * 1000
        with (
            (args.root / "results.jsonl").open("w", encoding="utf-8") as results,
            (args.root / "retrieval.jsonl").open("w", encoding="utf-8") as retrieval,
        ):
            timings = benchmark(index, documents, queries, alerts, methods, vectors, assess,
                                results, retrieval)

    summary = dict(model=None if args.keyword_only else MODEL, index_ms=index_ms,
                   embedding_ms=embedding_ms, api_usage=usage, sizes=timings)
    write_row(sys.stdout, summary)


if __name__ == "__main__":
    main()
