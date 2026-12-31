"""Operator-reviewed feedback for report-only candidate ordering."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Mapping, Sequence

from .errors import ContractViolation
from .evidence import parse_time
from .postgresql import ConnectionFactory, _connection, _decode_document, _json

MINIMUM_COMPARISONS = 5
MAXIMUM_SAMPLES = 200
LOOKBACK = timedelta(days=90)
LOGGER = logging.getLogger(__name__)


def _scope(
    incident: Mapping[str, Any], context: Mapping[str, Any], report: Mapping[str, Any],
) -> tuple[str, ...] | None:
    source = incident["source_entity"]
    frozen_scope = context["source_entity"].get("scope", {})
    cluster = frozen_scope.get("cluster_id")
    if (
        not cluster
        or source["kind"] != "Service"
        or frozen_scope.get("namespace") != source["namespace"]
    ):
        return None
    localization = report["fault_localization"]
    symptom = report["symptom"]["sli"]
    if localization is None or symptom == "unspecified":
        return None
    return (
        cluster, source["namespace"], source["name"], incident["alert"]["name"],
        symptom, localization["method"],
    )


def baseline_ranks(localization: Mapping[str, Any]) -> dict[str, int]:
    """Preserve the original service ranking even when reviewing an adjusted report."""
    adjustment = localization.get("feedback_adjustment", {}).get("baseline_ranks", {})
    ranks: dict[str, int] = {}
    for candidate in localization["candidates"]:
        service = candidate["api"]["service"]
        rank = adjustment.get(service, candidate["rank"])
        ranks[service] = min(ranks.get(service, rank), rank)
    return ranks


def calibrate(
    localization: Mapping[str, Any], samples: Sequence[tuple[str, Mapping[str, int]]],
) -> Mapping[str, Any]:
    """Swap at most one adjacent pair with strong historical reversal support."""
    if "feedback_adjustment" in localization:
        return localization
    candidates = localization["candidates"]
    ranks = baseline_ranks(localization)
    if len(ranks) != len(candidates) or len(set(ranks.values())) != len(ranks):
        return localization
    for index, (higher, lower) in enumerate(zip(candidates, candidates[1:])):
        upper_service = higher["api"]["service"]
        lower_service = lower["api"]["service"]
        wins = comparisons = 0
        for confirmed, previous in samples:
            if (
                upper_service in previous and lower_service in previous
                and previous[upper_service] < previous[lower_service]
                and confirmed in (upper_service, lower_service)
            ):
                comparisons += 1
                wins += confirmed == lower_service
        if comparisons >= MINIMUM_COMPARISONS and 5 * wins >= 4 * comparisons:
            adjusted = list(candidates)
            adjusted[index:index + 2] = [
                dict(lower, rank=higher["rank"]),
                dict(higher, rank=lower["rank"]),
            ]
            return dict(
                localization, candidates=adjusted,
                feedback_adjustment={
                    "baseline_ranks": ranks, "promoted_service": lower_service,
                    "supporting_reviews": wins, "compared_reviews": comparisons,
                },
            )
    return localization


class PostgreSQLFeedbackRepository:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    def review(
        self, report_id: str, *, confirmed_service: str, actor: str, reason: str,
        expected_revision: int = 0,
    ) -> dict:
        """Record or correct feedback anchored to the original stored Report."""
        confirmed_service = confirmed_service.strip()
        if not confirmed_service:
            raise ContractViolation("confirmed service is required")
        return self._write(
            report_id, confirmed_service, actor, reason, expected_revision,
        )

    def retract(self, report_id: str, *, actor: str, reason: str, expected_revision: int) -> dict:
        if expected_revision < 1:
            raise ContractViolation("retraction requires an existing revision")
        return self._write(report_id, None, actor, reason, expected_revision)

    def _write(
        self, report_id: str, confirmed_service: str | None,
        actor: str, reason: str, expected_revision: int,
    ) -> dict[str, Any]:
        if not actor.strip() or not reason.strip() or expected_revision < 0:
            raise ContractViolation("actor, reason and a valid expected revision are required")
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT i.incident_id, i.document, c.document, r.document, r.generated_at
                FROM rca_reports r JOIN incidents i USING (incident_id)
                JOIN context_packages c ON c.context_id = r.context_id
                WHERE r.report_id = %s AND c.incident_id = i.incident_id
                FOR UPDATE OF i
                """,
                (report_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ContractViolation("report not found")
            incident_id, incident, context, report, generated_at = row
            incident, context, report = map(_decode_document, (incident, context, report))
            localization = report.get("fault_localization")
            if not localization or not localization["candidates"]:
                raise ContractViolation("report has no ranked candidates")
            scope = _scope(incident, context, report)
            if scope is None:
                raise ContractViolation("report has no eligible service and symptom scope")
            ranks = baseline_ranks(localization)
            cursor.execute(
                """
                SELECT revision, report_id, confirmed_service
                FROM incident_feedback_revisions WHERE incident_id = %s
                ORDER BY revision DESC LIMIT 1
                """,
                (incident_id,),
            )
            latest = cursor.fetchone()
            if (latest[0] if latest else 0) != expected_revision:
                raise ContractViolation("feedback revision does not match")
            if latest and latest[1] != report_id:
                raise ContractViolation("feedback must reference its original report")
            if latest and latest[2] is None and confirmed_service is None:
                raise ContractViolation("feedback is already retracted")
            cursor.execute(
                """
                INSERT INTO incident_feedback_revisions (
                    incident_id, revision, report_id, cluster_id, namespace,
                    source_service, alert_name, symptom, method, occurred_at,
                    baseline_ranks, confirmed_service, actor, reason
                )
                SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s
                WHERE %s <= statement_timestamp()
                RETURNING reviewed_at
                """,
                (
                    incident_id, expected_revision + 1, report_id, *scope,
                    incident["triggered_at"], _json(ranks), confirmed_service,
                    actor.strip(), reason.strip(), generated_at,
                ),
            )
            inserted = cursor.fetchone()
            if inserted is None:
                raise ContractViolation("report is dated after the current review")
        return {
            "incident_id": incident_id, "revision": expected_revision + 1,
            "report_id": report_id, "baseline_ranks": ranks,
            "confirmed_service": confirmed_service,
            "confirmed_service_baseline_rank": ranks.get(confirmed_service),
            "reviewed_at": inserted[0].isoformat(),
        }

    def adjust(
        self, incident: Mapping[str, Any], context: Mapping[str, Any], report: dict[str, Any],
    ) -> None:
        localization = report.get("fault_localization")
        if not localization or len(localization["candidates"]) < 2:
            return
        scope = _scope(incident, context, report)
        if scope is None:
            return
        cutoff = min(
            parse_time(incident["triggered_at"], "triggered_at"),
            parse_time(context["frozen_at"], "frozen_at"),
        )
        try:
            with _connection(self._connect) as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT feedback.confirmed_service, feedback.baseline_ranks
                    FROM incident_feedback_revisions feedback
                    WHERE (cluster_id, namespace, source_service, alert_name, symptom, method)
                        = (%s, %s, %s, %s, %s, %s)
                      AND occurred_at >= %s AND occurred_at < %s AND reviewed_at < %s
                      AND incident_id <> %s AND confirmed_service IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM incident_feedback_revisions newer
                          WHERE newer.incident_id = feedback.incident_id
                            AND newer.revision > feedback.revision
                            AND newer.reviewed_at < %s
                      )
                    ORDER BY occurred_at DESC, incident_id
                    LIMIT %s
                    """,
                    (*scope, cutoff - LOOKBACK, cutoff, cutoff, incident["incident_id"],
                     cutoff, MAXIMUM_SAMPLES),
                )
                samples = [
                    (service, _decode_document(ranks)) for service, ranks in cursor.fetchall()
                ]
        except Exception:
            LOGGER.warning("Incident feedback unavailable; using the baseline ranking")
            return
        report["fault_localization"] = calibrate(localization, samples)
