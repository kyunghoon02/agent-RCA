"""Deterministic user-facing SLI assessment built only from persisted Evidence.

The Prometheus feature provider calls ``compare_sli`` while raw samples are in
memory and stores the resulting numbers as Evidence facts. ``assess_sli`` later
reads those facts from the frozen Context, so the reporting worker needs neither
raw telemetry nor the service adapter. Nothing here can name a root cause: the
strongest possible result is a statistically associated hop.
"""

from __future__ import annotations

import copy
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .errors import ContractViolation
from .evidence import format_time, parse_time
from .krca import (
    APIEdgeSignal,
    APIRef,
    KRCACandidate,
    KRCADrilldownLocalizer,
    KRCADrilldownPolicy,
)
from .propagation import analyze_propagation
from .repository import context_evidence_ids
from .service_changes import (
    SERIES_LOST,
    ends_early,
    incomplete_changes,
    longest_gap,
    reported_changes,
)


SLI_ASSESSMENT_VERSION = "sli-edge-v1"
# Evidence of a profile without call edges: the entrypoint comparison alone.
SLI_ENTRYPOINT_FEATURE_SET = "sli-entrypoint-v1"
SLI_KINDS: Tuple[str, ...] = ("failure_rate", "latency")
SLI_UNITS: Mapping[str, str] = {"failure_rate": "ratio", "latency": "milliseconds"}
# Hops that regressed together with the entrypoint, in the order they are reported.
RANKED_HOP_STATUSES: Tuple[str, ...] = ("ASSOCIATED", "PROPAGATING")
SERIES_INTERRUPTED = "SERIES_INTERRUPTED"
TRAFFIC_LOST = "TRAFFIC_LOST_BEFORE_END"
# Why a series without a visible regression still does not show normal behaviour.
UNOBSERVED_REASONS: Mapping[str, str] = {
    SERIES_LOST: "its samples stop before the end of the window",
    SERIES_INTERRUPTED: "its samples are interrupted during the incident",
    TRAFFIC_LOST: "its traffic drops away before the end of the window",
}
# A rate query averages over its range, so a cut shows as a fall, not at once as zero.
TRAFFIC_LOST_RATIO = 0.5
# The Alertmanager normalizer fixes the investigation baseline at 30 minutes.
MAXIMUM_LOOKBACK_SECONDS = 1800
SEASONAL_WEEK_SECONDS = 7 * 24 * 60 * 60
MINIMUM_SEASONAL_WEEKS = 3
MAXIMUM_SEASONAL_WEEKS = 8


@dataclass(frozen=True)
class SLIAssessmentPolicy:
    """Reversible operator thresholds; a copy is stored with every result."""

    baseline_seconds: int = 1200
    onset_lead_seconds: int = 300
    minimum_baseline_samples: int = 10
    minimum_incident_samples: int = 4
    minimum_coverage: float = 0.7
    minimum_request_rate: float = 0.1
    failure_rate_minimum: float = 0.05
    failure_rate_minimum_increase: float = 0.03
    latency_minimum_increase_milliseconds: float = 50.0
    latency_minimum_increase_ratio: float = 0.5
    association_minimum_correlation: float = 0.8
    association_significance_alpha: float = 0.05
    association_onset_tolerance_seconds: int = 30
    association_tie_margin: float = 0.05
    seasonal_weeks: int = 0

    def __post_init__(self) -> None:
        if any(not math.isfinite(value) for value in asdict(self).values()):
            raise ValueError("SLI policy values must be finite")
        if self.baseline_seconds <= 0 or self.onset_lead_seconds < 0:
            raise ValueError("SLI baseline window is invalid")
        if self.baseline_seconds + self.onset_lead_seconds > MAXIMUM_LOOKBACK_SECONDS:
            raise ValueError(
                "SLI baseline plus onset lead exceeds the Incident baseline window"
            )
        if self.minimum_baseline_samples < 3 or self.minimum_incident_samples < 3:
            raise ValueError("SLI comparisons require at least 3 samples per side")
        if not 0 < self.minimum_coverage <= 1:
            raise ValueError("SLI minimum coverage must be in (0, 1]")
        if self.minimum_request_rate <= 0:
            raise ValueError("SLI minimum request rate must be positive")
        if not 0 < self.failure_rate_minimum <= 1:
            raise ValueError("SLI failure-rate minimum must be in (0, 1]")
        if (
            self.failure_rate_minimum_increase <= 0
            or self.latency_minimum_increase_milliseconds <= 0
            or self.latency_minimum_increase_ratio <= 0
        ):
            raise ValueError("SLI regression thresholds must be positive")
        if not 0 < self.association_minimum_correlation <= 1:
            raise ValueError("SLI association correlation must be in (0, 1]")
        if not 0 < self.association_significance_alpha < 1:
            raise ValueError("SLI association alpha must be between 0 and 1")
        if self.association_onset_tolerance_seconds < 0 or self.association_tie_margin < 0:
            raise ValueError("SLI association tolerances cannot be negative")
        if type(self.seasonal_weeks) is not int or (
            self.seasonal_weeks != 0
            and not MINIMUM_SEASONAL_WEEKS <= self.seasonal_weeks <= MAXIMUM_SEASONAL_WEEKS
        ):
            raise ValueError("SLI seasonal weeks must be zero or between 3 and 8")

    def snapshot(self) -> Dict[str, Any]:
        values = asdict(self)
        if not self.seasonal_weeks:
            del values["seasonal_weeks"]
        return values

    def regression_threshold(self, kind: str, baseline: float) -> float:
        if kind == "failure_rate":
            return max(
                self.failure_rate_minimum,
                baseline + self.failure_rate_minimum_increase,
            )
        return max(
            baseline + self.latency_minimum_increase_milliseconds,
            baseline * (1 + self.latency_minimum_increase_ratio),
        )


