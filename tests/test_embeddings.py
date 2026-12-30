"""The local embedding provider against a stub server, and provider selection."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import incident_platform.embeddings as embeddings
from incident_platform.embeddings import (
    OfflineHashEmbeddingProvider,
    OllamaEmbeddingProvider,
    embedding_provider_from_environment,
)
from incident_platform.errors import ContractViolation, KnowledgeRepositoryError


def vectors(count, dimensions=1024):
    return [[1.0] + [0.0] * (dimensions - 1) for _ in range(count)]


class StubServer:
    """One Ollama endpoint whose answer each test sets."""

    def __init__(self, case):
        self.requests = []
        self.answer = lambda body: (200, {"embeddings": vectors(len(body["input"]))}, {})
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler contract
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append((self.path, body))
                status, payload, headers = stub.answer(body)
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # The client gave up, as the timeout test wants.

            def log_message(self, *_):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        case.addCleanup(server.server_close)
        case.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"


class OllamaProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = StubServer(self)

    def provider(self, **options):
        return OllamaEmbeddingProvider(base_url=self.server.url, **options)

    def test_the_request_is_local_and_never_truncates(self):
        # A proxy in the environment must not see the text.
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}):
            result = self.provider().embed(["one", "two"])
        self.assertEqual([len(vector) for vector in result], [1024, 1024])
        ((path, body),) = self.server.requests
        self.assertEqual(path, "/api/embed")
        self.assertEqual(body["model"], "qwen3-embedding:0.6b")
        self.assertEqual(body["input"], ["one", "two"])
        self.assertIs(body["truncate"], False)

    def test_a_large_sync_is_split_and_keeps_its_order(self):
        def answer(body):
            rows = vectors(len(body["input"]))
            for row, text in zip(rows, body["input"]):
                row[1] = float(text)
            return 200, {"embeddings": rows}, {}

        self.server.answer = answer
        result = self.provider().embed([str(number) for number in range(1, 41)])
        self.assertEqual([vector[1] for vector in result], list(range(1, 41)))
        self.assertEqual([len(body["input"]) for _, body in self.server.requests], [16, 16, 8])

    def test_only_a_plain_url_of_this_machine_is_accepted(self):
        for url in ("http://localhost:11434/", "http://[::1]:11434", "http://host.docker.internal:11434"):
            OllamaEmbeddingProvider(base_url=url)
        for url in (
            "https://ollama.com",
            "http://ollama.com:11434",
            "http://192.168.0.5:11434",
            "http://127.0.0.1.example.com:11434",
            "http://127.0.0.1@example.com:11434",
            "http://user:pw@127.0.0.1:11434",
            "http://127.0.0.1:11434/proxy",
            "http://127.0.0.1:11434?x=1",
            "http://127.0.0.1:port",
            "file:///etc/passwd",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "OLLAMA_BASE_URL"):
                OllamaEmbeddingProvider(base_url=url)

    def test_cloud_and_unknown_models_are_refused(self):
        for model in ("qwen3-embedding:4b-cloud", "gpt-oss:120b-cloud", "nomic-embed-text"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "local"):
                OllamaEmbeddingProvider(model=model)

    def test_unusable_answers_fail(self):
        other = StubServer(self)
        good = vectors(1)
        for name, answer in {
            "redirect": (307, {}, {"Location": other.url + "/api/embed"}),
            "too long": (400, {"error": "input exceeds the context length"}, {}),
            "missing model": (404, {"error": "model not found"}, {}),
            "cloud": (200, {"embeddings": good, "remote_host": "https://ollama.com"}, {}),
            "dimensions": (200, {"embeddings": vectors(1, 2560)}, {}),
            "incomplete": (200, {"embeddings": []}, {}),
            "not a number": (200, {"embeddings": [["x"] * 1024]}, {}),
            "not finite": (200, {"embeddings": [[float("nan")] * 1024]}, {}),
            "zero": (200, {"embeddings": [[0.0] * 1024]}, {}),
            "not an object": (200, [], {}),
        }.items():
            self.server.answer = lambda body, answer=answer: answer
            with self.subTest(answer=name), self.assertRaises(KnowledgeRepositoryError) as caught:
                self.provider().embed(["secret words"])
            self.assertNotIn("secret words", str(caught.exception))
        self.assertEqual(other.requests, [])
        with self.assertRaises(ContractViolation):
            self.provider().embed([" "])

    def test_an_absent_server_fails_without_trying_another_provider(self):
        provider = OllamaEmbeddingProvider(base_url="http://127.0.0.1:9", timeout_seconds=2)
        with patch.object(
            embeddings, "OpenAIEmbeddingProvider", side_effect=AssertionError
        ), self.assertRaises(KnowledgeRepositoryError):
            provider.embed(["text"])

    def test_a_timeout_loads_the_model_once_without_sending_text(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def answer(body):
            release.wait(10)
            return 200, {"embeddings": vectors(len(body["input"]))}, {}

        self.server.answer = answer
        provider = self.provider(timeout_seconds=0.2, load_after_timeout=True)
        for _ in range(2):
            started = time.monotonic()
            with self.assertRaisesRegex(KnowledgeRepositoryError, "timed out"):
                provider.embed(["query"])
            self.assertLess(time.monotonic() - started, 2)
        deadline = time.monotonic() + 5
        while len(self.server.requests) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        inputs = [body["input"] for _, body in self.server.requests]
        self.assertEqual(sorted(inputs), [[], ["query"], ["query"]])
        release.set()


class ProviderSelectionTests(unittest.TestCase):
    def select(self, **environment):
        return embedding_provider_from_environment(environment)

    def test_the_default_is_the_small_local_model(self):
        # A key alone, or an old model setting, never selects the external service.
        with patch.object(embeddings, "OpenAIEmbeddingProvider", side_effect=AssertionError):
            provider = self.select(OPENAI_API_KEY="present")
            self.assertIsInstance(provider, OllamaEmbeddingProvider)
            self.assertEqual(
                (provider.model_name, provider.dimensions),
                ("ollama/qwen3-embedding:0.6b", 1024),
            )
            with self.assertRaisesRegex(ValueError, "local embedding model"):
                self.select(
                    OPENAI_API_KEY="present",
                    KNOWLEDGE_EMBEDDING_MODEL="text-embedding-3-small",
                )
        larger = self.select(KNOWLEDGE_EMBEDDING_MODEL="qwen3-embedding:4b")
        self.assertEqual(larger.dimensions, 2560)

    def test_other_providers_are_only_chosen_by_name(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}):
            provider = self.select(KNOWLEDGE_EMBEDDING_PROVIDER="openai")
        self.assertEqual(
            (provider.model_name, provider.dimensions), ("text-embedding-3-small", 1536)
        )
        self.assertIsInstance(
            self.select(KNOWLEDGE_EMBEDDING_PROVIDER="offline-hash"),
            OfflineHashEmbeddingProvider,
        )
        for environment in (
            {"KNOWLEDGE_EMBEDDING_PROVIDER": "azure"},
            {
                "KNOWLEDGE_EMBEDDING_PROVIDER": "openai",
                "KNOWLEDGE_EMBEDDING_MODEL": "qwen3-embedding:0.6b",
            },
        ):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                self.select(**environment)


if __name__ == "__main__":
    unittest.main()
