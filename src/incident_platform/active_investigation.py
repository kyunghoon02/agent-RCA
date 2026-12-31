"""Budgeted, read-only investigation over an operator-provided probe catalog."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, wait
from datetime import datetime
from threading import Thread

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
) -> dict:
    """Collect scoped evidence, reassess after each attempt, and report the stop."""
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        raise ValueError("investigation requires an ordered timezone-aware window")
    if max_probes < 0:
        raise ValueError("max_probes must be nonnegative")
    if assessor is None:
        from .hypothesis_gate import assess

        assessor = assess

    catalog = {
        key: callback for key, callback in probes.items()
        if key.partition(":")[0] and key.partition(":")[2]
    }
    remaining = dict.fromkeys([key for key in prior_keys if key in catalog] + sorted(catalog))
    deadline = time.monotonic() + _TIME_BUDGET_SECONDS
    by_id = {}
    findings = []
    probe_keys = []
    steps = []
    rounds = 0
    had_error = False
    independent_of = None
    stop_reason = "probes_exhausted"

    while remaining and rounds < max_probes:
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break
        selected = None
        if planner is not None and independent_of is None:
            state = {
                "remaining_keys": list(remaining),
                "findings": [
                    {field: finding.get(field) for field in
                     ("family", "subject", "level", "missing_signals")}
                    for finding in findings
                ],
                "rounds": rounds,
                "remaining_budget": max_probes - rounds,
            }
            try:
                selected = _planned_probe(_bounded_call(planner, deadline, state), remaining)
            except Exception:
                selected = None
            if selected is None:
                planner = None
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break

        if selected:
            family, key = selected
            method = "model"
            independent_of = key.partition(":")[0]
        else:
            family = None
            method = "fallback"
            key = _fallback_key(remaining, findings, independent_of)
            independent_of = None
        del remaining[key]
        rounds += 1
        try:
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
            outcome = "missing"
            if rows:
                probe_keys.append(key)
                outcome = "success"
        except Exception:
            had_error = True
            outcome = "failure"
        steps.append({"family": family, "key": key, "method": method, "outcome": outcome})

        try:
            findings = _bounded_call(
                assessor, deadline, [dict(row) for row in by_id.values()],
                service=service, start=start, end=end,
            )
        except Exception:
            had_error = True
            findings = []
        if time.monotonic() >= deadline:
            stop_reason = "time_budget"
            break
    else:
        if remaining:
            stop_reason = "probe_budget"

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
    return {
        "findings": findings,
        "observations": list(by_id.values()),
        "probe_keys": probe_keys,
        "rounds": rounds,
        "steps": steps,
        "stop_reason": stop_reason,
    }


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
        subjects = dict.fromkeys(key.partition(":")[0] for key in keys)
        subject_ids = {subject: str(index) for index, subject in enumerate(subjects)}
        signal_ids = {
            signal: signal if signal in _PUBLIC_SIGNALS else str(index)
            for index, signal in enumerate(
                dict.fromkeys(key.partition(":")[2] for key in keys)
            )
        }
        catalog = []
        for index, key in enumerate(keys):
            subject, _, signal = key.partition(":")
            catalog.append({"key": str(index), "subject": subject_ids[subject],
                            "signal": signal_ids[signal]})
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
                max_tokens=256,
                system=(
                    "Select the next read-only incident probes. Key and subject IDs "
                    "and numeric signal IDs are opaque. The first key must belong to "
                    "the selected subject. "
                    "Prefer missing evidence and independent counterevidence. Return only a "
                    "JSON object with family, subject, and keys (an array of catalog key strings). "
                    f"Allowed families: {', '.join(sorted(_FAMILIES))}."
                ),
                messages=[{"role": "user", "content": json.dumps({
                    "catalog": catalog, "findings": findings,
                    "remaining_budget": state["remaining_budget"],
                })}],
            )
        decoded = json.loads("".join(block.text for block in response.content if block.type == "text"))
        by_key_id = {entry["key"]: key for entry, key in zip(catalog, keys)}
        by_subject_id = {label: subject for subject, label in subject_ids.items()}
        return {
            "family": decoded["family"],
            "subject": by_subject_id[decoded["subject"]],
            "keys": [by_key_id[label] for label in decoded["keys"]],
        }

    return plan