@dataclass(frozen=True)
class SLIAssessmentRequest:
    """Trusted adapter binding for the user-facing SLI that raised the alert."""

    alert_name: str
    sli_kind: str
    source: APIRef
    incident_start: str
    policy: SLIAssessmentPolicy

    def __post_init__(self) -> None:
        if self.sli_kind not in SLI_KINDS:
            raise ValueError(f"unsupported SLI kind: {self.sli_kind}")
        parse_time(self.incident_start, "SLI incident_start")


def compare_sli(
    kind: str,
    values: Mapping[float, float],
    request_rate: Mapping[float, float],
    *,
    start: float,
    incident_start: float,
    end: float,
    step_seconds: int,
    policy: SLIAssessmentPolicy,
    truncated: bool = False,
    available_until: Optional[float] = None,
    seasonal_medians: Optional[Mapping[int, float]] = None,
) -> Dict[str, Any]:
    """Compare one API series with its own pre-incident baseline.

    Alertmanager's startsAt follows the alert's ``for`` duration, so the samples
    in ``onset_lead_seconds`` before it are never used as baseline. Only sustained
    breaches form the incident quantity, so recovered samples cannot dilute it.

    Only a series observed to the end can be normal. ``available_until`` is the
    latest sample of any series in the same collection: a short delay that all of
    them share is late ingestion, not a loss of this one.
    """

    boundary = incident_start - policy.onset_lead_seconds
    times = sorted(set(values) & set(request_rate))
    baseline_times = [item for item in times if item < boundary]
    evaluated_times = [item for item in times if item >= boundary]
    baseline_expected = _expected_samples(start, boundary, step_seconds, closed=False)
    evaluated_expected = _expected_samples(
        start + baseline_expected * step_seconds, end, step_seconds, closed=True
    )
    coverage = min(
        _ratio(len(baseline_times), baseline_expected),
        _ratio(len(evaluated_times), evaluated_expected),
    )
    result: Dict[str, Any] = {
        "kind": kind,
        "unit": SLI_UNITS[kind],
        "status": "INSUFFICIENT_DATA",
        "reason_codes": [],
        "baseline_value": None,
        "incident_value": None,
        "threshold": None,
        "baseline_request_rate": None,
        "incident_request_rate": None,
        "baseline_samples": len(baseline_times),
        "incident_samples": 0,
        "coverage": round(coverage, 4),
        "onset_at": None,
        "last_breach_at": None,
    }
    reasons: List[str] = result["reason_codes"]
    if seasonal_medians is not None:
        result["threshold_basis"] = {
            "source": "local_fallback",
            "weeks_used": sorted(seasonal_medians),
            "local_threshold": None,
            "seasonal_threshold": None,
            "reason": (
                "INSUFFICIENT_SEASONAL_HISTORY"
                if len(seasonal_medians) < MINIMUM_SEASONAL_WEEKS
                else "LOCAL_COMPARISON_UNAVAILABLE"
            ),
        }
    if truncated:
        reasons.append("TRUNCATED_SAMPLES")
    if not values:
        reasons.append("MISSING_SLI_SERIES")
    if not request_rate:
        reasons.append("MISSING_TRAFFIC_SERIES")
    if len(baseline_times) < policy.minimum_baseline_samples:
        reasons.append("NO_USABLE_BASELINE")
    if len(evaluated_times) < policy.minimum_incident_samples:
        reasons.append("TOO_FEW_INCIDENT_SAMPLES")
    if coverage < policy.minimum_coverage:
        reasons.append("LOW_SAMPLE_COVERAGE")
    if not baseline_times or not evaluated_times:
        return result

    baseline = median(values[item] for item in baseline_times)
    threshold = policy.regression_threshold(kind, baseline)
    if seasonal_medians is not None:
        result["threshold_basis"]["local_threshold"] = round(threshold, 6)
    if seasonal_medians is not None and len(seasonal_medians) >= MINIMUM_SEASONAL_WEEKS:
        usual = median(seasonal_medians.values())
        deviation = median(abs(value - usual) for value in seasonal_medians.values())
        seasonal_threshold = max(
            policy.regression_threshold(kind, usual), usual + 3 * deviation
        )
        result["threshold_basis"].update(
            source="weekly_seasonal",
            seasonal_threshold=round(seasonal_threshold, 6),
            reason=None,
        )
        threshold = max(threshold, seasonal_threshold)
    breaches = _sustained_breaches(
        [(item, values[item] >= threshold) for item in evaluated_times],
        policy.minimum_incident_samples,
        step_seconds,
    )
    segment = breaches or evaluated_times
    baseline_rate = median(request_rate[item] for item in baseline_times)
    incident_rate = median(request_rate[item] for item in segment)
    result.update(
        baseline_value=round(baseline, 6),
        incident_value=round(median(values[item] for item in segment), 6),
        threshold=round(threshold, 6),
        baseline_request_rate=round(baseline_rate, 6),
        incident_request_rate=round(incident_rate, 6),
        incident_samples=len(segment),
    )
    if min(baseline_rate, incident_rate) < policy.minimum_request_rate:
        reasons.append("LOW_TRAFFIC")
    unobserved = (
        []
        if breaches
        else _unobserved_reasons(
            baseline_times,
            evaluated_times,
            request_rate,
            start=start,
            boundary=boundary,
            end=_available_end(end, available_until, step_seconds, policy),
            step_seconds=step_seconds,
            minimum_samples=policy.minimum_incident_samples,
        )
    )
    if unobserved:
        reasons.extend(unobserved)
        # The remaining samples precede the loss and do not describe the incident.
        result.update(incident_value=None, incident_request_rate=None, incident_samples=0)
    if reasons:
        return result
    if not breaches:
        result["status"] = "NOT_DEGRADED"
        reasons.append("NO_SUSTAINED_REGRESSION")
        if kind == "failure_rate" and baseline >= policy.failure_rate_minimum:
            reasons.append("BASELINE_ALREADY_ELEVATED")
        return result
    result["status"] = "DEGRADED"
    result["onset_at"] = _timestamp_text(breaches[0])
    result["last_breach_at"] = _timestamp_text(breaches[-1])
    return result


