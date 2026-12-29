from __future__ import annotations

import io
import json
import socket
import threading
import time
import unittest
from email.message import Message
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from urllib.error import HTTPError, URLError

from incident_platform.errors import PermanentProviderError, RetryableProviderError
from incident_platform.providers.http import (
    BoundedJSONTransport,
    ProviderNotFound,
    ProviderPageExpired,
)


class FakeResponse:
    def __init__(self, body: bytes, content_length=None) -> None:
        self._body = body
        self.headers = Message()
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, limit: int) -> bytes:
        return self._body[:limit]


class FakeOpener:
    def __init__(self, result) -> None:
        self.result = result
        self.calls = []

    def open(self, request, timeout: float):
        self.calls.append((request, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class BoundedJSONTransportTests(unittest.TestCase):
    def test_valid_object_is_returned(self) -> None:
        payload = json.dumps({"status": "success"}).encode()
        opener = FakeOpener(FakeResponse(payload, len(payload)))
        result = BoundedJSONTransport(
            max_response_bytes=100, opener=opener
        ).get_json("https://provider.example/api", timeout_seconds=1)
        self.assertEqual(result, {"status": "success"})
        self.assertEqual(opener.calls[0][0].get_method(), "GET")

    def test_declared_or_actual_oversize_response_is_rejected(self) -> None:
        transport = BoundedJSONTransport(
            max_response_bytes=10,
            opener=FakeOpener(FakeResponse(b"{}", 11)),
        )
        with self.assertRaisesRegex(PermanentProviderError, "byte limit"):
            transport.get_json("https://provider.example/api", timeout_seconds=1)

        transport = BoundedJSONTransport(
            max_response_bytes=10,
            opener=FakeOpener(FakeResponse(b"{" + (b"x" * 20))),
        )
        with self.assertRaisesRegex(PermanentProviderError, "byte limit"):
            transport.get_json("https://provider.example/api", timeout_seconds=1)

    def test_malformed_json_is_permanent(self) -> None:
        with self.assertRaisesRegex(PermanentProviderError, "malformed JSON"):
            BoundedJSONTransport(
                opener=FakeOpener(FakeResponse(b"not-json"))
            ).get_json("https://provider.example/api", timeout_seconds=1)

    def test_http_statuses_are_classified_without_response_body(self) -> None:
        cases = (
            (404, ProviderNotFound),
            (410, ProviderPageExpired),
            (302, PermanentProviderError),
            (403, PermanentProviderError),
            (429, RetryableProviderError),
            (503, RetryableProviderError),
        )
        for status, expected in cases:
            with self.subTest(status=status):
                opener = FakeOpener(
                    HTTPError(
                        "https://provider.example/api",
                        status,
                        "provider detail must not escape",
                        Message(),
                        io.BytesIO(b"sensitive provider response"),
                    )
                )
                with self.assertRaises(expected) as raised:
                    BoundedJSONTransport(opener=opener).get_json(
                        "https://provider.example/api", timeout_seconds=1
                    )
                self.assertNotIn("sensitive", str(raised.exception))

    def test_broken_responses_are_retryable_and_never_quoted(self) -> None:
        for error in (
            BadStatusLine("user@example.com"),
            RemoteDisconnected("user@example.com"),
            IncompleteRead(b"user@example.com"),
            ConnectionResetError("user@example.com"),
        ):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(RetryableProviderError) as raised:
                    BoundedJSONTransport(opener=FakeOpener(error)).get_json(
                        "https://provider.example/api", timeout_seconds=1
                    )
                self.assertEqual(str(raised.exception), "provider HTTP request failed")

    def test_network_error_is_retryable(self) -> None:
        with self.assertRaisesRegex(RetryableProviderError, "request failed"):
            BoundedJSONTransport(
                opener=FakeOpener(URLError("internal endpoint detail"))
            ).get_json("https://provider.example/api", timeout_seconds=1)


class RequestDeadlineTests(unittest.TestCase):
    """``timeout_seconds`` limits the whole request, not each read of it."""

    def serve(self, *parts, pause):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        stopped = threading.Event()
        self.addCleanup(stopped.set)

        def answer():
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                try:
                    for part in parts:
                        connection.sendall(part)
                        if stopped.wait(pause):
                            return
                except OSError:
                    pass  # The client gave up, as it should.

        threading.Thread(target=answer, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}/api"

    def test_a_response_that_only_drips_ends_at_the_deadline(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n"
        chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for name, parts in (
            ("status line", [b"H"] * 100),
            ("headers", [b"HTTP/1.1 200 OK\r\n", *[b"X: y\r\n"] * 90]),
            ("body", [head, *[b" "] * 100]),
            ("chunks", [chunked, *[b"1\r\n \r\n"] * 100]),
            ("unframed body", [b"HTTP/1.1 200 OK\r\n\r\n", *[b" "] * 100]),
        ):
            with self.subTest(part=name):
                url = self.serve(*parts, pause=0.05)
                started = time.monotonic()
                with self.assertRaisesRegex(RetryableProviderError, "request failed"):
                    BoundedJSONTransport().get_json(url, timeout_seconds=0.4)
                self.assertLess(time.monotonic() - started, 1.5)

    def test_a_slow_response_within_the_deadline_is_read(self):
        body = b'{"status": "success"}'
        chunks = [b"%x\r\n%s\r\n" % (len(part), part) for part in (body[:7], body[7:])]
        for parts in (
            [b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body), body[:5], body[5:]],
            [b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", *chunks, b"0\r\n\r\n"],
            [b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n", body],
        ):
            url = self.serve(*parts, pause=0.05)
            self.assertEqual(
                BoundedJSONTransport().get_json(url, timeout_seconds=5),
                {"status": "success"},
            )


if __name__ == "__main__":
    unittest.main()
