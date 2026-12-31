#!/usr/bin/env python3
"""Build a reusable per-route baseline JSON artifact from historical NDJSON."""

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from incident_platform.route_baseline import MAX_ARTIFACT_BYTES, build_baselines

_MAX_INPUT_BYTES = 128 * 1024 * 1024
_MAX_LINE_BYTES = 1024 * 1024


def _observations(source):
    total = 0
    first_line = True
    while line := source.readline(_MAX_LINE_BYTES + 1):
        total += len(line)
        if len(line) > _MAX_LINE_BYTES or total > _MAX_INPUT_BYTES:
            raise ValueError("NDJSON exceeds the 1 MiB line or 128 MiB input limit")
        decoded = line.decode("utf-8-sig" if first_line else "utf-8")
        first_line = False
        if decoded.strip():
            yield json.loads(decoded)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="historical NDJSON observations")
    parser.add_argument("--output", required=True, type=Path)
    for key in ("environment", "cluster-id", "namespace", "service"):
        parser.add_argument(f"--{key}", required=True)
    parser.add_argument("--start", help="inclusive timestamp for a fixed window")
    parser.add_argument("--end", help="exclusive timestamp for a fixed window")
    parser.add_argument("--refresh-days", type=int, choices=range(1, 29), metavar="DAYS",
                        help="rolling window of 1 to 28 days ending at the current UTC hour boundary")
    parser.add_argument("--exclude", nargs=2, action="append", default=[], metavar=("START", "END"),
                        help="known contaminated interval, repeatable")
    args = parser.parse_args()
    if args.refresh_days is None:
        if args.start is None or args.end is None:
            parser.error("--start and --end are required without --refresh-days")
        start, end = args.start, args.end
    else:
        if args.start is not None or args.end is not None:
            parser.error("--refresh-days cannot be combined with --start or --end")
        end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=args.refresh_days)
    scope = {key: getattr(args, key) for key in ("environment", "cluster_id", "namespace", "service")}
    staging = None
    try:
        if args.input.resolve() == args.output.resolve():
            raise ValueError("input and output paths must differ")
        if args.refresh_days is None:
            with args.input.open(encoding="utf-8-sig") as source:
                artifact = build_baselines(
                    (json.loads(line) for line in source if line.strip()), scope=scope,
                    start=start, end=end, exclusions=args.exclude,
                )
        else:
            with args.input.open("rb") as source:
                artifact = build_baselines(
                    _observations(source), scope=scope, start=start, end=end, exclusions=args.exclude,
                )
            if not artifact["utc_hour_of_week"]:
                raise ValueError("rolling window contains no eligible observations")
        with NamedTemporaryFile(mode="wb", dir=args.output.parent,
                                delete=False) as output:
            staging = Path(output.name)
            size = 1  # Final newline.
            for chunk in json.JSONEncoder(allow_nan=False, sort_keys=True).iterencode(artifact):
                encoded = chunk.encode("ascii")
                size += len(encoded)
                if size > MAX_ARTIFACT_BYTES:
                    raise ValueError("baseline artifact exceeds the runtime size limit")
                output.write(encoded)
            output.write(b"\n")
        staging.replace(args.output)
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        parser.error(str(exc))
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
