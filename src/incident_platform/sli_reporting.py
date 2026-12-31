"""Add SLI impact and a model-independent report to the bounded Agent RCA service.

This extends the service instead of editing it, so an Incident without adapter
SLI Evidence keeps the inherited behaviour. The model prompt, draft contract and
Evidence Gate are inherited unchanged.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .agent_rca import (
    AgentModelRunner,
    AgentRCAPolicy,
    AgentRCAService,
    AgentRCAServiceRun,
    EvidenceCandidateSelector,
)
from .common_guidance import append_follow_up_checks
from .contracts import validate_contract
from .deterministic import DeterministicRCAEngine
from .errors import ContractViolation, InvalidTransition
from .fault_localization import association_localization, incident_symptom
from .feedback import PostgreSQLFeedbackRepository
from .incident_groups import PostgreSQLIncidentGroups
from .knowledge import BoundedKnowledgeRetriever, KnowledgeRetrievalRun
from .proof_binding import bind_decision
from .reporting import FastPathReportBuilder, render_markdown, reported_past_incidents
from .repository import IncidentRepository, context_evidence_ids
from .service_changes import is_change_evidence
from .sli import (
    apply_sli_assessment,
    assess_sli,
    associated_services,
    has_associated_sli,
)
from .sli_duplicate import (
    DuplicateCandidate,
    SLIDuplicateGuard,
    candidate_from_evidence,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SLIAwareRCAServiceRun(AgentRCAServiceRun):
    """``knowledge`` and ``audit`` are None when no model run was recorded."""

    analysis_mode: str = "agent"
    related_model_incident_id: Optional[str] = None


class SLIAwareEvidenceCandidateSelector(EvidenceCandidateSelector):
    """Keep what the SLI ranking rests on visible among equally scored summaries.

    That is the associated call edges, then the metric and log comparisons of the
    ranked services, the highest ranked first.
    """

    def select(
        self,
        context: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        *,
        max_candidates: int,
    ) -> Tuple[str, ...]:
        selected = super().select(context, evidence, max_candidates=max_candidates)
        allowed = context_evidence_ids(context)
        # The head of the selection holds registered proof pairs; replace the tail.
        limit = min(max_candidates // 2, max_candidates - 2)
        items = sorted(
            (item for item in evidence if item["evidence_id"] in allowed),
            key=lambda item: item["evidence_id"],
        )
        wanted = [item["evidence_id"] for item in items if has_associated_sli(item)]
        wanted.extend(
            item["evidence_id"]
            for service in associated_services(items)
            for item in items
            if is_change_evidence(item) and item["subject"]["name"] == service
        )
        replaceable = [
            evidence_id
            for evidence_id in selected[max_candidates - limit :]
            if evidence_id not in wanted
        ]
        room = max_candidates - len(selected)
        missing = [item for item in wanted if item not in selected][
            : room + len(replaceable)
        ]
        removed = replaceable[len(replaceable) - max(0, len(missing) - room) :]
        return (*(item for item in selected if item not in removed), *missing)


_KOREAN_LISTS = (
    ((), "limitations"),
    (("remediation",), "suggestions"),
    (("remediation",), "verification_conditions"),
)


def _korean_owner(report: Mapping[str, Any], path: Sequence[str]) -> Any:
    owner: Any = report
    for key in path:
        owner = owner[key]
    return owner


def _korean_renderings(report: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    """Map each original item to its Korean rendering before the lists change."""

    renderings = {}
    for path, name in _KOREAN_LISTS:
        owner = _korean_owner(report, path)
        if f"{name}_ko" in owner:
            renderings[name] = dict(zip(owner[name], owner[f"{name}_ko"]))
    return renderings


def _realign_korean(
    report: Dict[str, Any], renderings: Mapping[str, Mapping[str, str]]
) -> None:
    """Keep ``*_ko`` item for item with lists the SLI assessment added to.

    The added items have no Korean rendering and are carried as written; the
    Korean document says so whenever it shows an SLI assessment.
    """

    for path, name in _KOREAN_LISTS:
        if name in renderings:
            owner = _korean_owner(report, path)
            owner[f"{name}_ko"] = [
                renderings[name].get(item, item) for item in owner[name]
            ]


@dataclass
class _RunState:
    assessment: Optional[Mapping[str, Any]] = None
    failed: bool = False
    draft_accepted: bool = False
    failure_audits: list = field(default_factory=list)
    knowledge: Optional[KnowledgeRetrievalRun] = None


class SLIAwareRCAService(AgentRCAService):
    """Report SLI impact whether or not the model yields an accepted draft.

    Incidents without adapter SLI Evidence keep the inherited behaviour, including
    failing closed when the model fails. With ``model_runner=None`` every report is
    deterministic. One instance serves one worker thread, like the worker itself.
    """

    def __init__(
        self,
        repository: IncidentRepository,
        retriever: BoundedKnowledgeRetriever,
        model_runner: Optional[AgentModelRunner],
        *,
        policy: Optional[AgentRCAPolicy] = None,
        skip_related_sli_model: bool = False,
        incident_groups: Optional[PostgreSQLIncidentGroups] = None,
        feedback: Optional[PostgreSQLFeedbackRepository] = None,
        include_past_incidents: bool = True,
    ) -> None:
        super().__init__(
            repository,
            retriever,
            model_runner,  # type: ignore[arg-type]  # None never reaches the base run
            policy=policy,
            candidate_selector=SLIAwareEvidenceCandidateSelector(),
            include_past_incidents=include_past_incidents,
        )
        self._state = _RunState()
        self._feedback = feedback
        self._incident_groups = incident_groups if skip_related_sli_model else None
        self._duplicate_guard = (
            SLIDuplicateGuard()
            if skip_related_sli_model and model_runner and incident_groups is None
            else None
        )

    def run(
        self,
        incident_id: str,
        *,
        context_id: str,
        generated_at: Optional[datetime] = None,
    ) -> SLIAwareRCAServiceRun:
        self._state = state = _RunState()
        if self._model_runner is None:
            try:
                return self._report_deterministically(
                    incident_id,
                    context_id,
                    reason="Model analysis is disabled in this runtime.",
                )
            except InvalidTransition:
                raise
            except Exception:
                super()._mark_failed_without_masking(incident_id)
                raise
        guard = self._duplicate_guard
        candidate = (
            self._duplicate_candidate(incident_id, context_id, generated_at)
            if guard is not None or self._incident_groups is not None
            else None
        )
        if self._incident_groups is not None and candidate is not None:
            with ExitStack() as stack:
                try:
                    session = stack.enter_context(self._incident_groups.session(candidate))
                    match = session.match()
                except Exception as error:
                    logger.warning("Incident group lookup unavailable (%s)", type(error).__name__)
                else:
                    run = (
                        self._report_complement(incident_id, context_id, match.anchor_incident_id)
                        if match is not None
                        else self._run_model(incident_id, context_id, generated_at)
                    )
                    try:
                        if match is not None:
                            session.record_complement(match, context_id, run.report["report_id"])
                        elif run.analysis_mode == "agent" and state.draft_accepted:
                            session.record_anchor(
                                context_id, run.report["report_id"], run.audit["agent_run_id"]
                            )
                    except Exception as error:
                        logger.warning("Incident group write unavailable (%s)", type(error).__name__)
                    return run
        if guard is not None and candidate is not None:
            related = guard.take_match(candidate)
            if related is not None:
                return self._report_complement(incident_id, context_id, related)
        run = self._run_model(incident_id, context_id, generated_at)
        if (
            guard is not None and candidate is not None
            and run.analysis_mode == "agent" and state.draft_accepted
        ):
            guard.remember(candidate)
        return run

    def _report_complement(
        self, incident_id: str, context_id: str, related: str
    ) -> SLIAwareRCAServiceRun:
        try:
            return self._report_deterministically(
                incident_id,
                context_id,
                reason=(
                    "Model analysis skipped for a complementary SLI alert "
                    f"after an accepted model report for Incident {related}. "
                    "The frozen contexts independently show the same entrypoint, "
                    "leading dependency and overlapping regression signal."
                ),
                require_sli=True,
                related_model_incident_id=related,
            )
        except InvalidTransition:
            raise
        except Exception:
            super()._mark_failed_without_masking(incident_id)
            raise

    def _run_model(
        self, incident_id: str, context_id: str, generated_at: Optional[datetime]
    ) -> SLIAwareRCAServiceRun:
        state = self._state
        try:
            run = super().run(
                incident_id, context_id=context_id, generated_at=generated_at
            )
        except Exception:
            if not state.failed:
                # Rejected before analysis started; the lifecycle is untouched.
                raise
            if not state.draft_accepted:
                audit = self._stored_failure_audit(state)
                reason = (
                    audit["reason_code"] if audit is not None else "MODEL_NOT_STARTED"
                )
                try:
                    return self._report_deterministically(
                        incident_id,
                        context_id,
                        reason=(
                            f"Model analysis produced no accepted draft ({reason}); "
                            "none of its output is used here."
                        ),
                        audit=audit,
                        require_sli=True,
                    )
                except Exception:
                    # Preserve the model failure as the primary error.
                    pass
            super()._mark_failed_without_masking(incident_id)
            raise
        return SLIAwareRCAServiceRun(
            knowledge=run.knowledge,
            audit=run.audit,
            report=run.report,
            markdown=run.markdown,
            incident=run.incident,
        )

    def _duplicate_candidate(
        self, incident_id: str, context_id: str, generated_at: Optional[datetime]
    ) -> Optional[DuplicateCandidate]:
        if generated_at is not None and generated_at.tzinfo is None:
            return None
        try:
            incident = self._repository.get(incident_id)
            context = self._repository.get_context(context_id)
            if (
                incident["status"] != "ANALYZING"
                or context["incident_id"] != incident_id
                or context["localization"]["strategy"] != "stategraph"
            ):
                return None
            allowed = context_evidence_ids(context)
            evidence = tuple(
                item
                for item in self._repository.list_evidence(incident_id)
                if item["evidence_id"] in allowed
            )
            if {item["evidence_id"] for item in evidence} != allowed:
                return None
            assessment = assess_sli(
                incident,
                context,
                evidence,
                self._repository.get_localization_collection(incident_id),
            )
            if assessment is not None:
                return candidate_from_evidence(incident, context, assessment, evidence)
        except Exception:
            # Unavailable or unrecognized inputs require the ordinary service
            # path, which owns validation, auditing and lifecycle handling.
            return None
        return None

    def _localize(
        self,
        incident: Mapping[str, Any],
        context: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
    ) -> Tuple[Dict[str, str], Optional[Dict[str, Any]]]:
        assessment = assess_sli(
            incident,
            context,
            evidence,
            self._repository.get_localization_collection(incident["incident_id"]),
        )
        self._state.assessment = assessment
        if assessment is None:
            return super()._localize(incident, context, evidence)
        # The propagation ranking can name a hop that never left its own baseline,
        # so a Report with an SLI assessment does not carry it as well.
        return (
            incident_symptom(incident, assessment),
            association_localization(assessment, context),
        )

    def _retrieve(self, *arguments: Any, **options: Any) -> KnowledgeRetrievalRun:
        self._state.knowledge = super()._retrieve(*arguments, **options)
        return self._state.knowledge

    def _past_incidents(
        self,
        incident: Mapping[str, Any],
        context: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
    ) -> Tuple[Mapping[str, Any], ...]:
        """Past cases for a Report without a model; never a reason to fail it."""

        if not self._include_past_incidents or not self._retriever.searches_past_incidents:
            return ()
        try:
            knowledge = self._state.knowledge
            if knowledge is None:
                selected = self._candidate_selector.select(
                    context,
                    evidence,
                    max_candidates=self._policy.max_evidence_candidates,
                )
                by_id = {item["evidence_id"]: item for item in evidence}
                knowledge = self._retrieve(
                    context,
                    tuple(by_id[item] for item in selected),
                    datetime.now(timezone.utc),
                    incident=incident,
                )
            return reported_past_incidents(knowledge.references)
        except Exception:
            return ()

    def _mark_failed_without_masking(self, incident_id: str) -> None:
        # FAILED is terminal, so ``run`` decides after trying the SLI report.
        self._state.failed = True

    def _build_audit(self, **arguments: Any) -> Dict[str, Any]:
        audit = super()._build_audit(**arguments)
        if audit["status"] == "SUCCEEDED":
            self._state.draft_accepted = True
        else:
            self._state.failure_audits.append(audit)
        return audit

    def _stored_failure_audit(self, state: _RunState) -> Optional[Mapping[str, Any]]:
        if not state.failure_audits:
            return None
        try:
            return self._repository.get_agent_run(
                state.failure_audits[-1]["agent_run_id"]
            )
        except Exception:
            return None

    def _build_report(  # type: ignore[override]
        self,
        draft: Mapping[str, Any],
        context: Mapping[str, Any],
        audit: Mapping[str, Any],
        completed_at: datetime,
        **sections: Any,
    ) -> Dict[str, Any]:
        report = super()._build_report(
            draft, context, audit, completed_at, **sections
        )
        assessment = self._state.assessment
        if assessment is not None:
            korean = _korean_renderings(report)
            apply_sli_assessment(report, assessment, context)
            _realign_korean(report, korean)
            validate_contract("rca-report.schema.json", report)
        if self._feedback is not None and report.get("fault_localization"):
            incident = self._repository.get(context["incident_id"])
            self._feedback.adjust(incident, context, report)
            validate_contract("rca-report.schema.json", report)
        return report

    def _report_deterministically(
        self,
        incident_id: str,
        context_id: str,
        *,
        reason: str,
        audit: Optional[Mapping[str, Any]] = None,
        require_sli: bool = False,
        related_model_incident_id: Optional[str] = None,
    ) -> SLIAwareRCAServiceRun:
        """Persist registered proofs and SLI impact from the frozen Context only."""

        incident = self._repository.get(incident_id)
        if incident["status"] != "ANALYZING":
            raise InvalidTransition(
                f"RCA reporting requires ANALYZING, found {incident['status']}"
            )
        context = self._repository.get_context(context_id)
        if context["incident_id"] != incident_id:
            raise ContractViolation("Context belongs to a different Incident")
        allowed = context_evidence_ids(context)
        evidence = tuple(
            item
            for item in self._repository.list_evidence(incident_id)
            if item["evidence_id"] in allowed
        )
        if related_model_incident_id is not None and {
            item["evidence_id"] for item in evidence
        } != allowed:
            raise ContractViolation("Complementary SLI Incident lost frozen Context Evidence")
        symptom, fault_localization = self._localize(incident, context, evidence)
        assessment = self._state.assessment
        if require_sli and assessment is None:
            raise ContractViolation("Incident has no SLI Evidence to report")
        engine = DeterministicRCAEngine()
        completed_at = datetime.now(timezone.utc)
        past_incidents = self._past_incidents(incident, context, evidence)
        report, markdown = FastPathReportBuilder().build_for_context(
            incident=incident,
            context=context,
            evidence=evidence,
            decision=bind_decision(
                engine.evaluate(evidence),
                context=context,
                evidence=evidence,
                proof_engine=engine,
            ),
            generated_at=completed_at,
            minimum_context_completeness=(
                self._policy.minimum_conclusive_context_completeness
            ),
            symptom=symptom,
            fault_localization=fault_localization,
            sli_assessment=assessment,
            limitations=(reason,),
            past_incidents=past_incidents,
        )
        knowledge = self._state.knowledge
        guidance_added = append_follow_up_checks(
            report,
            incident=incident,
            evidence=evidence,
            has_past_incidents=bool(past_incidents),
            past_incident_relevance_review=bool(
                knowledge is not None
                and knowledge.audit.get("excluded_counts", {}).get(
                    "past_incident_relevance_review", 0
                )
            ),
        )
        feedback_applies = self._feedback is not None and report.get("fault_localization")
        if feedback_applies:
            self._feedback.adjust(incident, context, report)
        if guidance_added or feedback_applies:
            markdown = render_markdown(report)
        self._repository.store_report(report, markdown)
        reported = self._repository.transition(
            incident_id,
            expected_status="ANALYZING",
            next_status="REPORTED",
            occurred_at=completed_at,
        )
        return SLIAwareRCAServiceRun(
            knowledge=None,  # type: ignore[arg-type]
            audit=audit,  # type: ignore[arg-type]
            report=report,
            markdown=markdown,
            incident=reported,
            analysis_mode="deterministic",
            related_model_incident_id=related_model_incident_id,
        )
