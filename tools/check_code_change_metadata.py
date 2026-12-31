#!/usr/bin/env python3
"""Check exact deployed commit IDs in a local Git checkout."""

import argparse
import json
from pathlib import Path

from incident_platform.code_change_metadata import local_commit_metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("repository", type=Path)
    parser.add_argument("sha", nargs="+")
    options = parser.parse_args(argv)
    result = local_commit_metadata(options.repository, options.sha)
    if result is None:
        parser.error("expected an absolute repository root and 1 to 16 full commit IDs")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
