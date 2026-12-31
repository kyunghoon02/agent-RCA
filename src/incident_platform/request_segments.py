"""Bounded request-level segment hypotheses within individual routes."""

import re
from collections import Counter, defaultdict
from math import comb

MAX_REQUESTS = 64
MAX_HYPOTHESES = 12
MIN_ARM = 5
MIN_EXPOSURE = 3
MIN_EFFECT = 0.30
ALPHA = 0.05
_CATEGORICAL = ("version", "region", "datastore_instance", "external_dependency")
_DIMENSIONS = (*_CATEGORICAL, "cache_hit", "db_call_count")


def _threshold(value):
    return value if type(value) in (int, float) and 0 < value < 2**63 / 1e6 else None


def _cohort(request, threshold):
    outcome = request.get("outcome")
    if outcome == "error":
        return "error"
    if outcome != "ok":
        return None
    if threshold is None:
        return "healthy"
    duration = request.get("duration_ms")
    if type(duration) not in (int, float) or not 0 <= duration < 2**63 / 1e6:
        return None
    return "slow" if duration >= threshold else "healthy"


def _category(request, dimension):
    segments = request.get("segments")
    if not isinstance(segments, dict):
        return None
    value = segments.get(dimension)
    if dimension in _CATEGORICAL:
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", value):
            return value
    elif dimension == "cache_hit":
        if type(value) is bool:
            return "hit" if value else "miss"
    elif type(value) is int and value >= 0:
        if value < 2:
            return str(value)
        if value < 4:
            return "2-3"
        return "4-7" if value < 8 else "8+"
    return None


def _fisher_exact(control, affected, control_exposed, affected_exposed):
    exposed = control_exposed + affected_exposed
    weights = [
        comb(control, count) * comb(affected, exposed - count)
        for count in range(max(0, exposed - affected), min(exposed, control) + 1)
    ]
    observed = comb(control, control_exposed) * comb(affected, affected_exposed)
    return sum(weight for weight in weights if weight <= observed) / comb(control + affected, exposed)


def _dimension_tests(route_index, cohort, control, affected, dimension):
    normal = Counter(filter(None, (_category(row, dimension) for row in control)))
    adverse = Counter(filter(None, (_category(row, dimension) for row in affected)))
    normal_known, adverse_known = sum(normal.values()), sum(adverse.values())
    if (
        min(normal_known, adverse_known) < MIN_ARM
        or 5 * normal_known < 4 * len(control)
        or 5 * adverse_known < 4 * len(affected)
    ):
        return
    categories = normal.keys() | adverse.keys()
    if len(categories) > 16:
        return
    # Number groups using sample frequency and label as deterministic tie-breakers.
    categories = sorted(categories, key=lambda value: (-(normal[value] + adverse[value]), value))
    for index, value in enumerate(categories, 1):
        before, after = normal[value], adverse[value]
        exposed = before + after
        if min(exposed, normal_known + adverse_known - exposed) < MIN_EXPOSURE:
            continue
        yield {
            "route_index": route_index, "cohort": cohort, "dimension": dimension,
            "category": f"group-{index}" if dimension in _CATEGORICAL else value,
            "control_requests": len(control), "affected_requests": len(affected),
            "control_observed": normal_known, "affected_observed": adverse_known,
            "control_exposed": before, "affected_exposed": after,
            "delta": after / adverse_known - before / normal_known,
            "p_value": _fisher_exact(normal_known, adverse_known, before, after),
        }


def compare_segments(requests, *, latency_threshold_ms, route_baselines=None):
    """Compare observed category prevalence between healthy and affected samples.

    Input is a bounded list of rows with route, outcome (ok/error), duration_ms
    and optional segments. Per-route positive thresholds override the fallback.
    Route indices start at one in input encounter order. Categorical values are
    represented by local group labels. Missing telemetry is omitted from
    prevalence denominators and subject to an arm-level coverage requirement.
    Two-sided Fisher tests use Holm correction across all eligible tests.
    Sampled cohort fractions describe association within the collected batch.
    """
    if not isinstance(requests, list) or len(requests) > MAX_REQUESTS:
        return []
    baselines = route_baselines if isinstance(route_baselines, dict) else {}
    fallback = _threshold(latency_threshold_ms)
    routes = {}
    for request in requests:
        if not isinstance(request, dict):
            continue
        route = request.get("route")
        if not isinstance(route, str) or not 1 <= len(route) <= 256 or not route.strip():
            continue
        baseline = baselines.get(route)
        resolved = _threshold(baseline.get("latency_threshold_ms")) if isinstance(baseline, dict) else None
        arm = _cohort(request, resolved or fallback)
        if arm is not None:
            routes.setdefault(route, defaultdict(list))[arm].append(request)
    if len(routes) > 12:
        return []
    tests = []
    for route_index, arms in enumerate(routes.values(), 1):
        for cohort in ("error", "slow"):
            control, affected = arms["healthy"], arms[cohort]
            if min(len(control), len(affected)) < MIN_ARM:
                continue
            for dimension in _DIMENSIONS:
                tests.extend(_dimension_tests(route_index, cohort, control, affected, dimension))
    tests.sort(key=lambda row: (row["p_value"], -abs(row["delta"])))
    hypotheses = []
    adjusted = 0.0
    for index, test in enumerate(tests):
        adjusted = max(adjusted, (len(tests) - index) * test["p_value"])
        if adjusted > ALPHA:
            break
        if abs(test["delta"]) + 1e-12 >= MIN_EFFECT:
            hypotheses.append({**test, "adjusted_p_value": adjusted, "status": "hypothesis"})
        if len(hypotheses) == MAX_HYPOTHESES:
            break
    return hypotheses
