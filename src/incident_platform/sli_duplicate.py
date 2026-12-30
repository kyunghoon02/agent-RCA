"""A bounded, process-local guard for complementary SLI alerts."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
from time import monotonic
from typing import Any, Mapping, Sequence

from .evidence import parse_time
from .sli import _within_incident


@dataclass(frozen=True)
class DuplicateCandidate:
    incident_id: str
    kind: str
    onset: datetime
    last_breach: datetime
    signature: str
    associated_signals: frozenset[str]

    def matches(self, other: "DuplicateCandidate") -> bool:
        return (
            self.incident_id != other.incident_id
            and self.kind != other.kind
            and self.signature == other.signature
            and abs((self.onset - other.onset).total_seconds()) <= 15
            and min(self.last_breach, other.last_breach) > max(self.onset, other.onset)
            and bool(self.associated_signals & other.associated_signals)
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
        or assessment["changes"]
        or assessment["incomplete_changes"]
    ):
        return None
    leader = leaders[0]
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
            [
                assessment["cluster_id"],
                assessment["namespace"],
                profile,
                assessment["entrypoint"],
                assessment["policy"],
                path,
                edge["edge_id"],
                signals,
            ],
            sort_keys=True,
        ),
        associated_signals=associated,
    )


class SLIDuplicateGuard:
    """Remember only successful model anchors, each usable for one pair."""

    def __init__(self) -> None:
        self._recent: deque[tuple[float, DuplicateCandidate]] = deque(maxlen=128)

    def take_match(self, candidate: DuplicateCandidate) -> str | None:
        now = monotonic()
        while self._recent and now - self._recent[0][0] >= 300:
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
