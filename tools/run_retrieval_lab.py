"""Benchmark retrieval on synthetic JSONL with an existing pgvector database."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import random
import re
import statistics
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from incident_platform.embeddings import embedding_provider_from_environment

METHODS = ("lexical", "vector", "hybrid", "conditional")
BATCH = 16
DEPTH = 60
RRF_K = 60
TOKEN = re.compile(r"[^\W_]+(?:[-_.:/][^\W_]+)*")


def records(path):
    with path.open(encoding="utf-8") as stream:
        return [(row["id"], row["text"]) for row in map(json.loads, stream)]


def tokens(text):
    return TOKEN.findall(text.casefold())


def ts_literal(token):
    return "'" + token + "'"  # TOKEN excludes tsquery quoting characters.


def vector_literal(vector):
    return "[" + ",".join(map(str, vector)) + "]"


class Meter:
    def __init__(self, provider):
        self.provider = provider
        self.counts = Counter()

    def embed(self, texts):
        self.counts["requests"] += 1
        self.counts["inputs"] += len(texts)
        return self.provider.embed(texts)


class Index:
    def __init__(self, connection, documents, meter):
        self.db = connection
        self.frequency = Counter()
        self.document_tokens = {}
        self.db.execute(
            """CREATE TEMP TABLE retrieval_lab (
                id text PRIMARY KEY, words tsvector NOT NULL, embedding vector NOT NULL
            )"""
        )
        with self.db.cursor() as cursor:
            for offset in range(0, len(documents), BATCH):
                batch = documents[offset:offset + BATCH]
                vectors = meter.embed([body for _, body in batch])
                rows = []
                for (doc_id, body), vector in zip(batch, vectors, strict=True):
                    terms = set(tokens(body))
                    self.document_tokens[doc_id] = terms
                    self.frequency.update(terms)
                    lexemes = " ".join(map(ts_literal, sorted(terms)))
                    rows.append((doc_id, lexemes, vector_literal(vector)))
                cursor.executemany(
                    "INSERT INTO pg_temp.retrieval_lab VALUES (%s, %s::tsvector, %s::vector)",
                    rows,
                )

    def lexical(self, terms):
        if not terms:
            return []
        return self.db.execute(
            """WITH q AS (SELECT %s::tsquery AS value)
            SELECT id, ts_rank(words, q.value) AS score
            FROM pg_temp.retrieval_lab, q WHERE words @@ q.value
            ORDER BY score DESC, id COLLATE "C" LIMIT %s""",
            (" | ".join(map(ts_literal, sorted(terms))), DEPTH),
        ).fetchall()

    def vector(self, embedding):
        rows = self.db.execute(
            """SELECT id FROM pg_temp.retrieval_lab
            ORDER BY embedding <=> %s::vector, id COLLATE "C" LIMIT %s""",
            (vector_literal(embedding), DEPTH),
        ).fetchall()
        return [doc_id for (doc_id,) in rows]

    def confident(self, terms, ranked):
        if not ranked:
            return False
        top_id, score = ranked[0]
        runner_up = ranked[1][1] if len(ranked) > 1 else 0
        # Frozen gate: unique identifier in the winner and at least a 1.5x lead.
        return score > 0 and score >= 1.5 * runner_up and any(
            len(term) >= 4
            and any(char.isalpha() for char in term)
            and any(char.isdigit() or char in "-_.:/" for char in term)
            and self.frequency[term] == 1
            for term in terms & self.document_tokens[top_id]
        )


def fuse(lexical, vector):
    scores = Counter()
    for ranking in (lexical, vector):
        for rank, doc_id in enumerate(ranking, 1):
            scores[doc_id] += 1 / (RRF_K + rank)
    return sorted(scores, key=lambda doc_id: (-scores[doc_id], doc_id))


def retrieve(index, meter, method, body):
    if method != "vector":
        terms = set(tokens(body))
        ranked = index.lexical(terms)
        lexical = [doc_id for doc_id, _ in ranked]
        if method == "lexical" or (method == "conditional" and index.confident(terms, ranked)):
            return lexical[:3], False

    (embedding,) = meter.embed([body])
    vector = index.vector(embedding)
    if method == "vector":
        return vector[:3], True
    return fuse(lexical, vector)[:3], True


def benchmark(index, meter, queries, output):
    elapsed = {method: [] for method in METHODS}
    settings = random.Random(42)
    for query_id, body in queries:
        order = list(METHODS)
        settings.shuffle(order)
        for method in order:
            started = perf_counter()
            ids, embedded = retrieve(index, meter, method, body)
            ms = (perf_counter() - started) * 1000
            elapsed[method].append(ms)
            output.write(json.dumps(dict(id=query_id, method=method, ids=ids, ms=ms,
                                         embedded=embedded), ensure_ascii=False) + "\n")
            output.flush()
    return {
        method: dict(rows=len(times), total_ms=sum(times), median_ms=statistics.median(times))
        for method, times in elapsed.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-openai", action="store_true")
    args = parser.parse_args()
    provider_name = os.environ.get("KNOWLEDGE_EMBEDDING_PROVIDER", "").strip()
    if provider_name == "openai" and not args.allow_openai:
        parser.error("--allow-openai is required for the OpenAI embedding provider")
    dsn = os.environ.get("PGVECTOR_TEST_DSN")
    if not dsn:
        parser.error("PGVECTOR_TEST_DSN must point to a database with pgvector installed")

    inputs = [args.data / name for name in ("docs.jsonl", "queries.jsonl")]
    if args.output.resolve() in [path.resolve() for path in inputs]:
        parser.error("--output must differ from both input files")
    documents, queries = map(records, inputs)
    if not documents or not queries:
        parser.error("both input files must contain at least one row")

    import psycopg

    # Disable SDK retries so each measured OpenAI call is one request.
    timeout = 300.0 if provider_name == "openai" else None
    provider = embedding_provider_from_environment(os.environ, query_timeout_seconds=timeout)
    with psycopg.connect(dsn) as connection:
        started = perf_counter()
        index_meter = Meter(provider)
        index = Index(connection, documents, index_meter)
        index_ms = (perf_counter() - started) * 1000

        warmup_meter = Meter(provider)
        for method in METHODS:
            retrieve(index, warmup_meter, method, documents[0][1])

        query_meter = Meter(provider)
        with args.output.open("w", encoding="utf-8") as output:
            timing = benchmark(index, query_meter, queries, output)

    print(json.dumps(dict(
        model=provider.model_name, index_ms=index_ms,
        embedding_calls=dict(index=index_meter.counts, warmup=warmup_meter.counts,
                             queries=query_meter.counts),
        methods=timing,
    )))


if __name__ == "__main__":
    main()
