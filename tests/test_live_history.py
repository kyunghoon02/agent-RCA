"""Tests for observation-driven live lab history retrieval."""

import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from evaluation.live_lab import history
from incident_platform.errors import KnowledgeRepositoryError


ALERT = {
    "service": "gateway",
    "operation": "checkout",
    "error_rate": 0.15,
    "latency_ms": 750.0,
    "request_rate": 20.0,
}
LOCK_CASE = "Checkout: SQLSTATE 55P03 during a database lock wait"
QUERY_CASE = "Checkout: SQLSTATE 57014 during database queries"
PROFILE_TIMEOUT = "Checkout: profile timeout and profile trace latency"
PROFILE_UNAVAILABLE = "Checkout: profile upstream 503 with profile relative error increase"
LOCK_LOG = {"logs": {"services": {"gateway": {"errors": [
    {"operation": "GET /checkout", "failures": [{"dependency": "db", "sqlstate": "55P03"}]},
]}}}}


def document(identifier, title, *, environment="msa", status="approved"):
    return SimpleNamespace(metadata={
        "reference_document_id": identifier,
        "title": title,
        "review_status": status,
        "past_incident": {
            "incident_id": identifier,
            "cluster_id": environment,
            "namespace": history.NAMESPACE,
            "service": "gateway",
            "occurred_at": "2025-03-01T00:00:00Z",
            "reviewed_at": "2025-03-02T00:00:00Z",
        },
    }, content="Historical context")


