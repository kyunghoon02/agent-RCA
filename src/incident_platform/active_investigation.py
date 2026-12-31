"""Budgeted, read-only investigation over an operator-provided probe catalog."""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, wait
from copy import deepcopy
from datetime import datetime
from threading import Thread
from typing import TYPE_CHECKING

from .finding_attribution import attribute_findings
from .hypothesis_discrimination import choose_discriminating_probe, is_independent_probe
from .model_crosscheck import HypothesisCrosscheck
from .probe_priority import ProbePriority

if TYPE_CHECKING:
    from .learned_priority import LearnedPriority

_FAMILIES = frozenset({
    "exhaustion", "saturation", "dependency", "regression", "contention",
    "traffic", "availability", "performance",
})
_PUBLIC_SIGNALS = frozenset({
    "utilization", "wait_ms", "queue_depth", "timeout_rate", "error_rate",
    "latency_ms", "change", "lock_wait_ms", "request_rate", "unavailable",
    "cpu_throttle", "duration_ms", "lock_conflict",
})
_TIME_BUDGET_SECONDS = 20.0


def _bounded_call(callback, deadline, *args, **kwargs):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    result = Future()

    def run():
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(callback(*args, **kwargs))
            except BaseException as error:
                result.set_exception(error)

    # Injected collectors cannot be forcibly canceled. Late results are discarded.
    Thread(target=run, daemon=True).start()
    while not result.done():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result.cancel()
            raise TimeoutError
        wait((result,), timeout=remaining)
    if time.monotonic() >= deadline:
        raise TimeoutError
    return result.result()


def _validated_rows(rows, key, service, start, end):
    subject, _, signal = key.partition(":")
    if not isinstance(rows, list):
        raise ValueError("probe result must be a list")
    for row in rows:
        if (
            not isinstance(row, dict)
            or not {"evidence_id", "service", "subject", "signal", "source", "at",
                    "value", "baseline"} <= row.keys()
            or row["service"] != service
            or row["subject"] != subject
            or row["signal"] != signal
            or not all(isinstance(row[field], str) and row[field].strip()
                       for field in ("evidence_id", "source", "at"))
        ):
            raise ValueError("probe result does not match its catalog entry")
        timestamp = datetime.fromisoformat(row["at"])
        if timestamp.utcoffset() is None or not start <= timestamp <= end:
            raise ValueError("observation is outside the investigation window")
    return rows


def _planned_probe(plan, remaining):
    if not isinstance(plan, dict):
        return None
    family, subject, keys = (plan.get(field) for field in ("family", "subject", "keys"))
    if (
        not isinstance(family, str) or family not in _FAMILIES
        or not isinstance(subject, str)
        or not isinstance(keys, list) or not keys
        or not all(isinstance(key, str) and key in remaining for key in keys)
        or keys[0].partition(":")[0] != subject
    ):
        return None
    return family, keys[0]


def _fallback_key(remaining, findings, selected_subject=None):
    # Prefer an independent subject after a model-led probe, before spending the
    # remaining budget on additional signals supporting the same hypothesis.
    if selected_subject is not None:
        for key in remaining:
            if key.partition(":")[0] != selected_subject:
                return key
    for finding in findings:
        for key in remaining:
            subject, _, signal = key.partition(":")
            if subject == finding.get("subject") and signal in finding.get("missing_signals", []):
                return key
    return next(iter(remaining))


def _open_proposal(raw, remaining, proposals, budget, assessment_scope):
    if not isinstance(raw, dict) or not isinstance(checks := raw.get("checks"), list):
        return None
    if not 2 <= len(checks) <= budget:
        return None
    try:
        from .open_hypotheses import assess_open

        # With no observations, the gate applies its admission and deduplication rules.
        accepted = assess_open([*proposals, raw], [], **assessment_scope)
    except Exception:
        return None
    if len(accepted) != len(proposals) + 1:
        return None
    if any(check["key"] not in remaining for check in checks):
        return None
    support = [check for check in checks if check["role"] == "support"]
    refute = [check for check in checks if check["role"] == "refute"]
    primary = next((
        check for check in support
        if check["key"].partition(":")[0] == raw["subject"]
        and check["expect"] in ("rise", "fall")
    ), None)
    if primary is None:
        return None
    ordered = [primary, refute[0], *(check for check in support if check != primary), *refute[1:]]
    return {**raw, "checks": [dict(check) for check in ordered]}


