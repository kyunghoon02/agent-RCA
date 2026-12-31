"""Blind predictions on synthetic requests and an isolated history corpus."""

import contextlib
import io
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from tools import analyze_fault_lab as cli


ROOT = Path(__file__).resolve().parents[1]


def request(outcome="ok", duration=45, checkout_self=5, errors=(), route="/cart"):
    return {
        "outcome": outcome, "duration_ms": duration, "route": route,
        "spans": [
            {"service": service, "duration_ms": duration,
             "self_ms": own, "error": service in errors}
            for service, own in (("gateway", 3), ("checkout", checkout_self))
        ],
    }


def run_cli(cases, *options):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "cases.jsonl"
        path.write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main([str(path), *options])
    return [json.loads(line) for line in output.getvalue().splitlines()]


def candidate(service, rank, status="supported"):
    return {
        "service": service, "rank": rank,
        "ranking": {"status": status, "adjustments": [{"reason": "error_request_difference"}]},
    }


class MemoryRankingTest(unittest.TestCase):
    def setUp(self):
        self.memory = cli.ReviewedMemory("unused", "lab", "shop", None, [])

    def test_no_lookup_without_two_supported_candidates_at_same_rank(self):
        rows = [
            candidate("app", 1), candidate("cache", 1, "neutral"),
            candidate("db", 2), candidate("network", 3, "neutral"),
        ]
        with patch.object(self.memory.repository, "find_documents") as search:
            self.assertEqual(self.memory.rank(rows), (
                [["app", "cache"], ["db"], ["network"]], 0, [], [],
            ))
        search.assert_not_called()

    def test_only_supported_ties_are_queried_and_split(self):
        rows = [
            candidate("app", 1), candidate("db", 1), candidate("cache", 1, "neutral"),
            candidate("network", 4), candidate("proxy", 4), candidate("queue", 6),
        ]
        document = SimpleNamespace(
            metadata={"past_incident": {"service": "db"}}, content="Request error",
        )
        with patch.object(
            self.memory.repository, "find_documents", return_value=[document],
        ) as search:
            self.assertEqual(self.memory.rank(rows), (
                [["cache", "db"], ["app"], ["network", "proxy"], ["queue"]],
                1, ["db"], ["db"],
            ))
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0].services, ("app", "db", "network", "proxy"))


