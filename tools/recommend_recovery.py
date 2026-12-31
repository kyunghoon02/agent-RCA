#!/usr/bin/env python3
"""Print bounded, read-only recovery advice for a PostgreSQL Incident."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from dotenv import load_dotenv

from incident_platform.errors import ContractViolation
from incident_platform.postgresql import connection_factory_from_environment
from incident_platform.recovery_advice import recommend_recovery


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("incident_id")
    parser.add_argument("--limit", type=int, default=10)
    arguments = parser.parse_args(argv)
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-recovery-advice"
        )
        result = recommend_recovery(connect, arguments.incident_id, limit=arguments.limit)
    except ContractViolation as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"error: database operation failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
