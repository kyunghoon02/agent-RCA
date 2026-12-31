"""Retrieve historical incidents using only a case's public alert and observations."""

import argparse
from collections import Counter
from itertools import zip_longest
import json
import os
from pathlib import Path
from time import perf_counter

if __package__:
    from . import run_retrieval_lab as lab
else:
    import run_retrieval_lab as lab

from incident_platform.embeddings import OpenAIEmbeddingProvider


def read_jsonl(path):
    with path.open(encoding="utf-8") as stream:
        yield from map(json.loads, stream)


def query_text(alert, observations):
    groups = [observations.get(key, [])[:4] for key in ("logs", "metrics", "changes")]
    rows = [row for group in zip_longest(*groups) for row in group if row is not None]
    services = dict.fromkeys(row["service"][:80] for row in rows if row.get("service"))
    details = [
        json.dumps(row, sort_keys=True, ensure_ascii=False)[:120] for row in rows
    ]
    return "\n".join([alert.strip()[:400], " ".join(services)[:320], *details]).strip()


class CachedEmbeddings:
    """Cache exact inputs and meter the SDK request using its reported usage."""

    def __init__(self):
        from openai import OpenAI

        self.client = OpenAI(timeout=300.0, max_retries=0)
        self.embeddings = self
        self.provider = OpenAIEmbeddingProvider(client=self)
        self.cache = {}
        self.counts = Counter(requests=0, inputs=0, prompt_tokens=0,
                              total_tokens=0, api_ms=0.0, cache_hits=0)

    def create(self, **kwargs):
        started = perf_counter()
        response = self.client.embeddings.create(**kwargs)
        self.counts["api_ms"] += (perf_counter() - started) * 1000
        self.counts["requests"] += 1
        self.counts["inputs"] += len(kwargs["input"])
        self.counts["prompt_tokens"] += response.usage.prompt_tokens
        self.counts["total_tokens"] += response.usage.total_tokens
        return response

    def embed(self, texts):
        missing = list(dict.fromkeys(text for text in texts if text not in self.cache))
        self.counts["cache_hits"] += len(texts) - len(missing)
        if missing:
            vectors = self.provider.embed(missing)
            self.cache.update(zip(missing, vectors, strict=True))
        return tuple(self.cache[text] for text in texts)


class KeywordIndex(lab.Index):
    """Use the lab's lexical search with a PostgreSQL table containing only words."""

    def __init__(self, connection, documents):
        self.db = connection
        connection.execute(
            "CREATE TEMP TABLE retrieval_lab (id text PRIMARY KEY, words tsvector NOT NULL)"
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO pg_temp.retrieval_lab (id, words) VALUES (%s, %s::tsvector)",
                [
                    (doc_id, " ".join(map(lab.ts_literal, sorted(set(lab.tokens(body))))))
                    for doc_id, body in documents
                ],
            )


def retrieve(root, connection, meter):
    documents = dict(lab.records(root / "history.jsonl"))
    observations = {
        row["case_id"]: row for row in read_jsonl(root / "public" / "observations.jsonl")
    }
    queries = [
        (row["case_id"], query_text(row["alert"], observations[row["case_id"]]))
        for row in read_jsonl(root / "public" / "alerts.jsonl")
    ]
    if any(not query for _, query in queries):
        raise ValueError("each case must yield a non-empty query")

    started = perf_counter()
    records = list(documents.items())
    index = KeywordIndex(connection, records) if meter is None else lab.Index(
        connection, records, meter
    )
    measurements = {
        "model": meter.provider.model_name if meter is not None else None,
        "index_ms": (perf_counter() - started) * 1000,
        "index_embedding": dict(meter.counts) if meter is not None else {},
        "searches": [],
    }
    if meter is not None:
        for key in meter.counts:
            meter.counts[key] = 0

    methods = [("keyword", "lexical")]
    if meter is not None:
        methods.extend([("vector", "vector"), ("hybrid", "hybrid")])
    results = []
    for case_id, query in queries:
        if meter is not None:
            meter.embed([query])
        for method, lab_method in methods:
            started = perf_counter()
            ids, _ = lab.retrieve(index, meter, lab_method, query)
            elapsed = (perf_counter() - started) * 1000
            results.append({
                "case_id": case_id,
                "method": method,
                "hits": [{"id": doc_id, "text": documents[doc_id]} for doc_id in ids],
            })
            measurements["searches"].append({
                "case_id": case_id, "method": method, "search_ms": elapsed,
            })
    measurements["query_embedding"] = dict(meter.counts) if meter is not None else {}
    return results, measurements


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--keyword-only", action="store_true", help="skip the embedding API")
    mode.add_argument("--allow-openai", action="store_true", help="enable all three methods")
    args = parser.parse_args(argv)
    dsn = os.environ.get("PGVECTOR_TEST_DSN")
    if not dsn:
        parser.error("PGVECTOR_TEST_DSN must point to a PostgreSQL database with pgvector for vector search")

    import psycopg

    meter = CachedEmbeddings() if args.allow_openai else None
    with psycopg.connect(dsn) as connection:
        results, measurements = retrieve(args.root, connection, meter)
    with (args.root / "retrieval.jsonl").open("w", encoding="utf-8") as output:
        for row in results:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    (args.root / "retrieval_measurements.json").write_text(
        json.dumps(measurements, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
