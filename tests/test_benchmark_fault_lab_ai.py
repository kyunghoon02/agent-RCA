import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from tools import benchmark_fault_lab_ai as bench
from tools.score_fault_lab import load_answers, score


def response(content='{"services":["db","cache"]}', **overrides):
    return {
        "done": True, "done_reason": "stop", "response": content,
        "prompt_eval_count": 400, "eval_count": 12, **overrides,
    }


class BenchmarkFaultLabAITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.endpoint = bench.local_endpoint("http://127.0.0.1:11434")
        spans = [
            {"service": "db", "error": True, "duration_ms": 200, "self_ms": 190,
             "trace_id": "private-trace"},
            {"service": "cache", "error": False, "duration_ms": 100},
        ]
        observations = self.write("cases.jsonl", [
            {"case_id": "private-case", "scenario": "secret-mode", "services": ["secret-label"],
             "requests": [
                {"route": "/checkout", "outcome": "error", "duration_ms": 300,
                 "cache_hit": False, "spans": spans, "request_id": "private-request"},
                {"route": "/checkout", "outcome": "ok", "cache_hit": True, "spans": []},
             ]},
        ])
        self.cases = bench.load_cases(observations)

    def write(self, name, rows):
        path = self.root / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    @patch.object(bench, "ollama_request")
    def test_paired_requests_differ_only_in_ranks_and_score_as_joint_causes(self, send):
        ranks = bench.load_ranks(self.write("ranks.jsonl", [
            {"method": "sli_baseline", "case_id": "private-case", "ranked_services": [["cache"]]},
            {"method": "agent_rca", "case_id": "private-case", "ranked_services": [["db", "cache"]],
             "confirmed_services": ["secret-confirmation"]},
        ]), self.cases)
        send.return_value = response()
        output = self.root / "out"
        summary = bench.run(self.cases, ranks, self.endpoint, 10, output)
        self.assertEqual(send.call_count, 2)
        first, second = (call.args[1] for call in send.call_args_list)
        self.assertEqual(second, {
            **first, "prompt": first["prompt"].replace(
                '"agent_rca_ranks":null', '"agent_rca_ranks":[["cache","db"]]',
            ),
        })
        self.assertEqual(first["model"], "qwen2.5:3b")
        self.assertEqual(first["options"]["temperature"], 0)
        self.assertEqual(first["options"]["seed"], bench.SEED)
        self.assertNotIn("context", first)
        for payload in (first, second):
            for secret in ("private-case", "secret-mode", "secret-label",
                           "private-trace", "private-request", "secret-confirmation"):
                self.assertNotIn(secret, payload["prompt"])
        route = self.cases["private-case"][0]["/checkout"]
        self.assertEqual(route["errors"], 1)
        self.assertEqual(route["duration_ms"], [1, 300, 300, 300])
        self.assertEqual(route["services"]["db"]["self_ms"], [1, 190, 190, 190])
        self.assertNotIn("self_ms", route["services"]["cache"])
        self.assertEqual(route["cache"]["hits"]["n"], 1)
        self.assertEqual(route["cache"]["misses"]["duration_ms"], [1, 300, 300, 300])
        truth = {"private-case": {"cache", "db"}}
        answers = load_answers([output / "predictions.jsonl"], truth)
        scores = score(truth, answers)["methods"]
        for method in bench.METHODS:
            self.assertEqual(scores[method]["top1_exact"]["value"], 1)
            self.assertEqual(scores[method]["confirmation_coverage"]["value"], 0)
            self.assertEqual(scores[method]["measurements"]["input_tokens"]["mean"], 400)
            self.assertEqual(scores[method]["measurements"]["output_tokens"]["mean"], 12)
        self.assertEqual(summary["paired_coverage"]["value"], 1)

    @patch.object(bench, "ollama_request")
    def test_failed_call_is_missing_and_abstention_is_scored(self, send):
        send.side_effect = [URLError("offline"), response('{"services":[]}')]
        output = self.root / "out"
        summary = bench.run(self.cases, {}, self.endpoint, 10, output)
        predictions = [json.loads(line) for line in (output / "predictions.jsonl").read_text().splitlines()]
        diagnostics = [json.loads(line) for line in (output / "diagnostics.jsonl").read_text().splitlines()]
        self.assertEqual(len(predictions), 1)
        self.assertEqual(predictions[0]["ranked_services"], [])
        self.assertEqual([row["status"] for row in diagnostics], ["request_failed", "ok"])
        self.assertFalse(diagnostics[1]["ranks_supplied"])
        self.assertEqual(summary["paired_coverage"]["value"], 0)
        self.assertEqual(summary["agent_rca_rank_coverage"]["value"], 0)

    @patch.object(bench, "ollama_request")
    def test_strict_output_and_truncation_checks(self, send):
        for invalid in [
            response('{"services":["unknown"]}'),
            response('{"services":["db","db"]}'),
            response('{"services":[],"confirmed_services":[]}'),
            response('{"services":[],"services":[]}'),
            response('```json\n{"services":[]}\n```'),
            response('{"services":[1]}'),
            response(done_reason="length"),
            response(prompt_eval_count=None),
            response(prompt_eval_count=bench.CONTEXT_TOKENS),
        ]:
            with self.subTest(invalid=invalid):
                send.return_value = invalid
                prediction, diagnostic = bench.evaluate(
                    self.endpoint, 10, "case", bench.METHODS[0], {}, {"db", "cache"}, None,
                )
                self.assertIsNone(prediction)
                self.assertNotEqual(diagnostic["status"], "ok")
        send.reset_mock()
        prediction, diagnostic = bench.evaluate(
            self.endpoint, 10, "case", bench.METHODS[0], {"x" * bench.CONTEXT_TOKENS: {}}, set(), None,
        )
        self.assertIsNone(prediction)
        self.assertEqual(diagnostic["status"], "prompt_too_large")
        send.assert_not_called()

    def test_rank_validation(self):
        for groups in ([["unknown"]], [["db"], ["db"]], [[]], None):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                bench.load_ranks(self.write("ranks.jsonl", [
                    {"method": "agent_rca", "case_id": "private-case", "ranked_services": groups},
                ]), self.cases)

    def test_loopback_only_without_proxies_or_redirects(self):
        self.assertEqual(bench.local_endpoint("http://[::1]:1234"), "http://[::1]:1234/api/generate")
        for url in ("http://example.org", "http://127.0.0.1@example.org",
                    "http://127.0.0.1/custom", "http://127.0.0.1:0", "https://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                bench.local_endpoint(url)
        with patch.object(bench, "build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            bench.ollama_request(self.endpoint, {}, 10)
            proxy, redirect = build.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, "http://example.org"))
