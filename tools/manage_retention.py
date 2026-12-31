#!/usr/bin/env python3
"""Preview or remove old checkpoints or critical-path detail for one discovery scope."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from incident_platform.discovery import DiscoveryScope
from incident_platform.postgresql import connection_factory_from_environment
from incident_platform.retention import manage_retention


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Set DISCOVERY_RETENTION_DSN explicitly. The default transaction is read-only.",
    )
    parser.add_argument("--environment", required=True)
    parser.add_argument("--cluster-id", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--retention-days", required=True, type=int)
    parser.add_argument("--limit", required=True, type=int)
    parser.add_argument("--protect-batch-id", type=UUID, action="append", default=[])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--prune-critical-paths", action="store_true",
        help="Select critical-path detail for retention instead of redundant checkpoints.",
    )
    args = parser.parse_args(argv)

    dsn = os.environ.get("DISCOVERY_RETENTION_DSN", "").strip()
    if not dsn:
        parser.error("DISCOVERY_RETENTION_DSN is required")
    connect = connection_factory_from_environment(
        {"POSTGRES_DSN": dsn}, application_name="discovery-retention"
    )

    from psycopg import Error

    try:
        result = manage_retention(
            connect,
            DiscoveryScope(args.environment, args.cluster_id, args.namespace),
            retention_days=args.retention_days,
            limit=args.limit,
            protect_batch_ids=tuple(args.protect_batch_id),
            apply=args.apply,
            prune_critical_paths=args.prune_critical_paths,
        )
    except ValueError as error:
        parser.error(str(error))
    except Error as error:
        print(f"Retention transaction failed (SQLSTATE {error.sqlstate or 'unavailable'}).",
              file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
