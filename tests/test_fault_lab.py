import json
import os

import pytest

from evaluation.fault_lab.run import run, split_records


def test_observations_and_truth_stay_separate():
    observation = {"case_id": "example", "requests": []}
    answer = {"case_id": "example", "services": ["db"], "cause": "db_delay"}
    record = {"observation": observation, "truth": answer, "verified_recovery_requests": 3}
    assert split_records([record]) == ([observation], [answer])
    with pytest.raises(ValueError, match="inconsistent case ID"):
        split_records([record, record])
    with pytest.raises(ValueError, match="inconsistent case ID"):
        split_records([{**record, "truth": {**answer, "case_id": "other"}}])


@pytest.mark.skipif(
    os.environ.get("RUN_FAULT_LAB_DOCKER") != "1",
    reason="opt-in Docker Compose integration test with cached images",
)
def test_docker_lab_exports_all_verified_cases(tmp_path, capsys):
    output = tmp_path / "lab"
    run(output, offline=True)
    summary = json.loads(capsys.readouterr().out)
    cases = [json.loads(line) for line in (output / "cases.jsonl").read_text().splitlines()]
    truth = [json.loads(line) for line in (output / "truth.jsonl").read_text().splitlines()]

    assert summary["case_count"] == len(cases) == len(truth) == 15
    assert summary["request_count"] == 360
    assert summary["verified_recovery_requests"] == 45
    assert [case["case_id"] for case in cases] == [label["case_id"] for label in truth]
    assert {tuple(label["services"]) for label in truth} >= {
        (), ("app",), ("db",), ("network",), ("cache",), ("cache", "db")
    }
    for case, label in zip(cases, truth, strict=True):
        assert set(case) == {"case_id", "requests"}
        assert len(case["requests"]) == 24
        for request in case["requests"]:
            assert request["route"] == "/checkout"
            assert request["outcome"] in {"ok", "error"}
            if not label["services"]:
                assert request["outcome"] == "ok"
            assert request["duration_ms"] >= 0
            assert request["spans"]
            for span in request["spans"]:
                assert set(span) == {"service", "duration_ms", "self_ms", "error"}
                assert 0 <= span["self_ms"] <= span["duration_ms"]
                assert isinstance(span["error"], bool)
                if span["service"] != "app":
                    assert span["self_ms"] == span["duration_ms"]
            *children, app = request["spans"]
            assert app["service"] == "app"
            assert app["duration_ms"] == pytest.approx(
                app["self_ms"] + sum(span["duration_ms"] for span in children), abs=0.003
            )
