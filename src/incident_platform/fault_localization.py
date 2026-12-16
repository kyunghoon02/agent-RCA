"""What was breached and where it most likely originates, for an RCA Report.

Both answers are computed from frozen inputs without a model. The symptom is
the service-level indicator the alert declared. The localization re-runs the
KRCA API propagation ranking over the feature Evidence held by the frozen
Context, so a Report can say where to look even when no registered root cause
is proven. A ranked candidate is a place to investigate, not a proven cause.
"""

from __future__ import annotations

import copy
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence

from .errors import ContractViolation
from .krca import KRCADrilldownLocalizer, KRCADrilldownRun
from .krca_pipeline import APIEdgeEvidenceProjector
from .stategraph import EntityIdentity


PROPAGATION_METHOD = "krca-api-propagation"
DECLARED_SLIS = frozenset({"latency", "error-rate"})
REPORT_SCHEMA_VERSION = "1.3.0"


def incident_symptom(incident: Mapping[str, Any]) -> Dict[str, str]:
    """Return the breached indicator named by the alert's ``sli`` label."""

    declared = incident["alert"]["labels"].get("sli", "")
    return {"sli": declared if declared in DECLARED_SLIS else "unspecified"}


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
        edge = _strongest_edge_into(run, candidate.api)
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


def _strongest_edge_into(run: KRCADrilldownRun, api: Any) -> Any:
    return max(
        (
            edge
            for edge in run.scored_edges
            if edge.retained and edge.signal.child == api
        ),
        key=lambda edge: edge.score,
    )
