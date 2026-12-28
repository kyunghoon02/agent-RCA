"""What was breached and where it most likely originates, for an RCA Report.

Both answers are computed from frozen inputs without a model, so a Report can
say where to look even when no registered root cause is proven. A ranked
candidate is a place to investigate, not a proven cause.

A Report holds one ranking. For a service-adapter Incident it is the SLI
assessment's associated hops, and the symptom is the indicator the adapter binds
to the alert. For any other Incident the KRCA API propagation ranking is re-run
over the feature Evidence held by the frozen Context, and the symptom is the
indicator the alert declared.
"""

from __future__ import annotations

import copy
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence

from .errors import ContractViolation
from .krca import (
    KRCACandidate,
    KRCADrilldownLocalizer,
    KRCADrilldownRun,
    KRCAScoredEdge,
)
from .krca_pipeline import APIEdgeEvidenceProjector
from .sli import RANKED_HOP_STATUSES
from .stategraph import EntityIdentity


PROPAGATION_METHOD = "krca-api-propagation"
ASSOCIATION_METHOD = "sli-association"
DECLARED_SLIS = frozenset({"latency", "error-rate"})
REPORT_SCHEMA_VERSION = "1.3.0"
MAXIMUM_CANDIDATES = 3

_SYMPTOM_BY_SLI_KIND = {"failure_rate": "error-rate", "latency": "latency"}
_STATUS_BY_SLI_OUTCOME = {
    "ASSOCIATED_HOP": "TOP_N_READY",
    "TIED_HOPS": "TOP_N_READY",
    "NO_ASSOCIATED_HOP": "NO_SUSPICIOUS_DOWNSTREAM",
    "NO_SLI_REGRESSION": "NO_SLI_REGRESSION",
    "INSUFFICIENT_TELEMETRY": "INSUFFICIENT_TELEMETRY",
}


