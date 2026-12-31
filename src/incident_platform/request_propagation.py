"""Directional hypotheses from complete, route-paired request traces."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import median


@dataclass
class Span:
    service: str
    parent: str | None
    start: float
    end: float
    error: bool | None
    operation: str
    cache_hit: bool | None


def request_tree(request):
    """Reject incomplete, detached or temporally inconsistent call trees."""
    if request.get("topology_complete", True) is not True:
        return None
    spans = {}
    for item in request["spans"]:
        if not isinstance(item, Mapping):
            return None
        key, parent = item.get("span_id"), item.get("parent_span_id")
        service, operation = item.get("service"), item.get("operation", "")
        start, duration = item.get("start_ms"), item.get("duration_ms")
        if (
            not isinstance(key, str) or not key or key in spans
            or parent is not None and not isinstance(parent, str)
            or not isinstance(service, str) or not service
            or not isinstance(operation, str)
            or type(start) not in (float, int) or not 0 <= start < 1e15
            or type(duration) not in (float, int) or not 0 < duration < 1e15
            or start + duration <= start
        ):
            return None
        error = item.get("error")
        cache_hit = item.get("cache_hit")
        spans[key] = Span(service, parent or None, start, start + duration,
                          error if type(error) is bool else None, operation,
                          cache_hit if type(cache_hit) is bool else None)
    roots = [key for key, span in spans.items() if span.parent is None]
    if len(roots) != 1:
        return None
    children = defaultdict(list)
    for key, span in spans.items():
        if span.parent is None:
            continue
        parent = spans.get(span.parent)
        if parent is None or not parent.start <= span.start < span.end <= parent.end:
            return None
        children[span.parent].append(key)
    order = [roots[0]]
    paths = {roots[0]: ((spans[roots[0]].service, spans[roots[0]].operation),)}
    for key in order:
        for child in children[key]:
            span = spans[child]
            paths[child] = (*paths[key], (span.service, span.operation))
            order.append(child)
    if len(order) != len(spans):
        return None
    return spans, children, order, paths, request.get("duration_ms")


def _failure_roles(tree):
    spans, children, order, _, _ = tree
    reports = defaultdict(set)
    boundary = {}
    successes = {(span.parent, span.service, span.operation) for span in spans.values()
                 if span.error is False}
    for key in reversed(order):
        span = spans[key]
        reachable = set()
        for child in children[key]:
            target = spans[child]
            if target.error is False:
                continue  # A successful call contains any recovered failure.
            if target.error is None or (key, target.service, target.operation) in successes:
                reachable.add(None)
            elif target.service == span.service:
                reachable.update(boundary[child])
            else:
                reachable.add(target.service)
        boundary[key] = reachable
        parent = spans.get(span.parent)
        if span.error is True and not (
            parent and parent.service == span.service and parent.error is True
        ):
            if (span.parent, span.service, span.operation) in successes:
                reachable.add(None)
            reports[span.service].add(
                ("possible_origin", None) if not reachable else
                ("possible_relay", next(iter(reachable)))
                if len(reachable) == 1 and None not in reachable else ("ambiguous", None)
            )
    return reports


def _paired(controls, affected, minimum, control_count, affected_count):
    return (len(controls) >= max(minimum, 0.8 * control_count)
            and len(affected) >= max(minimum, 0.8 * affected_count))


def _result(status, **fields):
    return {"status": status, **fields}


def _combine(evidence):
    if not evidence or all(item["status"] == "insufficient" for item in evidence):
        return _result("insufficient")
    if all(item == evidence[0] for item in evidence):
        return evidence[0]
    return _result("ambiguous")


def _error_route(control, affected, service, minimum):
    controls = [tree for tree in control if tree and any(
        span.service == service and span.error is not None for span in tree[0].values()
    )]
    observed = [tree for tree in affected if tree and any(
        span.service == service and span.error is not None for span in tree[0].values()
    )]
    if not _paired(controls, observed, minimum, len(control), len(affected)):
        return _result("insufficient")
    reports = [_failure_roles(tree).get(service, set()) for tree in observed]
    failed = [report for report in reports if report]
    if len(failed) < minimum:
        return _result("insufficient")
    candidates = set().union(*failed)
    if len(candidates) != 1:
        return _result("ambiguous")
    status, target = candidates.pop()
    if target is not None and not all(any(
        span.service == target and span.error is False for span in tree[0].values()
    ) for tree in controls):
        return _result("insufficient")
    return _result(status, **({"downstream": target} if target is not None else {}))


def _union_length(intervals):
    total = right = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, right))
        right = max(right, end)
    return total


def _exposures(tree, service):
    spans, _, order, paths, _ = tree
    calls = defaultdict(list)
    for key in order:
        span = spans[key]
        path = paths[key]
        if span.service == service and all(ancestor != service for ancestor, _ in path[:-1]):
            calls[path].append(span)
    return {path: sorted(group, key=lambda span: span.start) for path, group in calls.items()}


def _counterfactual_route(control, affected, service, minimum, threshold):
    baselines = defaultdict(list)
    for tree in control:
        if tree is None:
            continue
        for path, calls in _exposures(tree, service).items():
            if all(span.error is not True for span in calls):
                baselines[path, len(calls)].append([span.end - span.start for span in calls])
    normals = {
        key: tuple(map(median, zip(*samples)))
        for key, samples in baselines.items()
        if len(samples) >= max(minimum, 0.8 * len(control))
    }
    bounds = []
    for tree in affected:
        if tree is None:
            continue
        exposures = _exposures(tree, service)
        if not exposures or any((path, len(calls)) not in normals
                                for path, calls in exposures.items()):
            continue
        windows = []
        for path, calls in exposures.items():
            for span, baseline in zip(calls, normals[path, len(calls)]):
                saving = span.end - span.start - baseline
                if saving > 0:
                    windows.append((span.start + baseline, span.end))
        duration = tree[-1]
        upper = min(duration, _union_length(windows))
        bounds.append((upper, duration - upper))
    if len(bounds) < max(minimum, 0.8 * len(affected)):
        return _result("insufficient")
    return _result(
        "estimated",
        samples=len(bounds),
        median_savings_lower_ms=0.0,
        median_savings_upper_ms=median(upper for upper, _ in bounds),
        median_adjusted_duration_lower_ms=median(adjusted for _, adjusted in bounds),
        median_adjusted_duration_upper_ms=median(upper + adjusted for upper, adjusted in bounds),
        possibly_below_threshold=sum(adjusted < threshold for _, adjusted in bounds),
    )


def _cache_route(control, affected, service, minimum):
    def labeled(tree, hit):
        calls = [span for span in tree[0].values() if span.service == service] if tree else []
        return bool(calls) and all(span.cache_hit is hit and span.error is not True for span in calls)

    hits = [tree for tree in control if labeled(tree, True)]
    misses = [tree for tree in affected if labeled(tree, False)]
    if not _paired(hits, misses, minimum, len(control), len(affected)):
        return False
    hits_outside = median(tree[-1] - _union_length([
        (span.start, span.end) for span in tree[0].values() if span.service == service
    ]) for tree in hits)
    misses_outside = median(tree[-1] - _union_length([
        (span.start, span.end) for span in tree[0].values() if span.service == service
    ]) for tree in misses)
    return misses_outside - hits_outside >= max(5, 0.25 * hits_outside)


def _callers(roles):
    callers = defaultdict(list)
    for service, role in roles.items():
        if role["status"] == "possible_relay":
            callers[role["downstream"]].append(service)
    return callers


def _ends_at_origin(service, roles):
    seen = set()
    while service not in seen:
        seen.add(service)
        role = roles.get(service, {})
        if role.get("status") == "possible_origin":
            return True
        if role.get("status") != "possible_relay":
            return False
        service = role["downstream"]
    return False


def _linked(routes, caller, downstream, minimum):
    for _, affected in routes:
        count = sum(
            any(path[-1][0] == downstream and path[-2][0] == caller
                for path in tree[3].values() if len(path) >= 2)
            for tree in affected if tree
        )
        if count < max(minimum, 0.8 * len(affected)):
            return False
    return bool(routes)


def analyze_requests(errors, latency, comparisons, minimum, threshold):
    """Aggregate per-route hypotheses without emitting request identities or routes."""
    error_routes = [(control, affected) for control, affected in errors.values()
                    if min(len(control), len(affected)) >= minimum]
    eligible_latency = [(route, control, affected) for route, (control, affected) in latency.items()
                        if min(len(control), len(affected)) >= minimum]
    latency_routes = [(control, affected) for _, control, affected in eligible_latency]
    errors_by_service = {
        service: _combine([_error_route(control, affected, service, minimum)
                           for control, affected in error_routes])
        if comparison["error"]["status"] == "positive" else _result("insufficient")
        for service, comparison in comparisons.items()
    }
    callers = _callers(errors_by_service)
    result = {}
    for service, comparison in comparisons.items():
        error = errors_by_service[service]
        if error["status"] == "possible_origin" and len(callers[service]) >= 2:
            error = _result("possible_common_dependency", upstream=sorted(callers[service]))
        elif error["status"] == "possible_relay" and not _ends_at_origin(service, errors_by_service):
            error = _result("ambiguous")
        estimates = [
            _counterfactual_route(control, affected, service, minimum,
                                  threshold[route] if isinstance(threshold, dict) else threshold)
            for route, control, affected in eligible_latency
        ]
        cache_misses = [_cache_route(control, affected, service, minimum)
                        for control, affected in latency_routes]
        latency_status = (
            "possible_cache_miss" if cache_misses and all(cache_misses) else
            "ambiguous" if any(cache_misses) else
            "estimated" if estimates and all(item["status"] == "estimated" for item in estimates)
            else "insufficient"
        )
        result[service] = {
            "status": error["status"] if error["status"] != "insufficient" else latency_status,
            "error": error,
            "latency": _result(latency_status, routes=estimates),
            "causality_verified": False,
        }
    direct_latency = {service: dict(item["latency"]) for service, item in result.items()}
    for service, comparison in comparisons.items():
        if comparison["latency"]["status"] not in ("neutral", "positive"):
            continue
        candidates = []
        for downstream, latency_evidence in direct_latency.items():
            if service == downstream:
                continue
            cache = latency_evidence["status"] == "possible_cache_miss"
            baseline = (
                comparison["latency"]["status"] == "neutral"
                and comparisons[downstream]["latency"]["status"] == "positive"
                and latency_evidence["status"] == "estimated"
                and all(estimate["median_savings_upper_ms"] >= 5
                        and estimate["possibly_below_threshold"] >= 0.8 * estimate["samples"]
                        for estimate in latency_evidence["routes"])
            )
            if (cache or baseline) and _linked(latency_routes, service, downstream, minimum):
                candidates.append(downstream)
        if len(candidates) > 1:
            result[service]["latency"]["status"] = "ambiguous"
        elif candidates:
            result[service]["latency"].update(status="possible_relay", downstream=candidates[0])
        if result[service]["error"]["status"] == "insufficient":
            result[service]["status"] = result[service]["latency"]["status"]
    return result
