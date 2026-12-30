#!/usr/bin/env python3
"""Record what an operator did about an Incident and show the SLIs that followed.

This tool only stores statements. It never performs, repeats or reverts an action.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from dotenv import load_dotenv

from incident_platform.errors import ContractViolation
from incident_platform.postgresql import (
    apply_migrations,
    connection_factory_from_environment,
)
from incident_platform.postgresql_recovery import PostgreSQLRecoveryRepository
from incident_platform.recovery import draft_past_actions


ROOT = Path(__file__).resolve().parents[1]


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    record = commands.add_parser(
        "record", help="store an action that was already performed"
    )
    record.add_argument("incident_id")
    record.add_argument(
        "--at", required=True, help="when, such as 2026-12-01T09:20:00+09:00"
    )
    record.add_argument("--by", required=True, help="who performed it")
    record.add_argument("--action", required=True, help="what was done")
    record.add_argument("--detail", help="anything a later reader needs to know")
    show = commands.add_parser(
        "show", help="print the actions of an Incident and their SLI checks"
    )
    show.add_argument("incident_id")
    retract = commands.add_parser("retract", help="withdraw a wrong record")
    retract.add_argument("action_id")
    retract.add_argument("--by", required=True, help="who retracts it")
    retract.add_argument("--reason", required=True)
    export = commands.add_parser(
        "export", help="print draft actions for a past case; every result needs a review"
    )
    export.add_argument("incident_id")
    return root


def execute(
    arguments: argparse.Namespace, repository: PostgreSQLRecoveryRepository
) -> Mapping[str, Any]:
    now = datetime.now(timezone.utc)
    if arguments.command == "record":
        return repository.record(
            arguments.incident_id,
            performed_at=arguments.at,
            performed_by=arguments.by,
            description=arguments.action,
            detail=arguments.detail,
            now=now,
        )
    if arguments.command == "retract":
        return repository.retract(
            arguments.action_id, actor=arguments.by, reason=arguments.reason, now=now
        )
    history = repository.history(arguments.incident_id)
    if arguments.command == "export":
        return {"incident_id": arguments.incident_id, **draft_past_actions(history)}
    return {"incident_id": arguments.incident_id, "actions": history}


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    load_dotenv(ROOT / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-recovery-actions"
        )
        apply_migrations(connect)
        result = execute(arguments, PostgreSQLRecoveryRepository(connect))
    except (ContractViolation, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # A driver error can quote connection settings.
        print(f"error: database operation failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
