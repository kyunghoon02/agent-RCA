"""Request-level association evidence and conservative cross-service ranking."""

from collections import defaultdict
from collections.abc import Mapping
from sys import float_info

from .errors import ContractViolation
from .evidence import parse_time
from .request_propagation import analyze_requests, request_tree


def _number(value):
    return type(value) in (int, float) and 0 <= value <= float_info.max


def _span_samples(spans, services):
    grouped = defaultdict(list)
    for span in spans:
        service = span.get("service") if isinstance(span, Mapping) else None
        if isinstance(service, str) and service in services:
            grouped[service].append(span)
    samples = {}
    for service, calls in grouped.items():
        errors = [call.get("error") for call in calls]
        inclusive = [call.get("duration_ms") for call in calls]
        own = [call.get("self_ms") for call in calls]
        samples[service] = {
            "error_rate": True if any(value is True for value in errors) else (
                False if all(value is False for value in errors) else None
            ),
            "duration_ms": max(inclusive) if all(map(_number, inclusive)) else None,
            "self_ms": max(own) if all(
                _number(value) and _number(duration) and value <= duration
                for value, duration in zip(own, inclusive)
            ) else None,
        }
    return samples


def _measure(samples, metric):
    return [
        sample[metric] for sample in samples
        if sample is not None and sample[metric] is not None
    ]


def _stat(values, metric):
    if not values:
        return None
    if metric == "error_rate":
        return sum(values) / len(values)
    ordered = sorted(values)
    middle = len(ordered) // 2
    upper = ordered[middle]
    if len(ordered) % 2:
        return upper
    lower = ordered[middle - 1]
    return lower + (upper - lower) / 2


def _route_comparison(control, affected, metric, min_samples):
    normal = _measure(control, metric)
    adverse = _measure(affected, metric)
    before, after = _stat(normal, metric), _stat(adverse, metric)
    delta = after - before if before is not None and after is not None else None
    eligible = (
        min(len(normal), len(adverse)) >= min_samples
        and len(normal) >= 0.8 * len(control)
        and len(adverse) >= 0.8 * len(affected)
    )
    direction = 0
    if eligible and metric != "duration_ms":
        if metric == "error_rate":
            cutoff = 0.2
        else:
            cutoff = max(5.0, 0.25 * before)
        if abs(delta) + 1e-12 >= cutoff:
            direction = 1 if delta > 0 else -1
    return {
        "control_samples": len(normal), "affected_samples": len(adverse),
        "control_value": before, "affected_value": after,
        "delta": delta, "eligible": eligible, "direction": direction,
    }


def _compare_routes(routes, service, min_samples, signal_metric):
    comparisons = []
    eligible_directions = []
    for control_requests, affected_requests in routes.values():
        control = [request.get(service) for request in control_requests]
        affected = [request.get(service) for request in affected_requests]
        metrics = {
            metric: _route_comparison(control, affected, metric, min_samples)
            for metric in ("error_rate", "duration_ms", "self_ms")
        }
        signal = metrics[signal_metric]
        if signal["eligible"]:
            eligible_directions.append(signal["direction"])
        comparisons.append({
            "control_requests": len(control), "affected_requests": len(affected),
            "control_present": sum(sample is not None for sample in control),
            "affected_present": sum(sample is not None for sample in affected),
            **metrics,
        })

    directions = set(eligible_directions)
    if not directions:
        status = "insufficient"
    elif directions == {1}:
        status = "positive"
    elif directions == {-1}:
        status = "negative"
    elif directions == {0}:
        status = "neutral"
    else:
        status = "mixed"
    return {
        "status": status,
        "eligible_routes": len(eligible_directions),
        "routes": comparisons,
    }


