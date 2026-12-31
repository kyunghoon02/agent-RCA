#!/usr/bin/env python3
"""Inspect evidence-matched SLI incident groups from PostgreSQL."""

import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv

from incident_platform.incident_groups import PostgreSQLIncidentGroups
from incident_platform.postgresql import connection_factory_from_environment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incident-id", help="Find the group for an anchor or complement")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-incident-groups"
        )
        groups = PostgreSQLIncidentGroups(connect).list(
            incident_id=args.incident_id, limit=args.limit,
        )
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(groups, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
