"""Bounded JSON-over-HTTP transport shared by read-only providers."""

from __future__ import annotations

import io
import json
import socket
import ssl
import time
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from typing import Any, Dict, Mapping, Optional
from urllib.error import HTTPError
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)

from ..errors import PermanentProviderError, RetryableProviderError


# Error codes that Prometheus and Loki document. They end up in Reports, so any other
# content of the field is replaced rather than repeated.
_QUERY_ERROR_TYPES = frozenset(
    {"bad_data", "canceled", "execution", "internal", "not_found", "timeout", "unavailable"}
)


def query_error_type(payload: Mapping[str, Any]) -> str:
    """Name why a query failed, without passing on text from the response."""

    value = payload.get("errorType")
    return value if isinstance(value, str) and value in _QUERY_ERROR_TYPES else "unknown"


class ProviderNotFound(PermanentProviderError):
    """A scoped provider resource does not exist."""


class ProviderPageExpired(RetryableProviderError):
    """A paginated provider snapshot expired and must restart."""


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class _DeadlineReader(io.RawIOBase):
    """Give every read of a response only the time that the whole request has left.

    A plain socket timeout starts again with each read, so a server that keeps
    sending single bytes could hold the connection for as long as it likes.
    """

    def __init__(self, sock: socket.socket, raw: io.RawIOBase, deadline: float) -> None:
        self._sock = sock
        self._raw = raw
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> Optional[int]:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the request deadline has passed")
        self._sock.settimeout(remaining)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _DeadlineResponse(HTTPResponse):
    def __init__(self, sock: Any, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_DeadlineReader(sock, self.fp.detach(), deadline))


def _until_deadline(connection: type[HTTPConnection], host: str, **options: Any) -> Any:
    """Open a connection whose ``timeout`` limits the request as a whole."""

    opened = connection(host, **options)
    opened.response_class = partial(
        _DeadlineResponse, deadline=time.monotonic() + options["timeout"]
    )
    return opened


class _HTTPHandler(HTTPHandler):
    def http_open(self, request):
        return self.do_open(partial(_until_deadline, HTTPConnection), request)


class _HTTPSHandler(HTTPSHandler):
    def __init__(self, context: Optional[ssl.SSLContext]) -> None:
        super().__init__(context=context)
        self._tls = context

    def https_open(self, request):
        return self.do_open(
            partial(_until_deadline, HTTPSConnection), request, context=self._tls
        )


@dataclass(frozen=True)
class BoundedJSONTransport:
    """GET JSON with response limits and stable provider error classes."""

    max_response_bytes: int = 2 * 1024 * 1024
    ssl_context: Optional[ssl.SSLContext] = None
    opener: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")

    def get_json(
        self,
        url: str,
        *,
        timeout_seconds: float,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        if timeout_seconds <= 0:
            raise RetryableProviderError("provider request deadline was exhausted")
        request_headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "incident-platform/1.0",
        }
        request_headers.update(dict(headers or {}))
        request = Request(url, headers=request_headers, method="GET")
        opener = self.opener
        if opener is None:
            opener = build_opener(
                _RejectRedirects(), _HTTPHandler(), _HTTPSHandler(self.ssl_context)
            )
        try:
            with opener.open(
                request,
                timeout=timeout_seconds,
            ) as response:
                declared_length = response.headers.get("Content-Length")
                if declared_length is not None:
                    try:
                        length = int(declared_length)
                    except ValueError as error:
                        raise PermanentProviderError(
                            "provider returned an invalid Content-Length"
                        ) from error
                    if length > self.max_response_bytes:
                        raise PermanentProviderError(
                            "provider response exceeds configured byte limit"
                        )
                body = response.read(self.max_response_bytes + 1)
                if len(body) > self.max_response_bytes:
                    raise PermanentProviderError(
                        "provider response exceeds configured byte limit"
                    )
        except HTTPError as error:
            if error.code == 404:
                raise ProviderNotFound("scoped provider resource was not found") from error
            if error.code == 410:
                raise ProviderPageExpired("provider pagination snapshot expired") from error
            if error.code == 429 or error.code >= 500:
                raise RetryableProviderError(
                    f"provider HTTP request failed with status {error.code}"
                ) from error
            raise PermanentProviderError(
                f"provider HTTP request failed with status {error.code}"
            ) from error
        except (OSError, HTTPException) as error:
            # Covers timeouts, broken connections and malformed responses. The original
            # text may quote the response, so it is not passed on.
            raise RetryableProviderError("provider HTTP request failed") from error

        try:
            decoded = json.loads(body)
        except (ValueError, RecursionError) as error:
            raise PermanentProviderError(
                "provider returned malformed JSON"
            ) from error
        if not isinstance(decoded, Mapping):
            raise PermanentProviderError("provider JSON response must be an object")
        return dict(decoded)