def _direction_hints(observations):
    directions = {}
    for row in observations:
        value, baseline = row["value"], row["baseline"]
        if not all(type(item) is int or (type(item) is float and math.isfinite(item))
                   for item in (value, baseline)):
            continue
        key = f"{row['subject']}:{row['signal']}"
        direction = "rise" if value > baseline else "fall" if value < baseline else "stable"
        directions.setdefault(key, set()).add(direction)
    return {key: next(iter(values)) for key, values in directions.items() if len(values) == 1}


def _has_anomalous_observation(rows):
    from .hypothesis_gate import _measurement, _Observation
    from .open_hypotheses import _direction

    for row in rows:
        signal = row["signal"]
        try:
            value = _measurement(row["value"], signal)
            baseline = _measurement(row["baseline"], signal)
        except (ValueError, OverflowError):
            continue
        observation = _Observation(
            row["evidence_id"], row["service"], row["subject"], signal,
            row["source"], datetime.fromisoformat(row["at"]), value, baseline,
        )
        if _direction(observation) in {"rise", "fall"}:
            return True
    return False


def _refresh_keys(callback, observations, eligible, ready):
    rows = deepcopy(list(observations))
    if ready is not None and not ready(rows):
        return None
    suggested = callback(rows)
    if not isinstance(suggested, Sequence) or isinstance(suggested, (str, bytes, bytearray)):
        return []
    return list(dict.fromkeys(
        key for key in suggested if isinstance(key, str) and key in eligible
    ))


def _has_sufficient_evidence(findings, observations, remaining, signal_hints, *, service, start, end):
    contenders = [
        finding for finding in findings
        if finding.get("level") not in {"unknown", "rejected"}
    ]
    if len(contenders) != 1:
        return False
    finding = contenders[0]
    if (
        finding.get("level") != "confirmed" or finding.get("role") != "direct"
        or finding.get("counter_ids") != [] or finding.get("missing_signals") != []
        or choose_discriminating_probe(remaining, findings, signal_hints)
    ):
        return False
    return bool(attribute_findings(
        findings, observations, service=service, start=start, end=end,
    )["cause_candidates"])


