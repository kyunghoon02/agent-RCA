"""Bounded follow-up across services named by the report's SLI ranking."""

from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Mapping

from .errors import ContractViolation
from .evidence import parse_time
from .investigation_status import probe_summary
from .sli import RANKED_HOP_STATUSES

_LOGGER = logging.getLogger(__name__)
_PROBE_BUDGET = 8
_SERVICE_LIMIT = 3
_LEVELS = {"suspected": 1, "likely": 2, "highly_likely": 3, "confirmed": 4}


def _api_key(api):
    if isinstance(api, Mapping):
        service, operation = api.get("service"), api.get("operation")
        if isinstance(service, str) and isinstance(operation, str):
            return service, operation
    return None


def _onset(signal, kind):
    if signal.get("status") != "DEGRADED" or signal.get("kind") != kind:
        return None
    try:
        return parse_time(signal.get("onset_at"), "SLI onset")
    except ContractViolation:
        return None


def select_targets(assessment, localization, scope, allowed, primary, entrypoint):
    """Keep the primary and entrypoint slots before filling from the top three ranks."""
    entry_api = _api_key(assessment["entrypoint"])
    eligible = {}
    if (
        isinstance(localization, Mapping)
        and localization.get("method") == "sli-association"
        and localization.get("status") == "TOP_N_READY"
        and localization.get("alerting_api") == assessment["entrypoint"]
        and all(assessment.get(key) == scope[key] for key in ("cluster_id", "namespace"))
    ):
        hops = {
            (hop["service"], hop["operation"]): hop
            for hop in assessment.get("hops", ())
            if hop["status"] in RANKED_HOP_STATUSES
        }
        for item in localization.get("candidates", ()):
            if not isinstance(item, Mapping):
                continue
            api = _api_key(item.get("api"))
            rank = item.get("rank")
            if type(rank) is not int or not 1 <= rank <= 3:
                continue
            if api not in hops or api[0] not in allowed:
                continue
            entity = item.get("entity")
            if entity is not None and (
                not isinstance(entity, Mapping)
                or entity.get("name") != api[0]
                or any(entity.get(key, value) != value for key, value in scope.items())
            ):
                continue
            previous = eligible.get(api[0])
            if previous is None or rank < previous[0]:
                eligible[api[0]] = (rank, api, hops[api].get("signal", {}))

    ordered = sorted(eligible, key=lambda service: eligible[service][0])
    if entrypoint in allowed:
        eligible[entrypoint] = (None, entry_api, assessment.get("impact", {}))
    targets = {}
    for service in dict.fromkeys((primary, entrypoint, *ordered)):
        if service in eligible:
            targets[service] = eligible[service]
        elif service == primary:
            targets[service] = (None, None, {})
        if len(targets) == _SERVICE_LIMIT:
            break
    return targets


def _empty_result(stop_reason):
    return {
        "findings": [], "observations": [], "probe_keys": [], "steps": [],
        "proposals": [], "rounds": 0, "stop_reason": stop_reason,
    }


def _run_service(run, service, budget):
    try:
        return run(service, budget)
    except Exception:
        _LOGGER.warning("Investigation failed for service %s", service, exc_info=True)
        return _empty_result("investigation_error")


def _relations(propagation, targets, onsets, tolerance):
    services_by_api = {api: service for service, (_, api, _) in targets.items() if api}
    relations = {}
    for link in propagation.get("links", ()):
        source = services_by_api.get(_api_key(link.get("callee")))
        target = services_by_api.get(_api_key(link.get("caller")))
        if link.get("relation") != "CALLEE_BEFORE_CALLER" or source == target:
            continue
        earlier, later = onsets.get(source), onsets.get(target)
        if earlier is not None and later is not None and (later - earlier).total_seconds() > tolerance:
            relations[source, target] = {
                "source": source, "target": target, "reason": "earlier_callee_onset",
            }
    return list(relations.values())


def run_cross_service(assessment, targets, primary, run, *, include_correlations=False):
    share, remainder = divmod(_PROBE_BUDGET, len(targets))
    with ThreadPoolExecutor(max_workers=len(targets)) as executor:
        futures = {
            service: executor.submit(_run_service, run, service, share + (index < remainder))
            for index, service in enumerate(targets)
        }
        results = {service: future.result() for service, future in futures.items()}

    onsets = {
        service: _onset(signal, assessment["sli_kind"])
        for service, (_, _, signal) in targets.items()
    }
    propagation = assessment.get("propagation") or {}
    tolerance = propagation.get("onset_tolerance_seconds", 0)
    relations = _relations(propagation, targets, onsets, tolerance)
    sources = {link["source"] for link in relations}
    recipients = {link["target"] for link in relations}
    independent = sources.intersection(propagation.get("independent_origin_candidates", ()))
    independent = independent - recipients

    # Group measured times relative to the first onset in each group. Missing
    # timing carries no ordering information, and a probe peak is never read here.
    onset_groups = {}
    anchor = None
    group = 0
    for onset in sorted(set(onsets.values()) - {None}):
        if anchor is None or (onset - anchor).total_seconds() > tolerance:
            anchor = onset
            group += 1
        onset_groups[onset] = group

    rows = []
    for service, (original_rank, _, signal) in targets.items():
        result = results[service] or {}
        onset = onsets[service]
        findings = result.get("findings", [])
        strength = max((_LEVELS.get(item.get("level"), 0) for item in findings), default=0)
        if service in recipients:
            role, tier = "possible_propagation", 2
        elif service in sources:
            role = "possible_origin"
            if len(independent) >= 2 and service in independent:
                role = "possible_independent_origin"
            tier = 0
        else:
            role, tier = "unresolved", 1
        priority = (tier, onset_groups.get(onset, group + 1), -strength, original_rank or 4)
        row = {
            "service": service, "original_rank": original_rank,
            "onset": onset.isoformat() if onset else None, "role": role,
            "findings": findings, "observations": result.get("observations", []),
            "probe_summary": probe_summary(
                results[service],
                signal.get("status") if signal.get("kind") == assessment["sli_kind"] else None,
            ),
        }
        if include_correlations:
            row["code_correlations"] = result.get("code_correlations", [])
        if "memory_guidance" in result:
            row["memory_guidance"] = result["memory_guidance"]
        if "attribution" in result:
            row["attribution"] = result["attribution"]
        if "model_crosscheck" in result:
            row["model_crosscheck"] = result["model_crosscheck"]
            row["steps"] = [
                {field: step.get(field) for field in ("method", "family", "key")}
                for step in result.get("steps", ())
                if isinstance(step, Mapping)
                and step.get("method") == "model" and step.get("family") != "open"
            ]
        rows.append((priority, row))

    ranked = []
    previous = None
    for position, (priority, row) in enumerate(sorted(rows, key=lambda item: item[0]), 1):
        if priority != previous:
            rank = position
            previous = priority
        ranked.append({**row, "rank": rank})

    primary_result = results[primary]
    if primary_result is None:
        primary_result = _empty_result("result_missing")
    if include_correlations and "code_correlations" not in primary_result:
        primary_result["code_correlations"] = []
    if "attribution" not in primary_result and any("attribution" in row for row in ranked):
        primary_result = {**primary_result, "attribution": {
            "investigated_service": primary, "affected_services": [], "cause_candidates": [],
        }}
    return {**primary_result, "cross_service": {"services": ranked, "relations": relations}}
