"""Select catalog checks that can separate explanations for observed symptoms."""

from dataclasses import dataclass

from .hypothesis_gate import _DIRECT_CONTENTION, _RULES


# These signals describe mechanisms more directly than generic latency or errors.
# Subjects are opaque. The same mechanism can be investigated on any subject.
_SIGNATURES = {
    "lock_conflict": ("contention", 2),
    "lock_wait_ms": ("contention", 1),
    "utilization": ("exhaustion", 1),
    "timeout_rate": ("dependency", 1),
    "unavailable": ("availability", 2),
    "change": ("regression", 1),
    "cpu_throttle": ("saturation", 2),
    "request_rate": ("traffic", 1),
    "duration_ms": ("performance", 0),
}
_DNS_ALIASES = frozenset({
    "dns_error_rate", "dns_timeout_rate", "dns_latency_ms", "dns_lookup_latency_ms",
    "dns_failure_rate", "dns_resolution_failure_rate", "dns_resolution_latency_ms",
})
_SUPPORT_LEVELS = {"suspected", "likely", "highly_likely", "confirmed"}


@dataclass(frozen=True)
class DiscriminatingProbe:
    key: str
    rationale: dict


def is_independent_probe(key, reference):
    """Recognize a different subject or a different mechanism on the same subject."""
    subject, _, signal = key.partition(":")
    reference_subject, _, reference_signal = reference.partition(":")
    signature = _SIGNATURES.get(signal)
    reference_signature = _SIGNATURES.get(reference_signal)
    return subject != reference_subject or (
        signature is not None and signature[1] > 0
        and (reference_signature is None or signature[0] != reference_signature[0])
    )


def _tests_family(signal, family):
    groups = _RULES.get(family, ())
    if family == "contention":
        groups += _DIRECT_CONTENTION
    return any(signal in group for group in groups)


def choose_discriminating_probe(
    eligible, findings, signal_hints, independent_of=None, *, guided=False,
):
    """Compare unread signatures against evidence assessed by the gate.

    An eligible probe can test a rival or check a gap in a contested finding.
    A rejected signature does not warrant another targeted check. Missing or
    failed reads do not reject a hypothesis. Use caller order for equal checks
    so history and cost can still rank comparable probes.
    """
    supported = {}
    assessments = {}
    for finding in findings:
        candidate = finding.get("subject"), finding.get("family")
        assessments[candidate] = finding
        if finding.get("level") in _SUPPORT_LEVELS and finding.get("support_ids"):
            supported[candidate] = finding
    if not supported:
        return None

    best = None
    for key in eligible:
        subject, _, signal = key.partition(":")
        signature = _SIGNATURES.get(signal)
        hint = signal_hints.get(key)
        if isinstance(hint, str) and hint in _DNS_ALIASES:
            signature = "dns_resolution", 2
        if independent_of is not None and subject == independent_of:
            continue
        checks = [
            ((3 if guided else 1, 0, 0), "resolve_conflicting_evidence", family, finding)
            for (owner, family), finding in supported.items()
            if owner == subject and finding.get("counter_ids")
            and signal in finding.get("missing_signals", ())
        ]
        if signature is not None:
            family, specificity = signature
            target = subject, family
            references = [
                finding for (owner, other_family), finding in supported.items()
                if (owner, other_family) != target
                and (owner != subject or not _tests_family(signal, other_family))
                and (specificity or (owner != subject and other_family != family))
            ]
            if references and assessments.get(target, {}).get("level") != "rejected":
                # An already supported mechanism needs a distinct check against
                # a rival on that subject, not ordinary corroboration elsewhere.
                if target not in supported or (
                    specificity and any(reference["subject"] == subject for reference in references)
                ):
                    references.sort(key=lambda reference: reference["subject"] != subject)
                    checks.append((
                        (2, specificity, len(references)), "test_competing_signature",
                        family, references[0],
                    ))
        for score, reason, family, reference in checks:
            if best is None or score > best[0]:
                best = score, DiscriminatingProbe(key, {
                    "reason": reason,
                    "target_family": family,
                    "reference_family": reference["family"],
                    "reference_subject": reference["subject"],
                    "support_ids": list(reference["support_ids"]),
                    "counter_ids": list(reference.get("counter_ids", ())),
                })
    return best[1] if best is not None else None
