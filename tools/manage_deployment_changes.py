#!/usr/bin/env python3
"""Register CI deployment changes or show their correlation with a stored incident."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from dotenv import load_dotenv

from incident_platform.deployment_changes import PostgreSQLDeploymentChangeRepository
from incident_platform.errors import ContractViolation
from incident_platform.postgresql import apply_migrations, connection_factory_from_environment


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", allow_abbrev=False)
    for option in ("change-id", "cluster-id", "namespace", "service", "deployed-at",
                   "version", "git-commit"):
        register.add_argument(f"--{option}", required=True)
    register.add_argument("--config-key", dest="changed_config_keys", action="append", default=[])
    register.add_argument("--rollback-of", help="Earlier CI change ID in the same service and scope")
    correlate = commands.add_parser("correlate", allow_abbrev=False)
    correlate.add_argument("incident_id")
    correlate.add_argument("--related-service", dest="related_services", action="append", default=[])
    correlate.add_argument("--as-of", help="RFC3339 cutoff for deployment and registration timestamps")
    options = vars(parser.parse_args(argv))
    command = options.pop("command")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-deployment-changes",
        )
        apply_migrations(connect)
        repository = PostgreSQLDeploymentChangeRepository(connect)
        result = repository.register(**options) if command == "register" else repository.correlate(**options)
    except (ContractViolation, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
