"""Scoped retention of redundant checkpoints and sampled critical-path detail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from .critical_paths import PRUNED_BODY_SHA256, normalized_body_sha256
from .discovery import SCOPE_FIELDS, DiscoveryRepository, DiscoveryScope
from .postgresql import ConnectionFactory, _connection

MAX_LIMIT = 1000
MAX_RETENTION_DAYS = 36500

# Graph and diff accept timestamps, so only the last checkpoint at a timestamp
# can ever serve a read. The latest checkpoint also anchors incremental ingestion.
_CANDIDATES = """
    SELECT c.observed_at, c.kind, c.batch_id
    FROM discovery_checkpoints AS c
    WHERE (c.environment, c.cluster_id, c.namespace) = (%s, %s, %s)
      AND c.observed_at < %s
      AND NOT (c.batch_id = ANY(%s::uuid[]))
      AND EXISTS (
          SELECT 1 FROM discovery_checkpoints AS later
          WHERE (later.environment, later.cluster_id, later.namespace, later.observed_at)
                = (c.environment, c.cluster_id, c.namespace, c.observed_at)
            AND (later.kind, later.batch_id) > (c.kind, c.batch_id)
      )
    ORDER BY c.observed_at, c.kind, c.batch_id
    LIMIT %s
"""

_DELETE = """
    DELETE FROM discovery_checkpoints AS c
    USING candidates AS candidate
    WHERE (c.environment, c.cluster_id, c.namespace) = (%s, %s, %s)
      AND (c.observed_at, c.kind, c.batch_id)
          = (candidate.observed_at, candidate.kind, candidate.batch_id)
    RETURNING c.observed_at, c.kind, c.batch_id
"""

_DETAIL_CANDIDATES = """
    WITH scoped_incidents AS (
        SELECT i.incident_id, i.document, i.triggered_at, i.updated_at, i.status
        FROM incidents AS i
        WHERE COALESCE(i.document #>> '{source_entity,namespace}', '') IN ('', %s)
           OR EXISTS (
               SELECT 1 FROM discovery_incident_selections AS s
               WHERE s.incident_id = i.incident_id
                 AND (s.environment, s.cluster_id, s.namespace) = (%s, %s, %s)
           )
    ), protected_windows AS (
        SELECT COALESCE((document #>> '{window,baseline_start}')::timestamptz,
                        triggered_at) AS starts_at,
               CASE
                   WHEN status IN ('RECEIVED', 'COLLECTING', 'LOCALIZING', 'ANALYZING')
                       OR (document #>> '{window,incident_start}' IS NOT NULL
                           AND document #>> '{window,incident_end}' IS NULL)
                       THEN 'infinity'::timestamptz
                   ELSE GREATEST(updated_at,
                       (document #>> '{window,incident_end}')::timestamptz,
                       (document #>> '{window,recovery_end}')::timestamptz)
               END AS ends_at
        FROM scoped_incidents
        UNION ALL
        SELECT p.window_start, p.window_end
        FROM stategraph_history_pins AS p JOIN scoped_incidents USING (incident_id)
        UNION ALL
        SELECT COALESCE((e.document #>> '{window,start}')::timestamptz, e.observed_at),
               COALESCE((e.document #>> '{window,end}')::timestamptz, e.observed_at)
        FROM evidence_items AS e JOIN scoped_incidents USING (incident_id)
    )
    SELECT b.observed_at, b.kind, b.batch_id
    FROM discovery_batches AS b
    WHERE (b.environment, b.cluster_id, b.namespace) = (%s, %s, %s)
      AND b.observed_at < %s
      AND b.kind = 'observed' AND b.body ? 'critical_paths'
      AND NOT (b.batch_id = ANY(%s::uuid[]))
      AND NOT EXISTS (
          SELECT 1 FROM protected_windows AS w
          WHERE b.observed_at BETWEEN w.starts_at AND w.ends_at
      )
    ORDER BY b.observed_at, b.batch_id
    LIMIT %s
"""


def manage_retention(
    connect: ConnectionFactory,
    scope: DiscoveryScope,
    *,
    retention_days: int,
    limit: int,
    protect_batch_ids: tuple[UUID, ...] = (),
    apply: bool = False,
    prune_critical_paths: bool = False,
) -> dict:
    """Preview or apply one bounded retention pass for an exact scope."""
    if not 1 <= retention_days <= MAX_RETENTION_DAYS:
        raise ValueError(f"retention_days must be between 1 and {MAX_RETENTION_DAYS}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    params = (*scope.values, cutoff, list(protect_batch_ids), limit)
    with _connection(connect) as connection, connection.cursor() as cursor:
        if apply:
            # Candidate selection must see commits from writers that held the scope lock.
            cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        else:
            cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '10s'")
        if apply:
            cursor.execute("SET LOCAL lock_timeout = '2s'")
            DiscoveryRepository._lock_scope(cursor, scope)
        if prune_critical_paths:
            if apply:
                # Keep protection records stable until the selected bodies commit.
                cursor.execute(
                    "LOCK TABLE incidents, discovery_incident_selections, "
                    "stategraph_history_pins, evidence_items IN SHARE MODE"
                )
            cursor.execute(_DETAIL_CANDIDATES, (scope.namespace, *scope.values, *params))
        elif apply:
            cursor.execute(
                f"WITH candidates AS MATERIALIZED ({_CANDIDATES}) {_DELETE}",
                (*params, *scope.values),
            )
        else:
            cursor.execute(_CANDIDATES, params)

        rows = cursor.fetchall()
        if prune_critical_paths and apply:
            for _, _, batch_id in rows:
                key = (*scope.values, batch_id)
                cursor.execute(
                    """SELECT body FROM discovery_batches
                       WHERE (environment, cluster_id, namespace, batch_id) = (%s,%s,%s,%s)
                       FOR UPDATE""",
                    key,
                )
                body, = cursor.fetchone()
                cursor.execute(
                    """UPDATE discovery_batches
                       SET body = (body - 'critical_paths') || jsonb_build_object(%s::text, %s::text)
                       WHERE (environment, cluster_id, namespace, batch_id) = (%s,%s,%s,%s)""",
                    (PRUNED_BODY_SHA256, normalized_body_sha256(body), *key),
                )

    checkpoints = [
        {"observed_at": observed_at.isoformat(), "kind": kind, "batch_id": str(batch_id)}
        for observed_at, kind, batch_id in sorted(rows)
    ]
    return {
        "mode": "apply" if apply else "dry-run",
        "scope": dict(zip(SCOPE_FIELDS, scope.values)),
        "retention_days": retention_days,
        "cutoff": cutoff.isoformat(),
        "limit": limit,
        "protected": {
            "discovery_batches": True,
            "critical_paths": not prune_critical_paths,
            "incident_evidence": True,
            "last_checkpoint_per_timestamp": True,
            "checkpoint_batch_ids": sorted(str(batch_id) for batch_id in protect_batch_ids),
        },
        "checkpoints": [] if prune_critical_paths else checkpoints,
        "critical_path_batches": checkpoints if prune_critical_paths else [],
    }