def compare_requests(requests, *, services, latency_threshold_ms=None, min_samples=5,
                     route_baselines=None):
    """Return {service: {"error": comparison, "latency": comparison}}.

    Error cohorts compare errors against OK requests, irrespective of duration.
    Latency cohorts compare OK requests at/above the threshold against faster OK
    requests with known duration. Resolved per-route historical cutoffs override
    the fixed cutoff for the primary comparison. When used, the fixed cutoff is
    also reported separately as latency_slo.
    Requests require a nonblank route, a known outcome and a list of spans.
    Route labels and input rows are omitted. Route summaries follow first
    occurrence order within each cohort, including unmatched routes.

    Each request contributes at most one metric value per service: any span
    error, longest span, and longest self time, respectively. A missing service
    or incomplete measurements supply no numeric sample. A true error remains
    known even if another call has unknown error status. A metric needs at
    least min_samples per arm and 80% arm coverage on a route. Error rates use
    request fractions, durations use medians, and deltas are affected minus
    control. Direction requires a 20 percentage point error-rate difference or
    a self-time difference of at least 5 ms and 25% of the control median.
    Inclusive duration is descriptive because it can include downstream time.
    All eligible routes must agree to emit directional evidence. These are
    descriptive thresholds, without significance or causal interpretation.

    Propagation requires complete trees with span_id, parent_span_id, start_ms
    and duration_ms. Its counterfactual bounds hold observed call starts and
    retry counts fixed and replace excess durations with route/path controls.
    They describe potential savings without observing which calls block the
    response. Bounds apply to the measured requests, not to future requests.
    """
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError("min_samples must be a positive integer")
    if latency_threshold_ms is not None and not _number(latency_threshold_ms):
        raise ValueError("latency_threshold_ms must be finite and nonnegative")

    allowed = dict.fromkeys(services)
    error_routes = defaultdict(lambda: ([], []))
    latency_routes = defaultdict(lambda: ([], []))
    error_trees = defaultdict(lambda: ([], []))
    latency_trees = defaultdict(lambda: ([], []))
    slo_routes = defaultdict(lambda: ([], []))
    cutoffs = {}
    historical_routes = set()
    for request in requests:
        if not isinstance(request, Mapping):
            continue
        route, outcome, spans = (
            request.get("route"), request.get("outcome"), request.get("spans")
        )
        if (
            not isinstance(route, str) or not route.strip()
            or outcome not in ("ok", "error") or not isinstance(spans, list)
        ):
            continue
        samples = _span_samples(spans, allowed)
        tree = request_tree(request)
        error_routes[route][outcome == "error"].append(samples)
        error_trees[route][outcome == "error"].append(tree)
        duration = request.get("duration_ms")
        if outcome != "ok" or not _number(duration):
            continue
        baseline = (route_baselines or {}).get(route)
        historical_cutoff = baseline.get("latency_threshold_ms") if isinstance(baseline, Mapping) else None
        cutoff = latency_threshold_ms
        if _number(historical_cutoff) and historical_cutoff > 0:
            cutoff = historical_cutoff
            historical_routes.add(route)
        if cutoff is not None:
            cutoffs[route] = cutoff
            latency_routes[route][duration >= cutoff].append(samples)
            latency_trees[route][duration >= cutoff].append(tree)
        if route_baselines and latency_threshold_ms is not None:
            slo_routes[route][duration >= latency_threshold_ms].append(samples)

    comparisons = {
        service: {
            "error": _compare_routes(error_routes, service, min_samples, "error_rate"),
            "latency": _compare_routes(latency_routes, service, min_samples, "self_ms"),
        }
        for service in allowed
    }
    if historical_routes:
        for service, comparison in comparisons.items():
            for route, summary in zip(latency_routes, comparison["latency"]["routes"]):
                summary["latency_threshold_ms"] = cutoffs[route]
                summary["threshold_source"] = "historical" if route in historical_routes else "fixed"
            if latency_threshold_ms is not None:
                comparison["latency_slo"] = {
                    "latency_threshold_ms": latency_threshold_ms,
                    **_compare_routes(slo_routes, service, min_samples, "self_ms"),
                }
    for service, propagation in analyze_requests(
        error_trees, latency_trees, comparisons, min_samples,
        cutoffs if historical_routes else latency_threshold_ms,
    ).items():
        comparisons[service]["propagation"] = propagation
    return comparisons


def _observation_sources(row):
    by_id = defaultdict(set)
    for observation in row.get("observations", ()):
        key, source = observation.get("evidence_id"), observation.get("source")
        if observation.get("service") == row["service"] and key and source:
            by_id[key].add(source)
    return {
        key: next(iter(sources)) for key, sources in by_id.items()
        if len(sources) == 1
    }