class LiveHistoryTests(unittest.TestCase):
    def test_no_lookup_for_unsupported_or_healthy_alert(self):
        with patch.object(history, "PostgreSQLIncidentMemoryRepository") as repository:
            for alert, environment in (
                (ALERT, "unknown"),
                ({**ALERT, "operation": "browse"}, "msa"),
                ({**ALERT, "error_rate": 0.01, "latency_ms": 100.0}, "msa"),
                ({**ALERT, "request_rate": 0}, "msa"),
                ({**ALERT, "error_rate": float("nan")}, "msa"),
                ({**ALERT, "latency_ms": None}, "msa"),
                ({**ALERT, "error_rate": 1.1}, "msa"),
            ):
                with self.subTest(alert=alert, environment=environment):
                    self.assertEqual(history.lookup(alert, environment, observations=LOCK_LOG), [])
            repository.assert_not_called()

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_generic_errors_and_untrusted_fields_do_not_start_retrieval(self, repository):
        self.assertEqual(history.lookup(ALERT, "msa"), [])
        observations = {"logs": {"services": {
            "gateway": {"errors": [
                {"status": 503, "error": "http_error", "message": "55P03"},
                {"dependency": ["db"], "error": {"timeout": True}, "sqlstate": "bogus"},
                {"operation": "/browse", "sqlstate": "55P03"},
            ]},
            "other": LOCK_LOG["logs"]["services"]["gateway"],
        }}}
        self.assertEqual(history.lookup(ALERT, "msa", observations=observations), [])
        repository.assert_not_called()

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_local_semantic_ranking_cannot_bypass_scope_or_relevance(self, repository):
        records = repository.return_value
        records.semantic_neighbours.return_value = ("unrelated", "other-env", "second")
        records.find_documents.return_value = (
            document("first", LOCK_CASE),
            document("second", LOCK_CASE),
            document("other-env", LOCK_CASE, environment="k8s"),
            document("unrelated", QUERY_CASE),
            document("draft", LOCK_CASE, status="draft"),
        )
        results = history.lookup({**ALERT, "extra": "private-canary"}, "msa", observations=LOCK_LOG)
        self.assertEqual([item["incident_id"] for item in results], ["second", "first"])
        self.assertEqual([item["search_mode"] for item in results], ["local-ollama-pgvector", "keyword"])
        for item in results:
            self.assertIs(item["is_evidence"], False)
            self.assertIn("sqlstate 55p03", item["match_reason"])
            self.assertEqual(item["suggested_tools"], ["locks", "logs", "traces"])
        query, = records.semantic_neighbours.call_args.args
        self.assertEqual(query, "Checkout observations: sqlstate 55p03.")
        scope, = records.find_documents.call_args.args
        self.assertEqual(records.semantic_neighbours.call_args.kwargs["scope"], scope)
        self.assertEqual(records.find_documents.call_args.kwargs["query_terms"], ("sqlstate 55p03",))
        self.assertEqual((scope.cluster_id, scope.namespace, scope.services),
                         ("msa", history.NAMESPACE, ("gateway",)))
        self.assertLessEqual(scope.frozen_at, datetime.now(timezone.utc))

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_keyword_fallback_and_unrelated_records(self, repository):
        records = repository.return_value
        records.semantic_neighbours.side_effect = KnowledgeRepositoryError("offline")
        matching = document("match", LOCK_CASE)
        records.find_documents.return_value = (matching,)
        results = history.lookup(ALERT, "msa", observations=LOCK_LOG)
        self.assertEqual(results[0]["search_mode"], "keyword")
        self.assertEqual(records.find_documents.call_args.kwargs["include_ids"], ())
        records.find_documents.return_value = (
            document("other", "Maintenance: elevated error rate and elevated latency"),
        )
        self.assertEqual(history.lookup(ALERT, "msa", observations=LOCK_LOG), [])

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_keyword_and_trace_matches_outrank_weaker_vector_hit(self, repository):
        records = repository.return_value
        records.semantic_neighbours.return_value = ("unavailable",)
        records.find_documents.return_value = (
            document("unavailable", PROFILE_UNAVAILABLE, environment="k8s"),
            document("timeout", PROFILE_TIMEOUT, environment="k8s"),
        )
        observations = {
            "logs": {"services": {"gateway": {"errors": [
                {"dependency": "profile", "error": "timeout", "message": "private-canary"},
            ]}}},
            "traces": {"services": {"profile": {"operations": {"GET profile/checkout": {
                "span_count": 1, "error_count": 1, "max_duration_ms": 800,
            }}}}},
            "metrics": {"services": {
                "gateway": {"request_rate": 20, "error_rate": 0.15},
                "profile": {"request_rate": 10, "error_rate": 0.6},
            }},
        }
        results = history.lookup(ALERT, "k8s", observations=observations)
        self.assertEqual([item["incident_id"] for item in results], ["timeout", "unavailable"])
        self.assertIn("profile trace latency", results[0]["match_reason"])
        self.assertIn("profile timeout", results[0]["match_reason"])
        self.assertIn("profile relative error increase", results[1]["match_reason"])
        self.assertIn("pods", results[1]["suggested_tools"])
        self.assertNotIn("private-canary", repr(records.method_calls))

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_lock_snapshot_can_supply_a_signal_by_itself(self, repository):
        records = repository.return_value
        records.semantic_neighbours.return_value = ()
        records.find_documents.return_value = (document("match", LOCK_CASE),)
        observations = {"locks": {"waits": [
            {"wait_event_type": "Lock", "wait_seconds": 1.0, "waiter_pid": 123},
        ]}}
        result, = history.lookup(ALERT, "msa", observations=observations)
        self.assertIn("database lock wait", result["match_reason"])
        self.assertNotIn("123", repr(records.method_calls))

    @patch.object(history, "_docker")
    def test_cleanup_rejects_container_without_ownership_label(self, docker):
        docker.side_effect = ["same-name-container", ""]
        with self.assertRaisesRegex(RuntimeError, "ownership label"):
            history.cleanup()
        self.assertEqual(docker.call_count, 2)


@unittest.skipUnless(os.environ.get("LIVE_HISTORY_INTEGRATION") == "1", "requires prepare")
class LiveHistoryIntegrationTests(unittest.TestCase):
    def test_real_repository_scopes_and_filters_reviewed_history(self):
        with history._connect() as connection:
            counts = dict(connection.execute(
                "SELECT review_status, count(*) FROM incident_memories GROUP BY review_status"
            ).fetchall())
            added_cases = len(history.REVIEWED_CASES) * len(history.ENVIRONMENTS) * len(history.SERVICES)
            self.assertEqual(counts, {"approved": 4854 + added_cases, "draft": 6})
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM incident_memory_revisions WHERE action = 'RECORDED'"
            ).fetchone()[0], 4860 + added_cases)
        for environment, service in (("mono", "monolith"), ("msa", "gateway"), ("k8s", "gateway")):
            with self.subTest(environment=environment):
                alert = {**ALERT, "service": service}
                observations = {"logs": {"services": {service: LOCK_LOG["logs"]["services"]["gateway"]}}}
                self.assertEqual(history.lookup(alert, environment), [])
                results = history.lookup(alert, environment, observations=observations)
                self.assertEqual([item["title"] for item in results], [LOCK_CASE])
                self.assertTrue(all(item["cluster_id"] == environment for item in results))
                self.assertTrue(all(item["service"] == service for item in results))


if __name__ == "__main__":
    unittest.main()
