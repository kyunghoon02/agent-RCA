"""Conservative evidence matching for complementary SLI alerts."""

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
import json
from math import isfinite
from time import monotonic
from typing import Any, Mapping, Sequence

from .evidence import parse_time
from .service_changes import MAXIMUM_REPORTED_CHANGES, reported_changes
from .sli import _within_incident


ONSET_TOLERANCE_SECONDS = 15
ANCHOR_LIFETIME_SECONDS = 300


@dataclass(frozen=True)
class ServiceChange:
    source: str
    name: str
    unit: str
    onset: datetime
    baseline: float
    incident: float

    @property
    def identity(self) -> tuple[str, str, str, datetime]:
        return self.source, self.name, self.unit, self.onset

    def matches(self, other: "ServiceChange") -> bool:
        return (
            self.identity == other.identity
            and (self.incident > self.baseline) == (other.incident > other.baseline)
            and _same_measurement(self.baseline, other.baseline)
            and _same_measurement(self.incident, other.incident)
        )


def _same_measurement(left: float, right: float) -> bool:
    return left == right or (
        min(left, right) > 0 and abs(left - right) <= 0.01 * min(left, right)
    )


def leading_service_changes(
    changes: Sequence[Mapping[str, Any]], service: str
) -> tuple[ServiceChange, ...] | None:
    if len(changes) > MAXIMUM_REPORTED_CHANGES:
        return None
    by_identity = {}
    for item in changes:
        if item["service"] != service:
            return None
        change = ServiceChange(
            item["source"],
            item["change_id"],
            item["unit"],
            parse_time(item["onset_at"], "service change onset"),
            item["baseline_value"],
            item["incident_value"],
        )
        if (
            change.identity in by_identity
            or not isfinite(change.baseline)
            or not isfinite(change.incident)
            or change.baseline == change.incident
        ):
            return None
        by_identity[change.identity] = change
    return tuple(by_identity[key] for key in sorted(by_identity))


@dataclass(frozen=True)
class DuplicateCandidate:
    incident_id: str
    kind: str
    onset: datetime
    last_breach: datetime
    signature: str
    associated_signals: frozenset[str]
    changes: tuple[ServiceChange, ...] = ()

    def matches(self, other: "DuplicateCandidate") -> bool:
        return (
            self.incident_id != other.incident_id
            and self.kind != other.kind
            and self.signature == other.signature
            and abs((self.onset - other.onset).total_seconds()) <= ONSET_TOLERANCE_SECONDS
            and min(self.last_breach, other.last_breach) > max(self.onset, other.onset)
            and bool(self.associated_signals & other.associated_signals)
            and len(self.changes) == len(other.changes)
            and all(left.matches(right) for left, right in zip(self.changes, other.changes))
        )

    def as_document(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "kind": self.kind,
            "onset": self.onset.isoformat(),
            "last_breach": self.last_breach.isoformat(),
            "associated_signals": sorted(self.associated_signals),
            "changes": [
                {**asdict(change), "onset": change.onset.isoformat()}
                for change in self.changes
            ],
        }

    @classmethod
    def from_document(
        cls, signature: str, document: Mapping[str, Any]
    ) -> "DuplicateCandidate":
        return cls(
            incident_id=document["incident_id"],
            kind=document["kind"],
            onset=parse_time(document["onset"], "SLI onset"),
            last_breach=parse_time(document["last_breach"], "SLI last breach"),
            signature=signature,
            associated_signals=frozenset(document["associated_signals"]),
            changes=tuple(
                ServiceChange(**{**item, "onset": parse_time(item["onset"], "change onset")})
                for item in document["changes"]
            ),
        )


def candidate_from_evidence(
    incident: Mapping[str, Any],
    context: Mapping[str, Any],
    assessment: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
) -> DuplicateCandidate | None:
    scope = context["scope"].get("correlation_keys", {})
    profile = scope.get("krca_profile")
    kind = assessment["sli_kind"]
    leaders = [hop for hop in assessment["hops"] if hop["status"] == "ASSOCIATED"]
    if (
        not profile
        or not assessment["cluster_id"]
        or not assessment["namespace"]
        or scope.get("cluster_id") != assessment["cluster_id"]
        or scope.get("namespace") != assessment["namespace"]
        or kind not in {"failure_rate", "latency"}
        or assessment["outcome"] != "ASSOCIATED_HOP"
        or len(assessment["leading_services"]) != 1
        or len(leaders) != 1
        or any(
            hop["status"] in {"INSUFFICIENT_DATA", "NOT_ASSOCIATED"}
            for hop in assessment["hops"]
        )
        or assessment["incomplete_changes"]
    ):
        return None
    leader = leaders[0]
    changes = leading_service_changes(
        reported_changes(incident, evidence, regression_onset=None, limit=None),
        leader["service"],
    )
    if changes is None:
        return None
    path = leader["path"]
    if len(path) < 2:
        return None
    incoming = []
    for item in evidence:
        facts = item["facts"]
        child = facts.get("child", {})
        parent = facts.get("parent", {})
        if (
            item["evidence_id"] in leader["evidence_ids"]
            and "sli_assessment" in facts
            and (child.get("service"), child.get("operation"))
            == (leader["service"], leader["operation"])
            and (parent.get("service"), parent.get("operation"))
            == (path[-2]["service"], path[-2]["operation"])
        ):
            incoming.append(_within_incident(item, incident)["facts"])
    if len(incoming) != 1:
        return None

    edge = incoming[0]
    raw = edge["sli_assessment"]
    # Require the same measured child comparison, including breach interval,
    # values, traffic and coverage. Rounded correlation scores alone cannot
    # establish that both alerts observed the same child regression.
    signals = {
        name: comparison
        for name, comparison in raw["child"].items()
        if comparison["status"] == "DEGRADED"
    }
    associated = frozenset(
        name for name in signals if raw["associations"][name]["status"] == "ASSOCIATED"
    )
    if not associated:
        return None
    impact = assessment["impact"]
    return DuplicateCandidate(
        incident_id=incident["incident_id"],
        kind=kind,
        onset=parse_time(impact["onset_at"], "SLI onset"),
        last_breach=parse_time(impact["last_breach_at"], "SLI last breach"),
        signature=json.dumps(
            {
                "cluster_id": assessment["cluster_id"],
                "namespace": assessment["namespace"],
                "profile": profile,
                "entrypoint": assessment["entrypoint"],
                "policy": assessment["policy"],
                "path": path,
                "edge_id": edge["edge_id"],
                "signals": signals,
            },
            sort_keys=True,
        ),
        associated_signals=associated,
        changes=changes,
    )


class SLIDuplicateGuard:
    """Remember only successful model anchors, each usable for one pair."""

    def __init__(self) -> None:
        self._recent: deque[tuple[float, DuplicateCandidate]] = deque(maxlen=128)

    def take_match(self, candidate: DuplicateCandidate) -> str | None:
        now = monotonic()
        while self._recent and now - self._recent[0][0] >= ANCHOR_LIFETIME_SECONDS:
            self._recent.popleft()
        matches = [
            entry for entry in self._recent if candidate.matches(entry[1])
        ]
        # Discard ambiguous matches too, so they cannot seed a future skip.
        for entry in matches:
            self._recent.remove(entry)
        return matches[0][1].incident_id if len(matches) == 1 else None

    def remember(self, candidate: DuplicateCandidate) -> None:
        self._recent.append((monotonic(), candidate))
