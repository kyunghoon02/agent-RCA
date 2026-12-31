import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from incident_platform.route_baseline import build_baselines, resolve_baselines
from test_route_baseline import END, SCOPE, START, observation
from tools import build_route_baselines


class TrafficBaselineTests(unittest.TestCase):
    def test_bucket_edges_and_sparse_or_missing_traffic_fall_back(self):
        rows = [
            observation(duration, requests_per_second=rps)
            for rps, duration, count in ((0, 10, 2), (0.99, 10, 2), (1, 20, 2),
                                         (10, 30, 2), (100, 40, 1), (None, 90, 1))
            for _ in range(count)
        ]
        artifact = build_baselines(rows, scope=SCOPE, start=START, end=END)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            settings = dict(enabled=True, artifact_path=str(path), min_samples=2)
            path.write_text(json.dumps(artifact), encoding="utf-8")
            for rps, expected in ((0, 10), (0.99, 10), (1, 20), (10, 30), (99.9, 30),
                                  (100, 90), (None, 90), (True, 90), (-1, 90), (float("nan"), 90)):
                with self.subTest(rps=rps):
                    summary = resolve_baselines(
                        {**settings, "route_rps": {"/checkout": rps}}, scope=SCOPE, start=END,
                    )["/checkout"]
                    self.assertEqual(summary["latency_threshold_ms"], expected)
            artifact.pop("traffic_by_utc_hour_of_week")
            path.write_text(json.dumps(artifact), encoding="utf-8")
            summary = resolve_baselines(
                {**settings, "route_rps": {"/checkout": 1}}, scope=SCOPE, start=END,
            )["/checkout"]
            self.assertEqual(summary["latency_threshold_ms"], 90)


class RefreshTests(unittest.TestCase):
    def test_refresh_uses_closed_utc_hours_and_preserves_previous_artifact_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "history.ndjson"
            output = Path(directory) / "baseline.json"
            rows = [
                observation(999, timestamp="2026-12-13T23:59:59Z"),
                observation(10, timestamp=START),
                observation(999, timestamp="2026-12-14T00:30:00Z"),
                observation(999, timestamp=END),
            ]
            source.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8-sig")
            args = ["build_route_baselines", "--input", str(source), "--output", str(output)]
            for key, value in SCOPE.items():
                args.extend((f"--{key.replace('_', '-')}", value))
            args.extend(("--refresh-days", "7", "--exclude",
                         "2026-12-14T00:30:00Z", "2026-12-14T01:00:00Z"))
            with patch("sys.argv", args), patch.object(build_route_baselines, "datetime") as clock:
                clock.now.return_value = datetime.fromisoformat("2026-12-21T00:45:30+00:00")
                build_route_baselines.main()
                previous = output.read_bytes()
                artifact = json.loads(previous)
                self.assertEqual(artifact["window_start"], "2026-12-14T00:00:00+00:00")
                self.assertEqual(artifact["window_end"], "2026-12-21T00:00:00+00:00")
                self.assertEqual(artifact["utc_hour_of_week"]["0"]["/checkout"]["request_count"], 1)

                with patch.object(build_route_baselines, "MAX_ARTIFACT_BYTES", 16):
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        build_route_baselines.main()
                self.assertEqual(output.read_bytes(), previous)
                self.assertEqual(set(Path(directory).iterdir()), {source, output})

                for data, message in (("", "no eligible observations"),
                                      (" " * ((1024 * 1024) + 1), "input limit")):
                    source.write_text(data, encoding="utf-8")
                    errors = io.StringIO()
                    with redirect_stderr(errors), self.assertRaises(SystemExit):
                        build_route_baselines.main()
                    self.assertIn(message, errors.getvalue())
                    self.assertEqual(output.read_bytes(), previous)
