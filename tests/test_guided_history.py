"""PostgreSQL contract for evidence-linked investigation guidance."""

import os
import unittest

from tests import test_investigation_history as fixtures
from tests.test_incident_memory import case


QUERY = "DNS resolution timed out"
SUPPORT = "db:errors"
COUNTER = "redis:latency"
UNUSED = "api:requests"


def evidence_result():
    result = fixtures.result(UNUSED, COUNTER, SUPPORT, COUNTER, "ghost:latency")
    result["findings"].extend([
        {"subject": "db", "level": "likely", "support_ids": ["db-1", "ghost-1"]},
        {"subject": "api", "level": "unknown", "support_ids": ["api-1"]},
    ])
    for subject, signal, service in (
        ("db", "errors", "checkoutservice"),
        ("api", "requests", "checkoutservice"),
        ("ghost", "latency", "other-service"),
    ):
        result["observations"].append({
            "evidence_id": f"{subject}-1", "subject": subject, "signal": signal,
            "service": service,
        })
    result["rounds"] = 5
    return result


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires a PostgreSQL test DB")
class GuidedHistoryTests(unittest.TestCase):
    setUp = fixtures.InvestigationHistoryTests.setUp
    database_time = fixtures.InvestigationHistoryTests.database_time

    def seed(self, number=1, *, scope=None, result=None, **options):
        memory = {"symptoms": [QUERY], **options.pop("memory_changes", {})}
        incident_id = fixtures.InvestigationHistoryTests.proposal_case(
            self, number, scope=scope, memory_changes=memory, **options
        )
        # Use the same reviewed recovery fixture while replacing its legacy
        # proposal snapshot with a snapshot recorded by the guidance path.
        with self.connect() as connection:
            connection.execute("DELETE FROM active_investigations WHERE incident_id = %s",
                               (incident_id,))
        result = {**(result or evidence_result()), "memory_guidance": {"status": "unavailable"}}
        self.history.save(incident_id=incident_id, result=result, **(fixtures.SCOPE | (scope or {})))
        return incident_id

    def guided(self, query=QUERY, *, incident_id="current", before=None, available=None):
        return self.history.guided_keys(
            incident_id=incident_id, before=before or self.database_time(), query_text=query,
            available_keys={SUPPORT, COUNTER, UNUSED, "ghost:latency"} if available is None else available,
            **fixtures.SCOPE,
        )

    def test_returns_only_available_cited_keys_and_records_guided_audit(self):
        incident_id = self.seed()
        self.seed(2)
        self.assertEqual(self.guided(), {"status": "matched", "keys": [COUNTER, SUPPORT]})
        self.assertEqual(self.guided(available=[SUPPORT]), {"status": "matched", "keys": [SUPPORT]})
        self.assertEqual(self.guided(available=[UNUSED]), {"status": "no_match", "keys": []})
        self.assertEqual(self.history.get(incident_id)["guided_learning"], {
            "key_roles": {COUNTER: ["counterevidence"], SUPPORT: ["support"]},
            "useful_probes": 2, "successful_probes": 4, "attempted_probes": 5,
            "unresolved_findings": 1, "rejected_findings": 1,
        })
        legacy = evidence_result()
        self.history.save(incident_id="legacy", result=legacy, **fixtures.SCOPE)
        self.assertEqual(self.history.get("legacy"), legacy)

    def test_bounds_keys_in_probe_order(self):
        keys = [f"db:signal-{number}" for number in range(20)]
        ids = [str(number) for number in range(len(keys))]
        result = {
            "probe_keys": keys,
            "findings": [{"level": "confirmed", "support_ids": ids}],
            "observations": [
                {"evidence_id": evidence_id, "service": fixtures.SCOPE["service"],
                 "subject": "db", "signal": key.partition(":")[2]}
                for evidence_id, key in zip(ids, keys)
            ],
        }
        self.seed(result=result)
        self.assertEqual(self.guided(available=keys), {"status": "matched", "keys": keys[:16]})

    def test_relevance_uses_symptoms_and_abstains_on_ambiguous_overlap(self):
        self.seed(memory_changes={"symptoms": ["Timeout"], "title": QUERY, "confirmed_cause": QUERY})
        self.assertEqual(self.guided("DNS"), {"status": "no_match", "keys": []})
        self.assertEqual(self.guided("timeout"), {"status": "review", "keys": []})
        self.assertEqual(self.guided(""), {"status": "no_match", "keys": []})

    def test_requires_scope_real_origin_approved_resolution_and_recovery(self):
        self.seed(1, scope={"environment": "prod"})
        self.seed(2, scope={"cluster_id": "another"})
        self.seed(3, scope={"namespace": "another"})
        self.seed(4, scope={"service": "another"})
        self.seed(5, scope={"symptom": "failure_rate"})
        self.seed(6, labels={"replay_cohort": "experiment"})
        self.seed(7, memory_changes={"review_status": "draft"})
        self.seed(8, memory_changes={"outcome": "unresolved"})
        self.seed(9, verdict=None)
        self.seed(10, verdict="NOT_RECOVERED")
        self.assertEqual(self.guided(), {"status": "no_match", "keys": []})

    def test_excludes_current_case_future_revision_and_withdrawals(self):
        incident_id = self.seed()
        cutoff = self.database_time()
        self.assertEqual(self.guided(incident_id=incident_id), {"status": "no_match", "keys": []})
        self.memory.revise(
            case(symptoms=[QUERY], reviewed_at="2026-07-03T00:00:00Z"),
            expected_revision=1, reason="Correction",
        )
        self.assertEqual(self.guided(before=cutoff), {"status": "no_match", "keys": []})
        self.assertEqual(self.guided(), {"status": "matched", "keys": [COUNTER, SUPPORT]})
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE recovery_actions
                SET retracted_at = now(), retracted_by = 'operator', retraction_reason = 'stale'
                WHERE action_id = %s
                """,
                (incident_id,),
            )
        self.assertEqual(self.guided(), {"status": "no_match", "keys": []})
