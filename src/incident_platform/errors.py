"""Domain errors raised by the incident core."""

from __future__ import annotations

from typing import Any, Mapping, Optional


class IncidentPlatformError(RuntimeError):
    """Base class for incident-platform domain failures."""


class InvalidAlert(IncidentPlatformError):
    """An alert cannot be normalized into the Incident contract."""


class InvalidTransition(IncidentPlatformError):
    """An Incident status transition violates the lifecycle contract."""


class WorkLeaseLost(InvalidTransition):
    """A worker no longer holds the lease of the work it tries to write.

    This says nothing about the work itself, so it must not fail the Incident:
    another claim may retry it, and the reaper ends it once its attempts are
    exhausted.
    """


class ContractViolation(IncidentPlatformError):
    """A runtime object does not satisfy a frozen JSON contract."""

    def __init__(
        self,
        message: str,
        *,
        validation_detail: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.validation_detail = (
            dict(validation_detail) if validation_detail is not None else None
        )


class EvidenceGateViolation(ContractViolation):
    """A safe, machine-readable Evidence Gate rejection.

    The reason code is suitable for audit storage. The human-readable message
    remains an exception detail and must not be copied into persisted audits.
    """

    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        validation_detail: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message, validation_detail=validation_detail)
        self.reason_code = reason_code


class ProviderError(IncidentPlatformError):
    """Base class for an external evidence-provider failure."""


class RetryableProviderError(ProviderError):
    """A transient provider failure that may be retried within budget."""


class PermanentProviderError(ProviderError):
    """A provider request is invalid or cannot succeed by retrying."""


class KnowledgeRepositoryError(IncidentPlatformError):
    """An approved Operational Knowledge repository cannot serve a query."""