def _local_evidence(row):
    sources = _observation_sources(row)
    supporting = set()
    rebutted = set()
    candidates = []
    for finding in row.get("findings", ()):
        if finding.get("role") != "direct" or finding.get("family") == "open":
            continue
        scope = (finding.get("subject"), finding.get("family"))
        counters = sources.keys() & set(finding.get("counter_ids", ()))
        if counters and finding.get("level") in ("rejected", "unknown"):
            rebutted.add(scope)
        if not counters and finding.get("level") in ("likely", "highly_likely", "confirmed"):
            candidates.append((scope, finding))
    for scope, finding in candidates:
        if scope not in rebutted:
            supporting.update(sources.keys() & set(finding.get("support_ids", ())))
    overlap = any(
        item.get("service", row["service"]) == row["service"]
        and item.get("before_sha") and item.get("after_sha")
        and item["before_sha"] != item["after_sha"]
        and item.get("changed_lines")
        and supporting.intersection(item.get("evidence_ids", ()))
        for item in row.get("code_correlations", ())
    )
    return rebutted, {sources[key] for key in supporting}, overlap


def _onset(row):
    try:
        return parse_time(row.get("onset"), "service onset")
    except ContractViolation:
        return None


def _adjustment(row, comparison, onset, latest_onset, service_onsets):
    signals = []
    for cohort in ("error", "latency"):
        status = comparison.get(cohort, {}).get("status")
        if status == "positive":
            signals.append({"reason": f"{cohort}_request_difference", "points": 3})
        elif status == "negative":
            signals.append({"reason": f"{cohort}_request_counterevidence", "points": -4})
    propagation = comparison.get("propagation", {})
    if (comparison.get("latency", {}).get("status") == "neutral"
            and propagation.get("latency", {}).get("status") == "possible_cache_miss"):
        signals.append({"reason": "latency_request_difference", "points": 2})
    rebutted, sources, overlap = _local_evidence(row)
    # A scoped rebuttal can lower priority when neither another finding nor
    # a request comparison supplies positive evidence for the service.
    if rebutted and not sources and not any(signal["points"] > 0 for signal in signals):
        signals.append({"reason": "direct_finding_counterevidence", "points": -4})
    if sources:
        signals.append({"reason": "supported_direct_finding", "points": 2})
    if len(sources) >= 2:
        signals.append({"reason": "independent_observation_sources", "points": 1})
    if overlap:
        signals.append({"reason": "deployment_code_overlap", "points": 1})
    positive = any(signal["points"] > 0 for signal in signals)
    negative = any(signal["points"] < 0 for signal in signals)
    directional_relay = False
    for cohort in ("error", "latency"):
        hypothesis = propagation.get(cohort, {})
        target_onset = service_onsets.get(hypothesis.get("downstream"))
        if hypothesis.get("status") == "possible_relay" and (
            onset is None or target_onset is None
            or (target_onset - onset).total_seconds() <= 1
        ):
            directional_relay = True
    if directional_relay:
        signals.append({"reason": "possible_propagation", "points": -2})
    elif positive and row.get("role") == "possible_propagation":
        signals.append({"reason": "possible_propagation", "points": -1})
    if (
        positive and not negative and onset is not None and latest_onset is not None
        and onset < latest_onset
        and row.get("role") in ("possible_origin", "possible_independent_origin")
    ):
        signals.append({"reason": "earlier_corroborating_onset", "points": 1})
    score = sum(signal["points"] for signal in signals)
    if negative and score >= 0:
        signals.append({"reason": "counterevidence_caps_priority", "points": -1 - score})
        score = -1
    return {
        "score": score,
        "status": "counterevidence" if negative else "supported" if positive else "held",
        "adjustments": signals,
    }


def rerank_services(rows, differential):
    """Return copied rows with rank and a ranking explanation.

    Explanations are ranking.score, ranking.status and ranking.adjustments
    (reason and signed points). Prior rank breaks score ties. Equal scores and
    prior ranks retain their tie and order. No evidence leaves all ranks intact.
    Findings must cite same-service observations to affect ranking. Finding
    rebuttals invalidate support for their own subject and family. Distinct
    observation source labels are a proxy for independence, and a code overlap
    must cite supporting observations. Timing only corroborates other evidence.
    """
    onsets = [_onset(row) for row in rows]
    service_onsets = {row["service"]: onset for row, onset in zip(rows, onsets)}
    latest = max((onset for onset in onsets if onset is not None), default=None)
    ranked = [
        {**row, "ranking": _adjustment(
            row, differential.get(row["service"], {}), onset, latest, service_onsets,
        )}
        for row, onset in zip(rows, onsets)
    ]
    if not any(row["ranking"]["score"] for row in ranked):
        return ranked

    def priority(row):
        return -row["ranking"]["score"], row["rank"]

    ranked.sort(key=priority)
    previous = None
    for position, row in enumerate(ranked, 1):
        current = priority(row)
        if current != previous:
            rank = position
            previous = current
        row["rank"] = rank
    return ranked
