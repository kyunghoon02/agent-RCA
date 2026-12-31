from __future__ import annotations

import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from incident_platform.agent_rca import (
    AgentModelRun,
    AgentRCADraft,
    ClaudeMessagesRunner,
    _agent_input,
)
from incident_platform.contracts import validate_contract
from incident_platform.errors import ContractViolation
from incident_platform.fault_localization import (
    association_localization,
    incident_symptom,
    model_view,
    propagation_localization,
)
from incident_platform.knowledge import BoundedKnowledgeRetriever
from incident_platform.reporting import render_markdown
from incident_platform.repository import report_evidence_ids
from incident_platform.sli_reporting import SLIAwareRCAService
from incident_platform.viewer import IncidentViewerQueryService

import tests.test_downstream_collection as downstream
from tests.test_agent_rca import (
    AbstainingFakeRunner,
    PartialProofFakeRunner,
    StaticKnowledgeRepository,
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


def with_korean(draft):
    """Upgrade a fake draft to the bilingual v1.3 contract."""

    draft = copy.deepcopy(dict(draft))
    draft["schema_version"] = "1.3.0"
    if draft["root_cause"] is not None:
        draft["root_cause"]["summary_ko"] = "런타임 상태와 지표가 워크로드 장애를 뒷받침합니다."
    for hypothesis in draft["hypotheses"]:
        hypothesis["summary_ko"] = "호출 측 지연이 오를 때 checkout 응답도 함께 느려졌습니다."
        hypothesis["missing_evidence_ko"] = [
            f"부족한 근거 {index}"
            for index, _ in enumerate(hypothesis["missing_evidence"], start=1)
        ]
    remediation = draft["remediation"]
    remediation["suggestions_ko"] = [
        f"조치 제안 {index}"
        for index, _ in enumerate(remediation["suggestions"], start=1)
    ]
    remediation["verification_conditions_ko"] = [
        "워크로드가 Ready가 되고 알림이 해소됩니다."
        for _ in remediation["verification_conditions"]
    ]
    draft["limitations_ko"] = [
        "Agent는 고정되고 범위가 제한된 Context만 사용했습니다."
        for _ in draft["limitations"]
    ]
    return draft


class BilingualAbstainingRunner(LocalizedAbstainingRunner):
    def __init__(self, change=lambda draft: None) -> None:
        super().__init__()
        self.change = change

    def run(self, invocation):
        model_run = super().run(invocation)
        draft = with_korean(model_run.draft)
        self.change(draft)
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

    def test_split_scores_come_from_the_ranked_path_not_from_a_cycle(self):
        (feature,) = self.features()

        def edge(parent, child, correlation):
            item = copy.deepcopy(feature)
            item["evidence_id"] = f"ev-{parent}-to-{child}"
            item["facts"].update(
                parent={"service": parent, "operation": "call"},
                child={"service": child, "operation": "call"},
                edge_id=f"{parent}-{child}",
                failure_rate_correlation=correlation,
                failure_rate_p_value=0.0,
                latency_anomaly=0.0,
                latency_fluctuation_contribution=0.0,
                latency_correlation=0.0,
            )
            return item

        cycle = [
            edge("frontend", "checkoutservice", 0.80),
            edge("checkoutservice", "orders", 0.90),
            edge("orders", "checkoutservice", 0.99),
        ]
        context = dict(self.context, evidence_ids=[item["evidence_id"] for item in cycle])

        localization = propagation_localization(self.incident, context, cycle)

        self.assertEqual(
            [
                (item["api"]["service"], item["score"], item["failure_rate_score"])
                for item in localization["candidates"]
            ],
            [("orders", 0.90, 0.90), ("checkoutservice", 0.80, 0.80)],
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

    def test_korean_markdown_shows_untranslated_prose_as_written(self):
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
            "> 한글 번역이 없는 분석 문장은 작성된 원문 그대로 표시합니다.",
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

    def test_disabled_model_still_reports_the_propagation_ranking(self):
        run = SLIAwareRCAService(
            self.incidents,
            BoundedKnowledgeRetriever(
                StaticKnowledgeRepository(), utc_now=lambda: self.now
            ),
            None,
        ).run(self.incident_id, context_id=self.context["context_id"])

        self.assertEqual(run.analysis_mode, "deterministic")
        self.assertNotIn("sli_assessment", run.report)
        self.assertEqual(run.report["schema_version"], "1.3.0")
        self.assertEqual(run.report["symptom"], {"sli": "latency"})
        self.assertEqual(
            run.report["fault_localization"],
            propagation_localization(self.incident, self.context, self.evidence),
        )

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


class BilingualReportTests(KRCAContextFixture):
    def run_agent(self, runner):
        return service(self.incidents, runner).run(
            self.incident_id,
            context_id=self.context["context_id"],
            generated_at=self.now,
        )

    def test_korean_prose_is_stored_beside_the_original_and_rendered(self):
        run = self.run_agent(BilingualAbstainingRunner())
        report = run.report
        (hypothesis,) = report["hypotheses"]

        self.assertEqual(report["schema_version"], "1.3.0")
        self.assertEqual(
            hypothesis["summary"],
            "Checkout responses slowed while its caller's latency rose with it.",
        )
        self.assertEqual(
            hypothesis["summary_ko"],
            "호출 측 지연이 오를 때 checkout 응답도 함께 느려졌습니다.",
        )
        self.assertEqual(hypothesis["missing_evidence_ko"], ["부족한 근거 1"])
        self.assertEqual(report["remediation"]["suggestions_ko"], [])
        self.assertEqual(
            report["remediation"]["verification_conditions"],
            [
                "Compare request duration and downstream span times over the same window. "
                "Normal downstream times weaken the downstream slowdown hypothesis.",
                "The workload becomes Ready and the alert resolves.",
            ],
        )
        self.assertEqual(
            report["remediation"]["verification_conditions_ko"],
            [
                "같은 시간 구간의 요청 처리 시간과 하위 호출의 스팬 소요 시간을 비교하세요. "
                "하위 호출 소요 시간이 평소 수준이면 하위 서비스 지연 가능성이 낮습니다.",
                "워크로드가 Ready가 되고 알림이 해소됩니다.",
            ],
        )
        validate_contract("rca-report.schema.json", report)

        # English is unchanged by the Korean prose and carries none of it.
        self.assertNotIn("호출 측", run.markdown)
        self.assertIn(f"### 1. {hypothesis['summary']}", run.markdown)

        korean = render_markdown(report, language="ko")
        self.assertIn(f"### 1. {hypothesis['summary_ko']}", korean)
        self.assertIn("- 부족한 근거: 부족한 근거 1", korean)
        for condition in report["remediation"]["verification_conditions_ko"]:
            self.assertIn(f"- {condition}", korean)
        for condition in report["remediation"]["verification_conditions"]:
            self.assertIn(f"- {condition}", run.markdown)
        self.assertIn("- Agent는 고정되고 범위가 제한된 Context만 사용했습니다.", korean)
        self.assertNotIn(hypothesis["summary"], korean)
        self.assertNotIn("원문 그대로 표시합니다", korean)
        self.assertEqual(len(korean.splitlines()), len(run.markdown.splitlines()))

        detail = IncidentViewerQueryService(self.incidents).get_incident_detail(
            self.incident_id
        )
        validate_contract("viewer-incident-detail.schema.json", detail)
        self.assertEqual(detail["reports"][0]["markdown_ko"], korean)
        self.assertEqual(detail["reports"][0]["markdown"], run.markdown)

    def test_misaligned_translation_is_dropped_not_rejected(self):
        def drop_one(draft):
            draft["hypotheses"][0]["missing_evidence_ko"] = []
            draft["limitations_ko"] = draft["limitations_ko"] + ["짝이 없는 문장"]

        run = self.run_agent(BilingualAbstainingRunner(drop_one))
        (hypothesis,) = run.report["hypotheses"]

        self.assertEqual(self.incidents.get(self.incident_id)["status"], "REPORTED")
        self.assertNotIn("missing_evidence_ko", hypothesis)
        self.assertNotIn("limitations_ko", run.report)
        self.assertIn("summary_ko", hypothesis)
        korean = render_markdown(run.report, language="ko")
        self.assertIn(
            "- 부족한 근거: CPU throttling and rollout history for checkoutservice.",
            korean,
        )
        self.assertIn("> 한글 번역이 없는 분석 문장은 작성된 원문 그대로 표시합니다.", korean)
        self.assertNotIn("짝이 없는 문장", korean)

    def test_current_draft_contract_requires_the_korean_fields(self):
        def forget(draft):
            del draft["hypotheses"][0]["summary_ko"]

        with self.assertRaises(ContractViolation) as raised:
            self.run_agent(BilingualAbstainingRunner(forget))

        self.assertEqual(raised.exception.reason_code, "GATE_DRAFT_CONTRACT_INVALID")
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


class AssociationLocalizationTests(KRCAContextFixture):
    def assessment(self, *hops, leading):
        subject = self.features()[0]["subject"]
        return {
            "outcome": "TIED_HOPS" if len(leading) > 1 else "ASSOCIATED_HOP",
            "sli_kind": "latency",
            "cluster_id": subject["cluster_id"],
            "namespace": subject["namespace"],
            "entrypoint": {"service": "frontend", "operation": "POST"},
            "leading_services": list(leading),
            "hops": [
                {
                    "service": service,
                    "operation": operation,
                    "status": status,
                    "correlation": 0.9,
                    "path": [
                        {"service": "frontend", "operation": "POST"},
                        {"service": service, "operation": operation},
                    ],
                    "evidence_ids": [self.features()[0]["evidence_id"]],
                }
                for service, operation, status in hops
            ],
        }

    def test_each_service_is_ranked_once_and_at_most_three_are_kept(self):
        localization = association_localization(
            self.assessment(
                ("checkoutservice", "PlaceOrder", "ASSOCIATED"),
                ("cartservice", "GetCart", "ASSOCIATED"),
                ("checkoutservice", "Quote", "PROPAGATING"),
                ("shippingservice", "Ship", "PROPAGATING"),
                ("emailservice", "Send", "PROPAGATING"),
                ("adservice", "GetAds", "NOT_DEGRADED"),
                leading=("checkoutservice",),
            ),
            self.context,
        )

        self.assertEqual(
            [
                (item["rank"], item["api"]["service"], item["api"]["operation"])
                for item in localization["candidates"]
            ],
            [
                (1, "checkoutservice", "PlaceOrder"),
                (2, "cartservice", "GetCart"),
                (3, "shippingservice", "Ship"),
            ],
        )
        # A service without a frozen Entity keeps its rank.
        self.assertEqual(
            [item["entity"] and item["entity"]["name"] for item in localization["candidates"]],
            ["checkoutservice", None, None],
        )

    def test_only_the_propagation_method_must_split_its_score(self):
        report = service(self.incidents, LocalizedAbstainingRunner()).run(
            self.incident_id,
            context_id=self.context["context_id"],
            generated_at=self.now,
        ).report
        associated = association_localization(
            self.assessment(
                ("checkoutservice", "PlaceOrder", "ASSOCIATED"),
                leading=("checkoutservice",),
            ),
            self.context,
        )

        validate_contract(
            "rca-report.schema.json", dict(report, fault_localization=associated)
        )
        with self.assertRaises(ContractViolation):
            validate_contract(
                "rca-report.schema.json",
                dict(
                    report,
                    fault_localization=dict(associated, method="krca-api-propagation"),
                ),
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

    def test_adapter_binding_decides_the_symptom_over_the_label(self):
        incident = {"alert": {"labels": {"sli": "latency"}}}

        self.assertEqual(
            incident_symptom(incident, {"sli_kind": "failure_rate"}),
            {"sli": "error-rate"},
        )

    def test_model_output_schema_matches_the_bilingual_draft_contract(self):
        output_format = ClaudeMessagesRunner("offline-schema-check").output_format
        generated = AgentRCADraft.model_json_schema()
        frozen = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "contracts/schemas/agent-rca-draft-v1.3.schema.json"
            ).read_text(encoding="utf-8")
        )

        self.assertIs(output_format["schema"]["additionalProperties"], False)
        self.assertIn("summary_ko", output_format["schema"]["$defs"]["DraftHypothesis"]["required"])
        self.assertEqual(generated["properties"]["schema_version"]["const"], "1.3.0")
        self.assertEqual(set(generated["required"]), set(frozen["required"]))
        for generated_name, frozen_name in (
            ("DraftRootCause", "rootCause"),
            ("DraftHypothesis", "hypothesis"),
            ("DraftRemediation", "remediation"),
        ):
            self.assertEqual(
                set(generated["$defs"][generated_name]["required"]),
                set(frozen["$defs"][frozen_name]["required"]),
            )
        for name in ("suggestions_ko", "verification_conditions_ko"):
            self.assertEqual(
                generated["$defs"]["DraftRemediation"]["properties"][name]["maxItems"],
                frozen["$defs"]["remediation"]["properties"][name]["maxItems"],
            )

    def test_bilingual_draft_without_localization_reports_a_proven_cause(self):
        class BilingualProvenRunner(SuccessfulFakeRunner):
            def run(self, invocation):
                model_run = super().run(invocation)
                return replace(model_run, draft=with_korean(model_run.draft))

        repository, incident_id, context_id = prepared_repository()
        run = service(repository, BilingualProvenRunner()).run(
            incident_id, context_id=context_id
        )

        self.assertEqual(run.report["schema_version"], "1.3.0")
        self.assertEqual(run.report["status"], "conclusive")
        self.assertEqual(run.report["symptom"], {"sli": "unspecified"})
        self.assertIsNone(run.report["fault_localization"])
        self.assertEqual(
            run.report["root_cause"]["summary_ko"],
            "런타임 상태와 지표가 워크로드 장애를 뒷받침합니다.",
        )
        self.assertEqual(run.report["remediation"]["suggestions_ko"], ["조치 제안 1"])
        korean = render_markdown(run.report, language="ko")
        self.assertIn("런타임 상태와 지표가 워크로드 장애를 뒷받침합니다.", korean)
        self.assertIn("- 조치 제안 1", korean)
        self.assertNotIn("원문 그대로 표시합니다", korean)

    def test_platform_added_limitations_stay_aligned_in_both_languages(self):
        class BilingualPartialRunner(PartialProofFakeRunner):
            def run(self, invocation):
                model_run = super().run(invocation)
                return replace(model_run, draft=with_korean(model_run.draft))

        repository, incident_id, context_id = prepared_repository(
            collector_failures=(
                {
                    "collector": "kubernetes",
                    "error": "bounded Event coverage was partial",
                },
            )
        )
        report = (
            service(repository, BilingualPartialRunner())
            .run(incident_id, context_id=context_id)
            .report
        )

        self.assertEqual(len(report["limitations"]), len(report["limitations_ko"]))
        self.assertEqual(
            report["limitations"][-1],
            "One or more Evidence collectors were incomplete.",
        )
        self.assertEqual(
            report["limitations_ko"][-1],
            "하나 이상의 Evidence 수집기가 수집을 완료하지 못했습니다.",
        )
        self.assertNotIn(
            "원문 그대로 표시합니다", render_markdown(report, language="ko")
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
