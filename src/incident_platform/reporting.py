"""Schema-valid Fast Path RCA artifacts built only from collected Evidence."""

from __future__ import annotations

import copy
import hashlib
import html
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .contracts import validate_contract
from .deterministic import DeterministicDecision, RuleEvaluation
from .errors import ContractViolation
from .fault_localization import ASSOCIATION_METHOD, attach_localization
from .network_policy import NETWORK_POLICY_CAUSE
from .repository import report_evidence_ids
from .service_changes import NO_BASELINE_LOGS, format_change_value
from .sli import (
    apply_sli_assessment,
    describe_hop,
    describe_impact,
)


_FAILED_COLLECTOR_STATUSES = frozenset({"PARTIAL", "FAILED", "TIMED_OUT"})

_REMEDIATION_CATALOG = {
    "network.policy-denied-dependency": {
        "suggestions": ("Review policies affecting the registered dependency through the deployment source of truth; do not remove policies blindly.",),
        "verification_conditions": ("The registered caller RPC succeeds and matching policy denials stop during a reviewed recovery window.",),
    },
    "kubernetes.container-oomkilled": {
        "suggestions": (
            "Review the workload memory request and limit, then apply an approved "
            "change through the deployment source of truth.",
        ),
        "verification_conditions": (
            "The affected Pod remains Ready without another OOMKilled termination.",
            "Memory working set remains below the declared threshold during the recovery window.",
            "The originating alert resolves.",
        ),
    },
    "kubernetes.image-pull-failure": {
        "suggestions": (
            "Correct the image reference or registry access through the deployment "
            "source of truth.",
        ),
        "verification_conditions": (
            "The configured image can be pulled by the affected node.",
            "The affected workload rollout becomes Ready.",
            "The originating alert resolves.",
        ),
    },
    "kubernetes.missing-configmap": {
        "suggestions": (
            "Restore the reviewed ConfigMap through the deployment source of truth.",
        ),
        "verification_conditions": (
            "The required ConfigMap exists in the affected namespace.",
            "The affected workload becomes Ready.",
            "The originating alert resolves.",
        ),
    },
}