def incident_symptom(
    incident: Mapping[str, Any],
    assessment: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """Return the breached indicator.

    A service adapter binds the alert name to one indicator, so its assessment
    wins over the alert's ``sli`` label, which adapter alerts need not carry.
    """

    if assessment is not None:
        return {"sli": _SYMPTOM_BY_SLI_KIND[assessment["sli_kind"]]}
    declared = incident["alert"]["labels"].get("sli", "")
    return {"sli": declared if declared in DECLARED_SLIS else "unspecified"}


def association_localization(
    assessment: Mapping[str, Any],
    context: Mapping[str, Any],
) -> Dict[str, Any]:
    """Express the associated hops of an SLI assessment as the Report's ranking.

    Only hops that regressed together with the alerting API are ranked, so a
    healthy service is never named. Services the assessment could not separate
    share rank 1. Without a candidate the status says why.
    """

    entities = _context_entities(context)
    leaders = set(assessment["leading_services"])
    ranked: Dict[str, Mapping[str, Any]] = {}
    for hop in assessment["hops"]:
        if hop["status"] in RANKED_HOP_STATUSES:
            ranked.setdefault(hop["service"], hop)
    candidates = [
        {
            "rank": 1 if service in leaders else position,
            "entity": entities.get(
                EntityIdentity.logical_service(
                    cluster_id=assessment["cluster_id"] or "",
                    namespace=assessment["namespace"],
                    service_name=service,
                ).entity_id
            ),
            "api": {"service": service, "operation": hop["operation"]},
            "score": hop["correlation"],
            "path": [f"{api['service']}::{api['operation']}" for api in hop["path"]],
            "evidence_ids": list(hop["evidence_ids"]),
        }
        for position, (service, hop) in enumerate(ranked.items(), start=1)
    ][:MAXIMUM_CANDIDATES]
    return {
        "method": ASSOCIATION_METHOD,
        "alerting_api": dict(assessment["entrypoint"]),
        "status": _STATUS_BY_SLI_OUTCOME[assessment["outcome"]],
        "candidates": candidates,
    }


def propagation_localization(
    incident: Mapping[str, Any],
    context: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    *,
    localizer: Optional[KRCADrilldownLocalizer] = None,
) -> Optional[Dict[str, Any]]:
    """Rank where the symptom originates, or return None when it cannot be told.

    The ranking starts at the API of the service the alert fired on. A frozen
    Context may already be centred on a downstream service, so the alerting
    service is read from the Incident. None means the frozen Context holds no
    usable propagation features or they do not identify one alerting API; it
    never means "no fault".
    """

    projector = APIEdgeEvidenceProjector()
    frozen_ids = set(context["evidence_ids"])
    features = [
        item
        for item in evidence
        if item["evidence_id"] in frozen_ids
        and projector.supports(item)
        and item["facts"].get("result_status") == "HAS_DATA"
    ]
    if not features:
        return None
    try:
        signals = [projector.project(item) for item in features]
        called = {signal.child for signal in signals}
        alerting_service = incident["source_entity"].get("name")
        alerting = {
            signal.parent
            for signal in signals
            if signal.parent.service == alerting_service
            and signal.parent not in called
        }
        if len(alerting) != 1:
            return None
        run = (localizer or KRCADrilldownLocalizer()).localize(
            next(iter(alerting)), signals
        )
    except ContractViolation:
        # Malformed or duplicated features cannot support a ranking.
        return None

    subject = features[0]["subject"]
    entities = _context_entities(context)
    candidates: List[Dict[str, Any]] = []
    for rank, candidate in enumerate(run.top_services, start=1):
        edge = _adopted_edge(run, candidate)
        candidates.append(
            {
                "rank": rank,
                # Null when the frozen Context holds no Entity for the service;
                # the rank is kept so a lower candidate is never promoted.
                "entity": entities.get(
                    EntityIdentity.logical_service(
                        cluster_id=subject.get("cluster_id") or "",
                        namespace=subject.get("namespace") or "",
                        service_name=candidate.api.service,
                    ).entity_id
                ),
                "api": _api(candidate.api),
                "score": candidate.score,
                "failure_rate_score": edge.failure_rate_score,
                "latency_score": edge.latency_score,
                "path": [api.key for api in candidate.path],
                "evidence_ids": list(candidate.evidence_ids),
            }
        )
    return {
        "method": PROPAGATION_METHOD,
        "alerting_api": _api(run.alerting_api),
        "status": run.stop_reason,
        "candidates": candidates,
    }


def attach_localization(
    report: Dict[str, Any],
    symptom: Mapping[str, str],
    localization: Optional[Mapping[str, Any]],
) -> None:
    """Add both answers and move the Report to the contract that defines them.

    A Report that would carry neither keeps its earlier contract version.
    """

    if (
        symptom["sli"] == "unspecified"
        and localization is None
        and report["schema_version"] != REPORT_SCHEMA_VERSION
    ):
        return
    report["schema_version"] = REPORT_SCHEMA_VERSION
    report["symptom"] = dict(symptom)
    report["fault_localization"] = copy.deepcopy(localization)


def model_view(
    localization: Optional[Mapping[str, Any]],
    *,
    claimable_entity_ids: AbstractSet[str],
    candidate_ref_by_evidence_id: Mapping[str, str],
) -> Optional[Dict[str, Any]]:
    """Compact the localization for the model.

    ``entity_id`` is given only when the model may claim that Entity, and
    Evidence is named by the catalog references the inspection tool accepts,
    so the model is never handed an identifier it could cite uninspected.
    """

    if localization is None:
        return None
    compact = copy.deepcopy(dict(localization))
    for candidate in compact["candidates"]:
        entity = candidate.pop("entity")
        entity_id = entity["entity_id"] if entity is not None else None
        candidate["entity_id"] = (
            entity_id if entity_id in claimable_entity_ids else None
        )
        candidate["candidate_refs"] = [
            candidate_ref_by_evidence_id[evidence_id]
            for evidence_id in candidate.pop("evidence_ids")
            if evidence_id in candidate_ref_by_evidence_id
        ]
    return compact


def _api(api: Any) -> Dict[str, str]:
    return {"service": api.service, "operation": api.operation}


def _context_entities(context: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    entities = {
        entity["entity_id"]: copy.deepcopy(dict(entity))
        for path in context["state_paths"]
        for entity in path["entities"]
        if "entity_id" in entity
    }
    source = context["source_entity"]
    if "entity_id" in source:
        entities.setdefault(source["entity_id"], copy.deepcopy(dict(source)))
    return entities


def _adopted_edge(run: KRCADrilldownRun, candidate: KRCACandidate) -> KRCAScoredEdge:
    """Return the edge that ends the candidate's path, not a stronger one.

    Another edge into the same API, such as one closing a cycle, scores a call
    the candidate was not ranked by.
    """

    parent, child = candidate.path[-2:]
    return next(
        edge
        for edge in run.scored_edges
        if (edge.signal.parent, edge.signal.child) == (parent, child)
    )
