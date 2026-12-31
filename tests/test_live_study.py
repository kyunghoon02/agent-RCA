from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from evaluation.live_lab import study


ALERT = {
    "service": "gateway", "operation": "checkout", "request_rate": 10,
    "error_rate": 0.2, "latency_ms": 900,
}
OBSERVATIONS = {
    "metrics": {"services": {
        "one": {"request_rate": 10, "error_rate": 0.2, "latency_ms": 700},
        "two": {"request_rate": 10, "error_rate": 0.1, "latency_ms": 80},
    }},
    "logs": {"services": {
        "one": {"error_count": 3},
        "gateway": {"errors": [{"sqlstate": "55P03", "occurrences": 1}]},
    }},
    "traces": {"services": {"one": {"span_count": 10, "error_count": 3}}},
    "locks": {"waits": [{"wait_event_type": "Lock", "wait_seconds": 2}]},
    "pods": {"pods": [{"name": "one-123", "ready": False}]},
}


class StudyTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        case = {"case_id": "opaque-id", "environment": "k8s", "observations": OBSERVATIONS,
                "alert": {**ALERT, "extra": "exclude from the alert"}, "internal": "exclude"}
        (self.root / "cases.jsonl").write_text(json.dumps(case) + "\n", encoding="utf-8")

    def cli(self, *arguments, check=True):
        env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
        return subprocess.run(
            [sys.executable, "-m", "evaluation.live_lab.study",
             "--root", str(self.root), *arguments],
            env=env, capture_output=True, text=True, check=check,
        )

    def test_alerts_are_allowlisted(self):
        cases_file = self.root / "cases.jsonl"
        case = json.loads(cases_file.read_text(encoding="utf-8"))
        environments = ("mono", "msa", "k8s")
        cases = [
            {**case, "case_id": f"opaque-{index}", "environment": environment}
            for index, environment in enumerate(environments)
        ]
        cases_file.write_text(
            "".join(json.dumps(row) + "\n" for row in cases), encoding="utf-8",
        )
        response = self.cli("alerts")
        distributed = {
            "services": ["gateway", "orders", "profile", "db", "cache",
                         "prometheus", "tempo", "loki"],
            "internal_operations": {},
        }
        monolith = {
            "services": ["monolith", "db", "prometheus", "tempo", "loki"],
            "internal_operations": {"profile": "monolith"},
        }
        self.assertEqual(
            [json.loads(line) for line in response.stdout.splitlines()],
            [
                {"case_id": row["case_id"], "alert": ALERT, "deployment_catalog": catalog}
                for row, catalog in zip(cases, (monolith, distributed, distributed))
            ],
        )
        self.assertFalse((self.root / "audit.sqlite3").exists())

    def test_mcp_calls_only_return_selected_payload_and_charge_per_mode(self):
        args = ("inspect", "--case", "opaque-id")
        for count in range(1, 5):
            result = json.loads(self.cli(*args, "--mode", "gpt", "--tool", "logs").stdout)
            self.assertEqual(result, {
                "case_id": "opaque-id", "mode": "gpt", "used": count,
                "tool": "logs", "observation": OBSERVATIONS["logs"],
            })
        error = self.cli(*args, "--mode", "gpt", "--tool", "traces", check=False)
        self.assertEqual(error.returncode, 2)
        self.assertIn("tool budget exhausted", error.stderr)
        result = json.loads(self.cli(*args, "--mode", "rca", "--tool", "metrics").stdout)
        self.assertEqual(result["used"], 1)
        self.assertEqual([row["service"] for row in result["ranking"]], ["one", "two"])
        with closing(sqlite3.connect(self.root / "audit.sqlite3")) as db:
            rows = db.execute("SELECT mode, tool FROM calls ORDER BY id").fetchall()
        self.assertEqual(rows, [("gpt", "logs")] * 4 + [("rca", "metrics")])

    @staticmethod
    def investigate(*, probes, memory_keys, evidence_refresh, evidence_refresh_ready, max_probes, **_):
        remaining = list(dict.fromkeys([*memory_keys, *probes]))
        steps, observations = [], []
        refreshed = False
        while remaining and len(steps) < max_probes:
            if (
                not refreshed
                and any(row["value"] > row["baseline"] for row in observations)
                and evidence_refresh_ready(observations)
            ):
                keys = evidence_refresh(observations)
                remaining.sort(key=lambda key: keys.index(key) if key in keys else len(keys))
                refreshed = True
            key = remaining.pop(0)
            rows = probes[key]()
            observations.extend(rows)
            steps.append({"key": key, "outcome": "success" if rows else "missing"})
        return {
            "observations": observations, "steps": steps, "findings": [],
            "stop_reason": "probes_exhausted",
        }

    def test_memory_uses_audited_evidence_and_reuses_both_searches(self):
        case = study._cases(self.root)["opaque-id"]
        with patch.object(study, "_lookup", side_effect=[[{"id": "initial"}], [{"id": "refresh"}]]) as lookup:
            results = [
                study._inspect(self.root, "opaque-id", "memory", case, tool)
                for tool in ("metrics", "traces", "logs", "locks")
            ]
        self.assertEqual([result["used"] for result in results], [1, 2, 3, 4])
        self.assertEqual([result["memory"][0]["id"] for result in results],
                         ["initial", "initial", "refresh", "refresh"])
        self.assertEqual(lookup.call_count, 2)
        self.assertIsNone(lookup.call_args_list[0].kwargs["observations"])
        self.assertEqual(lookup.call_args_list[1].kwargs["observations"], {
            name: OBSERVATIONS[name] for name in ("metrics", "traces", "logs")
        })

    def test_memory_ignores_later_audit_entries_and_duplicate_reads(self):
        case = study._cases(self.root)["opaque-id"]
        for tool in ("metrics", "metrics", "logs"):
            study._audit(self.root, "opaque-id", "memory", tool)
        with patch.object(study, "_lookup", side_effect=[[{"id": "initial"}], [{"id": "refresh"}]]) as lookup:
            refreshed = study._snapshot_memory(self.root, "opaque-id", case, 3)
            earlier = study._snapshot_memory(self.root, "opaque-id", case, 2)
        self.assertEqual(refreshed, [{"id": "refresh"}])
        self.assertEqual(earlier, [{"id": "initial"}])
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(set(lookup.call_args.kwargs["observations"]), {"metrics", "logs"})

    def test_log_compaction_preserves_unique_details_and_total(self):
        row = {"status": 502, "failures": [{"service": "two", "kind": "timeout"}]}
        payload = {"services": {"one": {"error_count": 3, "errors": [
            row, dict(reversed(list(row.items()))), {"status": 500},
        ]}}}
        self.assertEqual(study._observation("logs", payload), {"services": {"one": {
            "error_count": 3, "errors": [
                {**row, "occurrences": 2}, {"status": 500, "occurrences": 1},
            ],
        }}})
        self.assertEqual(len(payload["services"]["one"]["errors"]), 3)

    def test_active_exposes_and_charges_only_engine_selected_tools(self):
        case = study._cases(self.root)["opaque-id"]
        with (
            patch.object(study, "_lookup", side_effect=[
                [{"suggested_tools": ["traces", "locks"]}], [],
            ]) as lookup,
            patch.object(study, "investigate", side_effect=self.investigate),
        ):
            result = study._inspect(self.root, "opaque-id", "active", case, None)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(lookup.call_args_list[0].args, (ALERT, "k8s"))
        self.assertEqual(list(lookup.call_args.kwargs["observations"]), ["metrics", "traces", "locks"])
        self.assertEqual(result["used"], 4)
        self.assertEqual(result["call_count"], 4)
        self.assertEqual(list(result["observations"]), result["calls"])
        self.assertEqual(result["calls"][0], "metrics")
        self.assertEqual(len(result["investigation"]["steps"]), 3)
        self.assertNotIn("missing", [row["outcome"] for row in result["investigation"]["steps"]])
        self.assertEqual(set(study.TOOLS) - result["observations"].keys(), {"pods"})

    def test_live_active_without_snapshot(self):
        calls = []

        def fetch(name):
            calls.append(name)
            return OBSERVATIONS[name]

        with (
            patch.object(study, "_lookup", return_value=[{"suggested_tools": ["locks"]}]),
            patch.object(study, "investigate", side_effect=self.investigate),
        ):
            result = study.run_live_active(ALERT, "msa", fetch)
        self.assertEqual(calls, result["calls"])
        self.assertEqual(result["call_count"], 4)
        self.assertEqual(set(calls), {"metrics", "logs", "locks", "traces"})
        self.assertIsInstance(json.dumps(result), str)

    def test_active_refresh_uses_trace_errors_outside_ranked_service(self):
        traces = {"services": {
            "one": {"span_count": 10, "error_count": 0},
            "profile": {"span_count": 5, "error_count": 2, "operations": {
                "profile": {"span_count": 5, "max_duration_ms": 800},
            }},
        }}
        observed = {**OBSERVATIONS, "traces": traces}
        with (
            patch.object(study, "_lookup", side_effect=[
                [{"suggested_tools": ["traces"]}],
                [{"suggested_tools": ["locks", "metrics", "unknown", "locks"]}],
            ]) as lookup,
            patch.object(study, "investigate", side_effect=self.investigate),
        ):
            result = study.run_live_active(ALERT, "k8s", observed.__getitem__)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(lookup.call_args.kwargs["observations"], {
            "metrics": OBSERVATIONS["metrics"], "traces": traces,
        })
        self.assertEqual(result["calls"], ["metrics", "traces", "locks", "logs"])
        self.assertEqual(result["investigation"]["signals"][0]["value"], 0.4)

    def test_active_can_skip_refresh_when_only_final_probe_matches(self):
        observed = {**OBSERVATIONS, "logs": {"services": {"one": {"error_count": 3}}}}
        with (
            patch.object(study, "_lookup", return_value=[]) as lookup,
            patch.object(study, "investigate", side_effect=self.investigate),
        ):
            result = study.run_live_active(ALERT, "k8s", observed.__getitem__)
        self.assertEqual(result["calls"], ["metrics", "logs", "traces", "locks"])
        lookup.assert_called_once_with(ALERT, "k8s")

    def test_missing_measurements_are_not_zero_filled(self):
        empty_traces = {"services": {"one": {"span_count": 0, "error_count": 0}}}
        self.assertIsNone(study._probe_value("traces", empty_traces, "one"))
        self.assertIsNone(study._probe_value("pods", {"pods": []}, "one"))
        self.assertIsNone(study._probe_value("locks", {"error": "unavailable"}, "one"))
        self.assertEqual(study._probe_value("locks", {"waits": []}, "one"), 0)
