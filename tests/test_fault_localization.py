from __future__ import annotations

import copy
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from incident_platform.agent_rca import AgentModelRun, _agent_input
from incident_platform.contracts import validate_contract
from incident_platform.errors import ContractViolation
from incident_platform.fault_localization import (
    incident_symptom,
    model_view,
    propagation_localization,
)
from incident_platform.reporting import render_markdown
from incident_platform.repository import report_evidence_ids
from incident_platform.viewer import IncidentViewerQueryService

import tests.test_downstream_collection as downstream
from tests.test_agent_rca import (
    AbstainingFakeRunner,
    SuccessfulFakeRunner,
    prepared_repository,
    service,
)


plain_payload = downstream.payload


def latency_payload(**kwargs):
    alert = plain_payload(**kwargs)
    alert["alerts"][0]["labels"]["sli"] = "latency"
    return alert


class LocalizedAbstainingRunner(AbstainingFakeRunner):
    """Abstain on the cause, and explain the symptom at the localized service."""

    def __init__(self) -> None:
        super().__init__()
        self.invocation = None

    def run(self, invocation):
        self.invocation = invocation
        with patch(
            "tests.test_agent_rca.ENTITY_ID",
            invocation.fault_localization["candidates"][0]["entity"]["entity_id"],
        ):
            model_run = super().run(invocation)
        feature_id = invocation.fault_localization["candidates"][0]["evidence_ids"][0]
        invocation.tool_runtime.inspect_evidence(feature_id)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["hypotheses"][0].update(
            summary="Checkout responses slowed while its caller's latency rose with it.",
            status="competing",
            confidence=0.4,
            supporting_evidence_ids=[feature_id],
            missing_evidence=["CPU throttling and rollout history for checkoutservice."],
        )
        return replace(model_run, draft=draft)


class KRCAContextFixture(unittest.TestCase):
    payload = staticmethod(latency_payload)

    def setUp(self) -> None:
        with patch.object(downstream, "payload", self.payload):
            downstream.DownstreamCollectionTests.setUp(self)
        result = self.worker.process_one()
        self.assertEqual(result["status"], "PROCESSED", result)
        self.context = self.incidents.get_context(result["context_id"])
        self.evidence = self.incidents.list_evidence(self.incident_id)

    def features(self):
        return [
            item
            for item in self.evidence
            if item["facts"].get("feature_set") == "krca-api-edge-v1"
        ]


class PropagationLocalizationTests(KRCAContextFixture):
    def test_ranks_the_downstream_service_from_frozen_feature_evidence(self):
        localization = propagation_localization(self.incident, self.context, self.evidence)

        self.assertEqual(localization["method"], "krca-api-propagation")
        self.assertEqual(localization["status"], "TOP_N_READY")
        self.assertEqual(localization["alerting_api"]["service"], "frontend")
        (candidate,) = localization["candidates"]
        self.assertEqual(candidate["rank"], 1)
        self.assertEqual(candidate["api"]["service"], "checkoutservice")
        self.assertEqual(candidate["entity"]["name"], "checkoutservice")
        self.assertEqual(candidate["entity"]["entity_type"], "Service")
        self.assertGreaterEqual(candidate["score"], 0.8)
        self.assertEqual(
            candidate["score"],
            max(candidate["failure_rate_score"], candidate["latency_score"]),
        )
        self.assertEqual(candidate["path"][0].split("::")[0], "frontend")
        self.assertEqual(candidate["path"][-1].split("::")[0], "checkoutservice")
        self.assertEqual(
            candidate["evidence_ids"],
            [item["evidence_id"] for item in self.features()],
        )

    def test_evidence_outside_the_frozen_context_is_not_used(self):
        context = dict(self.context)
        feature_ids = {item["evidence_id"] for item in self.features()}
        context["evidence_ids"] = [
            item for item in context["evidence_ids"] if item not in feature_ids
        ]

        self.assertIsNone(propagation_localization(self.incident, context, self.evidence))

    def test_unsuspicious_edges_report_no_candidate_instead_of_guessing(self):
        calm = []
        for item in self.evidence:
            item = copy.deepcopy(item)
            if item["facts"].get("feature_set") == "krca-api-edge-v1":
                item["facts"].update(
                    failure_rate_correlation=0.1,
                    failure_rate_p_value=0.9,
                    latency_anomaly=0.1,
                    latency_fluctuation_contribution=0.1,
                    latency_correlation=0.1,
                )
            calm.append(item)

        localization = propagation_localization(self.incident, self.context, calm)

        self.assertEqual(localization["status"], "NO_SUSPICIOUS_DOWNSTREAM")
        self.assertEqual(localization["candidates"], [])

    def test_unusable_features_yield_no_localization(self):
        incomplete = []
        for item in self.evidence:
            item = copy.deepcopy(item)
            if item["facts"].get("feature_set") == "krca-api-edge-v1":
                item["facts"]["result_status"] = "INSUFFICIENT_DATA"
            incomplete.append(item)
        self.assertIsNone(propagation_localization(self.incident, self.context, incomplete))

        other_alert = dict(
            self.incident,
            source_entity=dict(self.incident["source_entity"], name="not-the-caller"),
        )
        self.assertIsNone(
            propagation_localization(other_alert, self.context, self.evidence)
        )

    def test_candidate_without_a_frozen_entity_keeps_its_rank(self):
        context = copy.deepcopy(self.context)
        for path in context["state_paths"]:
            path["entities"] = [
                entity
                for entity in path["entities"]
                if entity.get("name") != "checkoutservice"
            ]
        context["source_entity"] = next(
            entity
            for path in self.context["state_paths"]
            for entity in path["entities"]
            if entity.get("name") == "frontend"
        )

        (candidate,) = propagation_localization(self.incident, context, self.evidence)["candidates"]

        self.assertEqual(candidate["rank"], 1)
        self.assertIsNone(candidate["entity"])
        self.assertEqual(candidate["api"]["service"], "checkoutservice")

    def test_model_view_names_only_claimable_entities_and_catalog_refs(self):
        localization = propagation_localization(self.incident, self.context, self.evidence)
        entity_id = localization["candidates"][0]["entity"]["entity_id"]
        feature_id = localization["candidates"][0]["evidence_ids"][0]

        claimable = model_view(
            localization,
            claimable_entity_ids={entity_id},
            candidate_ref_by_evidence_id={feature_id: "E7"},
        )["candidates"][0]
        self.assertEqual(claimable["entity_id"], entity_id)
        self.assertEqual(claimable["candidate_refs"], ["E7"])
        self.assertNotIn("evidence_ids", claimable)
        self.assertNotIn("entity", claimable)

        hidden = model_view(
            localization, claimable_entity_ids=set(), candidate_ref_by_evidence_id={}
        )["candidates"][0]
        self.assertIsNone(hidden["entity_id"])
        self.assertEqual(hidden["candidate_refs"], [])
        self.assertIsNone(
            model_view(None, claimable_entity_ids=set(), candidate_ref_by_evidence_id={})
        )