class BlindPredictionsTest(unittest.TestCase):
    def test_normal_slow_error_and_combined_predictions(self):
        normal = [request()] * 5
        slow = [request(duration=300, checkout_self=200)] * 5
        errors = [request("error", errors=("gateway", "checkout"))] * 5
        cases = [
            {"case_id": "normal", "requests": normal},
            {"case_id": "slow", "requests": normal + slow},
            {"case_id": "errors", "requests": normal + errors},
            {"case_id": "both", "requests": normal + slow + errors},
        ]
        rows = run_cli(cases, "--latency-threshold-ms", "300")
        self.assertEqual([row["ranked_services"] for row in rows], [
            [], [],
            [["checkout", "gateway"]], [["checkout"], ["gateway"]],
            [["checkout", "gateway"]], [["checkout", "gateway"]],
            [["checkout", "gateway"]], [["checkout"], ["gateway"]],
        ])
        self.assertEqual(
            [row["method"] for row in rows], ["sli_baseline", "agent_rca"] * len(cases),
        )
        for row in rows:
            self.assertEqual(row["confirmed_services"], [])
            self.assertGreaterEqual(row["elapsed_ms"], 0)
            self.assertEqual(row["external_calls"], 0)
            self.assertNotIn("input_tokens", row)
            self.assertNotIn("output_tokens", row)

    def test_counterevidence_removes_service_even_if_baseline_votes_for_it(self):
        normal = [request(errors=("gateway",))] * 5
        errors = (
            [request("error", errors=("gateway", "checkout"))]
            + [request("error", errors=("checkout",))] * 4
        )
        rows = run_cli([{"case_id": "opaque", "requests": normal + errors}])
        self.assertEqual(rows[0]["ranked_services"], [["checkout"], ["gateway"]])
        self.assertEqual(rows[1]["ranked_services"], [["checkout"]])

    def test_mixed_routes_withhold_the_conflicting_service(self):
        requests = (
            [request()] * 5 + [request("error", errors=("checkout",))] * 5
            + [request(route="/other", errors=("checkout",))] * 5
            + [request("error", route="/other")] * 5
        )
        rows = run_cli([{"case_id": "opaque", "requests": requests}])
        self.assertEqual(rows[0]["ranked_services"], [["checkout"]])
        self.assertEqual(rows[1]["ranked_services"], [])

    def test_case_ids_and_extra_labels_do_not_affect_predictions(self):
        requests = [request()] * 5 + [request("error", errors=("checkout",))] * 5
        with patch.dict(os.environ, {"FAULT_LAB_HISTORY_DSN": "unused"}), patch.object(
            cli.ReviewedMemory, "connect", side_effect=AssertionError("unexpected memory access")
        ):
            rows = run_cli([
                {"case_id": "gateway-caused", "requests": requests, "truth": ["gateway"]},
                {"case_id": "checkout-caused", "requests": requests, "truth": ["checkout"]},
            ])
        for original, renamed in zip(rows[:2], rows[2:]):
            self.assertEqual(original["ranked_services"], renamed["ranked_services"])
            self.assertEqual(original["confirmed_services"], renamed["confirmed_services"])
            self.assertEqual(original["ranked_services"], [["checkout"]])


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "POSTGRES_TEST_DSN is unset")
class HistoryPredictionsTest(unittest.TestCase):
    def test_uses_real_search_filters_and_refuses_evaluation_overlap(self):
        import psycopg
        from psycopg.conninfo import make_conninfo

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = "fault_lab_" + uuid.uuid4().hex
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f"CREATE SCHEMA {schema}")
            self.addCleanup(admin_cleanup, dsn, schema)
        history_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
        with psycopg.connect(history_dsn) as connection:
            connection.execute((ROOT / "db/migrations/009_incident_memory.sql").read_text("utf-8"))
        repository = PostgreSQLIncidentMemoryRepository(lambda: psycopg.connect(history_dsn))
        example = json.loads(
            (ROOT / "contracts/examples/incident-memory.example.json").read_text("utf-8")
        )
        historical = {
            **example,
            "incident_id": "historical-gateway",
            "cluster_id": "lab", "namespace": "shop", "service": "gateway",
            "occurred_at": "2020-01-01T00:00:00Z", "reviewed_at": "2020-01-02T00:00:00Z",
            "review_status": "approved", "title": "Gateway error", "symptoms": ["Request error"],
        }
        repository.record(historical)
        repository.record({
            **historical, "incident_id": "historical-draft", "service": "checkout",
            "review_status": "draft",
        })
        repository.record({
            **historical, "incident_id": "historical-other-scope", "service": "checkout",
            "namespace": "other",
        })
        repository.record({
            **historical, "incident_id": "historical-reviewed-late", "service": "checkout",
            "reviewed_at": "2020-03-01T00:00:00Z",
        })
        cases = [{
            "case_id": "blind-evaluation-01",
            "requests": [request()] * 5
            + [request("error", errors=("gateway", "checkout"))] * 5,
        }]
        options = (
            "--history-cluster", "lab", "--history-namespace", "shop",
            "--history-cutoff", "2020-02-01T00:00:00Z",
        )
        with patch.dict(os.environ, {"FAULT_LAB_HISTORY_DSN": history_dsn}):
            rows = run_cli(cases, *options)
            self.assertEqual(rows[1]["ranked_services"], [["checkout", "gateway"]])
            self.assertEqual(rows[2]["ranked_services"], [["gateway"], ["checkout"]])
            self.assertEqual(rows[2]["method"], "agent_rca_memory")
            self.assertEqual(rows[2]["external_calls"], 1)
            self.assertEqual(rows[2]["history_retrieved_services"], ["gateway"])
            self.assertEqual(rows[2]["history_matched_services"], ["gateway"])
            self.assertEqual(rows[2]["confirmed_services"], [])

            repository.record({**historical, "incident_id": cases[0]["case_id"]})
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as result:
                run_cli(cases, *options)
            self.assertEqual(result.exception.code, 1)
            self.assertIn("historical corpus overlaps", errors.getvalue())


def admin_cleanup(dsn, schema):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(f"DROP SCHEMA {schema} CASCADE")
