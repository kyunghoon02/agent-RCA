#!/usr/bin/env python3
"""Record, revise, retract and show past Incidents that an operator reviewed."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml
from dotenv import load_dotenv

from incident_platform.errors import ContractViolation
from incident_platform.evidence import format_time
from incident_platform.incident_memory import PostgreSQLIncidentMemoryRepository
from incident_platform.postgresql import (
    apply_migrations,
    connection_factory_from_environment,
)


ROOT = Path(__file__).resolve().parents[1]


def read_record(path: str) -> Mapping[str, Any]:
    """Read one YAML or JSON case; ``-`` reads standard input."""

    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ContractViolation("past Incident file is not valid YAML or JSON") from error
    if not isinstance(value, dict):
        raise ContractViolation("past Incident file must hold one object")
    # YAML turns an unquoted timestamp into a datetime.
    return {
        key: format_time(item) if isinstance(item, datetime) else item
        for key, item in value.items()
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="store a newly reviewed Incident")
    record.add_argument("file")
    revise = commands.add_parser(
        "revise", help="replace a case after a new review, or restore a retracted one"
    )
    revise.add_argument("file")
    retract = commands.add_parser("retract", help="stop showing a case")
    retract.add_argument("incident_id")
    retract.add_argument("--by", required=True, help="who retracts it")
    for command in (revise, retract):
        command.add_argument("--expected-revision", type=int, required=True)
        command.add_argument("--reason", required=True)
    show = commands.add_parser("show", help="print a case and its history")
    show.add_argument("incident_id")
    return root


def execute(
    arguments: argparse.Namespace, repository: PostgreSQLIncidentMemoryRepository
) -> Mapping[str, Any]:
    if arguments.command == "record":
        return repository.record(read_record(arguments.file))
    if arguments.command == "revise":
        return repository.revise(
            read_record(arguments.file),
            expected_revision=arguments.expected_revision,
            reason=arguments.reason,
        )
    if arguments.command == "retract":
        return repository.retract(
            arguments.incident_id,
            expected_revision=arguments.expected_revision,
            actor=arguments.by,
            reason=arguments.reason,
        )
    found = repository.get(arguments.incident_id)
    if found is None:
        raise ContractViolation("past Incident is not recorded")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    load_dotenv(ROOT / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-incident-memory"
        )
        apply_migrations(connect)
        result = execute(arguments, PostgreSQLIncidentMemoryRepository(connect))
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
