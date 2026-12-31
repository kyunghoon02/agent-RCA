"""Infer possible symptom propagation from persisted SLI onsets and call edges."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from .errors import ContractViolation
from .evidence import parse_time
from .krca import APIRef


def _api(value: Mapping[str, Any]) -> APIRef:
    return APIRef(value["service"], value["operation"])


def _ref(api: APIRef) -> dict[str, str]:
    return {"service": api.service, "operation": api.operation}


def _onset(signal: Mapping[str, Any]) -> datetime | None:
    value = signal.get("onset_at")
    if not isinstance(value, str):
        return None
    try:
        return parse_time(value, "SLI onset")
    except ContractViolation:
        return None


def _reachable(start: APIRef, graph: Mapping[APIRef, set[APIRef]]) -> set[APIRef]:
    reachable: set[APIRef] = set()
    pending = list(graph.get(start, ()))
    while pending:
        api = pending.pop()
        if api not in reachable:
            reachable.add(api)
            pending.extend(graph.get(api, ()))
    return reachable


def analyze_propagation(
    source: APIRef,
    impact: Mapping[str, Any],
    hops: Sequence[Mapping[str, Any]],
    call_edges: Iterable[tuple[APIRef, APIRef]],
    tolerance_seconds: float,
    conflicting_onsets: set[APIRef],
) -> dict[str, Any] | None:
    """Describe a partial onset order. A dependency calls in the opposite direction."""

    ranked = {}
    detached = {}
    for hop in hops:
        api = _api(hop)
        if api == source:
            continue
        if hop["status"] in {"ASSOCIATED", "PROPAGATING"}:
            ranked[api] = hop
        elif "CALL_PATH_NOT_CONTIGUOUS" in hop["reason_codes"]:
            detached[api] = hop
    if not ranked and not detached:
        return None

    graph: dict[APIRef, set[APIRef]] = defaultdict(set)
    callers: dict[APIRef, set[APIRef]] = defaultdict(set)
    for caller, callee in call_edges:
        graph[caller].add(callee)
        callers[callee].add(caller)
    signals = {api: hop["signal"] for api, hop in ranked.items()}
    signals[source] = impact
    onsets = {api: _onset(signal) for api, signal in signals.items()}
    paths = {api: tuple(map(_api, hop["path"])) for api, hop in ranked.items()}
    links: dict[tuple[APIRef, APIRef], dict[str, Any]] = {}
    for caller in sorted(signals, key=lambda api: api.key):
        for callee in sorted(graph[caller] & signals.keys(), key=lambda api: api.key):
            caller_onset, callee_onset = onsets[caller], onsets[callee]
            delay = (
                (caller_onset - callee_onset).total_seconds()
                if caller_onset is not None and callee_onset is not None
                else None
            )
            if caller in _reachable(callee, graph) or caller.service == callee.service:
                relation = "CYCLIC_OR_SAME_SERVICE"
            elif caller in conflicting_onsets or callee in conflicting_onsets:
                relation = "CONFLICTING_ONSETS"
                delay = None
            elif delay is None:
                relation = "MISSING_ONSET"
            elif abs(delay) <= tolerance_seconds:
                relation = "WITHIN_ONSET_TOLERANCE"
            elif signals[caller]["kind"] != signals[callee]["kind"]:
                relation = "DIFFERENT_SLI_KINDS"
            elif delay > 0:
                relation = "CALLEE_BEFORE_CALLER"
            else:
                relation = "CALLER_BEFORE_CALLEE"
            links[caller, callee] = {
                "caller": _ref(caller),
                "callee": _ref(callee),
                "caller_minus_callee_seconds": delay,
                "relation": relation,
            }

    by_service: dict[str, list[APIRef]] = defaultdict(list)
    for api in ranked.keys() | detached.keys():
        if api.service != source.service:
            by_service[api.service].append(api)
    path_issues: dict[APIRef, set[str]] = {}
    for api in ranked.keys() | detached.keys():
        path = paths.get(api, ())
        if len(path) < 2 or path[0] != source or path[-1] != api:
            path_issues[api] = {"ASSOCIATED_CALL_PATH_MISSING"}
            continue
        path_issues[api] = set()
        for edge in zip(path, path[1:]):
            link = links.get(edge)
            relation = link["relation"] if link else "ASSOCIATED_CALL_PATH_MISSING"
            if relation != "CALLEE_BEFORE_CALLER":
                path_issues[api].add(relation)

    services = []
    candidates = []
    for service, apis in sorted(by_service.items()):
        reasons = set().union(*(path_issues[api] for api in apis))
        downstream = {
            api for api in _reachable(apis[0], graph)
            if api.service != service and api in ranked
        }
        if len(apis) > 1:
            reasons.add("MULTIPLE_OPERATIONS_SAME_SERVICE")
        elif any(path_issues[api] or apis[0] not in paths[api] for api in downstream):
            reasons.add("DOWNSTREAM_ONSET_ORDER_UNRESOLVED")
        if reasons:
            role = "UNRESOLVED"
        elif downstream:
            role = "POSSIBLE_RELAY"
            reasons.add("ASSOCIATED_CALLEE_FURTHER_DOWNSTREAM")
        else:
            role = "POSSIBLE_ORIGIN"
            reasons.add("EARLIER_ONSETS_ALONG_CALL_PATH")
            candidates.append(apis[0])
        services.append({
            "service": service,
            "role": role,
            "operations": sorted(api.operation for api in apis),
            "reason_codes": sorted(reasons),
        })

    # Shared non-entrypoint callers, observed cross-branch paths, and unresolved
    # services prevent an independent-origin interpretation of the symptom set.
    branches = [
        {node.service for node in _reachable(api, callers) | _reachable(api, graph) | {api}}
        for api in candidates
    ]

    def separate(left: int, right: int) -> bool:
        first, second = onsets[candidates[left]], onsets[candidates[right]]
        return (
            branches[left] & branches[right] == {source.service}
            and first is not None and second is not None
            and abs((first - second).total_seconds()) > tolerance_seconds
        )

    distinct_branches = all(
        separate(left, right)
        for left in range(len(branches))
        for right in range(left + 1, len(branches))
    )
    independent = (
        len(candidates) >= 2 and distinct_branches
        and all(service["role"] != "UNRESOLVED" for service in services)
    )
    return {
        "onset_tolerance_seconds": tolerance_seconds,
        "links": list(links.values()),
        "services": services,
        "independent_origin_candidates": sorted(api.service for api in candidates)
        if independent else [],
        "causality_verified": False,
    }
