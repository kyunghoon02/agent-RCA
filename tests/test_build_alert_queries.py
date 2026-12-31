import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

from tools.alert_investigate import main as investigate
from tools.build_alert_queries import main, make_query


def span(service, parent="", *, error=False, self_ms=1):
    return {
        "service": service, "span_id": service, "parent_span_id": parent,
        "error": error, "self_ms": self_ms, "duration_ms": self_ms,
    }


def request(*spans, route="/orders", outcome="ok"):
    return {"route": route, "outcome": outcome, "spans": spans, "duration_ms": 50}


class BuildAlertQueriesTests(unittest.TestCase):
    def setUp(self):
        self.alert = "/orders errors=1/5 p95=50ms"
        self.ok = request(span("edge"), span("inventory", "edge"))
        self.failed = request(
            span("inventory", "edge", error=True), span("edge", error=True), outcome="error",
        )
        self.logs = {"logs": [
            {"service": "inventory", "route": "/orders", "http_status": 503, "request_id": "secret-id"},
            {"service": "inventory", "route": "/preview", "http_status": 500},
        ]}

    def test_local_error_and_successful_comparison(self):
        preview = request(span("other", error=True), route="/preview", outcome="error")
        text, service = make_query(
            {"requests": [self.failed, self.ok, preview, self.ok, self.ok, self.ok]}, self.alert, self.logs,
        )
        self.assertEqual(service, "inventory")
        self.assertIn("HTTP 503", text)
        self.assertIn("4/5 sampled /orders requests succeeded", text)
        self.assertIn("failed children accompanied errors in edge (1)", text)
        for excluded in ("secret-id", "/preview", "HTTP 500"):
            self.assertNotIn(excluded, text)

    def test_local_latency_despite_successful_requests(self):
        slow = request({**span("edge"), "duration_ms": 100}, span("inventory", "edge", self_ms=90))
        text, service = make_query({"requests": [slow, self.ok, self.ok, self.ok]}, self.alert, {})
        self.assertEqual(service, "inventory")
        self.assertIn("90.0 ms versus 1.0 ms", text)
        self.assertIn("healthy on 3 successful requests", text)

    def test_tied_and_missing_signals_have_no_selected_service(self):
        tied = request(
            *self.failed["spans"], span("payments", "edge", error=True), outcome="error",
        )
        text, service = make_query({"requests": [tied, self.ok]}, self.alert, {})
        self.assertIsNone(service)
        self.assertIn("2 services with equal evidence", text)
        text, service = make_query({"requests": [self.ok]}, self.alert, {})
        self.assertIsNone(service)
        self.assertIn("No local span errors", text)

    def test_cli_and_opt_in_guidance_use_same_public_query(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = root / "public"
            public.mkdir()
            case_id = "opaque"
            for name, row in {
                "cases": {"requests": [self.ok, self.failed], "cause": "private-cause"},
                "alerts": {"alert": self.alert},
                "observations": self.logs,
            }.items():
                (public / f"{name}.jsonl").write_text(
                    json.dumps({"case_id": case_id, **row}) + "\n", encoding="utf-8",
                )
            self.assertEqual(main(["--root", directory]), 0)
            query = json.loads((root / "alert_queries.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(set(query), {"id", "text", "project", "service"})
            self.assertEqual((query["id"], query["project"], query["service"]), (case_id, "shop", "inventory"))
            self.assertNotIn("private-cause", query["text"])
            module = ModuleType("incident_platform.common_guidance")

            def suggest(text):
                self.assertEqual(text, query["text"])
                return ("Inspect trace timings.",)

            module.suggest = suggest
            args = ["--root", directory, "--tool", "logs", "--case", case_id, "--guidance"]
            with (
                patch.dict(sys.modules, {module.__name__: module}),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(investigate([*args, "--mode", "rca"]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["guidance"], ["Inspect trace timings."])
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                investigate([*args, "--mode", "monitoring"])


if __name__ == "__main__":
    unittest.main()