def _available_end(
    end: float,
    available_until: Optional[float],
    step_seconds: int,
    policy: SLIAssessmentPolicy,
) -> float:
    """Excuse a shared delay, but never one that could hide a sustained breach."""

    if available_until is None:
        return end
    longest_delay = (policy.minimum_incident_samples - 1) * step_seconds
    return min(end, max(available_until, end - longest_delay))


def _unobserved_reasons(
    baseline_times: Sequence[float],
    evaluated_times: Sequence[float],
    request_rate: Mapping[float, float],
    *,
    start: float,
    boundary: float,
    end: float,
    step_seconds: int,
    minimum_samples: int,
) -> List[str]:
    """Say why the absence of a breach does not show that the API was normal."""

    reasons = []
    if ends_early(
        baseline_times,
        evaluated_times[-1],
        start=start,
        end=end,
        step_seconds=step_seconds,
        minimum_samples=minimum_samples,
    ):
        reasons.append(SERIES_LOST)
    # A shorter gap could not have hidden a sustained breach.
    if longest_gap([baseline_times[-1], *evaluated_times], step_seconds) > max(
        minimum_samples - 1, longest_gap(baseline_times, step_seconds)
    ):
        reasons.append(SERIES_INTERRUPTED)
    usual = [rate for time, rate in request_rate.items() if time < boundary]
    latest = request_rate[max(request_rate)]
    # Below every baseline sample too, so that uneven traffic is not taken for a cut.
    if latest < min(usual) and latest <= median(usual) * TRAFFIC_LOST_RATIO:
        reasons.append(TRAFFIC_LOST)
    return reasons


def _expected_samples(start: float, end: float, step: int, *, closed: bool) -> int:
    if end < start:
        return 0
    steps = (end - start) / step
    return math.floor(steps + 1e-9) + 1 if closed else math.ceil(steps - 1e-9)


