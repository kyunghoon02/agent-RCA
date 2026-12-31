import copy
import unittest
from dataclasses import replace
from unittest.mock import patch

from incident_platform.common_guidance import append_follow_up_checks, suggest
from incident_platform.reporting import render_markdown
from test_agent_rca import NOW, SuccessfulFakeRunner, prepared_repository, service
import test_sli_rca_pipeline as sli_fixture


class CommonGuidanceTests(unittest.TestCase):
    def test_matches_bilingual_signals_and_returns_only_fixed_checks(self):
        for signal, expected in (
            ("DBConnectionPoolSaturation", "pool checkout"),
            ("OOMKilled", "OOM"),
            ("DNS lookup failures", "resolver"),
            ("인증 오류", "401/403"),
            ("HTTP 5xx spike", "HTTP statuses"),
            ("응답 시간 지연", "request duration"),
        ):
            with self.subTest(signal=signal):
                checks = suggest(f"{signal} secret-value-123")
                self.assertTrue(any(expected in item for item in checks), checks)
                self.assertNotIn("secret-value-123", " ".join(checks))
        self.assertEqual(suggest("unclassified incident"), ())
        self.assertEqual(len(suggest("connection pool OOM DNS HTTP 5xx latency")), 3)

    def test_history_keeps_a_bounded_follow_up_and_review(self):
        report = {
            "schema_version": "1.3.0",
            "root_cause": None,
            "hypotheses": [],
            "remediation": {
                "suggestions": [],
                "verification_conditions": ["Existing check"],
                "verification_conditions_ko": ["기존 점검"],
            },
        }
        original = copy.deepcopy(report)
        options = {
            "incident": {"alert": {"name": "OOMKilled DNS Latency"}},
            "evidence": (),
            "has_past_incidents": True,
            "past_incident_relevance_review": True,
        }
        self.assertTrue(append_follow_up_checks(report, **options))
        self.assertFalse(append_follow_up_checks(report, **options))
        conditions = report["remediation"].pop("verification_conditions")
        korean = report["remediation"].pop("verification_conditions_ko")
        self.assertEqual(len(conditions), 3)
        self.assertEqual(len(korean), 3)
        self.assertIn("error signature", conditions[1])
        self.assertIn("오류 패턴", korean[1])
        self.assertEqual(conditions[-1], "Existing check")
        self.assertEqual(korean[-1], "기존 점검")
        for field in ("verification_conditions", "verification_conditions_ko"):
            del original["remediation"][field]
        self.assertEqual(report, original)

    def test_model_report_persists_guidance_after_evidence_gate(self):
        repository, incident_id, context_id = prepared_repository()
        rca = service(repository, SuccessfulFakeRunner())
        retrieve = rca._retrieve

        def retrieve_with_review(*args, **kwargs):
            run = retrieve(*args, **kwargs)
            return replace(
                run,
                audit={
                    **run.audit,
                    "excluded_counts": {"past_incident_relevance_review": 1},
                },
            )

        with patch.object(rca, "_retrieve", side_effect=retrieve_with_review):
            run = rca.run(incident_id, context_id=context_id, generated_at=NOW)
        self.assertEqual(run.report["status"], "conclusive")
        self.assertNotIn("past_incidents", run.report)
        markdown = repository.get_report_markdown(run.report["report_id"])
        self.assertIn("Compare memory usage", markdown)
        self.assertIn("error signature", markdown)
        self.assertNotIn("error signature", run.report["root_cause"]["summary"])

    def test_guidance_preserves_recovery_conditions_at_capacity(self):
        english = [str(index) * 1000 for index in range(9)]
        korean = [f"{index} " + "가" * 998 for index in range(9)]
        remediation = {
            "verification_conditions": english.copy(),
            "verification_conditions_ko": korean.copy(),
        }
        report = {"schema_version": "1.3.0", "remediation": remediation}
        options = {
            "incident": {"alert": {"name": "OOMKilled DNS Latency"}},
            "evidence": (),
            "has_past_incidents": False,
            "past_incident_relevance_review": True,
        }
        self.assertTrue(append_follow_up_checks(report, **options))
        conditions = remediation["verification_conditions"]
        translations = remediation["verification_conditions_ko"]
        self.assertEqual(conditions[1:], english)
        self.assertEqual(translations[1:], korean)
        self.assertIn("error signature", conditions[0])
        self.assertIn("오류 패턴", translations[0])
        self.assertTrue(all(0 < len(item) <= 1000 for item in conditions + translations))
        self.assertFalse(append_follow_up_checks(report, **options))

    def test_model_free_sli_worker_persists_bilingual_checks(self):
        pipeline = sli_fixture.SLIRCAPipelineTests()
        pipeline.setUp()
        self.addCleanup(pipeline.doCleanups)
        telemetry = sli_fixture.healthy_telemetry()
        telemetry[("storefront", "latency")] = sli_fixture.step(120.0, 1000.0)
        report = pipeline.report_for(telemetry, sli_fixture.LATENCY_ALERT)
        pipeline.assert_no_proof(report)
        markdown = pipeline.incidents.get_report_markdown(report["report_id"])
        self.assertIn("Compare request duration", markdown)
        self.assertIn("하위 호출의 스팬", render_markdown(report, language="ko"))
