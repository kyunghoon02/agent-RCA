import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.fault_lab_mcp import load_observations
from tools.score_fault_lab import (
    case_route_duration_coverage,
    load_answers,
    load_truth,
    pooled_route_duration_coverage_by_truth_cohort,
    score,
)


ROOT = Path(__file__).resolve().parents[1]


class FaultLabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, *rows):
        path = self.root / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def answer(self, case_id, ranked, confirmed, **extras):
        return {
            "case_id": case_id,
            "method": "rules",
            "ranked_services": ranked,
            "confirmed_services": confirmed,
            **extras,
        }

    def test_metrics_ties_multicausal_normals_zero_and_null(self):
        truth = {"joint": {"a", "b"}, "fault": {"c"}, "normal": set()}
        path = self.write(
            "answers.jsonl",
            self.answer("joint", [["a", "b", "d"]], ["a", "d"], elapsed_ms=0),
            self.answer("fault", [["d"], ["b"], ["c"]], [], elapsed_ms=20, cost_usd=None),
            self.answer("normal", [["d"]], [], external_calls=0),
        )
        report = score(truth, load_answers([path], truth))["methods"]["rules"]
        self.assertEqual(report["top1_exact"], {"numerator": 0, "denominator": 2, "value": 0})
        self.assertEqual(report["top3"], {"numerator": 2, "denominator": 2, "value": 1})
        self.assertEqual(report["false_confirmation_rate"]["value"], 1)
        self.assertEqual(report["normal_false_positive_rate"]["value"], 1)
        self.assertEqual(report["confirmation_coverage"]["value"], 1 / 3)
        self.assertEqual(report["measurements"]["elapsed_ms"],
                         {"mean": 10, "measured": 2, "denominator": 3})
        self.assertEqual(report["measurements"]["external_calls"],
                         {"mean": 0, "measured": 1, "denominator": 3})
        self.assertEqual(report["measurements"]["cost_usd"],
                         {"mean": None, "measured": 0, "denominator": 3})

    def test_missing_coverage_and_exact_tie(self):
        truth = {"one": {"a", "b"}, "two": {"a"}}
        path = self.write("answers.jsonl", self.answer("one", [["b", "a"]], []))
        answers = load_answers([path], truth)
        with self.assertRaisesRegex(ValueError, "missing 1"):
            score(truth, answers)
        methods = score(truth, answers, ["claude"], allow_missing=True)["methods"]
        self.assertEqual(methods["rules"]["coverage"]["value"], 0.5)
        self.assertEqual(methods["rules"]["top1_exact"]["value"], 1)
        self.assertEqual(methods["rules"]["missing_case_ids"], ["two"])
        self.assertIsNone(methods["claude"]["top1_exact"]["value"])
        self.assertEqual(methods["claude"]["coverage"]["value"], 0)

    def test_duplicate_and_invalid_rows(self):
        row = self.answer("case", [["a"]], [])
        path = self.write("answers.jsonl", row)
        with self.assertRaisesRegex(ValueError, "duplicate answer"):
            load_answers([path, path], {"case": {"a"}})
        duplicate_truth = self.write(
            "truth.jsonl", {"case_id": "case", "services": []},
            {"case_id": "case", "services": ["a"]},
        )
        with self.assertRaisesRegex(ValueError, "duplicate truth"):
            load_truth(duplicate_truth)
        for invalid in (
            dict(row, case_id="unknown"),
            dict(row, ranked_services=[["a"], ["a"]]),
            dict(row, ranked_services=[[]]),
            dict(row, confirmed_services=["a", "a"]),
            dict(row, input_tokens=1.5),
            dict(row, external_calls=True),
            dict(row, elapsed_ms=float("inf")),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                load_answers([self.write("invalid.jsonl", invalid)], {"case": {"a"}})

    def test_top_three_service_slots_and_faulty_abstentions(self):
        truth = {
            "wide": {"a", "b", "c", "d"}, "crossing": {"c"},
            "fits": {"c"}, "empty": {"a"}, "missing": {"a"}, "normal": set(),
        }
        path = self.write(
            "answers.jsonl",
            self.answer("wide", [["a", "b", "c", "d"]], []),
            self.answer("crossing", [["a", "b"], ["c", "d"], ["e"]], []),
            self.answer("fits", [["a"], ["b", "c"]], []),
            self.answer("empty", [], ["a"]),
            self.answer("normal", [], []),
        )
        report = score(truth, load_answers([path], truth), allow_missing=True)["methods"]["rules"]
        self.assertEqual(report["top1_exact"]["numerator"], 1)
        self.assertEqual(report["top3"], {"numerator": 1, "denominator": 4, "value": 0.25})
        self.assertEqual(report["coverage"]["value"], 5 / 6)
        self.assertEqual(report["faulty_prediction_coverage"], {
            "numerator": 3, "denominator": 5, "value": 0.6,
        })
        self.assertEqual(report["faulty_abstention_count"], 1)

    def test_stdio_protocol_and_offline_alias_scoring(self):
        private_id = "scenario-secret-payments-fault"
        public_request = {
            "outcome": "error",
            "route": "GET /example",
            "duration_ms": 8,
            "spans": [{"service": "backend", "duration_ms": 5, "self_ms": 5, "error": True}],
        }
        private_request = {
            **public_request,
            "request_label": "secret request",
            "spans": [{**public_request["spans"][0], "cause": "secret span"}],
        }
        cases = self.write(
            "cases.jsonl", {"case_id": private_id, "requests": [private_request],
                            "scenario": "secret scenario"},
        )

        def request(method, request_id=None, **params):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            return json.dumps(message)

        wire = [
            "{",
            request("tools/list", 0),
            request("initialize", 1, protocolVersion="2024-11-05", capabilities={},
                    clientInfo={"name": "test", "version": "1"}),
            request("notifications/initialized"),
            request("ping", 2),
            request("tools/list", 3),
            request("tools/call", 4, name="list_cases", arguments={}),
            request("tools/call", 5, name="get_case", arguments={"case_id": private_id}),
            request("tools/call", 6, name="get_case", arguments={"case_id": "case-000001"}),
            request("tools/call", 7, name="get_case",
                    arguments={"case_id": "case-000001", "path": "truth.jsonl"}),
            request("resources/read", 8, uri="file:///truth.jsonl"),
        ]
        process = subprocess.run(
            [sys.executable, str(ROOT / "tools/fault_lab_mcp.py"), "--cases", str(cases)],
            input="\n".join(wire) + "\n", capture_output=True, text=True, timeout=10, check=True,
        )
        self.assertEqual(process.stderr, "")
        self.assertNotIn("secret", process.stdout)
        responses = {row["id"]: row for row in map(json.loads, process.stdout.splitlines())}
        self.assertEqual(len(process.stdout.splitlines()), 10)
        self.assertEqual(responses[None]["error"]["code"], -32700)
        self.assertEqual(responses[0]["error"]["code"], -32002)
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(responses[2]["result"], {})
        self.assertEqual([tool["name"] for tool in responses[3]["result"]["tools"]],
                         ["list_cases", "get_case"])
        self.assertEqual(json.loads(responses[4]["result"]["content"][0]["text"]),
                         {"case_ids": ["case-000001"]})
        self.assertTrue(responses[5]["result"]["isError"])
        self.assertEqual(json.loads(responses[6]["result"]["content"][0]["text"]),
                         {"case_id": "case-000001", "requests": [public_request]})
        self.assertTrue(responses[7]["result"]["isError"])
        self.assertEqual(responses[8]["error"]["code"], -32601)

        truth = self.write("truth.jsonl", {"case_id": private_id, "services": ["backend"]})
        answers = self.write("external.jsonl", self.answer("case-000001", [["backend"]], []))
        process = subprocess.run(
            [sys.executable, str(ROOT / "tools/score_fault_lab.py"), "--truth", str(truth),
             "--cases", str(cases), "--mcp-answers", str(answers), "--latency-threshold-ms", "8"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        report = json.loads(process.stdout)
        self.assertEqual(report["methods"]["rules"]["top1_exact"]["value"], 1)
        self.assertEqual(report["latency_threshold_ms"], 8)
        self.assertEqual(report["case_route_duration_coverage"]["case-000001"]["GET /example"]["error"], 1)

    def test_observation_ids_do_not_depend_on_label_or_input_order(self):
        def case(case_id, route):
            return {"case_id": case_id, "requests": [{"outcome": "ok", "route": route, "spans": []}]}

        first = self.write("first.jsonl", case("hint-a", "/a"), case("hint-b", "/b"))
        second = self.write("second.jsonl", case("changed-b", "/b"), case("changed-a", "/a"))
        self.assertEqual(load_observations(first)[0], load_observations(second)[0])
        duplicate = self.write("duplicate.jsonl", case("a", "/a"), case("a", "/b"))
        with self.assertRaisesRegex(ValueError, "duplicate observation"):
            load_observations(duplicate)
        with self.assertRaisesRegex(ValueError, "cannot be truth"):
            load_observations(self.root / "truth.jsonl")

    def test_route_latency_requires_five_measured_requests_per_cohort(self):
        enough = {"route": "/enough", "duration_ms": 5}
        short = {"route": "/short", "duration_ms": 6}
        cases = {
            "public-normal": {"requests": [enough] * 5 + [short] * 5},
            "public-fault": {"requests": [enough] * 5 + [short] * 4 + [{"route": "/short"}]},
        }
        report = pooled_route_duration_coverage_by_truth_cohort(
            cases, {"public-normal": "normal", "public-fault": "fault"},
            {"normal": set(), "fault": {"backend"}},
        )
        self.assertEqual(report["/enough"], {
            "normal": 5, "faulty": 5, "both_truth_cohorts_have_at_least_five": True,
        })
        self.assertEqual(report["/short"], {
            "normal": 5, "faulty": 4, "both_truth_cohorts_have_at_least_five": False,
        })

    def test_case_route_cohorts_use_measured_requests_and_inclusive_threshold(self):
        fast = {"route": "/a", "outcome": "ok", "duration_ms": 4}
        slow = {**fast, "duration_ms": 5}
        error = {**slow, "outcome": "error"}
        unmeasured_error = {"route": "/a", "outcome": "error"}
        cases = {
            "one": {"requests": [fast] * 5 + [slow] * 5 + [error] * 4 + [unmeasured_error]},
            "two": {"requests": [slow] * 5 + [error] * 5},
            "three": {"requests": [fast] * 5 + [{**slow, "route": "/b"}] * 5},
        }
        report = case_route_duration_coverage(cases, 5)
        self.assertEqual(report["one"]["/a"], {
            "ok": 10, "error": 4, "ok_fast": 5, "ok_slow": 5,
            "ok_and_error_have_at_least_five": False,
            "ok_fast_and_slow_have_at_least_five": True,
        })
        self.assertTrue(report["two"]["/a"]["ok_and_error_have_at_least_five"])
        self.assertFalse(report["two"]["/a"]["ok_fast_and_slow_have_at_least_five"])
        self.assertFalse(report["three"]["/a"]["ok_fast_and_slow_have_at_least_five"])
        self.assertEqual(case_route_duration_coverage(cases)["two"]["/a"], {
            "ok": 5, "error": 5, "ok_and_error_have_at_least_five": True,
        })


if __name__ == "__main__":
    unittest.main()
