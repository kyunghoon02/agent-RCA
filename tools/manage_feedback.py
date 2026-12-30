#!/usr/bin/env python3
"""Record, correct or retract operator-reviewed cause service feedback."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from dotenv import load_dotenv

from incident_platform.errors import ContractViolation
from incident_platform.feedback import PostgreSQLFeedbackRepository
from incident_platform.postgresql import apply_migrations, connection_factory_from_environment


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for operation in ("record", "revise", "retract"):
        command = commands.add_parser(operation)
        command.add_argument("report_id")
        command.add_argument("--by", required=True)
        command.add_argument("--reason", required=True)
        if operation != "retract":
            command.add_argument("--service", required=True)
        if operation != "record":
            command.add_argument("--expected-revision", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command != "record" and args.expected_revision < 1:
        parser.error("--expected-revision must be positive")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-feedback",
        )
        apply_migrations(connect)
        repository = PostgreSQLFeedbackRepository(connect)
        options = {
            "actor": args.by, "reason": args.reason,
            "expected_revision": getattr(args, "expected_revision", 0),
        }
        if args.command == "retract":
            result = repository.retract(args.report_id, **options)
        else:
            result = repository.review(
                args.report_id, confirmed_service=args.service, **options,
            )
    except (ValueError, ContractViolation) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
