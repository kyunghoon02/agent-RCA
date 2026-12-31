"""Run the isolated Compose lab and export separate observations and labels."""
import argparse
import json
import os
import random
import subprocess
import sys
import uuid
from pathlib import Path

COMPOSE = Path(__file__).with_name("compose.yaml").resolve()


def split_records(records):
    observations = []
    truth = []
    ids = set()
    for record in records:
        observation = record["observation"]
        answer = record["truth"]
        case_id = observation["case_id"]
        if case_id in ids or case_id != answer["case_id"]:
            raise ValueError(f"inconsistent case ID: {case_id}")
        ids.add(case_id)
        observations.append(observation)
        truth.append(answer)
    return observations, truth


def write_jsonl(path, records):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")


def run(output, offline):
    project = f"agent-rca-fault-lab-{uuid.uuid4().hex[:12]}"
    command = ["docker", "compose", "-f", str(COMPOSE), "-p", project]

    def compose(*args, capture=False, version="stable"):
        env = {**os.environ, "LAB_UNRELATED_VERSION": version}
        result = subprocess.run([*command, *args], text=True, encoding="utf-8",
                                errors="replace", env=env, stdout=subprocess.PIPE)
        if not capture or result.returncode != 0:
            sys.stderr.write(result.stdout)
        result.check_returncode()
        return result.stdout

    def collect(stage):
        result = compose("exec", "-T", "app", "python", "lab.py", "collect", stage,
                         capture=True)
        return [json.loads(line) for line in result.splitlines()]

    output.mkdir(parents=True, exist_ok=False)
    if not offline:
        compose("pull", "--policy", "missing", "db", "cache")
        compose("build", "app")
    try:
        compose("up", "-d", "--no-build", "--pull", "never")
        baseline = collect("baseline")
        prior = compose("ps", "-q", "unrelated", capture=True).strip()
        compose("up", "-d", "--force-recreate", "--no-deps", "--no-build", "--pull", "never",
                "unrelated", version="updated")
        updated = compose("ps", "-q", "unrelated", capture=True).strip()
        if not prior or not updated or prior == updated:
            raise RuntimeError("unrelated container was not replaced")
        records = baseline + collect("faults")
    finally:
        compose("down", "--volumes")
    random.SystemRandom().shuffle(records)
    observations, truth = split_records(records)
    write_jsonl(output / "truth.jsonl", truth)
    write_jsonl(output / "cases.jsonl", observations)
    print(json.dumps({
        "cases": str(output / "cases.jsonl"),
        "truth": str(output / "truth.jsonl"),
        "case_count": len(records),
        "request_count": sum(len(case["requests"]) for case in observations),
        "verified_recovery_requests": sum(row["verified_recovery_requests"] for row in records),
    }))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new directory for JSONL files")
    parser.add_argument("--offline", action="store_true", help="use only cached Docker images")
    args = parser.parse_args()
    run(args.output.resolve(), args.offline)


if __name__ == "__main__":
    main()
