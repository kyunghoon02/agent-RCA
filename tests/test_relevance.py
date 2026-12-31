from __future__ import annotations

import unittest

from incident_platform.relevance import assess
from tests.test_incident_memory import (
    HYBRID,
    LeakyRepository,
    as_document,
    case,
    retrieve,
)
from tests.test_knowledge_retrieval import StaticSemanticIndex


class RelevanceTests(unittest.TestCase):
    def test_generic_words_and_verified_status_do_not_create_a_match(self):
        self.assertEqual(
            assess("incident error service", "service incident error", verified=True).decision,
            "reject",
        )
        self.assertEqual(assess("timeout", "request timed out", verified=True).decision, "review")

    def test_bilingual_failure_patterns_and_statuses(self):
        examples = (
            ("DNS 이름 해석 실패", "NXDOMAIN for the API host"),
            ("인증서 오류", "TLS handshake failed"),
            ("결제 응답 코드 503", "HTTP 503 for checkout requests"),
            ("HTTP 5xx responses", "HTTP status 502 from upstream"),
            ("마운트 실패", "FailedMount on deployment"),
        )
        for query, document in examples:
            with self.subTest(query=query, document=document):
                self.assertEqual(assess(query, document).decision, "accept")

    def test_conflicting_patterns_statuses_and_services_override_verification(self):
        examples = (
            ("HTTP 503 and DNS failure", "HTTP 404 and DNS failure", ""),
            ("TLS timeout", "DNS timeout", ""),
            ("service: cart\nTLS failure", "TLS failure", "checkout"),
            ("HTTP 503 on /checkout", "HTTP 503 on /login", ""),
        )
        for query, document, service in examples:
            with self.subTest(query=query, document=document):
                result = assess(query, document, service=service, verified=True)
                self.assertEqual(result.decision, "reject")
                self.assertTrue(result.reasons[0].startswith("conflicting_"))

    def test_component_or_explicit_service_can_corroborate_a_shared_symptom(self):
        self.assertEqual(
            assess("checkout latency", "request latency increased", service="checkout").decision,
            "accept",
        )
        self.assertEqual(
            assess("latency on /checkout", "slow requests to /checkout").decision,
            "accept",
        )
        self.assertEqual(assess("latency", "latency from 400 ms to 500 ms").decision, "review")
        self.assertEqual(assess("500", "500 queued tasks").decision, "reject")

    def test_remediation_and_negated_observations_do_not_supply_matches(self):
        document = "# Slow requests\n\n## Symptoms\nlatency\n\n## Actions\nChecked TLS"
        self.assertEqual(assess("TLS failure", document).decision, "reject")
        self.assertEqual(assess("TLS failure", "no TLS failure").decision, "reject")
        self.assertEqual(assess("OOMKilled", "메모리 부족 없음").decision, "reject")

    def test_review_is_audited_without_ranking_or_returning_the_case(self):
        document = as_document(case())
        semantic = StaticSemanticIndex(())
        run = retrieve(
            LeakyRepository(document, neighbours=(document.metadata["reference_document_id"],)),
            terms=("latency",),
            retrieval_method=HYBRID,
            semantic_index=semantic,
        )
        self.assertEqual(run.references, ())
        self.assertEqual(run.audit["excluded_counts"], {"past_incident_relevance_review": 1})
        self.assertEqual(semantic.calls, [])


if __name__ == "__main__":
    unittest.main()
