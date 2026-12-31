#!/usr/bin/env python3
"""Build a reusable per-route baseline JSON artifact from historical NDJSON."""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from incident_platform.route_baseline import MAX_ARTIFACT_BYTES, build_baselines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="historical NDJSON observations")
    parser.add_argument("--output", required=True, type=Path)
    for key in ("environment", "cluster-id", "namespace", "service", "start", "end"):
        parser.add_argument(f"--{key}", required=True)
    parser.add_argument("--exclude", nargs=2, action="append", default=[], metavar=("START", "END"),
                        help="known contaminated interval, repeatable")
    args = parser.parse_args()
    scope = {key: getattr(args, key) for key in ("environment", "cluster_id", "namespace", "service")}
    staging = None
    try:
        if args.input.resolve() == args.output.resolve():
            raise ValueError("input and output paths must differ")
        with args.input.open(encoding="utf-8-sig") as source:
            artifact = build_baselines(
                (json.loads(line) for line in source if line.strip()), scope=scope,
                start=args.start, end=args.end, exclusions=args.exclude,
            )
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                                delete=False) as output:
            staging = Path(output.name)
            json.dump(artifact, output, allow_nan=False, sort_keys=True)
            output.write("\n")
        if staging.stat().st_size > MAX_ARTIFACT_BYTES:
            raise ValueError("baseline artifact exceeds the runtime size limit")
        staging.replace(args.output)
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        parser.error(str(exc))
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
