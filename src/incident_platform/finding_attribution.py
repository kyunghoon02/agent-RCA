"""Project evidence-backed direct findings onto their observed resources."""

from .hypothesis_gate import _positive, _scoped_observations


_SUPPORTED_LEVELS = frozenset({"suspected", "likely", "highly_likely", "confirmed"})


def attribute_findings(findings, observations, *, service, start, end):
    """Keep the investigation scope and each direct resource candidate distinct.

    Candidate levels come from the final assessment, including any holds or
    downgrades. Impact requires separate context from the caller.
    """
    by_subject = _scoped_observations(observations, service, start, end)
    evidence_by_subject = {
        subject: {row.evidence_id: row for row in rows}
        for subject, rows in by_subject.items()
    }
    candidates = []
    for finding in findings:
        if finding.get("role") != "direct" or finding.get("level") not in _SUPPORTED_LEVELS:
            continue
        subject, family = finding.get("subject"), finding.get("family")
        if not isinstance(subject, str) or not isinstance(family, str) or not family:
            continue
        support_ids = finding.get("support_ids")
        evidence = evidence_by_subject.get(subject, {})
        if not isinstance(support_ids, (list, tuple)) or not support_ids or not all(
            isinstance(evidence_id, str)
            and evidence_id in evidence
            and _positive(evidence[evidence_id], family)
            for evidence_id in support_ids
        ):
            continue
        candidates.append({
            "resource": subject,
            "family": family,
            "level": finding["level"],
            "support_ids": list(support_ids),
        })
    return {
        "investigated_service": service,
        "affected_services": [],
        "cause_candidates": candidates,
    }
