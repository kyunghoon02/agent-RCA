import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.fault_lab_mcp import call_tool, load_observations, project_request


ROOT = Path(__file__).resolve().parents[1]


def span(service="backend", **fields):
    return {"service": service, "duration_ms": 5, "error": False, **fields}


def request(*spans, **fields):
    return {"outcome": "ok", "route": "/api", "spans": list(spans), **fields}


class FaultLabMcpProjectionTests(unittest.TestCase):
    def test_topology_uses_only_request_local_aliases(self):
        raw = request(
            span(span_id="secret-child", parent_span_id="secret-root", start_ms=2,
                 cache_hit=False, internal_note="secret span"),
            span("frontend", span_id="secret-root", parent_span_id="", start_ms=0,
                 cache_hit=True),
            cache_hit=False, private_label="secret request",
        )
        projected = project_request(raw, "fixture")
        self.assertEqual(projected, request(
            span(span_id="span-1", parent_span_id="span-2", start_ms=2, cache_hit=False),
            span("frontend", span_id="span-2", parent_span_id="", start_ms=0, cache_hit=True),
            cache_hit=False,
        ))
        other = project_request(request(
            span(span_id="secret-child", parent_span_id="secret-root"),
            cache_hit=True,
        ), "fixture")
        self.assertEqual(other, request(span(span_id="span-1"),
                                        cache_hit=True, topology_complete=False))

    def test_incomplete_and_malformed_topology(self):
        root = span(span_id="root", parent_span_id=None)
        for broken in (
            span(span_id="child"),
            span(span_id="root", parent_span_id="root"),
            span(span_id="child", parent_span_id="child"),
            span(span_id="child", parent_span_id=""),
            span(span_id={}, parent_span_id=[]),
            span(span_id="child", parent_span_id="root", start_ms=float("inf")),
            span(span_id="child", parent_span_id="root", start_ms=True),
        ):
            with self.subTest(broken=broken):
                projected = project_request(request(root, broken), "fixture")
                self.assertIs(projected["topology_complete"], False)
                self.assertNotIn("start_ms", projected["spans"][1])
        self.assertEqual(project_request(request(root, topology_complete=False), "fixture"),
                         request(span(span_id="span-1", parent_span_id=""),
                                 topology_complete=False))

    def test_legacy_and_non_boolean_cache_values(self):
        legacy = request(span(self_ms=3), duration_ms=9)
        self.assertEqual(project_request(legacy, "fixture"), legacy)
        invalid = request(span(self_ms=3, cache_hit=1), duration_ms=9, cache_hit="false")
        self.assertEqual(project_request(invalid, "fixture"), legacy)

    def test_mcp_public_ids_align_with_offline_scoring(self):
        with tempfile.TemporaryDirectory() as directory:
            def write(name, rows):
                path = Path(directory) / name
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                return path

            cases_path = write("cases.jsonl", [
                {"case_id": f"secret-{service}", "requests": [request(
                    span(service, span_id=f"hidden-{service}", parent_span_id="", start_ms=0),
                )]}
                for service in ("frontend", "backend")
            ])
            cases, _ = load_observations(cases_path)
            rows = []
            for case_id in cases:
                result = call_tool(cases, {"name": "get_case", "arguments": {"case_id": case_id}})
                payload = result["content"][0]["text"]
                self.assertNotIn("secret-", payload)
                self.assertNotIn("hidden-", payload)
                service = json.loads(payload)["requests"][0]["spans"][0]["service"]
                rows.append({"case_id": case_id, "method": "model",
                             "ranked_services": [[service]], "confirmed_services": []})
            answers = write("answers.jsonl", rows)
            truth = write("truth.jsonl", [
                {"case_id": f"secret-{service}", "services": [service]}
                for service in ("frontend", "backend")
            ])
            result = subprocess.run(
                [sys.executable, str(ROOT / "tools/score_fault_lab.py"), "--truth", str(truth),
                 "--cases", str(cases_path), "--mcp-answers", str(answers)],
                capture_output=True, text=True, check=True, timeout=10,
            )
            self.assertEqual(json.loads(result.stdout)["methods"]["model"]["top1_exact"],
                             {"numerator": 2, "denominator": 2, "value": 1})
