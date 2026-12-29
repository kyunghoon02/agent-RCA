"""Attach compared runtime metrics and log counts to their logical Service."""

from __future__ import annotations

from typing import Any, Mapping

from ..contracts import validate_contract
from ..errors import ContractViolation
from ..service_changes import LOG_FEATURE_SET, SIGNAL_FEATURE_SET
from ..stategraph import GraphProjection, stable_graph_id, validate_graph_record
from .krca import KRCAPIEdgeEvidenceProjector


class ServiceChangeEvidenceProjector:
    """Record a change at the time it began, so it counts as a recent change.

    An unchanged comparison becomes an ordinary metric summary, which does not.
    """

    projector_name = "service-change-evidence-projector"
    changed_event_type = "SERVICE_CHANGE"
    unchanged_event_type = "PROMETHEUS_METRIC_SUMMARY"
    accepted = frozenset(
        {
            (
                "prometheus",
                "metric-summary",
                "prometheus-service-signal-provider",
                SIGNAL_FEATURE_SET,
            ),
            ("logs", "log-pattern", "loki-service-log-count-provider", LOG_FEATURE_SET),
        }
    )

    def supports(self, evidence: Mapping[str, Any]) -> bool:
        facts = evidence.get("facts")
        provenance = evidence.get("provenance")
        return (
            isinstance(facts, Mapping)
            and isinstance(provenance, Mapping)
            and (
                evidence.get("source"),
                evidence.get("kind"),
                provenance.get("provider"),
                facts.get("feature_set"),
            )
            in self.accepted
        )

    def project(self, evidence: Mapping[str, Any]) -> GraphProjection:
        validate_contract("evidence-item.schema.json", evidence)
        if not self.supports(evidence):
            raise ContractViolation(
                "ServiceChangeEvidenceProjector requires compared service Evidence"
            )
        subject = evidence["subject"]
        if (
            subject.get("kind") != "Service"
            or not subject.get("cluster_id")
            or not subject.get("namespace")
        ):
            raise ContractViolation(
                "service change Evidence requires a trusted cluster-scoped Service"
            )
        changed = [
            item for item in evidence["facts"]["changes"] if item["status"] == "CHANGED"
        ]
        entity = KRCAPIEdgeEvidenceProjector._service_entity(
            subject["cluster_id"], subject["namespace"], subject["name"], evidence
        )
        event = {
            "record_type": "event_aggregate",
            "event_id": stable_graph_id(
                "evt",
                {
                    "projector": self.projector_name,
                    "evidence_id": evidence["evidence_id"],
                },
            ),
            "entity_id": entity["entity_id"],
            "event_type": (
                self.changed_event_type if changed else self.unchanged_event_type
            ),
            "first_seen_at": min(
                (item["onset_at"] for item in changed),
                default=evidence["window"]["start"],
            ),
            "last_seen_at": evidence["window"]["end"],
            "count": max(1, len(changed)),
            "attributes": {
                "feature_set": evidence["facts"]["feature_set"],
                "result_status": evidence["facts"]["result_status"],
                "changed": sorted(item["change_id"] for item in changed),
            },
            "evidence_ids": [evidence["evidence_id"]],
        }
        validate_graph_record(entity)
        validate_graph_record(event)
        return GraphProjection((entity, event))
