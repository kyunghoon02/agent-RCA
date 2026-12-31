"""Eligibility policy for follow-up investigation of an RCA report."""

from collections.abc import Mapping
from typing import Any


def needs_investigation(report: Mapping[str, Any]) -> bool:
    """Keep investigating unresolved SLI reports unless the SLI was normal."""
    assessment = report.get("sli_assessment")
    if (
        report.get("root_cause") is not None
        or not isinstance(assessment, Mapping)
        or not assessment
    ):
        return False
    impact = assessment.get("impact")
    if isinstance(impact, Mapping) and impact.get("status") is not None:
        return impact["status"] != "NOT_DEGRADED"
    return assessment.get("outcome") != "NO_SLI_REGRESSION"
