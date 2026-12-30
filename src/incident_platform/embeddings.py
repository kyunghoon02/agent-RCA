"""Embedding providers. The default one runs on this machine.

A provider is chosen by name and never replaced by another one: when the local
model is down, retrieval falls back to words, not to an external service.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlsplit

from .errors import ContractViolation, KnowledgeRepositoryError


DEFAULT_PROVIDER = "ollama"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
# Only these models run, so an Ollama cloud model name is refused as well.
OLLAMA_MODELS: Mapping[str, int] = {
    "qwen3-embedding:0.6b": 1_024,
    "qwen3-embedding:4b": 2_560,
}
DEFAULT_OLLAMA_MODEL = "qwen3-embedding:0.6b"
DEFAULT_OPENAI_MODEL = "text-embedding-3-small"
OPENAI_DIMENSIONS = 1_536
SUPPORTED_DIMENSIONS = frozenset({OPENAI_DIMENSIONS, *OLLAMA_MODELS.values()})
# This machine, also as seen from a container on it.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "host.docker.internal"})
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_LOAD_TIMEOUT_SECONDS = 120.0
_LOCAL_BATCH_SIZE = 16


class EmbeddingProvider(Protocol):
    """Provider-neutral embedding boundary used by sync and query paths."""

    model_name: str
    dimensions: int

    def embed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        ...


def validate_vector(vector: Sequence[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise KnowledgeRepositoryError(
            f"embedding dimension mismatch: expected {dimensions}, got {len(vector)}"
        )
    if any(not math.isfinite(float(value)) for value in vector):
        raise KnowledgeRepositoryError("embedding contains a non-finite value")


def _require_texts(texts: Sequence[str]) -> Tuple[str, ...]:
    values = tuple(text for text in texts if isinstance(text, str) and text.strip())
    if not values or len(values) != len(texts):
        raise ContractViolation("embedding input must contain non-empty strings")
    return values


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


class OllamaEmbeddingProvider:
    """``POST /api/embed`` of an Ollama server on this machine only."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_OLLAMA_MODEL,
        base_url: str = DEFAULT_OLLAMA_URL,
        timeout_seconds: float = 300.0,
        load_after_timeout: bool = False,
    ) -> None:
        """``load_after_timeout`` suits short timeouts.

        Ollama drops a model that is still loading when the caller gives up, so a
        cold model would never become ready for such a caller.
        """

        if model not in OLLAMA_MODELS:
            raise ValueError(
                "local embedding model must be one of " + ", ".join(OLLAMA_MODELS)
            )
        if not 0 < timeout_seconds <= 600:
            raise ValueError("embedding timeout must be in (0, 600]")
        self._url = self._endpoint(base_url)
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._load_after_timeout = load_after_timeout
        self._loading = threading.Lock()
        # The prefix keeps these vectors apart from any other provider's.
        self.model_name = f"ollama/{model}"
        self.dimensions = OLLAMA_MODELS[model]
        # An empty mapping also ignores HTTP_PROXY from the environment.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _RefuseRedirects()
        )

    @staticmethod
    def _endpoint(base_url: str) -> str:
        try:
            parts = urlsplit(base_url)
            port = parts.port or 11434
        except ValueError as error:
            raise ValueError("OLLAMA_BASE_URL is not a valid URL") from error
        if (
            parts.scheme != "http"
            or parts.hostname not in _LOCAL_HOSTS
            or parts.username is not None
            or parts.password is not None
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "OLLAMA_BASE_URL must be http on this machine: 127.0.0.1, localhost "
                "or host.docker.internal"
            )
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return f"http://{host}:{port}/api/embed"

    def embed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        values = _require_texts(texts)
        # Small requests keep one slow CPU batch inside the timeout.
        return tuple(
            vector
            for offset in range(0, len(values), _LOCAL_BATCH_SIZE)
            for vector in self._embed_batch(values[offset : offset + _LOCAL_BATCH_SIZE])
        )

    def _embed_batch(self, values: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        try:
            answer = self._post(list(values), self._timeout_seconds)
        except TimeoutError as error:
            if self._load_after_timeout:
                self._load_in_background()
            raise KnowledgeRepositoryError("local embedding timed out") from error
        except (OSError, ValueError) as error:
            # A refused redirect and a too long input arrive here as HTTP errors.
            raise KnowledgeRepositoryError("local embedding request failed") from error
        if not isinstance(answer, dict) or answer.get("remote_host"):
            raise KnowledgeRepositoryError("local embedding answer is not local")
        rows = answer.get("embeddings")
        if not isinstance(rows, list) or len(rows) != len(values):
            raise KnowledgeRepositoryError("local embedding returned an incomplete batch")
        try:
            vectors = tuple(tuple(float(value) for value in row) for row in rows)
        except (TypeError, ValueError) as error:
            raise KnowledgeRepositoryError("local embedding is not numeric") from error
        for vector in vectors:
            validate_vector(vector, self.dimensions)
            if not any(vector):
                raise KnowledgeRepositoryError("local embedding is a zero vector")
        return vectors

    def _post(self, texts: Sequence[str], timeout_seconds: float) -> Any:
        request = urllib.request.Request(
            self._url,
            data=json.dumps(
                {
                    "model": self._model,
                    "input": texts,
                    # Refuse a text that does not fit instead of embedding a part.
                    "truncate": False,
                    "keep_alive": "30m",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout_seconds) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise error.reason from error
            raise
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError("local embedding answer is too large")
        return json.loads(body)

    def _load_in_background(self) -> None:
        """Ask once for the model itself; the request carries no text."""

        if not self._loading.acquire(blocking=False):
            return

        def load() -> None:
            try:
                self._post([], _LOAD_TIMEOUT_SECONDS)
            except Exception:
                # The next retrieval reports the outage where it matters.
                pass
            finally:
                self._loading.release()

        threading.Thread(target=load, name="embedding-model-load", daemon=True).start()


class OpenAIEmbeddingProvider:
    """Lazy OpenAI embeddings adapter; credentials remain environment-owned."""

    def __init__(
        self,
        *,
        client: Optional[Any] = None,
        model_name: str = DEFAULT_OPENAI_MODEL,
        dimensions: int = OPENAI_DIMENSIONS,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        """``timeout_seconds`` also disables retries, for callers on a budget."""

        if not model_name.strip():
            raise ValueError("embedding model name must be non-empty")
        if dimensions != OPENAI_DIMENSIONS:
            raise ValueError("OpenAI embeddings are fixed at 1536 dimensions")
        if client is None:
            try:
                from openai import OpenAI
            except ImportError as error:
                raise RuntimeError("openai package is required for live embeddings") from error
            client = (
                OpenAI()
                if timeout_seconds is None
                else OpenAI(timeout=timeout_seconds, max_retries=0)
            )
        self._client = client
        self.model_name = model_name
        self.dimensions = dimensions

    def embed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        normalized = _require_texts(texts)
        try:
            response = self._client.embeddings.create(
                model=self.model_name,
                input=list(normalized),
                dimensions=self.dimensions,
            )
        except Exception as error:
            raise KnowledgeRepositoryError("embedding provider request failed") from error
        rows = sorted(response.data, key=lambda item: item.index)
        if [row.index for row in rows] != list(range(len(normalized))):
            raise KnowledgeRepositoryError("embedding provider returned invalid indexes")
        vectors = tuple(tuple(float(value) for value in row.embedding) for row in rows)
        for vector in vectors:
            validate_vector(vector, self.dimensions)
        return vectors


class OfflineHashEmbeddingProvider:
    """Deterministic feature hashing without any model, for tests and trials.

    Texts that share words or parts of words come out close. It knows nothing
    about meaning, so it checks the pipeline and not the retrieval quality.
    """

    model_name = "offline-hash-v1"
    dimensions = 1_536

    def embed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        return tuple(self._vector(text) for text in _require_texts(texts))

    def _vector(self, text: str) -> Tuple[float, ...]:
        words = re.findall(r"\w+", text.casefold()) or [text.strip()]
        weights: Dict[int, float] = {}
        for word in words:
            parts = [word[index : index + 3] for index in range(len(word) - 2)]
            for feature, weight in [(word, 1.0), *((f"#{part}", 0.3) for part in parts)]:
                digest = hashlib.sha256(feature.encode("utf-8")).digest()
                slot = int.from_bytes(digest[:4], "big") % self.dimensions
                weights[slot] = weights.get(slot, 0.0) + weight
        norm = math.sqrt(sum(value * value for value in weights.values()))
        return tuple(
            weights.get(slot, 0.0) / norm for slot in range(self.dimensions)
        )


def embedding_provider_from_environment(
    environment: Mapping[str, str], *, query_timeout_seconds: Optional[float] = None
) -> EmbeddingProvider:
    """Build the configured provider; only a named ``openai`` sends text out."""

    name = environment.get("KNOWLEDGE_EMBEDDING_PROVIDER", "").strip() or DEFAULT_PROVIDER
    model = environment.get("KNOWLEDGE_EMBEDDING_MODEL", "").strip()
    builders: Dict[str, Callable[[], EmbeddingProvider]] = {
        "ollama": lambda: OllamaEmbeddingProvider(
            model=model or DEFAULT_OLLAMA_MODEL,
            base_url=environment.get("OLLAMA_BASE_URL", "").strip()
            or DEFAULT_OLLAMA_URL,
            timeout_seconds=query_timeout_seconds or 300.0,
            load_after_timeout=query_timeout_seconds is not None,
        ),
        "openai": lambda: OpenAIEmbeddingProvider(
            model_name=model or DEFAULT_OPENAI_MODEL,
            timeout_seconds=query_timeout_seconds,
        ),
        "offline-hash": OfflineHashEmbeddingProvider,
    }
    if name not in builders:
        raise ValueError(
            "KNOWLEDGE_EMBEDDING_PROVIDER must be ollama, openai or offline-hash"
        )
    if name == "openai" and model in OLLAMA_MODELS:
        raise ValueError("KNOWLEDGE_EMBEDDING_MODEL names a local model, not OpenAI's")
    return builders[name]()