def _ratio(observed: int, expected: int) -> float:
    return min(1.0, observed / expected) if expected > 0 else 0.0


def _sustained_breaches(
    samples: Sequence[Tuple[float, bool]], minimum: int, step_seconds: int
) -> List[float]:
    """Return every long enough run of breaches; a missing step ends a run."""

    sustained: List[float] = []
    current: List[float] = []
    for timestamp, breached in (*samples, (math.inf, False)):
        contiguous = not current or timestamp - current[-1] <= step_seconds
        if not breached or not contiguous:
            if len(current) >= minimum:
                sustained.extend(current)
            current = []
        if breached:
            current.append(timestamp)
    return sustained


def _timestamp_text(value: float) -> str:
    return format_time(datetime.fromtimestamp(value, tz=timezone.utc))


# --- Assessment of persisted Evidence -------------------------------------------------


def assess_sli(
    incident: Mapping[str, Any],
    context: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    downstream: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Rank associated hops, or return None when no adapter SLI was collected.

    ``downstream`` is the stored record of the collection from suspected services.
    """

    allowed = context_evidence_ids(context)
    items = sorted(
        (
            item
            for item in evidence
            if item["evidence_id"] in allowed
            and isinstance(item["facts"].get("sli_assessment"), Mapping)
        ),
        key=lambda item: str(item["facts"].get("edge_id")),
    )
    if not items:
        return None
    items = [_within_incident(item, incident) for item in items]
    first = items[0]["facts"]["sli_assessment"]
    source_entity = incident["source_entity"]
    for item in items:
        facts = item["facts"]["sli_assessment"]
        if facts.get("version") != SLI_ASSESSMENT_VERSION:
            raise ContractViolation("SLI Evidence version is unsupported")
        if (
            item["incident_id"] != incident["incident_id"]
            or item["subject"].get("namespace") != source_entity["namespace"]
            or item["subject"].get("cluster_id") != items[0]["subject"].get("cluster_id")
            or facts["source"]["service"] != source_entity["name"]
        ):
            raise ContractViolation("SLI Evidence is outside the Incident scope")
        if any(
            facts[key] != first[key]
            for key in ("alert_name", "sli_kind", "source", "policy")
        ):
            raise ContractViolation("SLI Evidence disagrees about the affected entrypoint")

    # Entrypoint-only Evidence has no child API and therefore no hop to rank.
    edges = [item for item in items if "child" in item["facts"]]
    policy = SLIAssessmentPolicy(**first["policy"])
    source = APIRef(first["source"]["service"], first["source"]["operation"])
    impact = copy.deepcopy(dict(first["source"]["comparison"]))
    degraded = impact["status"] == "DEGRADED"
    # NOT_DEGRADED or insufficient sources never rank a hop, whatever children show.
    ordered, propagating = (
        _ranked_candidates(source, edges, policy) if degraded else ([], set())
    )
    hops = []
    seen = set()
    for candidate in ordered:
        seen.add(candidate.api)
        hops.append(
            _hop(
                candidate.api,
                edges,
                status="PROPAGATING" if candidate.api in propagating else "ASSOCIATED",
                path=candidate.path,
                evidence_ids=candidate.evidence_ids,
            )
        )
    for item in edges:
        api = _api(item["facts"]["child"])
        if api in seen:
            continue
        seen.add(api)
        hops.append(_hop(api, edges, status=None))

    leaders = [item for item in ordered if item.api not in propagating]
    tied = {
        item.api.service
        for item in leaders
        if leaders[0].score - item.score <= policy.association_tie_margin
    }
    if impact["status"] == "INSUFFICIENT_DATA":
        outcome = "INSUFFICIENT_TELEMETRY"
    elif not degraded:
        outcome = "NO_SLI_REGRESSION"
    elif not leaders:
        outcome = "NO_ASSOCIATED_HOP"
    else:
        outcome = "TIED_HOPS" if len(tied) > 1 else "ASSOCIATED_HOP"

    compared = [item for item in evidence if item["evidence_id"] in allowed]
    changes = reported_changes(
        incident, compared, regression_onset=impact["onset_at"]
    )
    propagation = analyze_propagation(
        source,
        impact,
        hops,
        ((_api(item["facts"]["parent"]), _api(item["facts"]["child"])) for item in edges),
        policy.association_onset_tolerance_seconds,
        _conflicting_hop_onsets(hops, edges),
    )
    return {
        "outcome": outcome,
        "alert_name": first["alert_name"],
        "sli_kind": first["sli_kind"],
        "cluster_id": items[0]["subject"].get("cluster_id"),
        "namespace": source_entity["namespace"],
        "entrypoint": {"service": source.service, "operation": source.operation},
        "impact": impact,
        "leading_services": sorted(tied),
        "hops": hops,
        **({"propagation": propagation} if propagation is not None else {}),
        "evidence_ids": sorted(
            {
                *(item["evidence_id"] for item in items),
                *(change["evidence_id"] for change in changes),
            }
        ),
        "missing_evidence": _missing_evidence(outcome, impact, hops),
        "policy": policy.snapshot(),
        "causality_verified": False,
        "changes": changes,
        # Kept apart from missing_evidence, which only unproven hypotheses repeat.
        "incomplete_changes": incomplete_changes(
            incident,
            compared,
            downstream,
            associated=[item.api.service for item in ordered],
        ),
    }


def _conflicting_hop_onsets(
    hops: Sequence[Mapping[str, Any]], edges: Sequence[Mapping[str, Any]]
) -> Set[APIRef]:
    signals = {
        _api(hop): hop["signal"]
        for hop in hops if hop["status"] in RANKED_HOP_STATUSES
    }
    conflicts = set()
    for item in edges:
        facts = item["facts"]
        api = _api(facts["child"])
        if api in signals:
            chosen = signals[api]
            observed = facts["sli_assessment"]["child"][chosen["kind"]]
            if observed["status"] == "DEGRADED" and observed["onset_at"] != chosen["onset_at"]:
                conflicts.add(api)
    return conflicts


def _within_incident(
    item: Mapping[str, Any], incident: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Withdraw every comparison whose breaches run past the Incident end.

    The end can arrive after collection. Only the summary of a series is stored,
    so breaches of a later event cannot be separated from those of this Incident.
    """

    window = incident["window"]
    end = window["recovery_end"] or window["incident_end"]
    if end is None:
        return item
    limit = parse_time(end, "Incident window end")

    def withdraw(comparison: Dict[str, Any]) -> bool:
        if (
            comparison["status"] != "DEGRADED"
            or parse_time(comparison["last_breach_at"], "SLI last_breach_at") <= limit
        ):
            return False
        # The stored Evidence keeps its values; a report must not show them.
        comparison.update(
            status="INSUFFICIENT_DATA",
            incident_value=None,
            incident_request_rate=None,
            incident_samples=0,
            onset_at=None,
            last_breach_at=None,
        )
        comparison["reason_codes"].append("BREACH_AFTER_INCIDENT_END")
        return True

    item = copy.deepcopy(dict(item))
    facts = item["facts"]["sli_assessment"]
    source_withdrawn = withdraw(facts["source"]["comparison"])
    for kind, comparison in facts["child"].items():
        if withdraw(comparison) or source_withdrawn:
            facts["associations"][kind].update(
                status="NOT_EVALUATED",
                correlation=None,
                p_value=None,
                lag_samples=None,
                onset_offset_seconds=None,
                reason_codes=["BREACH_AFTER_INCIDENT_END"],
            )
    return item


def _api(value: Mapping[str, Any]) -> APIRef:
    return APIRef(value["service"], value["operation"])


def has_associated_sli(item: Mapping[str, Any]) -> bool:
    return (
        isinstance(item["facts"].get("sli_assessment"), Mapping)
        and _best_association(item) is not None
    )


def _best_association(item: Mapping[str, Any]) -> Optional[Tuple[str, Mapping[str, Any]]]:
    associated = [
        (kind, value)
        for kind, value in item["facts"]["sli_assessment"]["associations"].items()
        if value["status"] == "ASSOCIATED"
    ]
    if not associated:
        return None
    return sorted(associated, key=lambda pair: (-pair[1]["correlation"], pair[0]))[0]


def associated_services(evidence: Sequence[Mapping[str, Any]]) -> Tuple[str, ...]:
    """Name the services the report will rank, in its order, before it is written.

    This reads stored Evidence only, so a retry selects the same services. An
    Incident end that arrives later can still withdraw a comparison.
    """

    edges = sorted(
        (
            item
            for item in evidence
            if isinstance(item["facts"].get("sli_assessment"), Mapping)
            and item["facts"]["sli_assessment"].get("version") == SLI_ASSESSMENT_VERSION
            and "child" in item["facts"]
        ),
        key=lambda item: str(item["facts"].get("edge_id")),
    )
    if not edges:
        return ()
    facts = edges[0]["facts"]["sli_assessment"]
    if facts["source"]["comparison"]["status"] != "DEGRADED":
        return ()
    ordered, _ = _ranked_candidates(
        _api(facts["source"]), edges, SLIAssessmentPolicy(**facts["policy"])
    )
    return tuple(dict.fromkeys(item.api.service for item in ordered))


def _ranked_candidates(
    source: APIRef,
    edges: Sequence[Mapping[str, Any]],
    policy: SLIAssessmentPolicy,
) -> Tuple[List[KRCACandidate], Set[APIRef]]:
    """Order the associated hops and tell which of them only pass it on."""

    candidates = _associated_candidates(source, edges, policy)
    # Only hops that precede another candidate on its selected path forward the
    # regression. Other edges between candidates, such as cycles, give no order.
    propagating = {api for candidate in candidates for api in candidate.path[1:-1]}
    ordered = sorted(
        candidates,
        key=lambda item: (item.api in propagating, -item.score, item.api.key),
    )
    return ordered, propagating


def _associated_candidates(
    source: APIRef,
    items: Sequence[Mapping[str, Any]],
    policy: SLIAssessmentPolicy,
) -> Tuple[KRCACandidate, ...]:
    """Reuse KRCA traversal so only contiguous associated paths are ranked."""

    signals = []
    for item in items:
        best = _best_association(item)
        if best is None:
            continue
        signals.append(
            APIEdgeSignal(
                parent=_api(item["facts"]["parent"]),
                child=_api(item["facts"]["child"]),
                failure_rate_correlation=best[1]["correlation"],
                failure_rate_p_value=best[1]["p_value"],
                latency_anomaly=0.0,
                latency_fluctuation_contribution=0.0,
                latency_correlation=0.0,
                evidence_ids=(item["evidence_id"],),
            )
        )
    localizer = KRCADrilldownLocalizer(
        policy=KRCADrilldownPolicy(
            propagation_threshold=policy.association_minimum_correlation,
            significance_alpha=policy.association_significance_alpha,
        )
    )
    return localizer.localize(source, signals).candidates


def _hop(
    api: APIRef,
    items: Sequence[Mapping[str, Any]],
    *,
    status: Optional[str],
    path: Sequence[APIRef] = (),
    evidence_ids: Sequence[str] = (),
) -> Dict[str, Any]:
    incoming = [item for item in items if _api(item["facts"]["child"]) == api]
    chosen = next(
        (item for item in incoming if item["evidence_id"] in evidence_ids), incoming[0]
    )
    facts = chosen["facts"]["sli_assessment"]
    best = _best_association(chosen)
    if best is not None:
        kind = best[0]
    else:
        # Show the most informative signal for a hop that was not associated.
        order = {"DEGRADED": 0, "INSUFFICIENT_DATA": 1, "NOT_DEGRADED": 2}
        kind = min(
            SLI_KINDS,
            key=lambda item: (
                order[facts["child"][item]["status"]],
                item != facts["sli_kind"],
            ),
        )
    comparison = facts["child"][kind]
    association = facts["associations"][kind]
    reasons = list(association["reason_codes"])
    if status is None:
        if comparison["status"] == "INSUFFICIENT_DATA":
            status = "INSUFFICIENT_DATA"
        elif comparison["status"] == "NOT_DEGRADED":
            status = "NOT_DEGRADED"
        else:
            status = "NOT_ASSOCIATED"
            if best is not None:
                reasons.append("CALL_PATH_NOT_CONTIGUOUS")
    return {
        "service": api.service,
        "operation": api.operation,
        "status": status,
        "signal": copy.deepcopy(dict(comparison)),
        "correlation": association["correlation"],
        "p_value": association["p_value"],
        "onset_offset_seconds": association["onset_offset_seconds"],
        "reason_codes": reasons,
        "path": [{"service": item.service, "operation": item.operation} for item in path],
        "evidence_ids": list(evidence_ids)
        or [item["evidence_id"] for item in incoming],
    }


def _missing_evidence(
    outcome: str,
    impact: Mapping[str, Any],
    hops: Sequence[Mapping[str, Any]],
) -> List[str]:
    missing = []
    if outcome == "INSUFFICIENT_TELEMETRY":
        missing.append(
            "Entrypoint SLI comparison is unusable: "
            + ", ".join(impact["reason_codes"])
            + _unobserved_text(impact)
        )
    if outcome in {"ASSOCIATED_HOP", "TIED_HOPS"}:
        missing.append(
            "Direct runtime Evidence of a failure mechanism in the associated hop "
            "(for example logs, traces, resource state or a change record)"
        )
    if outcome == "TIED_HOPS":
        missing.append("Evidence that separates the equally associated hops")
    if outcome == "NO_ASSOCIATED_HOP":
        missing.append(
            "Evidence for the entrypoint service itself and for dependencies that "
            "the adapter does not declare"
        )
    if outcome != "NO_SLI_REGRESSION":
        missing.extend(
            f"Usable telemetry for {hop['service']} {hop['operation']}: "
            + ", ".join(hop["signal"]["reason_codes"])
            + _unobserved_text(hop["signal"])
            for hop in hops
            if hop["status"] == "INSUFFICIENT_DATA"
        )
    return missing


# --- Report rendering -----------------------------------------------------------------


def format_sli_value(value: Optional[float], unit: str) -> str:
    if value is None:
        return "unavailable"
    return f"{value * 100:.2f}%" if unit == "ratio" else f"{value:.1f} ms"


def _unobserved_text(signal: Mapping[str, Any]) -> str:
    """Explain a loss of telemetry, or return nothing when there was none."""

    texts = [
        text
        for code, text in UNOBSERVED_REASONS.items()
        if code in signal["reason_codes"]
    ]
    return f" ({'; '.join(texts)}; neither normal nor faulty)" if texts else ""


def describe_impact(assessment: Mapping[str, Any]) -> str:
    impact = assessment["impact"]
    entrypoint = assessment["entrypoint"]
    label = "failure rate" if assessment["sli_kind"] == "failure_rate" else "p95 latency"
    subject = f"{entrypoint['service']} {entrypoint['operation']} {label}"
    values = (
        f"baseline {format_sli_value(impact['baseline_value'], impact['unit'])}, "
        f"incident {format_sli_value(impact['incident_value'], impact['unit'])}"
    )
    basis = impact.get("threshold_basis")
    if basis and impact["threshold"] is not None:
        source = (
            f"local and {len(basis['weeks_used'])} weekly baselines"
            if basis["source"] == "weekly_seasonal"
            else "local fallback due to insufficient weekly history"
        )
        values += f", limit {format_sli_value(impact['threshold'], impact['unit'])} ({source})"
    rate = impact["incident_request_rate"]
    traffic = (
        f"{'unavailable' if rate is None else f'{rate:.2f}'} requests/s, "
        f"{impact['coverage'] * 100:.0f}% sample coverage"
    )
    if impact["status"] == "DEGRADED":
        return f"{subject} regressed: {values} ({traffic}, onset {impact['onset_at']})."
    if impact["status"] == "NOT_DEGRADED":
        return f"{subject} shows no sustained regression: {values} ({traffic})."
    return (
        f"{subject} could not be compared ({', '.join(impact['reason_codes'])}): "
        f"{values} ({traffic})."
    )


def describe_hop(hop: Mapping[str, Any]) -> str:
    signal = hop["signal"]
    label = "failure rate" if signal["kind"] == "failure_rate" else "p95 latency"
    text = (
        f"{hop['service']} {hop['operation']} {label}: baseline "
        f"{format_sli_value(signal['baseline_value'], signal['unit'])}, incident "
        f"{format_sli_value(signal['incident_value'], signal['unit'])}"
    )
    if hop["correlation"] is not None:
        text += f", correlation with the entrypoint {hop['correlation']:.2f}"
    offset = hop["onset_offset_seconds"]
    if offset is not None:
        text += (
            ", same onset"
            if offset == 0
            else f", onset {abs(offset):.0f}s {'after' if offset > 0 else 'before'} it"
        )
    return text + _unobserved_text(signal)


def sli_hypotheses(
    assessment: Mapping[str, Any],
    context: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Express the assessment as unproven, evidence-linked hypotheses."""

    impact = describe_impact(assessment)
    outcome = assessment["outcome"]
    ranked = [
        hop
        for hop in assessment["hops"]
        if hop["status"] in RANKED_HOP_STATUSES
    ][:5]
    hypotheses: List[Dict[str, Any]] = []
    for hop in ranked:
        tied = (
            outcome == "TIED_HOPS"
            and hop["status"] == "ASSOCIATED"
            and hop["service"] in assessment["leading_services"]
        )
        role = (
            "lies on the affected call path and appears to propagate the regression"
            if hop["status"] == "PROPAGATING"
            else "is one of several equally associated hops"
            if tied
            else "is an associated hop on the configured call path"
        )
        hypotheses.append(
            _hypothesis(
                f"{impact} {hop['service']} {role} ({describe_hop(hop)}). "
                "This is an association, not a verified cause.",
                _service_entity(assessment, context, hop["service"]),
                "competing" if tied else "unresolved",
                hop["evidence_ids"],
                assessment["missing_evidence"],
            )
        )
    if not hypotheses:
        unjudged = [
            f"{hop['service']} {hop['operation']}"
            for hop in assessment["hops"]
            if hop["status"] == "INSUFFICIENT_DATA"
        ]
        conclusion = {
            "NO_ASSOCIATED_HOP": (
                "No configured downstream hop was seen to regress in step with it, "
                f"but {', '.join(unjudged)} could not be judged. That dependency, "
                "the entrypoint service or an undeclared dependency remains possible."
                if unjudged
                else "No configured downstream hop regressed in step with it, so the "
                "entrypoint service or an undeclared dependency remains possible."
            ),
            "NO_SLI_REGRESSION": (
                "The alerted degradation is not confirmed by the collected telemetry."
            ),
        }.get(outcome, "No affected hop was ranked because telemetry is insufficient.")
        hypotheses.append(
            _hypothesis(
                f"{impact} {conclusion}",
                _service_entity(
                    assessment, context, assessment["entrypoint"]["service"]
                ),
                "unresolved",
                # A change elsewhere is listed separately; it does not support this.
                [
                    evidence_id
                    for evidence_id in assessment["evidence_ids"]
                    if evidence_id
                    not in {item["evidence_id"] for item in assessment["changes"]}
                ],
                assessment["missing_evidence"],
            )
        )
    return [{"rank": rank, **item} for rank, item in enumerate(hypotheses, start=1)]


def _hypothesis(
    summary: str,
    entity: Mapping[str, Any],
    status: str,
    evidence_ids: Sequence[str],
    missing: Sequence[str],
) -> Dict[str, Any]:
    return {
        "cause_id": None,
        "summary": summary,
        "entity": dict(entity),
        # Zero encodes "no causal proof", as for other unresolved deterministic
        # results. Association strength is stated separately in the summary.
        "confidence": 0.0,
        "status": status,
        "supporting_evidence_ids": list(evidence_ids),
        "contradicting_evidence_ids": [],
        "reference_document_ids": [],
        "missing_evidence": list(missing),
    }


def _service_entity(
    assessment: Mapping[str, Any], context: Mapping[str, Any], service: str
) -> Dict[str, Any]:
    for path in context["state_paths"]:
        for entity in path["entities"]:
            if (
                entity.get("domain") == "web-service"
                and entity.get("entity_type") == "Service"
                and entity.get("name") == service
                and entity.get("scope", {}).get("namespace") == assessment["namespace"]
                and entity.get("scope", {}).get("cluster_id") == assessment["cluster_id"]
            ):
                return copy.deepcopy(dict(entity))
    return {
        "cluster_id": assessment["cluster_id"],
        "api_version": "v1",
        "kind": "Service",
        "namespace": assessment["namespace"],
        "name": service,
        "uid": None,
        "exists": True,
    }


def sli_verification_conditions(assessment: Mapping[str, Any]) -> List[str]:
    entrypoint = assessment["entrypoint"]
    name = f"{entrypoint['service']} {entrypoint['operation']}"
    conditions = []
    if assessment["leading_services"]:
        conditions.append(
            "Inspect traces, logs, resource state and recent changes for "
            + ", ".join(assessment["leading_services"])
            + " around the recorded onset to confirm or reject a mechanism."
        )
    threshold = assessment["impact"]["threshold"]
    if threshold is not None:
        conditions.append(
            f"{name} returns below "
            f"{format_sli_value(threshold, assessment['impact']['unit'])} "
            "with traffic at or above the configured minimum."
        )
    else:
        conditions.append(
            f"Restore SLI, traffic and baseline telemetry for {name}, then re-evaluate."
        )
    return conditions


SLI_LIMITATION = (
    "SLI hop ranking is a statistical association between time series; it does not "
    "prove causality and never sets the verified root cause."
)


def apply_sli_assessment(
    report: Dict[str, Any],
    assessment: Mapping[str, Any],
    context: Mapping[str, Any],
    *,
    hops_first: bool = True,
) -> None:
    """Attach impact and, without a proven cause, add the ranked hops."""

    report["sli_assessment"] = copy.deepcopy(dict(assessment))
    report["limitations"].append(SLI_LIMITATION)
    if report["root_cause"] is not None:
        return
    others = []
    for item in report["hypotheses"]:
        # Without an accepted proof no producer, including the model, may present
        # its explanation of a statistical association as established.
        demoted = {**item}
        if demoted["status"] == "supported":
            demoted["status"] = "unresolved"
        others.append(demoted)
    hops = sli_hypotheses(assessment, context)
    report["hypotheses"] = [
        {**item, "rank": rank}
        for rank, item in enumerate(
            [*hops, *others] if hops_first else [*others, *hops], start=1
        )
    ]
    report["remediation"]["verification_conditions"] = list(
        dict.fromkeys(
            [
                *sli_verification_conditions(assessment),
                *report["remediation"]["verification_conditions"],
            ]
        )
    )
