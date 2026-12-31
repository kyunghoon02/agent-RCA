"""Tests for the alert-only live lab history integration."""

import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from evaluation.live_lab import history
from incident_platform.errors import KnowledgeRepositoryError
from incident_platform.knowledge import ReferenceDocument


ALERT = {
    "service": "gateway",
    "operation": "checkout",
    "error_rate": 0.15,
    "latency_ms": 750.0,
    "request_rate": 20.0,
}


def document(identifier, title, *, environment="msa"):
    return SimpleNamespace(metadata={
        "reference_document_id": identifier,
        "title": title,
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
        with patch.object(history, "_connect") as connect:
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
                    self.assertEqual(history.lookup(alert, environment), [])
            connect.assert_not_called()

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_local_semantic_ranking_and_alert_only_query(self, repository):
        records = repository.return_value
        title = "Checkout: elevated error rate and elevated latency"
        records.semantic_neighbours.return_value = ("second", "other-env", "unrelated")
        records.find_documents.return_value = (
            document("first", title),
            document("second", title),
            document("other-env", title, environment="k8s"),
            document("unrelated", "Checkout: low request rate"),
        )
        results = history.lookup({**ALERT, "extra": "private-canary"}, "msa")
        self.assertEqual([item["incident_id"] for item in results], ["second", "first"])
        self.assertTrue(all(item["search_mode"] == "local-ollama-pgvector" for item in results))
        self.assertTrue(all(item["is_evidence"] is False for item in results))
        query, = records.semantic_neighbours.call_args.args
        self.assertEqual(query, "Checkout symptoms: elevated error rate, elevated latency.")
        scope, = records.find_documents.call_args.args
        self.assertEqual((scope.cluster_id, scope.namespace, scope.services),
                         ("msa", history.NAMESPACE, ("gateway",)))
        self.assertLessEqual(scope.frozen_at, datetime.now(timezone.utc))

    @patch.object(history, "PostgreSQLIncidentMemoryRepository")
    def test_keyword_fallback_and_unrelated_records(self, repository):
        records = repository.return_value
        records.semantic_neighbours.side_effect = KnowledgeRepositoryError("offline")
        matching = document("match", "Checkout: elevated error rate and elevated latency")
        records.find_documents.return_value = (matching,)
        self.assertEqual(history.lookup(ALERT, "msa")[0]["search_mode"], "keyword")
        self.assertEqual(records.find_documents.call_args.kwargs["include_ids"], ())
        records.find_documents.return_value = (
            document("other", "Maintenance: elevated error rate and elevated latency"),
        )
        self.assertEqual(history.lookup(ALERT, "msa"), [])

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
            self.assertEqual(counts, {"approved": 4854, "draft": 6})
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM incident_memory_revisions WHERE action = 'RECORDED'"
            ).fetchone()[0], 4860)
        for environment, service in (("mono", "monolith"), ("msa", "gateway"), ("k8s", "gateway")):
            with self.subTest(environment=environment):
                results = history.lookup({**ALERT, "service": service}, environment)
                self.assertEqual(len(results), 3)
                self.assertTrue(all(item["cluster_id"] == environment for item in results))
                self.assertTrue(all(item["service"] == service for item in results))
                self.assertTrue(all("awaiting review" not in item["title"] for item in results))
                self.assertEqual(len({item["content"] for item in results}), 3)


if __name__ == "__main__":
    unittest.main()