class LocalizedReportTests(KRCAContextFixture):
    def run_agent(self, runner):
        return service(self.incidents, runner).run(
            self.incident_id,
            context_id=self.context["context_id"],
            generated_at=self.now,
        )

    def test_unproven_cause_still_reports_where_and_ranked_hypotheses(self):
        runner = LocalizedAbstainingRunner()
        run = self.run_agent(runner)
        report = run.report

        self.assertEqual(report["schema_version"], "1.3.0")
        self.assertEqual(report["status"], "inconclusive")
        self.assertIsNone(report["root_cause"])
        self.assertEqual(report["remediation"]["suggestions"], [])
        self.assertEqual(report["symptom"], {"sli": "latency"})
        self.assertEqual(
            report["fault_localization"],
            propagation_localization(self.incident, self.context, self.evidence),
        )
        (hypothesis,) = report["hypotheses"]
        self.assertIsNone(hypothesis["cause_id"])
        self.assertEqual(hypothesis["status"], "competing")
        self.assertEqual(hypothesis["entity"]["name"], "checkoutservice")
        self.assertTrue(hypothesis["missing_evidence"])
        validate_contract("rca-report.schema.json", report)
        self.assertTrue(
            set(report["fault_localization"]["candidates"][0]["evidence_ids"])
            <= report_evidence_ids(report)
        )

        self.assertIn("No single root cause was proven.", run.markdown)
        self.assertIn("Breached indicator: `latency`", run.markdown)
        self.assertIn("### Candidate 1: `checkoutservice`", run.markdown)
        self.assertIn("not a proven cause", run.markdown)

        detail = IncidentViewerQueryService(self.incidents).get_incident_detail(
            self.incident_id
        )
        self.assertEqual(detail["reports"][0]["report"], report)
        self.assertEqual(detail["reports"][0]["markdown"], run.markdown)

    def test_korean_markdown_translates_fixed_wording_and_nothing_else(self):
        run = self.run_agent(LocalizedAbstainingRunner())
        korean = render_markdown(run.report, language="ko")

        self.assertEqual(render_markdown(run.report), run.markdown)
        for expected in (
            "단일 근본 원인이 증명되지 않았습니다.",
            "위반된 지표: `latency`",
            "## 진원지 후보",
            "후보는 조사할 위치이며 증명된 원인이 아닙니다.",
            "### 후보 1: `checkoutservice`",
            "- 전파 경로: `frontend::POST` → `checkoutservice::PlaceOrder`",
            "- 원인 분류 ID: 미등록",
            "- 반박하는 Evidence: 없음",
            "분석 중 작성된 문장은 원문 그대로 표시합니다.",
        ):
            self.assertIn(expected, korean)
        # Identifiers, enum values and analysis prose stay as the Report holds them.
        hypothesis = run.report["hypotheses"][0]
        self.assertIn(f"### 1. {hypothesis['summary']}", korean)
        self.assertIn("- 상태: `competing`", korean)
        self.assertIn(hypothesis["supporting_evidence_ids"][0], korean)
        # Both renderings carry the same lines in the same order.
        self.assertEqual(
            len(korean.splitlines()) - 2, len(run.markdown.splitlines())
        )

        detail = IncidentViewerQueryService(self.incidents).get_incident_detail(
            self.incident_id
        )
        self.assertEqual(detail["reports"][0]["markdown_ko"], korean)
        with self.assertRaises(ValueError):
            render_markdown(run.report, language="ja")

    def test_model_receives_the_symptom_and_the_localization(self):
        runner = LocalizedAbstainingRunner()
        self.run_agent(runner)
        model_input = json.loads(_agent_input(runner.invocation))

        self.assertEqual(model_input["symptom"], {"sli": "latency"})
        (candidate,) = model_input["fault_localization"]["candidates"]
        self.assertIn(
            candidate["entity_id"],
            model_input["hard_rules"]["allowed_claim_entity_ids"],
        )
        catalog_refs = {
            item["candidate_ref"]
            for item in model_input["investigation_view"]["candidate_evidence_catalog"]
        }
        self.assertTrue(candidate["candidate_refs"])
        self.assertTrue(set(candidate["candidate_refs"]) <= catalog_refs)

    def test_localization_never_stands_in_for_a_root_cause(self):
        class ClaimsTheLocalizedService(LocalizedAbstainingRunner):
            def run(self, invocation):
                model_run = super().run(invocation)
                draft = copy.deepcopy(dict(model_run.draft))
                leading = draft["hypotheses"][0]
                leading.update(
                    cause_id="kubernetes.container-oomkilled", status="supported"
                )
                draft["decision"] = "CONCLUSIVE"
                draft["root_cause"] = {
                    "cause_id": leading["cause_id"],
                    "summary": "The localized service is the root cause.",
                    "entity_id": leading["entity_id"],
                    "supporting_evidence_ids": leading["supporting_evidence_ids"],
                    "contradicting_evidence_ids": [],
                    "reference_document_ids": leading["reference_document_ids"],
                }
                return replace(model_run, draft=draft)

        with self.assertRaises(ContractViolation) as raised:
            self.run_agent(ClaimsTheLocalizedService())

        self.assertEqual(raised.exception.reason_code, "GATE_PROOF_INSUFFICIENT")
        self.assertEqual(self.incidents.get(self.incident_id)["status"], "FAILED")


