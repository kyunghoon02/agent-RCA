"""Read-only paired evaluation of stored, operator-reviewed service rankings."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from .errors import ContractViolation
from .evidence import parse_time, verify_evidence_content_hash
from .fault_localization import (
    ASSOCIATION_METHOD,
    PROPAGATION_METHOD,
    association_localization,
    propagation_localization,
)
from .krca_pipeline import APIEdgeEvidenceProjector
from .postgresql import ConnectionFactory, _connection
from .repository import context_evidence_ids
from .sli import assess_sli

MAX_LIMIT = 500
MAX_EVIDENCE = 500
MAX_PERIOD = timedelta(days=90)
EXPERIMENT_LABELS = ("verification_id", "controlled_fault_id", "experiment_id", "synthetic")


@dataclass(frozen=True)
class ReplayScope:
    cluster: str
    namespace: str
    since: datetime
    until: datetime
    cohort: str
    limit: int = 100
    service: str | None = None

    def __post_init__(self) -> None:
        if (
            not self.cluster.strip() or not self.namespace.strip()
            or (self.service is not None and not self.service.strip())
        ):
            raise ValueError("cluster, namespace and any provided service must be nonempty")
        if self.cohort not in ("real", "experiment"):
            raise ValueError("cohort must be real or experiment")
        if self.since.utcoffset() is None or self.until.utcoffset() is None:
            raise ValueError("since and until must include a timezone")
        if not timedelta(0) < self.until - self.since <= MAX_PERIOD:
            raise ValueError("the half-open period must be positive and at most 90 days")
        if not 1 <= self.limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")


class _Unreplayable(Exception):
    pass


def _historical_incident(incident, cursor, frozen_at, generated_at):
    """Recover the mutable end only when its audit history establishes timing."""
    window = incident["window"]
    if window["recovery_end"] is not None:
        raise _Unreplayable("unversioned_incident_window")
    if window["incident_end"] is None:
        return incident
    cursor.execute(
        """
        SELECT occurred_at, details->>'incident_end'
        FROM incident_audit_events
        WHERE incident_id = %s AND event_type = 'ALERT_RESOLVED'
        ORDER BY event_id LIMIT 2
        """,
        (incident["incident_id"],),
    )
    events = cursor.fetchall()
    if len(events) != 1 or events[0][1] != window["incident_end"]:
        raise _Unreplayable("unversioned_incident_window")
    resolved_at = events[0][0]
    if resolved_at <= frozen_at:
        return incident
    if resolved_at <= generated_at:
        raise _Unreplayable("incident_window_changed_during_analysis")
    return dict(incident, window=dict(window, incident_end=None))


def _frozen_evidence(cursor, incident_id, context, frozen_at):
    ids = context_evidence_ids(context)
    if len(ids) > MAX_EVIDENCE:
        raise _Unreplayable("evidence_limit")
    cursor.execute(
        """
        SELECT document, content_hash, observed_at
        FROM evidence_items WHERE incident_id = %s AND evidence_id = ANY(%s)
        ORDER BY evidence_id
        """,
        (incident_id, sorted(ids)),
    )
    rows = cursor.fetchall()
    if {item["evidence_id"] for item, _, _ in rows} != ids or len(rows) != len(ids):
        raise _Unreplayable("missing_frozen_evidence")
    for item, content_hash, observed_at in rows:
        if (
            item["incident_id"] != incident_id
            or item["provenance"]["content_hash"] != content_hash
            or not verify_evidence_content_hash(item)
            or parse_time(item["observed_at"], "observed_at") != observed_at
        ):
            raise _Unreplayable("invalid_frozen_evidence")
        if max(
            observed_at,
            parse_time(item["provenance"]["collected_at"], "collected_at"),
            parse_time(item["window"]["end"], "window.end"),
        ) > frozen_at:
            raise _Unreplayable("evidence_after_context_freeze")
    return [item for item, _, _ in rows]


def _rerank(incident, context, evidence, method):
    if method == ASSOCIATION_METHOD:
        assessment = assess_sli(incident, context, evidence)
        if assessment is None:
            raise _Unreplayable("missing_sli_features")
        return association_localization(assessment, context)
    if method == PROPAGATION_METHOD:
        projector = APIEdgeEvidenceProjector()
        if not any(
            item["evidence_id"] in context["evidence_ids"]
            and projector.supports(item)
            and item["facts"].get("result_status") == "HAS_DATA"
            for item in evidence
        ):
            raise _Unreplayable("missing_propagation_features")
        return propagation_localization(incident, context, evidence)
    raise _Unreplayable("unsupported_method")


def _ranks(localization: Mapping[str, Any] | None) -> dict[str, int]:
    ranks: dict[str, int] = {}
    for candidate in (localization or {}).get("candidates", ()):
        service, rank = candidate["api"]["service"], candidate["rank"]
        if type(rank) is not int or rank < 1 or not service:
            raise _Unreplayable("invalid_ranking")
        ranks[service] = min(rank, ranks.get(service, rank))
    return ranks


def _measure(results):
    total = len(results)
    top1 = top3 = wrong = abstained = 0
    for ranks, truth in results:
        leaders = {service for service, rank in ranks.items() if rank == 1}
        top1 += leaders == {truth}
        top3 += ranks.get(truth, 4) <= 3
        wrong += len(leaders) == 1 and truth not in leaders
        abstained += len(leaders) != 1
    return {
        "sample_size": total,
        **{
            name: {"numerator": count, "denominator": denominator,
                   "rate": count / denominator if denominator else None}
            for name, count, denominator in (
                ("top1", top1, total), ("top3", top3, total),
                ("misjudgment_rate", wrong, total - abstained),
                ("abstention_rate", abstained, total),
            )
        },
    }


def replay_incidents(connect: ConnectionFactory, scope: ReplayScope) -> dict[str, Any]:
    """Compare the published ranking and today's deterministic ranking."""
    by_service = defaultdict(list)
    excluded = defaultdict(Counter)
    cases = []
    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '15s'")
        cursor.execute(
            """
            SELECT f.incident_id, f.source_service, f.method, f.confirmed_service,
                   i.document, c.document, r.document, c.frozen_at, r.generated_at,
                   f.reviewed_at
            FROM incident_feedback_revisions f
            JOIN incidents i ON i.incident_id = f.incident_id
            LEFT JOIN rca_reports r ON r.report_id = f.report_id
                AND r.incident_id = f.incident_id
            LEFT JOIN context_packages c ON c.context_id = r.context_id
                AND c.incident_id = f.incident_id
            WHERE f.cluster_id = %s AND f.namespace = %s
              AND (%s::text IS NULL OR f.source_service = %s)
              AND f.occurred_at >= %s AND f.occurred_at < %s
              AND NOT EXISTS (
                  SELECT 1 FROM incident_feedback_revisions newer
                  WHERE newer.incident_id = f.incident_id AND newer.revision > f.revision
              )
            ORDER BY f.occurred_at DESC, f.incident_id
            LIMIT %s
            """,
            (scope.cluster, scope.namespace, scope.service, scope.service,
             scope.since, scope.until, scope.limit + 1),
        )
        rows = cursor.fetchall()
        for row in rows[:scope.limit]:
            (
                incident_id, service, method, truth, incident, context, report,
                frozen, generated, reviewed,
            ) = row
            try:
                if truth is None:
                    raise _Unreplayable("withdrawn_review")
                labels = incident["alert"]["labels"]
                marked_experiment = any(labels.get(key) for key in EXPERIMENT_LABELS)
                if scope.cohort == "real" and marked_experiment:
                    raise _Unreplayable("experiment_marker_in_real_scope")
                if labels.get("replay_cohort", scope.cohort) != scope.cohort:
                    raise _Unreplayable("cohort_mismatch")
                if context is None or report is None:
                    raise _Unreplayable("missing_report_or_context")
                source = incident["source_entity"]
                frozen_scope = context["source_entity"]["scope"]
                if (
                    source["kind"] != "Service"
                    or source["name"] != service
                    or source["namespace"] != scope.namespace
                    or frozen_scope.get("namespace") != scope.namespace
                    or frozen_scope.get("cluster_id") != scope.cluster
                ):
                    raise _Unreplayable("scope_mismatch")
                if not (
                    parse_time(incident["triggered_at"], "triggered_at")
                    <= frozen <= generated <= reviewed
                    and parse_time(context["frozen_at"], "frozen_at") == frozen
                    and parse_time(report["generated_at"], "generated_at") == generated
                ):
                    raise _Unreplayable("invalid_snapshot_timestamps")
                historical = report["fault_localization"]
                if not historical or historical["method"] != method:
                    raise _Unreplayable("missing_or_inconsistent_historical_ranking")
                before = _ranks(historical)
                if not before:
                    raise _Unreplayable("missing_or_inconsistent_historical_ranking")
                evidence = _frozen_evidence(cursor, incident_id, context, frozen)
                if method == ASSOCIATION_METHOD:
                    incident = _historical_incident(incident, cursor, frozen, generated)
                after = _ranks(_rerank(incident, context, evidence, method))
            except _Unreplayable as error:
                excluded[service][str(error)] += 1
                cases.append({"incident_id": incident_id, "source_service": service,
                              "excluded": str(error)})
                continue
            except (ContractViolation, KeyError, TypeError, ValueError, AttributeError):
                excluded[service]["invalid_snapshot"] += 1
                cases.append({"incident_id": incident_id, "source_service": service,
                              "excluded": "invalid_snapshot"})
                continue
            by_service[service].append((before, after, truth))
            cases.append({"incident_id": incident_id, "source_service": service,
                          "historical_ranks": before, "replay_ranks": after,
                          "reviewed_service": truth})

    return {
        "scope": {
            "cluster": scope.cluster, "namespace": scope.namespace,
            "service": scope.service, "cohort": scope.cohort,
            "since_inclusive": scope.since.isoformat(), "until_exclusive": scope.until.isoformat(),
            "limit": scope.limit,
        },
        "selection": (
            "Latest review per deduplicated incident, including withdrawn reviews. "
            "Unreviewed incidents are outside the selection. Cohort is operator-attested "
            "for this exact scope; known experiment markers are excluded from real runs."
        ),
        "comparison": (
            "Historical ranks are the published report ranks, including any adjustment "
            "already present. Replay uses frozen service-ranking features and excludes "
            "feedback calibration, live telemetry and model analysis. Related alerts "
            "with distinct incident IDs cannot be deduplicated from review history."
        ),
        "metric_definitions": {
            "top1": "Unique rank-1 match / paired sample size",
            "top3": "Reviewed service has rank <= 3, including ties / paired sample size",
            "misjudgment_rate": "Incorrect unique rank-1 / all unique rank-1 predictions",
            "abstention_rate": "No unique rank-1 (including ties) / paired sample size",
        },
        "examined": min(len(rows), scope.limit),
        "truncated": len(rows) > scope.limit,
        "services": {
            service: {
                "excluded": dict(sorted(excluded[service].items())),
                "historical": _measure([(before, truth) for before, _, truth in by_service[service]]),
                "replay": _measure([(after, truth) for _, after, truth in by_service[service]]),
            }
            for service in sorted(by_service.keys() | excluded.keys())
        },
        "cases": cases,
    }
