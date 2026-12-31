"""Recovery actions an operator performed, and what the SLIs showed afterwards.

An operator states what was done and when. A worker then compares the entrypoint
of that Incident with the same pre-incident baseline and thresholds as the RCA,
over a later period. It reads telemetry only: nothing here can act on a service,
and no verdict says that the action caused what followed.
"""

from __future__ import annotations

import copy
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from .errors import (
    ContractViolation,
    ProviderError,
    RetryableProviderError,
    WorkLeaseLost,
)
from .evidence import (
    CollectionRequest,
    EvidenceWindow,
    ResourceScope,
    format_time,
    parse_time,
)
from .krca_runtime import KRCARuntimeConfig, KRCARuntimeProfile
from .providers.prometheus import PrometheusRangeClient
from .sli import (
    SLI_KINDS,
    TRAFFIC_LOST,
    SLIAssessmentRequest,
    compare_sli,
    format_sli_value,
)


RECOVERED = "RECOVERED"
NOT_RECOVERED = "NOT_RECOVERED"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
MAXIMUM_ATTEMPTS = 5
# Prometheus may store the last samples of a period a moment after it ends.
INGESTION_DELAY = timedelta(seconds=60)


@dataclass(frozen=True)
class RecoveryPolicy:
    """How long an entrypoint must stay normal, and how long that is awaited."""

    stable_seconds: int = 600
    maximum_seconds: int = 3600

    def __post_init__(self) -> None:
        if not 60 <= self.stable_seconds <= 3600:
            raise ValueError("the stable period must be between 60 and 3600 seconds")
        if not self.stable_seconds <= self.maximum_seconds <= 86400:
            raise ValueError(
                "recovery observation must last between one stable period and a day"
            )


# --- Judging one period ---------------------------------------------------------------


