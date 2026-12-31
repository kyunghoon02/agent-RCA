"""Conservative retention of redundant discovery checkpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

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


def manage_retention(
    connect: ConnectionFactory,
    scope: DiscoveryScope,
    *,
    retention_days: int,
    limit: int,
    protect_batch_ids: tuple[UUID, ...] = (),
    apply: bool = False,
) -> dict:
    """Preview or remove one batch of old checkpoints for an exact scope.

    Raw discovery batches and incident evidence stay intact. Critical-path detail
    is also protected until ingestion can validate retransmissions after pruning.
    """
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
            cursor.execute(
                f"WITH candidates AS MATERIALIZED ({_CANDIDATES}) {_DELETE}",
                (*params, *scope.values),
            )
        else:
            cursor.execute(_CANDIDATES, params)

        rows = cursor.fetchall()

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
            "critical_paths": True,
            "incident_evidence": True,
            "last_checkpoint_per_timestamp": True,
            "checkpoint_batch_ids": sorted(str(batch_id) for batch_id in protect_batch_ids),
        },
        "checkpoints": checkpoints,
    }