def investigate(
    *,
    service: str,
    start: datetime,
    end: datetime,
    probes: dict[str, Callable[[], list[dict]]],
    prior_keys: Sequence[str] = (),
    planner=None,
    max_probes: int = 8,
    assessor=None,
    prior_proposals: Sequence[dict] = (),
    signal_hints: Mapping[str, str] | None = None,
    priority_config: dict | None = None,
    priority_cost_shares: int = 1,
    learned_priority: LearnedPriority | None = None,
    memory_keys: Sequence[str] | None = None,
    evidence_refresh: Callable[[list[dict]], Sequence[str]] | None = None,
    evidence_refresh_ready: Callable[[list[dict]], bool] | None = None,
) -> dict:
    """Collect scoped evidence and optionally rank probes by estimated information gain.

    Fallback can prefer a catalog check for an observed symptom, a competing
    explanation, or conflicting evidence. Accepted model plans and reserved
    open checks retain precedence.

    A single uncontested, confirmed direct finding can end collection early
    once remaining probes have no competing signature or verification work.

    An accepted registered model hypothesis is collected blind to the engine
    assessment. Conflicting candidates receive scoped follow-up checks within
    the same budget. The result includes their model_crosscheck decision.

    Set priority_config.enabled to True to enable ranking. Optional costs maps
    catalog keys to positive estimates in common, caller-selected units.
    default_cost is 1, and max_total_cost is an optional nonnegative estimate cap.
    max_exploration_probes defaults to 1 and caps unmodeled probes explicitly
    selected for exploration from a mixed affordable catalog. Set it to 0 to
    disable this preference. Failed and empty attempts still consume cost.
    Concurrent services each receive one equal share of the incident cost cap.
    Passing memory_keys enables guided scheduling, even for an empty sequence.
    Reviewed keys can order equally ranked fallback probes. Model plans and
    current evidence still determine checks and findings.
    Guidance lists the catalog matches, suggested probes selected as ordinary
    fallback, attempted counterchecks, and attempts without usable observations.
    Evidence refresh receives a copy of collected rows once a baseline deviation
    is observed and another probe is affordable. An optional readiness predicate
    can defer that call until the collected rows contain the required evidence.
    Ordered suggestions can select ordinary fallback probes. The result tracks
    suggestions and attempts attributed to the refresh.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        raise ValueError("investigation requires an ordered timezone-aware window")
    if max_probes < 0:
        raise ValueError("max_probes must be nonnegative")
    if type(priority_cost_shares) is not int or priority_cost_shares < 1:
        raise ValueError("priority_cost_shares must be a positive integer")
    if assessor is None:
        from .hypothesis_gate import assess

        assessor = assess

    catalog = {
        key: callback for key, callback in probes.items()
        if key.partition(":")[0] and key.partition(":")[2]
    }
    remaining = dict.fromkeys([key for key in prior_keys if key in catalog] + sorted(catalog))
    memory_order = None
    guidance = None
    if memory_keys is not None:
        suggested = list(dict.fromkeys(
            key for key in memory_keys if isinstance(key, str) and key in catalog
        ))
        memory_order = {key: index for index, key in enumerate(suggested)}
        guidance = {
            "status": "matched" if suggested else "no_match",
            "suggested_keys": suggested,
            "used_keys": [],
            "countercheck_keys": [],
            "missing_keys": [],
        }
    priority = (
        ProbePriority(remaining, prior_keys, {"max_exploration_probes": 0, **(priority_config or {})})
        if guidance is not None
        else ProbePriority(remaining, prior_keys, priority_config, learned_priority)
        if priority_config is not None and priority_config.get("enabled") is True
        else None
    )
    if priority is not None and priority.limit is not None:
        priority.limit /= priority_cost_shares
    deadline = time.monotonic() + _TIME_BUDGET_SECONDS
    by_id = {}
    findings = []
    probe_keys = []
    steps = []
    rounds = 0
    had_error = False
    had_missing = False
    planner_failed = False
    independent_of = None
    crosscheck = None
    stop_reason = "probes_exhausted"
    proposals = []
    pending_checks = []
    open_method = "fallback"
    prior = deque(prior_proposals)
    assessment_scope = dict(service=service, start=start, end=end, allowed_keys=tuple(catalog))
    refresh = (
        {"status": "not_called", "suggested_keys": [], "used_keys": []}
        if evidence_refresh is not None else None
    )

    while remaining and rounds < max_probes:
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break
        eligible = remaining
        ranking = {}
        if priority is not None:
            ranking = priority.rank(
                remaining, _direction_hints(by_id.values()),
                memory_order={} if guidance is not None else None,
            )
            eligible = {key: None for key in ranking if priority.affordable((key,))}
            if not eligible:
                stop_reason = "cost_budget"
                break
        if (
            refresh is not None and refresh["status"] == "not_called"
            and _has_anomalous_observation(by_id.values())
        ):
            try:
                suggested = _bounded_call(
                    _refresh_keys, deadline, evidence_refresh, by_id.values(), eligible,
                    evidence_refresh_ready,
                )
                if suggested is not None:
                    refresh["suggested_keys"] = suggested
                    refresh["status"] = "matched" if suggested else "no_match"
            except Exception:
                refresh["status"] = "error"
            if time.monotonic() >= deadline:
                stop_reason = "time_budget"
                break
        selected = None
        if not pending_checks and independent_of is None:
            while prior:
                raw = prior.popleft()
                proposal = _open_proposal(
                    raw, remaining, proposals, max_probes - rounds, assessment_scope,
                )
                if proposal and (priority is None or priority.affordable(
                    check["key"] for check in proposal["checks"]
                )):
                    proposals.append(proposal)
                    pending_checks = [check["key"] for check in proposal["checks"]]
                    open_method = "fallback"
                    break
        if (
            not pending_checks and planner is not None
            and independent_of is None and crosscheck is None
        ):
            # Keep legacy planner fields while withholding the engine assessment
            # and prior observations from the independent proposal.
            state = {
                "remaining_keys": sorted(eligible) if by_id and priority is not None else list(eligible),
                "findings": [],
                "rounds": rounds,
                "remaining_budget": max_probes - rounds,
                "signal_hints": dict(signal_hints or {}),
                "direction_hints": {},
            }
            if priority is not None and not by_id:
                state["probe_priorities"] = {key: ranking[key] for key in eligible}
            try:
                plan = _bounded_call(planner, deadline, state)
                if isinstance(plan, dict) and plan.get("family") == "open":
                    proposal = _open_proposal(
                        plan.get("proposal"), eligible, proposals, max_probes - rounds,
                        assessment_scope,
                    )
                    if proposal and proposal["subject"] == plan.get("subject"):
                        check_keys = [check["key"] for check in proposal["checks"]]
                        keys = plan.get("keys")
                        if (
                            isinstance(keys, list)
                            and all(isinstance(key, str) for key in keys)
                            and sorted(keys) == sorted(check_keys)
                            and (priority is None or priority.affordable(check_keys))
                        ):
                            proposals.append(proposal)
                            pending_checks = check_keys
                            open_method = "model"
                else:
                    selected = _planned_probe(plan, eligible)
            except Exception:
                planner_failed = True
                selected = None
            if selected is None and not pending_checks:
                planner = None
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break

        discriminator = None
        guided_countercheck = False
        crosscheck_key = (
            crosscheck.next_probe(eligible, findings)
            if crosscheck is not None and not pending_checks else None
        )
        if pending_checks:
            if priority is not None and len(pending_checks) == len(proposals[-1]["checks"]):
                priority.admit_open(proposals[-1])
                ranking = priority.rank(remaining, _direction_hints(by_id.values()))
            family, key, method = "open", pending_checks.pop(0), open_method
            reason = "fixed_open_check"
        elif selected:
            family, key = selected
            method = "model"
            independent_of = key.partition(":")[0]
            crosscheck = HypothesisCrosscheck(independent_of, family)
            reason = "model_selection"
        elif crosscheck_key is not None:
            family, key, method = None, crosscheck_key, "fallback"
            independent_of = None
            reason = "model_crosscheck"
        else:
            family = None
            method = "fallback"
            refreshed_key = None
            if refresh is not None and independent_of is None:
                refreshed_key = next(
                    (key for key in refresh["suggested_keys"] if key in eligible), None,
                )
            if guidance is not None:
                ranked = priority.rank(eligible, _direction_hints(by_id.values()),
                                       memory_order=memory_order)
                eligible = dict.fromkeys(ranked)
                if guidance["used_keys"] and not guidance["countercheck_keys"]:
                    reference = guidance["used_keys"][0]
                    alternatives = {key: None for key in ranking
                                    if key in eligible and is_independent_probe(key, reference)}
                    if alternatives and (
                        max_probes - rounds == 1
                        or not priority.affordable((
                            refreshed_key or next(iter(eligible)), min(alternatives, key=priority.cost),
                        ))
                    ):
                        eligible = alternatives
                        guided_countercheck = True
                        refreshed_key = None
            if refreshed_key is None:
                discriminator = choose_discriminating_probe(
                    eligible, findings, signal_hints or {}, independent_of,
                    guided=guidance is not None,
                    observations=by_id.values(),
                    cost=priority.cost if priority is not None else None,
                )
            if refreshed_key is not None:
                key = refreshed_key
                refresh["used_keys"].append(key)
                reason = "evidence_refresh"
            elif discriminator is not None:
                key = discriminator.key
                reason = "hypothesis_discrimination"
            elif priority is None:
                key = _fallback_key(eligible, findings, independent_of)
            else:
                key = next((key for key in eligible if independent_of is not None
                            and key.partition(":")[0] != independent_of), None)
                if key is not None:
                    reason = "independent_probe"
                elif (key := priority.exploration_key(eligible)) is not None:
                    reason = "unmodeled_exploration"
                    priority.exploration_left -= 1
                else:
                    key = next(iter(eligible))
                    reason = ("information_gain_per_cost"
                              if ranking[key]["expected_information_gain_bits"] > 0
                              else "history_and_cost")
            if guidance is not None:
                if guided_countercheck:
                    reason = "guided_countercheck"
                if (guided_countercheck or discriminator is not None
                        or (independent_of is not None and key.partition(":")[0] != independent_of)):
                    guidance["countercheck_keys"].append(key)
                elif refreshed_key is None and key in memory_order:
                    guidance["used_keys"].append(key)
            independent_of = None
        del remaining[key]
        rounds += 1
        if priority is not None:
            started = time.monotonic()
            priority.spent += priority.cost(key)
        new_ids = ()
        try:
            previous_ids = by_id.keys()
            rows = _validated_rows(
                _bounded_call(catalog[key], deadline), key, service, start, end
            )
            batch = by_id.copy()
            for row in rows:
                evidence_id = row["evidence_id"]
                if evidence_id in batch and batch[evidence_id] != row:
                    raise ValueError("conflicting observations share an evidence ID")
                batch[evidence_id] = dict(row)
            by_id = batch
            if crosscheck_key is not None:
                new_ids = by_id.keys() - previous_ids
            outcome = "missing"
            if rows:
                probe_keys.append(key)
                outcome = "success"
            else:
                had_missing = True
        except Exception:
            had_error = True
            outcome = "failure"
        step = {"family": family, "key": key, "method": method, "outcome": outcome}
        if refresh is not None and key in refresh["used_keys"]:
            step["decision_reason"] = "evidence_refresh"
        if discriminator is not None:
            step.update(decision_reason=reason, discrimination=discriminator.rationale)
        if crosscheck_key is not None:
            step["decision_reason"] = reason
            crosscheck.record_check(key, new_ids)
        if guidance is not None:
            if crosscheck_key is not None or (family == "open" and any(
                check["key"] == key and check["role"] == "refute"
                for check in proposals[-1]["checks"]
            )):
                guidance["countercheck_keys"].append(key)
            if outcome != "success":
                guidance["missing_keys"].append(key)
        if priority is not None:
            step.update(ranking[key], decision_reason=reason,
                        measured_probe_elapsed_seconds=time.monotonic() - started)
        steps.append(step)

        try:
            findings = _bounded_call(
                assessor, deadline, [dict(row) for row in by_id.values()],
                service=service, start=start, end=end,
            )
        except Exception:
            had_error = True
            findings = []
        if crosscheck is not None:
            crosscheck.observe(findings)
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break
        if (
            remaining and rounds < max_probes
            and (priority is None or any(priority.affordable((key,)) for key in remaining))
            and not (had_error or had_missing or planner_failed or prior or proposals)
            and independent_of is None
            and (crosscheck is None or crosscheck.result(findings)["decision"] != "hold")
            and (guidance is None or not guidance["used_keys"] or guidance["countercheck_keys"])
            and (refresh is None or (
                refresh["status"] in {"matched", "no_match"}
                and not remaining.keys() & set(refresh["suggested_keys"])
            ))
            and _has_sufficient_evidence(
                findings, by_id.values(), remaining, signal_hints or {},
                service=service, start=start, end=end,
            )
        ):
            stop_reason = "time_budget" if time.monotonic() >= deadline else "sufficient_evidence"
            break
    else:
        if remaining:
            stop_reason = "probe_budget"

    if proposals:
        try:
            from .open_hypotheses import assess_open

            open_findings = _bounded_call(
                assess_open, deadline, proposals, [dict(row) for row in by_id.values()],
                **assessment_scope,
            )
            findings = [
                *findings,
                *({**finding, "level": "likely"} if finding.get("level") == "confirmed"
                  else finding for finding in open_findings),
            ]
        except TimeoutError:
            stop_reason = "time_budget"
        except Exception:
            # Optional open assessment must not discard the registered findings.
            pass

    crosscheck_result = None
    if crosscheck is not None:
        crosscheck_result = crosscheck.result(
            findings, incomplete=had_error or stop_reason == "time_budget",
        )
        findings = crosscheck.apply_hold(findings, crosscheck_result)

    if had_error or stop_reason == "time_budget":
        findings = [
            {
                **finding,
                "level": "likely",
                "explanation": (
                    f"{finding['explanation']} Investigation was incomplete due to an error or timeout."
                ),
            }
            if finding["level"] in {"confirmed", "highly_likely"} else finding
            for finding in findings
        ]
    observations = list(by_id.values())
    result = {
        "findings": findings,
        "attribution": attribute_findings(
            findings, observations, service=service, start=start, end=end,
        ),
        "proposals": proposals,
        "observations": observations,
        "probe_keys": probe_keys,
        "rounds": rounds,
        "steps": steps,
        "stop_reason": stop_reason,
    }
    if priority is not None:
        result["measurement"] = {"incident_started_at": start.isoformat()}
    if guidance is not None:
        result["memory_guidance"] = guidance
    if refresh is not None:
        result["evidence_refresh"] = refresh
    if crosscheck_result is not None:
        result["model_crosscheck"] = crosscheck_result
    if priority is not None and learned_priority is not None:
        result["priority_learning"] = {
            "reviewed_cases": learned_priority.reviewed_cases,
            "weighted_probes": len(learned_priority.weights),
            "attempted_probes": rounds,
            "successful_probes": len(probe_keys),
            "estimated_total_cost": float(priority.spent),
            "probe_elapsed_seconds": sum(step["measured_probe_elapsed_seconds"] for step in steps),
        }
    return result


def make_planner_from_environment() -> Callable[[dict], dict] | None:
    """Use Claude Messages with allowlisted signal names and opaque identifiers."""
    if os.environ.get("ACTIVE_INVESTIGATION_MODEL_ENABLED", "").strip().lower() not in {
        "1", "true", "yes", "on",
    } or not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return None

    from .agent_rca import DEFAULT_AGENT_MODEL

    model = os.environ.get("AGENT_RCA_MODEL", "").strip() or DEFAULT_AGENT_MODEL

    def plan(state: dict) -> dict:
        import anthropic

        keys = state["remaining_keys"]
        directions = {
            key: direction for key, direction in state.get("direction_hints", {}).items()
            if direction in ("rise", "fall", "stable")
        }
        signal_hints = state.get("signal_hints", {})
        catalog_keys = list(dict.fromkeys([*keys, *directions]))
        selectable = set(keys)
        priority_ranks = {key: rank for rank, key in enumerate(state.get("probe_priorities", {}), 1)}
        subjects = dict.fromkeys(key.partition(":")[0] for key in catalog_keys)
        subject_ids = {subject: str(index) for index, subject in enumerate(subjects)}
        signal_ids = {
            signal: signal if signal in _PUBLIC_SIGNALS else str(index)
            for index, signal in enumerate(
                dict.fromkeys(key.partition(":")[2] for key in catalog_keys)
            )
        }
        catalog = []
        for index, key in enumerate(catalog_keys):
            subject, _, signal = key.partition(":")
            hint = signal_hints.get(key)
            if signal not in _PUBLIC_SIGNALS and isinstance(hint, str):
                if re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", hint) and len(hint) <= 48:
                    signal = hint
                else:
                    signal = signal_ids[signal]
            else:
                signal = signal_ids[signal]
            entry = {"key": str(index), "subject": subject_ids[subject], "signal": signal}
            if key not in selectable:
                entry.update(available=False, direction=directions[key])
            if key in priority_ranks:
                entry["priority_rank"] = priority_ranks[key]
            catalog.append(entry)
        findings = [
            {"family": finding["family"], "subject": subject_ids[finding["subject"]],
             "level": finding["level"],
             "missing_signals": [signal_ids[signal] for signal in finding["missing_signals"]
                                 if signal in signal_ids]}
            for finding in state["findings"]
            if finding["family"] in _FAMILIES and finding["subject"] in subject_ids
            and finding["level"] in {
                "confirmed", "highly_likely", "likely", "suspected", "unknown", "rejected",
            }
        ]
        with anthropic.Anthropic(max_retries=0, timeout=4.0) as client:
            response = client.messages.create(
                model=model,
                max_tokens=512,
                system=(
                    "Select the next read-only incident probes. Key and subject IDs "
                    "and numeric signal IDs are opaque. The first key must belong to "
                    "the selected subject. "
                    "Prefer missing evidence and independent counterevidence. Return only a "
                    "JSON object with family, subject, and keys (an array of catalog key strings). "
                    f"Registered families: {', '.join(sorted(_FAMILIES))}. "
                    "For an unregistered hypothesis, use family open and add proposal with a "
                    "generic title of 3 to 64 characters, the same opaque subject ID, and checks. "
                    "Start the title with an ASCII letter or Korean syllable and use only those "
                    "letters, digits, internal spaces, or hyphens. Avoid URLs, certainty claims, "
                    "credential terms, long identifiers, and runs of five or more digits. Each check "
                    "has a unique available catalog key, expect (rise, fall, stable), and role "
                    "(support, refute). Use only available keys within the remaining budget "
                    "and list exactly those keys in keys. Use two to six checks. Prefer two distinct "
                    "support signals predicting rise or fall (one for the selected subject and "
                    "one corroborating signal) and one refute check. Entries marked "
                    "available false are prior observations with direction hints only. "
                    "Make predictions for unread probes. Do not assert or grade findings."
                    + (" Prefer lower priority_rank values for comparable next probes."
                       if priority_ranks else "")
                ),
                messages=[{"role": "user", "content": json.dumps({
                    "catalog": catalog, "findings": findings,
                    "remaining_budget": state["remaining_budget"],
                })}],
            )
        decoded = json.loads("".join(block.text for block in response.content if block.type == "text"))
        by_key_id = {entry["key"]: key for entry, key in zip(catalog, catalog_keys)
                     if key in selectable}
        by_subject_id = {label: subject for subject, label in subject_ids.items()}
        result = {
            "family": decoded["family"],
            "subject": by_subject_id[decoded["subject"]],
            "keys": [by_key_id[label] for label in decoded["keys"]],
        }
        if result["family"] == "open":
            raw = decoded["proposal"]
            if raw.keys() != {"title", "subject", "checks"} or any(
                check.keys() != {"key", "expect", "role"} for check in raw["checks"]
            ):
                raise ValueError("invalid open proposal fields")
            result["proposal"] = {
                "title": raw["title"],
                "subject": by_subject_id[raw["subject"]],
                "checks": [
                    {"key": by_key_id[check["key"]], "expect": check["expect"],
                     "role": check["role"]}
                    for check in raw["checks"]
                ],
            }
        return result

    return plan
