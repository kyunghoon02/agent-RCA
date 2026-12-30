#!/usr/bin/env python3
"""Assess a planned change against read-only PostgreSQL evidence."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from incident_platform.change_risk import PlannedChange, assess_change
from incident_platform.discovery import utc_time
from incident_platform.postgresql import connection_factory_from_environment

MAX_INPUT_BYTES = 16 * 1024


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def _load_change(path: str) -> PlannedChange:
    if path == "-":
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    else:
        with Path(path).open("rb") as stream:
            data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError("change JSON exceeds the size limit")
    return PlannedChange.parse(json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="planned-change JSON file or - for stdin")
    parser.add_argument("--as-of", help="UTC RFC3339 cutoff (defaults to current time)")
    parser.add_argument("--depth", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--fail-on-risk", action="store_true", help="exit 3 when review is recommended")
    parser.add_argument("--fail-on-incomplete", action="store_true", help="exit 4 when evidence has gaps")
    args = parser.parse_args(argv)
    try:
        change = _load_change(args.file)
        as_of = utc_time(args.as_of) if args.as_of is not None else datetime.now(timezone.utc)
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"assessment": "error", "error": "invalid_change_input"}))
        return 2

    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-change-risk",
        )
        result = assess_change(connect, change, as_of, depth=args.depth)
    except (KeyError, ValueError, psycopg.Error) as error:
        print(json.dumps({
            "assessment": "error", "error": "assessment_unavailable",
            "error_type": type(error).__name__,
        }))
        return 2

    print(json.dumps(result, indent=2, sort_keys=True))
    if args.fail_on_risk and result["assessment"] == "review_recommended":
        return 3
    if args.fail_on_incomplete and result["evidence_gaps"]:
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