@dataclass(frozen=True)
class FastPathArtifacts:
    """One immutable Context Package plus its JSON and Markdown RCA report."""

    context: Dict[str, Any]
    report: Dict[str, Any]
    markdown: str


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("generated_at must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _stable_id(prefix: str, value: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:24]}"


def _unique(values: Sequence[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _collector_failures(incident: Mapping[str, Any]) -> Tuple[Dict[str, str], ...]:
    failures = []
    for status in incident.get("collector_statuses", []):
        if status.get("status") not in _FAILED_COLLECTOR_STATUSES:
            continue
        error = status.get("error") or f"collector ended as {status.get('status')}"
        failures.append({"collector": status["collector"], "error": error})
    return tuple(failures)


def _entity_for_ids(
    evidence_by_id: Mapping[str, Mapping[str, Any]],
    evidence_ids: Sequence[str],
    fallback: Mapping[str, Any],
) -> Dict[str, Any]:
    for evidence_id in evidence_ids:
        item = evidence_by_id.get(evidence_id)
        if item is not None:
            return copy.deepcopy(dict(item["subject"]))
    return copy.deepcopy(dict(fallback))


def _evaluation_evidence_ids(evaluation: RuleEvaluation) -> Tuple[str, ...]:
    return _unique(tuple(evaluation.supporting_evidence_ids))


class FastPathReportBuilder:
    """Build a deterministic report without LLM or additional tool calls.

    The builder freezes all provided Evidence into a namespace-fallback Context
    Package. Every Evidence reference in the report is checked against that
    package before the artifacts are returned.
    """

    def build(
        self,
        *,
        incident: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        decision: DeterministicDecision,
        generated_at: Optional[datetime] = None,
    ) -> FastPathArtifacts:
        frozen_at = generated_at or datetime.now(timezone.utc)
        timestamp = _format_time(frozen_at)
        incident_copy = copy.deepcopy(dict(incident))
        validate_contract("incident.schema.json", incident_copy)
        if decision.status not in {"PROVEN", "ABSTAIN", "AMBIGUOUS"}:
            raise ContractViolation(
                f"unsupported deterministic decision status: {decision.status}"
            )

        evidence_by_id = self._validate_evidence(
            incident_copy["incident_id"], evidence
        )
        self._validate_decision_references(decision, evidence_by_id)

        context = self._build_context(
            incident_copy,
            tuple(evidence_by_id.values()),
            decision,
            timestamp,
        )
        report = self._build_report(
            incident_copy,
            context,
            evidence_by_id,
            decision,
            timestamp,
        )
        self._validate_cross_references(context, report)
        return FastPathArtifacts(
            context=copy.deepcopy(context),
            report=copy.deepcopy(report),
            markdown=render_markdown(report),
        )

    def build_for_context(
        self,
        *,
        incident: Mapping[str, Any],
        context: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        decision: DeterministicDecision,
        generated_at: datetime,
        minimum_context_completeness: float,
        symptom: Mapping[str, str],
        fault_localization: Optional[Mapping[str, Any]],
        sli_assessment: Optional[Mapping[str, Any]] = None,
        limitations: Sequence[str] = (),
        past_incidents: Sequence[Mapping[str, Any]] = (),
    ) -> Tuple[Dict[str, Any], str]:
        """Report on an already frozen Context without changing or widening it."""

        evidence_by_id = self._validate_evidence(incident["incident_id"], evidence)
        self._validate_decision_references(decision, evidence_by_id)
        report = self._build_report(
            incident, context, evidence_by_id, decision, _format_time(generated_at)
        )
        # A model may have run and failed, so do not repeat the Fast Path claim.
        report["limitations"][0] = (
            "This report used deterministic rules only and contains no model output."
        )
        completeness = context["localization"]["context_completeness"]
        if (
            report["status"] == "conclusive"
            and completeness < minimum_context_completeness
        ):
            report["status"] = "partial"
            report["limitations"].append(
                "Context completeness is below the minimum for a conclusive result."
            )
        report["limitations"].extend(limitations)
        attach_localization(report, symptom, fault_localization)
        if sli_assessment is not None:
            # Two simultaneously proven rules stay ahead of statistical hops.
            apply_sli_assessment(
                report,
                sli_assessment,
                context,
                hops_first=decision.status != "AMBIGUOUS",
            )
        attach_past_incidents(report, past_incidents)
        report["report_id"] = _stable_id(
            "rpt", {"base": report["report_id"], "generated_at": report["generated_at"]}
        )
        validate_contract("rca-report.schema.json", report)
        self._validate_cross_references(context, report)
        return report, render_markdown(report)

    @staticmethod
    def _validate_evidence(
        incident_id: str,
        evidence: Sequence[Mapping[str, Any]],
    ) -> Dict[str, Dict[str, Any]]:
        if not evidence:
            raise ContractViolation("Fast Path report requires at least one Evidence item")
        by_id: Dict[str, Dict[str, Any]] = {}
        for item in evidence:
            candidate = copy.deepcopy(dict(item))
            validate_contract("evidence-item.schema.json", candidate)
            if candidate["incident_id"] != incident_id:
                raise ContractViolation(
                    "Evidence incident_id does not match Fast Path Incident"
                )
            evidence_id = candidate["evidence_id"]
            previous = by_id.get(evidence_id)
            if previous is not None and previous != candidate:
                raise ContractViolation(
                    f"duplicate evidence_id has conflicting content: {evidence_id}"
                )
            by_id[evidence_id] = candidate
        return by_id

    @staticmethod
    def _validate_decision_references(
        decision: DeterministicDecision,
        evidence_by_id: Mapping[str, Mapping[str, Any]],
    ) -> None:
        referenced = list(decision.supporting_evidence_ids)
        for evaluation in decision.evaluations:
            referenced.extend(evaluation.supporting_evidence_ids)
        unknown = sorted(set(referenced) - set(evidence_by_id))
        if unknown:
            raise ContractViolation(
                f"deterministic decision references unknown Evidence: {unknown}"
            )

    @staticmethod
    def _build_context(
        incident: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        decision: DeterministicDecision,
        timestamp: str,
    ) -> Dict[str, Any]:
        source_entity = copy.deepcopy(dict(incident["source_entity"]))
        subjects = [source_entity] + [dict(item["subject"]) for item in evidence]
        canonical_subjects = {
            json.dumps(subject, sort_keys=True, separators=(",", ":")): subject
            for subject in subjects
        }
        namespaces = _unique(
            tuple(
                subject["namespace"]
                for subject in canonical_subjects.values()
                if subject.get("namespace")
            )
        )
        if not namespaces:
            raise ContractViolation("Fast Path context requires a namespace")
        entity_uids = _unique(
            tuple(
                subject["uid"]
                for subject in canonical_subjects.values()
                if subject.get("uid")
            )
        )
        evidence_ids = tuple(item["evidence_id"] for item in evidence)
        failures = _collector_failures(incident)
        statuses = incident.get("collector_statuses", [])
        succeeded = sum(
            status.get("status") == "SUCCEEDED" for status in statuses
        )
        partial = sum(status.get("status") == "PARTIAL" for status in statuses)
        completeness = (
            (succeeded + (0.5 * partial)) / len(statuses) if statuses else 1.0
        )
        end = (
            incident["window"].get("recovery_end")
            or incident["window"].get("incident_end")
            or timestamp
        )
        context_identity = {
            "incident_id": incident["incident_id"],
            "frozen_at": timestamp,
            "evidence_ids": evidence_ids,
            "collector_failures": failures,
        }
        context = {
            "schema_version": "1.0.0",
            "context_id": _stable_id("ctx", context_identity),
            "incident_id": incident["incident_id"],
            "frozen_at": timestamp,
            "source_entity": source_entity,
            "scope": {
                "namespaces": list(namespaces),
                "entity_uids": list(entity_uids),
                "metapaths": [],
                "time_window": {
                    "start": incident["window"]["baseline_start"],
                    "end": end,
                },
                "max_entities": max(1, len(canonical_subjects)),
            },
            "state_paths": [],
            "evidence_ids": list(evidence_ids),
            "recent_change_evidence_ids": [],
            "missing_evidence": [
                {"source": "deterministic-rule", "reason": requirement}
                for requirement in decision.missing_requirements
            ],
            "collector_failures": list(failures),
            "localization": {
                "strategy": "namespace-fallback",
                "candidate_entities_before": len(canonical_subjects),
                "candidate_entities_after": len(canonical_subjects),
                "context_completeness": completeness,
            },
        }
        validate_contract("context-package.schema.json", context)
        return context

    def _build_report(
        self,
        incident: Mapping[str, Any],
        context: Mapping[str, Any],
        evidence_by_id: Mapping[str, Mapping[str, Any]],
        decision: DeterministicDecision,
        timestamp: str,
    ) -> Dict[str, Any]:
        hypotheses = self._build_hypotheses(
            incident, evidence_by_id, decision
        )
        root_cause = None
        if decision.status == "PROVEN":
            assert decision.statement is not None
            assert decision.root_cause_id is not None
            root_cause = {
                "cause_id": decision.root_cause_id,
                "summary": decision.statement,
                "entity": _entity_for_ids(
                    evidence_by_id,
                    decision.supporting_evidence_ids,
                    incident["source_entity"],
                ),
                "supporting_evidence_ids": list(
                    _unique(decision.supporting_evidence_ids)
                ),
                "reference_document_ids": [],
            }

        failures = context["collector_failures"]
        if failures or decision.root_cause_id == NETWORK_POLICY_CAUSE:
            status = "partial"
        elif decision.status == "PROVEN":
            status = "conclusive"
        else:
            status = "inconclusive"

        remediation = self._remediation(decision)
        limitations = [
            "This Fast Path report used deterministic rules and made no LLM calls.",
            "Confidence values encode deterministic rule status and are not calibrated probabilities.",
            "Remediation is advisory; the read-only platform does not modify Kubernetes resources.",
        ]
        limitations.extend(
            f"Collector {failure['collector']} was incomplete: {failure['error']}"
            for failure in failures
        )
        if decision.root_cause_id == NETWORK_POLICY_CAUSE:
            limitations.append("Hubble retention is unknown; aggregate RPC errors do not establish a unique policy object or individual HTTP-request cause.")
        if decision.status == "ABSTAIN":
            limitations.append(
                "The available Evidence did not satisfy a complete deterministic rule."
            )
        elif decision.status == "AMBIGUOUS":
            limitations.append(
                "Multiple deterministic rules were proven; no single root cause was selected."
            )

        report_identity = {
            "incident_id": incident["incident_id"],
            "context_id": context["context_id"],
            "decision_status": decision.status,
            "root_cause_id": decision.root_cause_id,
            "evidence_ids": context["evidence_ids"],
        }
        report = {
            "schema_version": "1.2.0" if any(
                item.get("cause_id") == NETWORK_POLICY_CAUSE for item in hypotheses
            ) else "1.1.0",
            "report_id": _stable_id("rpt", report_identity),
            "incident_id": incident["incident_id"],
            "context_id": context["context_id"],
            "path": "fast",
            "status": status,
            "generated_at": timestamp,
            "root_cause": root_cause,
            "hypotheses": hypotheses,
            "remediation": remediation,
            "budget": {
                "applicable": False,
                "llm_calls": 0,
                "tool_calls": 0,
                "tree_depth": 0,
                "wall_time_ms": 0,
                "exhausted": False,
            },
            "read_only": True,
            "limitations": limitations,
        }
        validate_contract("rca-report.schema.json", report)
        return report

    @staticmethod
    def _build_hypotheses(
        incident: Mapping[str, Any],
        evidence_by_id: Mapping[str, Mapping[str, Any]],
        decision: DeterministicDecision,
    ) -> list[Dict[str, Any]]:
        if decision.status == "PROVEN":
            assert decision.statement is not None
            return [
                {
                    "rank": 1,
                    "cause_id": decision.root_cause_id,
                    "summary": decision.statement,
                    "entity": _entity_for_ids(
                        evidence_by_id,
                        decision.supporting_evidence_ids,
                        incident["source_entity"],
                    ),
                    "confidence": 1.0,
                    "status": "supported",
                    "supporting_evidence_ids": list(
                        _unique(decision.supporting_evidence_ids)
                    ),
                    "contradicting_evidence_ids": [],
                    "reference_document_ids": [],
                    "missing_evidence": [],
                }
            ]

        if decision.status == "AMBIGUOUS":
            competing = [
                evaluation
                for evaluation in decision.evaluations
                if evaluation.status == "PROVEN"
            ]
            return [
                {
                    "rank": rank,
                    "cause_id": evaluation.rule_id,
                    "summary": evaluation.statement,
                    "entity": _entity_for_ids(
                        evidence_by_id,
                        evaluation.supporting_evidence_ids,
                        incident["source_entity"],
                    ),
                    "confidence": 1.0,
                    "status": "competing",
                    "supporting_evidence_ids": list(
                        _evaluation_evidence_ids(evaluation)
                    ),
                    "contradicting_evidence_ids": [],
                    "reference_document_ids": [],
                    "missing_evidence": list(decision.missing_requirements),
                }
                for rank, evaluation in enumerate(competing, start=1)
            ]

        insufficient = [
            evaluation
            for evaluation in decision.evaluations
            if evaluation.status == "INSUFFICIENT"
        ]
        if insufficient:
            return [
                {
                    "rank": rank,
                    "cause_id": evaluation.rule_id,
                    "summary": evaluation.statement,
                    "entity": _entity_for_ids(
                        evidence_by_id,
                        evaluation.supporting_evidence_ids,
                        incident["source_entity"],
                    ),
                    "confidence": 0.0,
                    "status": "unresolved",
                    "supporting_evidence_ids": list(
                        _evaluation_evidence_ids(evaluation)
                    ),
                    "contradicting_evidence_ids": [],
                    "reference_document_ids": [],
                    "missing_evidence": list(evaluation.missing_requirements),
                }
                for rank, evaluation in enumerate(insufficient, start=1)
            ]

        return [
            {
                "rank": 1,
                "cause_id": None,
                "summary": "No deterministic failure signature matched the available Evidence.",
                "entity": copy.deepcopy(dict(incident["source_entity"])),
                "confidence": 0.0,
                "status": "unresolved",
                "supporting_evidence_ids": [],
                "contradicting_evidence_ids": [],
                "reference_document_ids": [],
                "missing_evidence": list(decision.missing_requirements),
            }
        ]

    @staticmethod
    def _remediation(decision: DeterministicDecision) -> Dict[str, Any]:
        if decision.status == "PROVEN" and decision.root_cause_id:
            catalog_item = _REMEDIATION_CATALOG.get(decision.root_cause_id)
            if catalog_item is not None:
                return {
                    "suggestions": list(catalog_item["suggestions"]),
                    "verification_conditions": list(
                        catalog_item["verification_conditions"]
                    ),
                }
            return {
                "suggestions": [
                    "Review the proven condition and apply only an operator-approved "
                    "change through the source of truth."
                ],
                "verification_conditions": [
                    "The proven condition clears and the originating alert resolves."
                ],
            }
        return {
            "suggestions": [],
            "verification_conditions": [
                "Collect the missing Evidence and rerun deterministic checks before remediation."
            ],
        }

    @staticmethod
    def _validate_cross_references(
        context: Mapping[str, Any], report: Mapping[str, Any]
    ) -> None:
        unknown = sorted(report_evidence_ids(report) - set(context["evidence_ids"]))
        if unknown:
            raise ContractViolation(
                f"RCA Report references Evidence outside Context Package: {unknown}"
            )


def _markdown_text(value: Any) -> str:
    return html.escape(" ".join(str(value).split()), quote=False)


def _markdown_list(values: Sequence[str], *, empty: str = "None") -> list[str]:
    if not values:
        return [f"- {empty}"]
    return [f"- {_markdown_text(value)}" for value in values]


def _markdown_entity(entity: Mapping[str, Any]) -> str:
    if "entity_id" in entity:
        return "/".join(
            _markdown_text(entity[key])
            for key in ("domain", "entity_type", "name")
        )
    namespace = entity.get("namespace") or "cluster"
    return "/".join(
        _markdown_text(value)
        for value in (entity["kind"], namespace, entity["name"])
    )


_MARKDOWN_LABELS: Dict[str, Dict[str, str]] = {
    "en": {
        "incident": "Incident",
        "path": "Path",
        "status": "Status",
        "generated_at": "Generated at",
        "user_impact": "User-facing impact",
        "assessment": "Assessment",
        "alert": "Alert",
        "causality_verified": "Causality verified",
        "call_path_hops": "Call-path hops, most plausible first",
        "changes": "What else changed, closest before the regression first",
        "changes_note": (
            "Timing only. A change that began before the regression is a clue to "
            "follow, not a proven cause."
        ),
        "change_before": "{seconds:.0f}s before the regression",
        "change_after": "{seconds:.0f}s after the regression",
        "change_together": "together with the regression",
        "change_from": "from {onset}",
        "change_no_baseline_logs": "no log lines in the baseline period",
        "incomplete_changes": "Not compared, or compared with incomplete data",
        "root_cause": "Root cause",
        "no_root_cause": "No single root cause was proven.",
        "taxonomy_id": "Taxonomy ID",
        "unregistered": "Unregistered",
        "affected_entity": "Affected entity",
        "supporting_evidence": "Supporting Evidence",
        "contradicting_evidence": "Contradicting Evidence",
        "operational_references": "Operational References",
        "missing_evidence": "Missing Evidence",
        "none": "None",
        "symptom": "Symptom",
        "breached_indicator": "Breached indicator",
        "fault_localization": "Fault localization",
        "localization_note": (
            "Propagation ranking of where the symptom originates. A candidate "
            "is a place to investigate, not a proven cause."
        ),
        "association_note": (
            "Services that regressed from their pre-incident baseline together "
            "with the alerting API. A candidate is a place to investigate, not "
            "a proven cause."
        ),
        "method": "Method",
        "alerting_api": "Alerting API",
        "result": "Result",
        "candidate": "Candidate",
        "entity": "Entity",
        "entity_not_frozen": "Not in the frozen Context",
        "tied": "tied",
        "association_score": "Correlation with the alerting API",
        "propagation_score": "Propagation score",
        "propagation_path": "Path",
        "failure_rate": "failure rate",
        "latency": "latency",
        "localization_evidence": "Evidence",
        "no_candidate": "No downstream candidate was retained.",
        "hypotheses": "Hypotheses",
        "past_incidents": "Similar past Incidents (reference only)",
        "past_incidents_note": (
            "Reviewed cases of the same service and environment. They are not "
            "Evidence for this Incident, and their causes may not apply."
        ),
        "occurred_at": "occurred at",
        "outcome": "outcome",
        "confidence": "Confidence encoding",
        "remediation": "Advisory remediation",
        "recovery": "Recovery verification",
        "limitations": "Limitations",
    },
    "ko": {
        "incident": "Incident",
        "path": "분석 경로",
        "status": "상태",
        "generated_at": "생성 시각",
        "user_impact": "사용자 영향",
        "assessment": "평가 결과",
        "alert": "Alert",
        "causality_verified": "인과관계 검증 여부",
        "call_path_hops": "호출 경로 구간 (가능성이 높은 순)",
        "changes": "함께 바뀐 것 (악화 직전에 바뀐 순)",
        "changes_note": (
            "시점만 비교한 결과입니다. 악화보다 먼저 바뀐 것은 따라가 볼 단서이며 "
            "증명된 원인이 아닙니다."
        ),
        "change_before": "악화 {seconds:.0f}초 전부터",
        "change_after": "악화 {seconds:.0f}초 뒤부터",
        "change_together": "악화와 동시에",
        "change_from": "{onset}부터",
        "change_no_baseline_logs": "기준 구간에 log 없음",
        "incomplete_changes": "비교하지 못했거나 자료가 부족한 항목",
        "root_cause": "근본 원인",
        "no_root_cause": "단일 근본 원인이 증명되지 않았습니다.",
        "taxonomy_id": "원인 분류 ID",
        "unregistered": "미등록",
        "affected_entity": "영향받은 Entity",
        "supporting_evidence": "뒷받침하는 Evidence",
        "contradicting_evidence": "반박하는 Evidence",
        "operational_references": "운영 참고 문서",
        "missing_evidence": "부족한 근거",
        "none": "없음",
        "symptom": "증상",
        "breached_indicator": "위반된 지표",
        "fault_localization": "진원지 후보",
        "localization_note": (
            "증상이 시작된 위치를 API 전파 순위로 추정한 결과입니다. 후보는 "
            "조사할 위치이며 증명된 원인이 아닙니다."
        ),
        "association_note": (
            "장애 전 기준값보다 나빠졌고 알림이 발생한 API와 함께 움직인 "
            "서비스입니다. 후보는 조사할 위치이며 증명된 원인이 아닙니다."
        ),
        "method": "방법",
        "alerting_api": "알림이 발생한 API",
        "result": "결과",
        "candidate": "후보",
        "entity": "Entity",
        "entity_not_frozen": "Frozen Context에 없음",
        "tied": "동률",
        "association_score": "알림이 발생한 API와의 상관계수",
        "propagation_score": "전파 점수",
        "propagation_path": "전파 경로",
        "failure_rate": "오류율",
        "latency": "지연",
        "localization_evidence": "근거 Evidence",
        "no_candidate": "순위에 오른 하위 서비스가 없습니다.",
        "hypotheses": "가설",
        "past_incidents": "비슷한 과거 장애 (참고용)",
        "past_incidents_note": (
            "같은 서비스와 환경에서 검토가 끝난 사례입니다. 현재 장애의 Evidence가 "
            "아니며 원인이 다를 수 있습니다."
        ),
        "occurred_at": "발생",
        "outcome": "결과",
        "confidence": "신뢰도 값",
        "remediation": "조치 제안 (참고용)",
        "recovery": "복구 확인 조건",
        "limitations": "한계",
        # Shown only when some prose had no Korean rendering to use.
        "language_note": (
            "한글 번역이 없는 분석 문장은 작성된 원문 그대로 표시합니다."
        ),
    },
}
MARKDOWN_LANGUAGES = frozenset(_MARKDOWN_LABELS)


def _change_line(change: Mapping[str, Any], text: Mapping[str, str]) -> str:
    offset = change["onset_offset_seconds"]
    if offset is None:
        timing = text["change_from"].format(onset=change["onset_at"])
    elif offset == 0:
        timing = text["change_together"]
    else:
        key = "change_after" if offset > 0 else "change_before"
        timing = text[key].format(seconds=abs(offset))
    values = " → ".join(
        format_change_value(change[key], change["unit"])
        for key in ("baseline_value", "incident_value")
    )
    if NO_BASELINE_LOGS in change["reason_codes"]:
        timing += f" ({text['change_no_baseline_logs']})"
    return (
        f"{change['service']} {change['change_id']}: {values}, {timing} "
        f"[{change['evidence_id']}]"
    )


def reported_past_incidents(
    references: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Any], ...]:
    """Keep only identity, time and outcome of the past cases in a retrieval."""

    return tuple(
        {
            "reference_document_id": item["reference_document_id"],
            "title": item["title"],
            "is_evidence": False,
            **item["past_incident"],
        }
        for item in references
        if "past_incident" in item
    )


def attach_past_incidents(
    report: Dict[str, Any], past_incidents: Sequence[Mapping[str, Any]]
) -> None:
    """List past cases beside the analysis; no claim in the Report changes."""

    # Contract 1.2 is frozen without this field.
    if past_incidents and report["schema_version"] != "1.2.0":
        report["past_incidents"] = [copy.deepcopy(dict(item)) for item in past_incidents]


def render_markdown(report: Mapping[str, Any], *, language: str = "en") -> str:
    """Render a schema-valid RCA Report as safe, stable Markdown.

    ``language`` selects the fixed wording, and for prose the ``*_ko`` rendering
    when the Report carries one. Prose without one is shown as written, and the
    document then says so. Identifiers and enum values are never translated.
    """

    validate_contract("rca-report.schema.json", report)
    if language not in _MARKDOWN_LABELS:
        raise ValueError(f"unsupported RCA Report language: {language}")
    text = _MARKDOWN_LABELS[language]

    def ids(values: Sequence[str]) -> str:
        return ", ".join(f"`{_markdown_text(item)}`" for item in values) or text["none"]

    untranslated = []

    def prose(source: Mapping[str, Any], field_name: str) -> Any:
        """Return the field in the requested language, else as written."""

        original = source[field_name]
        if language == "en":
            return original
        rendering = source.get(f"{field_name}_{language}")
        if rendering is None:
            if original:
                untranslated.append(field_name)
            return original
        return rendering

    header = [
        f"# RCA Report: {_markdown_text(report['report_id'])}",
        "",
        f"- {text['incident']}: `{_markdown_text(report['incident_id'])}`",
        f"- {text['path']}: `{_markdown_text(report['path'])}`",
        f"- {text['status']}: `{_markdown_text(report['status'])}`",
        f"- {text['generated_at']}: `{_markdown_text(report['generated_at'])}`",
    ]
    lines = [""]
    assessment = report.get("sli_assessment")
    if assessment is not None:
        if language != "en":
            # describe_impact and describe_hop only produce English sentences.
            untranslated.append("sli_assessment")
        lines.extend(
            [
                f"## {text['user_impact']}",
                "",
                _markdown_text(describe_impact(assessment)),
                "",
                f"- {text['assessment']}: `{assessment['outcome']}`",
                f"- {text['alert']}: `{_markdown_text(assessment['alert_name'])}`",
                f"- {text['causality_verified']}: `false`",
                "",
                f"{text['call_path_hops']}:",
                *_markdown_list(
                    [
                        f"{hop['status']}: {describe_hop(hop)} "
                        f"[{', '.join(hop['evidence_ids'])}]"
                        for hop in assessment["hops"]
                    ],
                    empty=text["none"],
                ),
                "",
            ]
        )
        # Reports written before changes were collected do not carry these fields.
        changes = assessment.get("changes", [])
        incomplete = assessment.get("incomplete_changes", [])
        if changes or incomplete:
            lines.extend(
                [
                    f"## {text['changes']}",
                    "",
                    text["changes_note"],
                    "",
                    *_markdown_list(
                        [_change_line(item, text) for item in changes],
                        empty=text["none"],
                    ),
                    "",
                ]
            )
        if incomplete:
            lines.extend(
                [
                    f"{text['incomplete_changes']}:",
                    *_markdown_list(incomplete, empty=text["none"]),
                    "",
                ]
            )
    lines.extend([f"## {text['root_cause']}", ""])
    if report["root_cause"] is None:
        lines.append(text["no_root_cause"])
    else:
        root = report["root_cause"]
        lines.extend(
            [
                _markdown_text(prose(root, "summary")),
                "",
                f"{text['taxonomy_id']}: `{_markdown_text(root['cause_id'])}`",
                "",
                f"{text['affected_entity']}: `{_markdown_entity(root['entity'])}`",
                "",
                f"{text['supporting_evidence']}:",
                *_markdown_list(root["supporting_evidence_ids"], empty=text["none"]),
                "",
                f"{text['operational_references']}:",
                *_markdown_list(root["reference_document_ids"], empty=text["none"]),
            ]
        )

    if "symptom" in report:
        lines.extend(
            [
                "",
                f"## {text['symptom']}",
                "",
                f"{text['breached_indicator']}: "
                f"`{_markdown_text(report['symptom']['sli'])}`",
            ]
        )
    localization = report.get("fault_localization")
    if localization is not None:
        alerting = localization["alerting_api"]
        associated = localization["method"] == ASSOCIATION_METHOD
        ranks = [candidate["rank"] for candidate in localization["candidates"]]
        lines.extend(
            [
                "",
                f"## {text['fault_localization']}",
                "",
                text["association_note" if associated else "localization_note"],
                "",
                f"- {text['method']}: `{_markdown_text(localization['method'])}`",
                f"- {text['alerting_api']}: "
                f"`{_markdown_text(alerting['service'])}::"
                f"{_markdown_text(alerting['operation'])}`",
                f"- {text['result']}: `{_markdown_text(localization['status'])}`",
            ]
        )
        adjustment = localization.get("feedback_adjustment")
        if adjustment:
            service = _markdown_text(adjustment["promoted_service"])
            support = adjustment["supporting_reviews"]
            total = adjustment["compared_reviews"]
            note = (
                f"Operator feedback promoted `{service}` one place ({support}/{total} comparable reviews)."
                if language == "en"
                else f"비교 가능한 운영자 검토 {total}건 중 {support}건을 근거로 `{service}` 후보를 한 단계 올렸습니다."
            )
            lines.extend(["", note])
        for candidate in localization["candidates"]:
            lines.extend(
                [
                    "",
                    f"### {text['candidate']} {candidate['rank']}"
                    + (f" ({text['tied']})" if ranks.count(candidate["rank"]) > 1 else "")
                    + f": `{_markdown_text(candidate['api']['service'])}`",
                    "",
                    f"- {text['entity']}: "
                    + (
                        f"`{_markdown_entity(candidate['entity'])}`"
                        if candidate["entity"] is not None
                        else text["entity_not_frozen"]
                    ),
                    f"- {text['association_score']}: `{candidate['score']}`"
                    if associated
                    else f"- {text['propagation_score']}: `{candidate['score']}` "
                    f"({text['failure_rate']} `{candidate['failure_rate_score']}`, "
                    f"{text['latency']} `{candidate['latency_score']}`)",
                    f"- {text['propagation_path']}: "
                    + " → ".join(
                        f"`{_markdown_text(item)}`" for item in candidate["path"]
                    ),
                    f"- {text['localization_evidence']}: "
                    + ids(candidate["evidence_ids"]),
                ]
            )
        if not localization["candidates"]:
            lines.extend(["", text["no_candidate"]])

    lines.extend(["", f"## {text['hypotheses']}", ""])
    for hypothesis in report["hypotheses"]:
        lines.extend(
            [
                f"### {hypothesis['rank']}. "
                f"{_markdown_text(prose(hypothesis, 'summary'))}",
                "",
                f"- {text['status']}: `{_markdown_text(hypothesis['status'])}`",
                f"- {text['taxonomy_id']}: "
                + (
                    f"`{_markdown_text(hypothesis['cause_id'])}`"
                    if hypothesis["cause_id"] is not None
                    else text["unregistered"]
                ),
                f"- {text['confidence']}: `{hypothesis['confidence']}`",
                f"- {text['supporting_evidence']}: "
                + ids(hypothesis["supporting_evidence_ids"]),
                f"- {text['contradicting_evidence']}: "
                + ids(hypothesis["contradicting_evidence_ids"]),
                f"- {text['operational_references']}: "
                + ids(hypothesis["reference_document_ids"]),
                f"- {text['missing_evidence']}: "
                + (
                    "; ".join(
                        _markdown_text(item)
                        for item in prose(hypothesis, "missing_evidence")
                    )
                    or text["none"]
                ),
                "",
            ]
        )

    past_incidents = report.get("past_incidents")
    if past_incidents:
        lines.extend(
            [
                f"## {text['past_incidents']}",
                "",
                text["past_incidents_note"],
                "",
                *_markdown_list(
                    [
                        f"{item['title']} ({item['incident_id']}, {item['service']}, "
                        f"{text['occurred_at']} {item['occurred_at']}, "
                        f"{text['outcome']} {item['outcome']}) "
                        f"[{item['reference_document_id']}]"
                        for item in past_incidents
                    ],
                    empty=text["none"],
                ),
                "",
            ]
        )
    lines.extend([f"## {text['remediation']}", ""])
    remediation = report["remediation"]
    lines.extend(
        _markdown_list(prose(remediation, "suggestions"), empty=text["none"])
    )
    lines.extend(["", f"## {text['recovery']}", ""])
    lines.extend(
        _markdown_list(
            prose(remediation, "verification_conditions"), empty=text["none"]
        )
    )
    lines.extend(["", f"## {text['limitations']}", ""])
    lines.extend(_markdown_list(prose(report, "limitations"), empty=text["none"]))
    if untranslated:
        header.extend(["", f"> {text['language_note']}"])
    return "\n".join(header + lines) + "\n"