@dataclass(frozen=True)
class RecoverySchedule:
    """Fixed consecutive periods after one action, whenever a worker reads them."""

    first_end: datetime
    limit: datetime
    stable: timedelta

    @classmethod
    def after(
        cls,
        performed_at: datetime,
        next_action_at: Optional[datetime],
        *,
        settle_seconds: float,
        policy: RecoveryPolicy,
    ) -> "RecoverySchedule":
        # A rate() sample shortly after the action still averages over what preceded it.
        settled = performed_at + timedelta(seconds=settle_seconds)
        stable = timedelta(seconds=policy.stable_seconds)
        limit = settled + timedelta(seconds=policy.maximum_seconds)
        return cls(
            first_end=settled + stable,
            # Later telemetry follows the next action as well as this one.
            limit=min(limit, next_action_at) if next_action_at else limit,
            stable=stable,
        )

    def aligned(self, end: Optional[datetime]) -> datetime:
        """The first period of this schedule that does not end before ``end``.

        A stored end may stem from other settings. Used as it is, its period could
        reach back to before the action; an earlier one may have been read already.
        """

        if end is None or end <= self.first_end:
            return self.first_end
        periods = -((self.first_end - end) // self.stable)
        return self.first_end + periods * self.stable

    def following(self, end: datetime) -> Optional[datetime]:
        following = end + self.stable
        return following if following <= self.limit else None


def settle_seconds(config: KRCARuntimeConfig, sli: SLIAssessmentRequest) -> float:
    """The onset lead already has to cover the range of the queries."""

    return max(sli.policy.onset_lead_seconds, config.query_spec.longest_range_seconds)


def _baseline_period(sli: SLIAssessmentRequest) -> Tuple[datetime, datetime]:
    boundary = parse_time(sli.incident_start, "incident_start") - timedelta(
        seconds=sli.policy.onset_lead_seconds
    )
    return boundary - timedelta(seconds=sli.policy.baseline_seconds), boundary


def check_period(
    client: PrometheusRangeClient,
    config: KRCARuntimeConfig,
    profile: KRCARuntimeProfile,
    sli: SLIAssessmentRequest,
    incident_id: str,
    *,
    start: datetime,
    end: datetime,
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """Judge both SLIs of the entrypoint in one period: verdict, reasons, signals."""

    provider = config.provider(client, profile, sli)
    baseline_start, boundary = _baseline_period(sli)

    def request(window_start: datetime, window_end: datetime) -> CollectionRequest:
        return CollectionRequest(
            request_id=f"recovery-{incident_id}",
            incident_id=incident_id,
            window=EvidenceWindow(format_time(window_start), format_time(window_end)),
            scope=ResourceScope(config.namespace, (sli.source.service,)),
            timeout_seconds=config.collection.timeout_seconds / 2,
        )

    deadline = time.monotonic() + config.collection.timeout_seconds
    before = provider.read_api(sli.source, request(baseline_start, boundary))
    after = provider.read_api(sli.source, request(start, end))
    history = (
        provider.read_seasonal_history(
            sli,
            request(baseline_start, boundary),
            deadline,
            # Both three-query reads and the final recent-traffic check.
            reserved_queries=7,
        )
        if sli.policy.seasonal_weeks
        else None
    )
    # The comparison expects one timeline, so the baseline is moved up to the period.
    # Its samples keep their distances; the time between the two is never read.
    offset = start.timestamp() - boundary.timestamp()

    def timeline(metric: str) -> Dict[float, float]:
        return {
            **{
                time + offset: value
                for time, value in before[metric].samples.items()
                if time < boundary.timestamp()
            },
            **after[metric].samples,
        }

    traffic = timeline("qps")
    signals = []
    for kind in SLI_KINDS:
        values = timeline(kind)
        series = [item[name] for item in (before, after) for name in (kind, "qps")]
        comparison = compare_sli(
            kind,
            values,
            traffic,
            start=start.timestamp() - sli.policy.baseline_seconds,
            incident_start=start.timestamp() + sli.policy.onset_lead_seconds,
            end=end.timestamp(),
            step_seconds=config.query_spec.step_seconds,
            policy=sli.policy,
            truncated=any(item.truncated for item in series),
            seasonal_medians=history if kind == sli.sli_kind else None,
        )
        observed = [
            value
            for time, value in values.items()
            if time >= start.timestamp() and time in traffic
        ]
        # A shorter pause at the end cannot hide a sustained return to normal.
        still_breaching_from = (
            end.timestamp()
            - (sli.policy.minimum_incident_samples - 1) * config.query_spec.step_seconds
        )
        signals.append(
            _signal(
                comparison,
                observed,
                still_breaching_from=still_breaching_from,
                warned=any(item.warnings for item in series),
            )
        )
    verdict, reasons = _verdict(signals)
    if verdict != RECOVERED:
        return verdict, reasons, signals
    # Both SLIs average over their range and look normal for a while without requests.
    recent = provider.read_recent_traffic(sli.source, request(start, end))
    if recent is not None and recent.warnings:
        doubt = "PROMETHEUS_WARNING"
    elif recent is None or not recent.samples:
        doubt = "RECENT_TRAFFIC_UNCONFIRMED"
    elif max(recent.samples.values()) <= 0:
        doubt = TRAFFIC_LOST
    else:
        return verdict, reasons, signals
    signals = [
        {
            **item,
            "status": INSUFFICIENT_DATA,
            "reason_codes": [*item["reason_codes"], doubt],
        }
        for item in signals
    ]
    return INSUFFICIENT_DATA, [doubt], signals


def _signal(
    comparison: Mapping[str, Any],
    observed: Sequence[float],
    *,
    still_breaching_from: float,
    warned: bool,
) -> Dict[str, Any]:
    threshold = comparison["threshold"]
    breaching = (
        0 if threshold is None else sum(value >= threshold for value in observed)
    )
    reasons = list(comparison["reason_codes"])
    if warned:
        # A warning may stand for series that are missing from the answer.
        reasons.append("PROMETHEUS_WARNING")
    last_breach = comparison["last_breach_at"]
    if comparison["status"] == INSUFFICIENT_DATA or warned:
        status = INSUFFICIENT_DATA
    elif (
        last_breach is not None
        and parse_time(last_breach, "last_breach_at").timestamp()
        >= still_breaching_from
    ):
        status = "DEGRADED"
    elif breaching:
        # Sustained but over, or too short to be sustained: neither state is shown.
        status = "UNSTABLE"
        reasons.append("NO_STABLE_PERIOD")
    else:
        status = "NORMAL"
    signal = {
        "kind": comparison["kind"],
        "unit": comparison["unit"],
        "status": status,
        "reason_codes": reasons,
        "baseline_value": comparison["baseline_value"],
        "observed_value": comparison["incident_value"],
        "threshold": threshold,
        "baseline_request_rate": comparison["baseline_request_rate"],
        "observed_request_rate": comparison["incident_request_rate"],
        "baseline_samples": comparison["baseline_samples"],
        "observed_samples": len(observed),
        "breaching_samples": breaching,
        "coverage": comparison["coverage"],
        "last_breach_at": last_breach,
    }
    if "threshold_basis" in comparison:
        signal["threshold_basis"] = comparison["threshold_basis"]
    return signal


def _verdict(signals: Sequence[Mapping[str, Any]]) -> Tuple[str, List[str]]:
    """Both SLIs must be normal; one that is still degraded is enough to deny it."""

    if any(item["status"] == "DEGRADED" for item in signals):
        return NOT_RECOVERED, ["SUSTAINED_REGRESSION"]
    unclear = [item for item in signals if item["status"] != "NORMAL"]
    if unclear:
        codes = [code for item in unclear for code in item["reason_codes"]]
        return INSUFFICIENT_DATA, [
            code for code in dict.fromkeys(codes) if code != "NO_SUSTAINED_REGRESSION"
        ]
    reasons = ["STABLE_PERIOD_NORMAL"]
    if any("BASELINE_ALREADY_ELEVATED" in item["reason_codes"] for item in signals):
        # Back to its baseline, which was not a healthy one.
        reasons.append("BASELINE_ALREADY_ELEVATED")
    return RECOVERED, reasons


# --- Worker ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveryClaim:
    """One leased verification; ``window_end`` is empty before the first check."""

    action_id: str
    incident: Mapping[str, Any]
    performed_at: datetime
    next_action_at: Optional[datetime]
    window_end: Optional[datetime]
    claim_token: str
    attempt_count: int


class RecoveryRepository(Protocol):
    def claim_next(
        self,
        *,
        namespace: str,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
    ) -> Optional[RecoveryClaim]:
        ...

    def postpone(
        self,
        claim: RecoveryClaim,
        *,
        window_end: datetime,
        available_at: datetime,
        now: datetime,
        failed: bool,
    ) -> None:
        """Return a claim whose period is not over or could not be read yet."""
        ...

    def finish(
        self,
        claim: RecoveryClaim,
        result: Mapping[str, Any],
        *,
        window_end: Optional[datetime],
        next_end: Optional[datetime],
        next_available_at: Optional[datetime],
        now: datetime,
    ) -> None:
        """Store one check together with what follows it."""
        ...


ProfileSelector = Callable[
    [Mapping[str, Any], KRCARuntimeConfig], Optional[KRCARuntimeProfile]
]


class RecoveryVerifier:
    """Check one due period at a time until an entrypoint is stable or time is up."""

    def __init__(
        self,
        repository: RecoveryRepository,
        client: PrometheusRangeClient,
        config: KRCARuntimeConfig,
        select_profile: ProfileSelector,
        *,
        worker_id: str,
        lease_duration: timedelta,
        policy: RecoveryPolicy = RecoveryPolicy(),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        samples = policy.stable_seconds // config.query_spec.step_seconds
        if config.sli_policy is None:
            raise ValueError("recovery verification needs a service adapter with SLIs")
        if samples < config.sli_policy.minimum_incident_samples:
            raise ValueError("the stable period cannot hold the minimum sample count")
        if samples + 1 > config.query_spec.max_samples_per_query:
            raise ValueError("the stable period exceeds the per-query sample budget")
        self._repository = repository
        self._client = client
        self._config = config
        self._select_profile = select_profile
        self._worker_id = worker_id
        self._lease_duration = lease_duration
        self._policy = policy
        self._clock = clock

    def process_one(self) -> Optional[Dict[str, Any]]:
        """Return what was done, or None when nothing is due."""

        claim = self._repository.claim_next(
            namespace=self._config.namespace,
            worker_id=self._worker_id,
            now=self._clock(),
            lease_duration=self._lease_duration,
        )
        if claim is None:
            return None
        record = {
            "stage": "RECOVERY",
            "incident_id": claim.incident["incident_id"],
            "action_id": claim.action_id,
            "attempt": claim.attempt_count,
        }
        try:
            return {**record, **self._process(claim)}
        except WorkLeaseLost:
            # Another action was recorded meanwhile, or another worker took over.
            return {**record, "status": "LEASE_LOST"}
        except Exception as error:
            # The lease expires, and then the same period is checked again.
            return {
                **record,
                "status": "FAILED",
                "error_code": type(error).__name__.upper(),
            }

    def _process(self, claim: RecoveryClaim) -> Dict[str, Any]:
        binding = self._bind(claim.incident)
        if binding is None:
            return self._finish(claim, None, reasons=["NO_SLI_BINDING"])
        profile, sli = binding
        schedule = RecoverySchedule.after(
            claim.performed_at,
            claim.next_action_at,
            settle_seconds=settle_seconds(self._config, sli),
            policy=self._policy,
        )
        end = schedule.aligned(claim.window_end)
        if end > schedule.limit:
            reason = (
                "NEXT_ACTION_TOO_SOON"
                if claim.next_action_at == schedule.limit
                else "OBSERVATION_TIME_EXCEEDED"
            )
            return self._finish(claim, sli, reasons=[reason])
        due = end + INGESTION_DELAY
        now = self._clock()
        moved = claim.window_end is not None and end != claim.window_end
        if now < due or moved:
            # Attempts to read another period do not count for this one.
            available_at = max(due, now)
            self._repository.postpone(
                claim, window_end=end, available_at=available_at, now=now, failed=False
            )
            return {"status": "SCHEDULED", "next_check_at": format_time(available_at)}
        next_end = schedule.following(end)
        if claim.attempt_count > MAXIMUM_ATTEMPTS:
            # Earlier attempts ended without an answer, not even a failure.
            return self._finish(
                claim, sli, reasons=["CHECK_INTERRUPTED"], end=end, next_end=next_end
            )
        try:
            verdict, reasons, signals = check_period(
                self._client,
                self._config,
                profile,
                sli,
                claim.incident["incident_id"],
                start=end - schedule.stable,
                end=end,
            )
        except ProviderError as error:
            if (
                isinstance(error, RetryableProviderError)
                and claim.attempt_count < MAXIMUM_ATTEMPTS
            ):
                now = self._clock()
                retry_at = now + timedelta(seconds=30 * 2 ** (claim.attempt_count - 1))
                self._repository.postpone(
                    claim, window_end=end, available_at=retry_at, now=now, failed=True
                )
                return {
                    "status": "RETRY",
                    "error_code": type(error).__name__.upper(),
                    "next_check_at": format_time(retry_at),
                }
            return self._finish(
                claim,
                sli,
                reasons=["TELEMETRY_UNAVAILABLE"],
                end=end,
                next_end=next_end,
            )
        return self._finish(
            claim,
            sli,
            verdict=verdict,
            reasons=reasons,
            signals=signals,
            end=end,
            next_end=None if verdict == RECOVERED else next_end,
        )

    def _bind(
        self, incident: Mapping[str, Any]
    ) -> Optional[Tuple[KRCARuntimeProfile, SLIAssessmentRequest]]:
        """The same rules as collection, so another service can never be judged."""

        try:
            profile = self._select_profile(incident, self._config)
            sli = self._config.sli_request(profile, incident) if profile else None
        except (ContractViolation, ValueError):
            return None
        return (profile, sli) if profile is not None and sli is not None else None

    def _finish(
        self,
        claim: RecoveryClaim,
        sli: Optional[SLIAssessmentRequest],
        *,
        reasons: Sequence[str],
        verdict: str = INSUFFICIENT_DATA,
        signals: Sequence[Mapping[str, Any]] = (),
        end: Optional[datetime] = None,
        next_end: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        def period(start: datetime, stop: datetime) -> Dict[str, str]:
            return {"start": format_time(start), "end": format_time(stop)}

        stable = timedelta(seconds=self._policy.stable_seconds)
        policy: Dict[str, Any] = asdict(self._policy)
        if sli is not None:
            policy["settle_seconds"] = settle_seconds(self._config, sli)
            policy.update(sli.policy.snapshot())
        result = {
            "schema_version": "1.0.0",
            "action_id": claim.action_id,
            "incident_id": claim.incident["incident_id"],
            "verdict": verdict,
            "reason_codes": list(reasons),
            "entrypoint": (
                {
                    "cluster_id": self._config.cluster_id,
                    "namespace": self._config.namespace,
                    "service": sli.source.service,
                    "operation": sli.source.operation,
                }
                if sli is not None
                else None
            ),
            "performed_at": format_time(claim.performed_at),
            "next_action_at": (
                format_time(claim.next_action_at) if claim.next_action_at else None
            ),
            "baseline_period": period(*_baseline_period(sli)) if sli else None,
            "observed_period": period(end - stable, end) if end else None,
            "signals": copy.deepcopy(list(signals)),
            "policy": policy,
            "causality_verified": False,
        }
        self._repository.finish(
            claim,
            result,
            window_end=end,
            next_end=next_end,
            next_available_at=next_end + INGESTION_DELAY if next_end else None,
            now=self._clock(),
        )
        return {
            "status": "PROCESSED",
            "verdict": verdict,
            "reason_codes": list(reasons),
            "completed": next_end is None,
        }


# --- Handing the actions to a past case -----------------------------------------------


def _describe(check: Mapping[str, Any]) -> str:
    labels = {"failure_rate": "failure rate", "latency": "p95 latency"}
    signals = ", ".join(
        f"{labels[item['kind']]} "
        f"{format_sli_value(item['observed_value'], item['unit'])} "
        f"(limit {format_sli_value(item['threshold'], item['unit'])})"
        for item in check["signals"]
    )
    period = check["observed_period"]
    return (
        f"SLI check {check['verdict']}"
        + (f", {period['start']} to {period['end']}" if period else "")
        + (f": {signals}" if signals else "")
        + ". Timing only, not proof of cause."
    )


def draft_past_actions(history: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Prepare the ``actions`` of a past case for an operator to review.

    ``result`` says whether an action worked, which an SLI cannot tell. It is left
    empty, and incident-memory.schema.json refuses the case until it is filled in.
    """

    actions = []
    for item in history:
        if item["retraction"] is not None:
            continue
        action, verification = item["action"], item["verification"]
        observed = (
            _describe(verification["checks"][-1])
            if verification["verdict"] is not None
            else "The SLI check is not finished."
        )
        actions.append(
            {
                "description": action["description"],
                "result": None,
                "detail": " ".join(
                    text for text in (action.get("detail"), observed) if text
                )[:500],
            }
        )
    return {
        "review_required": True,
        "instructions": (
            "After a review, set every result to succeeded, partial or failed, then "
            "copy actions into the past case."
        ),
        "actions": actions,
    }