class UndeclaredSymptomTests(KRCAContextFixture):
    payload = staticmethod(plain_payload)

    def test_localization_alone_still_uses_the_localized_report_contract(self):
        run = service(self.incidents, LocalizedAbstainingRunner()).run(
            self.incident_id,
            context_id=self.context["context_id"],
            generated_at=self.now,
        )

        self.assertEqual(run.report["schema_version"], "1.3.0")
        self.assertEqual(run.report["symptom"], {"sli": "unspecified"})
        self.assertEqual(
            run.report["fault_localization"]["candidates"][0]["api"]["service"],
            "checkoutservice",
        )


class SymptomAndContractTests(unittest.TestCase):
    def test_symptom_is_only_what_the_alert_declared(self):
        def incident(labels):
            return {"alert": {"labels": labels}}

        self.assertEqual(incident_symptom(incident({"sli": "latency"})), {"sli": "latency"})
        self.assertEqual(
            incident_symptom(incident({"sli": "error-rate"})), {"sli": "error-rate"}
        )
        self.assertEqual(
            incident_symptom(incident({"sli": "made-up"})), {"sli": "unspecified"}
        )
        self.assertEqual(
            incident_symptom(incident({"alertname": "SlowResponses"})),
            {"sli": "unspecified"},
        )

    def test_report_without_symptom_or_localization_keeps_its_contract(self):
        repository, incident_id, context_id = prepared_repository()
        run = service(repository, SuccessfulFakeRunner()).run(
            incident_id, context_id=context_id
        )

        self.assertEqual(run.report["schema_version"], "1.1.0")
        self.assertNotIn("symptom", run.report)
        self.assertNotIn("fault_localization", run.report)
        self.assertNotIn("## Fault localization", run.markdown)

        with self.assertRaises(ContractViolation):
            validate_contract(
                "rca-report.schema.json",
                dict(run.report, symptom={"sli": "latency"}),
            )
        localized = dict(run.report, schema_version="1.3.0", symptom={"sli": "latency"})
        with self.assertRaises(ContractViolation):
            validate_contract("rca-report.schema.json", localized)
        validate_contract(
            "rca-report.schema.json", dict(localized, fault_localization=None)
        )


if __name__ == "__main__":
    unittest.main()
