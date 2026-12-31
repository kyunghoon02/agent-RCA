import json
import subprocess
import sys
from collections import Counter
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "generate_retrieval_lab.py"


def test_cli_writes_deterministic_utf8_corpus(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for destination in (first, second):
        subprocess.run([sys.executable, str(SCRIPT), "--out", str(destination)], check=True)

    files = {"docs.jsonl", "queries.jsonl"}
    assert {path.name for path in first.iterdir()} == files
    for name in files:
        assert (first / name).read_bytes() == (second / name).read_bytes()

    docs = read_jsonl(first / "docs.jsonl")
    queries = read_jsonl(first / "queries.jsonl")
    assert all(set(doc) == {"id", "text", "cause"} for doc in docs)
    assert len({doc["id"] for doc in docs}) == len({doc["text"] for doc in docs}) == len(docs)
    assert len(docs) >= 1000
    assert len({doc["cause"] for doc in docs}) >= 20
    assert all(2 <= len(doc["cause"].split()) <= 5 for doc in docs)
    assert all(doc["cause"] not in doc["text"] for doc in docs)

    groups = {}
    for doc in docs:
        context = doc["text"].split(" 중 하류 호출 장애.", 1)[0]
        groups.setdefault(context, {}).setdefault(doc["cause"], set()).add(doc["id"])
    assert len(groups) >= 12
    assert all(len(mechanisms) >= 20 for mechanisms in groups.values())

    assert len({query["id"] for query in queries}) == len({query["text"] for query in queries}) == 80
    assert Counter(query["kind"] for query in queries) == dict.fromkeys(
        ("exact", "paraphrase", "mixed", "negative"), 20
    )
    for query in queries:
        assert set(query) == {"id", "text", "kind", "relevant", "cause"}
        context = query["text"].split(" 호출: ", 1)[0]
        assert context in groups
        if query["kind"] == "negative":
            assert query["cause"] is None
            assert query["relevant"] == []
        else:
            assert len(query["relevant"]) == len(set(query["relevant"])) >= 2
            assert set(query["relevant"]) == groups[context][query["cause"]]
            if query["kind"] == "paraphrase":
                assert query["cause"] not in query["text"]


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
