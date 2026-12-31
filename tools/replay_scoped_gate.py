"""Replay a service-scoped lexical gate against frozen retrieval results."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

if __package__:
    from .run_retrieval_lab import tokens
    from .score_retrieval_lab import load_corpus, load_runs, ratio
else:
    from run_retrieval_lab import tokens
    from score_retrieval_lab import load_corpus, load_runs, ratio


MAX_DOCUMENT_FREQUENCY = 5


def service_and_identifiers(text):
    service = text.split(maxsplit=1)[0]
    identifiers = {
        token for token in tokens(text)
        if any(char.isalpha() for char in token)
        and any(char.isdigit() or char in "-_.:/" for char in token)
    }
    return service, identifiers


class ScopedGate:
    def __init__(self, documents):
        self.documents = documents
        self.frequency = Counter(
            (service, identifier)
            for service, identifiers in documents.values()
            for identifier in identifiers
        )

    def route(self, text, lexical_ids):
        if not lexical_ids:
            return "empty_lexical"
        service, identifiers = service_and_identifiers(text)
        top_service, top_identifiers = self.documents[lexical_ids[0]]
        if service != top_service:
            return "different_service"
        if any(self.frequency[service, token] <= MAX_DOCUMENT_FREQUENCY
               for token in identifiers & top_identifiers):
            return "skip_vector"
        return "no_distinctive_overlap"


def summarize(replays):
    routes = Counter(route for _, route, _, _, _ in replays)
    positives = [row for row in replays if row[0]["cause"] is not None]
    negatives = [row for row in replays if row[0]["cause"] is None]
    summary = {
        "queries": len(replays),
        "positives": len(positives),
        "negatives": len(negatives),
        "routes": dict(sorted(routes.items())),
        "vector_skips": routes["skip_vector"],
        "hybrid_fallbacks": len(replays) - routes["skip_vector"],
        "query_embeddings_avoided_vs_hybrid": sum(
            route == "skip_vector" and embedded for _, route, _, _, embedded in replays
        ),
        "negative_gate_accepts": sum(route == "skip_vector" for _, route, _, _, _ in negatives),
        "negative_false_positives": sum(bool(selected) for _, _, selected, _, _ in negatives),
        "hybrid_negative_false_positives": sum(bool(hybrid) for _, _, _, hybrid, _ in negatives),
    }
    for depth in (1, 3):
        hits = [
            (not set(query["relevant"]).isdisjoint(selected[:depth]),
             not set(query["relevant"]).isdisjoint(hybrid[:depth]))
            for query, _, selected, hybrid, _ in positives
        ]
        selected_hits = sum(selected for selected, _ in hits)
        hybrid_hits = sum(hybrid for _, hybrid in hits)
        summary[f"hits@{depth}"] = selected_hits
        summary[f"hybrid_hits@{depth}"] = hybrid_hits
        summary[f"Hit@{depth}"] = ratio(selected_hits, len(positives))
        summary[f"hybrid_Hit@{depth}"] = ratio(hybrid_hits, len(positives))
        summary[f"losses_vs_hybrid@{depth}"] = sum(hybrid and not selected for selected, hybrid in hits)
    return summary


def run(data, runs_path, output):
    docs = load_corpus(data / "docs.jsonl")
    queries = load_corpus(data / "queries.jsonl", docs)
    runs = load_runs(runs_path, queries, docs)
    gate = ScopedGate({key: service_and_identifiers(doc["text"]) for key, doc in docs.items()})
    groups = defaultdict(list)
    replays = []
    for key, query in queries.items():
        lexical = runs[key, "lexical"]["ids"]
        hybrid = runs[key, "hybrid"]
        route = gate.route(query["text"], lexical)
        selected = lexical if route == "skip_vector" else hybrid["ids"]
        row = (query, route, selected, hybrid["ids"], hybrid["embedded"])
        replays.append(row)
        groups[query["kind"]].append(row)
    report = {
        "max_service_document_frequency": MAX_DOCUMENT_FREQUENCY,
        "negative_false_positive_definition": "Any returned document for a query with no relevant documents.",
        "overall": summarize(replays),
        "by_kind": {kind: summarize(rows) for kind, rows in sorted(groups.items())},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--runs", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        run(args.data, args.runs, args.output)
    except (ValueError, OSError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
