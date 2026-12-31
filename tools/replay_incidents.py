#!/usr/bin/env python3
"""Replay reviewed PostgreSQL incident rankings without modifying the database."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Sequence

import psycopg

from incident_platform.incident_replay import ReplayScope, replay_incidents
from incident_platform.postgresql import connection_factory_from_environment


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--source-service", dest="service")
    parser.add_argument("--since", required=True, type=datetime.fromisoformat)
    parser.add_argument("--until", required=True, type=datetime.fromisoformat)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--cohort", required=True, choices=("real", "experiment"),
        help="Attest that this cluster, namespace and period select this data cohort",
    )
    args = parser.parse_args(argv)
    try:
        scope = ReplayScope(**vars(args))
    except ValueError as error:
        parser.error(str(error))
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-incident-replay",
        )
        result = replay_incidents(connect, scope)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"PostgreSQL replay failed ({error.sqlstate or type(error).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
