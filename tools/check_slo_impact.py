#!/usr/bin/env python3
"""Evaluate a feature SLO and an incident interval against Prometheus."""

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from incident_platform.slo_impact import (
    FeatureSLO, SLOPrometheusClient, assess_slo_impact, parse_timestamp,
)


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--prometheus-url", default=os.environ.get("PROMETHEUS_URL"))
    parser.add_argument("--incident-start", required=True)
    parser.add_argument("--incident-end", required=True)
    parser.add_argument("--as-of", help="defaults to current UTC time")
    args = parser.parse_args(argv)
    try:
        with args.config.open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) > 16_384 or not args.prometheus_url:
            raise ValueError("invalid configuration")
        slo = FeatureSLO.parse(json.loads(raw, object_pairs_hook=_unique_object))
        client = SLOPrometheusClient(
            args.prometheus_url, bearer_token=os.environ.get("PROMETHEUS_BEARER_TOKEN"),
        )
        result = assess_slo_impact(
            slo, client.query,
            as_of=parse_timestamp(args.as_of) if args.as_of else int(datetime.now(timezone.utc).timestamp()),
            incident_start=parse_timestamp(args.incident_start),
            incident_end=parse_timestamp(args.incident_end),
        )
    except (OSError, ValueError, RecursionError, OverflowError):
        print(json.dumps({"status": "error", "error": "invalid_slo_input"}))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
