"""Assess feature SLO burn and incident impact from scoped Prometheus aggregates."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from types import MappingProxyType
from urllib.parse import urlencode, urlsplit

from .errors import PermanentProviderError, RetryableProviderError
from .providers.http import BoundedJSONTransport
from .providers.prometheus import _validate_base_url

DAY = 86400
BURN_TIERS = (
    ("page", 14.4, 300, 3600),
    ("page", 6.0, 1800, 21600),
    ("ticket", 1.0, 7200, 3 * DAY),
)
_SCOPE_LABELS = {"cluster", "namespace", "service", "feature"}
_COUNTERS = ("requests", "bad", "errors", "slow")
_USERS = ("active", "affected")


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("integer out of range")
    return value


def _metrics(value, keys):
    if not isinstance(value, Mapping) or set(value) != set(keys):
        raise ValueError("invalid metric mapping")
    if any(not isinstance(name, str) or not re.fullmatch(
        r"[a-zA-Z_:][a-zA-Z0-9_:]{0,127}", name
    ) for name in value.values()) or len(set(value.values())) != len(keys):
        raise ValueError("invalid or duplicate metric name")
    return MappingProxyType(dict(value))


@dataclass(frozen=True)
class FeatureSLO:
    scope: Mapping[str, str]
    objective: float
    latency_threshold_ms: int
    budget_seconds: int
    scrape_seconds: int
    min_requests: int
    counters: Mapping[str, str]
    users: Mapping[str, str] | None = None

    def __post_init__(self):
        scope = self.scope
        if (not isinstance(scope, Mapping) or not {"service", "feature"} <= scope.keys() <= _SCOPE_LABELS
                or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", v)
                       for v in scope.values())):
            raise ValueError("invalid feature scope")
        objective = self.objective
        if type(objective) not in (int, float) or not 0.5 <= objective < 1:
            raise ValueError("invalid SLO objective")
        _integer(self.latency_threshold_ms, 1, 600_000)
        _integer(self.budget_seconds, 3 * DAY, 90 * DAY)
        _integer(self.scrape_seconds, 1, 150)
        _integer(self.min_requests, 1, 10**9)
        object.__setattr__(self, "scope", MappingProxyType(dict(scope)))
        object.__setattr__(self, "counters", _metrics(self.counters, _COUNTERS))
        if self.users is not None:
            object.__setattr__(self, "users", _metrics(self.users, _USERS))

    @classmethod
    def parse(cls, value):
        required = {"scope", "objective", "latency_threshold_ms", "budget_seconds",
                    "scrape_seconds", "min_requests", "counters"}
        if not isinstance(value, dict) or not required <= value.keys() <= required | {"users"}:
            raise ValueError("invalid SLO fields")
        return cls(**value)


class SLOPrometheusClient:
    """Fetch one unlabeled aggregate at a pinned evaluation time."""

    def __init__(self, base_url, *, bearer_token=None, transport=None):
        self.base_url = _validate_base_url(base_url)
        if bearer_token and urlsplit(self.base_url).scheme != "https":
            raise ValueError("Prometheus bearer credentials require HTTPS")
        self.headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else {}
        self.transport = transport or BoundedJSONTransport(max_response_bytes=32 * 1024)

    def query(self, expression: str, at: int) -> float | None:
        params = urlencode({"query": expression, "time": at, "timeout": "4s"})
        payload = self.transport.get_json(
            f"{self.base_url}/api/v1/query?{params}", headers=self.headers, timeout_seconds=5,
        )
        data = payload.get("data")
        if (payload.get("status") != "success" or payload.get("warnings") or payload.get("infos")
                or not isinstance(data, dict) or data.get("resultType") != "vector"):
            raise PermanentProviderError("unusable SLO query response")
        result = data.get("result")
        if result == []:
            return None
        if (not isinstance(result, list) or len(result) != 1
                or not isinstance(result[0], dict) or result[0].get("metric") != {}):
            raise PermanentProviderError("expected one unlabeled aggregate")
        sample = result[0].get("value")
        if (not isinstance(sample, list) or len(sample) != 2
                or type(sample[0]) not in (int, float) or sample[0] != at
                or not isinstance(sample[1], str)):
            raise PermanentProviderError("invalid SLO sample")
        try:
            count = float(sample[1])
        except ValueError:
            raise PermanentProviderError("invalid SLO sample") from None
        if not math.isfinite(count) or count < 0:
            raise PermanentProviderError("invalid SLO sample")
        return count


def _selector(metric, labels):
    return metric + "{" + ",".join(f'{key}="{value}"' for key, value in sorted(labels.items())) + "}"


def counter_expression(slo: FeatureSLO, kind: str, seconds: int) -> str:
    """Require 80% of expected scrapes for every observed series before summing."""
    _integer(seconds, 1, 90 * DAY)
    labels = dict(slo.scope)
    if kind in {"bad", "slow"}:
        labels["latency_threshold_ms"] = str(slo.latency_threshold_ms)
    series = f"{_selector(slo.counters[kind], labels)}[{seconds}s]"
    minimum = max(2, math.ceil(seconds * 0.8 / slo.scrape_seconds))
    return f"sum(increase({series})) and (min(count_over_time({series})) >= {minimum})"


def _observe(query, expression, at):
    try:
        value = query(expression, at)
    except (PermanentProviderError, RetryableProviderError):
        return None, "query_unavailable"
    if value is None:
        return None, "missing_or_sparse_samples"
    if type(value) not in (int, float) or not 0 <= value <= 2**53:
        return None, "invalid_count"
    return value, None


def _exceeds(left, right):
    return left > right and not math.isclose(left, right, rel_tol=1e-12)


def _error_budget(slo):
    return float(1 - Decimal(str(slo.objective)))


def _window(slo, query, seconds, at, *, incident=False):
    result = {"window_seconds": seconds, "end": at}
    counts = {}
    for kind in _COUNTERS if incident else ("requests", "bad"):
        count, gap = _observe(query, counter_expression(slo, kind, seconds), at)
        if gap:
            return {**result, "status": "unknown", "reason": gap, "metric": kind}
        counts[kind] = count
    total, bad = counts["requests"], counts["bad"]
    if _exceeds(bad, total) or (incident and (
        _exceeds(max(counts["errors"], counts["slow"]), bad)
        or _exceeds(bad, counts["errors"] + counts["slow"])
    )):
        return {**result, "status": "unknown", "reason": "inconsistent_counts"}
    if total < slo.min_requests:
        return {**result, "status": "unknown", "reason": "insufficient_requests",
                "request_count": total}
    ratio = min(bad, total) / total
    result.update(status="observed", request_count=total, affected_request_count=bad,
                  affected_request_ratio=ratio, burn_rate=ratio / _error_budget(slo))
    if incident:
        result.update(error_request_count=counts["errors"], slow_request_count=counts["slow"])
    return result


def _priority(windows):
    evaluations = []
    for priority, threshold, short, long in BURN_TIERS:
        rates = [windows[seconds].get("burn_rate") for seconds in (short, long)]
        if any(rate is not None and rate < threshold for rate in rates):
            status = "clear"
        elif None in rates:
            status = "unknown"
        else:
            status = "triggered"
        evaluations.append({"priority": priority, "threshold": threshold, "status": status,
                            "short_seconds": short, "long_seconds": long})
    for priority in ("page", "ticket"):
        statuses = {row["status"] for row in evaluations if row["priority"] == priority}
        if "triggered" in statuses:
            return priority, evaluations
        if "unknown" in statuses:
            return "unknown", evaluations
    return "normal", evaluations


def _user_impact(slo, query, start, end, at):
    if slo.users is None:
        return {"status": "not_configured"}
    labels = {**slo.scope, "incident_start": str(start), "incident_end": str(end),
              "latency_threshold_ms": str(slo.latency_threshold_ms)}
    counts = {}
    for kind, metric in slo.users.items():
        selector = _selector(metric, labels)
        # An upstream aggregate is authoritative only when exactly one series matches.
        expression = f"max({selector}) and (count({selector}) == 1)"
        count, gap = _observe(query, expression, at)
        if gap:
            return {"status": "unknown", "reason": gap}
        if count != int(count):
            return {"status": "unknown", "reason": "invalid_unique_user_count"}
        counts[kind] = int(count)
    if counts["affected"] > counts["active"]:
        return {"status": "unknown", "reason": "inconsistent_user_counts"}
    if counts["active"] == 0:
        return {"status": "unknown", "reason": "no_active_users"}
    return {"status": "observed", "active_users": counts["active"],
            "affected_users": counts["affected"],
            "affected_user_ratio": counts["affected"] / counts["active"]}


def parse_timestamp(value: str) -> int:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None or timestamp.microsecond:
        raise ValueError("expected a whole-second timestamp with timezone")
    return int(timestamp.astimezone(timezone.utc).timestamp())


def assess_slo_impact(slo: FeatureSLO, query, *, as_of: int,
                      incident_start: int, incident_end: int) -> dict:
    """Evaluate rolling windows at as_of and impact at the incident's end."""
    if not all(type(value) is int for value in (as_of, incident_start, incident_end)):
        raise ValueError("expected integer epoch timestamps")
    if not 0 <= incident_start < incident_end <= as_of or incident_end - incident_start > 90 * DAY:
        raise ValueError("invalid incident interval")
    seconds = sorted({slo.budget_seconds, *(s for tier in BURN_TIERS for s in tier[2:])})
    windows = {s: _window(slo, query, s, as_of) for s in seconds}
    budget = dict(windows[slo.budget_seconds])
    if budget["status"] == "observed":
        allowed = budget["request_count"] * _error_budget(slo)
        remaining = allowed - budget["affected_request_count"]
        budget.update(allowed_bad_requests=allowed, remaining_bad_requests=max(0, remaining),
                      overspent_bad_requests=max(0, -remaining),
                      consumed_fraction=budget["burn_rate"],
                      remaining_fraction=max(0, 1 - budget["burn_rate"]))
    priority, tiers = _priority(windows)
    incident = _window(slo, query, incident_end - incident_start, incident_end, incident=True)
    incident.update(start=incident_start,
                    users=_user_impact(slo, query, incident_start, incident_end, as_of))
    return {"scope": dict(slo.scope), "objective": slo.objective,
            "latency_threshold_ms": slo.latency_threshold_ms, "as_of": as_of,
            "budget": budget, "priority": priority, "burn_tiers": tiers,
            "rolling_windows": list(windows.values()), "incident": incident}
