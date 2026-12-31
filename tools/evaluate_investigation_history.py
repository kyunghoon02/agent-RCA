#!/usr/bin/env python3
"""Evaluate stored investigations and optional paired external snapshots read-only."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

import psycopg

from incident_platform.investigation_calibration import HistoryScope, evaluate_history, load_history
from incident_platform.postgresql import connection_factory_from_environment


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--service")
    parser.add_argument("--since", required=True, type=datetime.fromisoformat,
                        help="Inclusive investigation recording time")
    parser.add_argument("--until", required=True, type=datetime.fromisoformat,
                        help="Exclusive investigation recording time")
    parser.add_argument("--as-of", required=True, type=datetime.fromisoformat,
                        help="Exclusive cutoff for review revisions")
    parser.add_argument("--cohort", choices=("real", "experiment"), required=True,
                        help="Attest the cohort of the selected scope, including unmarked cases")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--comparisons", type=Path, help=(
            "JSON mapping method name to incident ID to {input_as_of, result}. "
            "Each input_as_of attests that only information available by then was used. "
            "For service scoring, provide cross_service.services with service and rank, "
            "or a service on the result or causal finding. For cause scoring, provide "
            "findings with role, level, and a registered family code or open hypothesis title. "
            "Scorable cause reviews use a registered code, family:<registered code>, "
            "or title:<text>. Unmarked free-text reviews are unscorable. "
            "A single-service confirmation requires "
            "finding support_ids linked to observations by evidence_id, service, and subject. Optional "
            "measurement fields are incident_started_at, detected_at, identified_at "
            "(timezone-aware ISO timestamps), and cost_usd."
        ),
    )
    args = vars(parser.parse_args(argv))
    path = args.pop("comparisons")
    try:
        scope = HistoryScope(**args)
        comparisons = json.loads(path.read_text(encoding="utf-8")) if path else {}
        if not isinstance(comparisons, dict):
            raise ValueError("comparisons must map method names to snapshots")
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-investigation-evaluation",
        )
        cases, selection = load_history(connect, scope)
        report = evaluate_history(cases, comparisons)
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"PostgreSQL evaluation failed ({error.sqlstate or type(error).__name__}).",
              file=sys.stderr)
        return 1
    print(json.dumps({
        "scope": args,
        "selection": selection,
        "services": report,
    }, default=datetime.isoformat, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
