import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from evaluation.alert_lab.run import percentile95, run
from tools.analyze_fault_lab import read_cases
from tools.fault_lab_agent_mcp import analyze, service_metrics
from tools.fault_lab_mcp import load_observations


class AlertLabTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.output = Path(temporary.name)
        run(cls.output, seed=19)

    def rows(self, path):
        return [json.loads(line) for line in (self.output / path).read_text().splitlines()]

    def test_existing_consumers_accept_traces(self):
        path = self.output / "public/cases.jsonl"
        direct = read_cases(path)
        projected, aliases = load_observations(path)
        self.assertEqual(12, len(direct))
        self.assertEqual(set(direct), set(aliases.values()))
        for case in projected.values():
            requests = case["requests"]
            self.assertTrue(service_metrics(requests))
            self.assertTrue(analyze(requests, 80))
            for request in requests:
                self.assertIsNot(request.get("topology_complete"), False)
                spans = request["spans"]
                self.assertEqual(1, sum(span["parent_span_id"] == "" for span in spans))
                self.assertTrue(all(0 <= span["self_ms"] <= span["duration_ms"] for span in spans))

    def test_blind_outputs_and_aggregates(self):
        paths = ("public/cases.jsonl", "public/alerts.jsonl",
                 "public/observations.jsonl", "private/truth.jsonl")
        cases, alerts, observations, truth = [
            {row["case_id"]: row for row in self.rows(path)} for path in paths
        ]
        for rows in (alerts, observations, truth):
            self.assertEqual(cases.keys(), rows.keys())
            self.assertNotEqual(list(cases), list(rows))
        self.assertEqual(1, sum(not row["services"] for row in truth.values()))
        self.assertEqual(1, sum(len(row["services"]) == 2 for row in truth.values()))
        for case_id, case in cases.items():
            self.assertRegex(case_id, r"^[0-9a-f]{32}$")
            self.assertEqual({"case_id", "requests"}, case.keys())
            self.assertEqual({"case_id", "alert"}, alerts[case_id].keys())
            alert = alerts[case_id]["alert"]
            match = re.fullmatch(r"/api/items errors=(\d+)/(\d+) p95=(\d+\.\d)ms", alert)
            self.assertIsNotNone(match)
            entry = [row for row in case["requests"] if row["route"] == "/api/items"]
            self.assertEqual(sum(row["outcome"] == "error" for row in entry), int(match[1]))
            self.assertEqual(len(entry), int(match[2]))
            self.assertEqual(f'{percentile95([row["duration_ms"] for row in entry]):.1f}', match[3])
            observation = observations[case_id]
            self.assertEqual({"case_id", "logs", "metrics", "changes"}, observation.keys())
            for rows in (observation["logs"], observation["metrics"], observation["changes"]):
                self.assertTrue(all("service" in row for row in rows))
            self.assertEqual(sum(len(row["spans"]) for row in case["requests"]), len(observation["logs"]))
            for metric in observation["metrics"]:
                logs = [row for row in observation["logs"]
                        if (row["service"], row["route"]) == (metric["service"], metric["route"])]
                self.assertEqual(len(logs), metric["requests"])
                self.assertEqual(sum(row["http_status"] >= 500 for row in logs), metric["errors"])

    def test_similar_alerts_have_different_dependency_evidence(self):
        truth = {row["case_id"]: row for row in self.rows("private/truth.jsonl")}
        for case in self.rows("public/cases.jsonl"):
            expected = truth[case["case_id"]]["services"]
            entry = [row for row in case["requests"] if row["route"] == "/api/items"]
            errors = [row for row in entry if row["outcome"] == "error"]
            if not expected:
                self.assertFalse(errors)
            elif errors:
                for request in errors:
                    spans = {row["service"]: row for row in request["spans"]}
                    self.assertTrue(all(spans[service]["error"] for service in expected))
                    if expected == ["storage"]:
                        self.assertTrue(spans["catalog"]["error"])
            else:
                slow = [row for row in entry if row["duration_ms"] >= 100]
                self.assertTrue(slow)
                for request in slow:
                    slowest = max(request["spans"], key=lambda row: row["self_ms"])
                    self.assertIn(slowest["service"], expected)

    def test_catalog_lookup_delay_follows_storage_read(self):
        truth = next(row for row in self.rows("private/truth.jsonl")
                     if row["cause"] == "Catalog lookup delay")
        self.assertEqual(["catalog"], truth["services"])
        self.assertEqual("Catalog adds local wait after a successful storage read.",
                         truth["mechanism"])
        case = next(row for row in self.rows("public/cases.jsonl")
                    if row["case_id"] == truth["case_id"])
        delayed = []
        for request in case["requests"]:
            if request["route"] != "/api/items":
                continue
            spans = {span["service"]: span for span in request["spans"]}
            catalog, storage = spans["catalog"], spans["storage"]
            if catalog["self_ms"] >= 100:
                delayed.append((catalog, storage))

        self.assertTrue(delayed)
        for catalog, storage in delayed:
            self.assertEqual(catalog["span_id"], storage["parent_span_id"])
            self.assertFalse(catalog["error"])
            self.assertFalse(storage["error"])
            catalog_end = catalog["start_ms"] + catalog["duration_ms"]
            storage_end = storage["start_ms"] + storage["duration_ms"]
            self.assertGreaterEqual(catalog_end - storage_end, 100)

    def test_history_contains_no_current_ids_or_verbatim_truth(self):
        history = self.rows("history.jsonl")
        self.assertTrue(all(row.keys() == {"id", "text"} for row in history))
        self.assertEqual(len(history), len({row["id"] for row in history}))
        contents = json.dumps(history).casefold()
        for row in self.rows("private/truth.jsonl"):
            for field in ("case_id", "mechanism", "recovery"):
                self.assertNotIn(row[field].casefold(), contents)


if __name__ == "__main__":
    unittest.main()
