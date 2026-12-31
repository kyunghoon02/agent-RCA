import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from incident_platform.code_correlation import correlate_code


@unittest.skipUnless(shutil.which("git"), "Git is required")
class CodeCorrelationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.before = self.commit("def place_order():\n    return 1\n\ndef untouched():\n    return 3\n")
        self.after = self.commit(
            "def place_order():\n    return 'private-source-sentinel'\n\ndef untouched():\n    return 3\n"
        )
        self.start = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.deployed = self.start + timedelta(minutes=10)
        self.end = self.start + timedelta(hours=1)
        self.scope = {"environment": "dev", "cluster_id": "cluster", "namespace": "demo"}
        self.binding = {
            **self.scope,
            "repository_env": "KRCA_FIXTURE_REPO",
            "functions": [
                {"file": "orders.py", "function": "place_order", "subjects": ["order-span", "place-order"]},
                {"file": "orders.py", "function": "untouched", "subjects": ["other-span"]},
            ],
        }
        self.config = {
            **self.scope,
            "code_correlation": {"enabled": True, "services": {"checkout": self.binding}},
        }
        self.enterContext(patch.dict(os.environ, KRCA_FIXTURE_REPO=str(self.repo)))
        self.connect = MagicMock()
        self.cursor = self.connect.return_value.cursor.return_value.__enter__.return_value
        self.cursor.fetchall.return_value = [
            ("previous", self.start - timedelta(hours=1), self.before),
            ("current", self.deployed, self.after),
        ]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

    def commit(self, source):
        (self.repo / "orders.py").write_text(source, encoding="utf-8")
        self.git("add", "orders.py")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def observe(self, subject, key, at=None, **fields):
        return {"service": "checkout", "subject": subject, "evidence_id": key,
                "at": (at or self.deployed).isoformat(), **fields}

    def correlate(self, *observations):
        return correlate_code(self.config, connect=self.connect, service="checkout",
                              start=self.start, end=self.end, observations=list(observations))

    def test_returns_only_changed_function_with_observed_aliases(self):
        result, = self.correlate(
            self.observe("order-span", "span-1"),
            self.observe("place-order", "function-1"),
            self.observe("other-span", "untouched-1"),
            self.observe("order-span", "too-early", self.start),
            self.observe("order-span", "other-environment", environment="prod"),
            self.observe("order-span", "other-namespace", namespace="other"),
        )
        self.assertEqual(result, {
            **self.scope, "service": "checkout", "change_id": "current",
            "previous_change_id": "previous", "deployed_at": self.deployed.isoformat(),
            "before_sha": self.before, "after_sha": self.after, "file": "orders.py",
            "function": "place_order", "subjects": ["order-span", "place-order"],
            "changed_lines": [{"old": [2, 2], "new": [2, 2]}],
            "evidence_ids": ["function-1", "span-1"],
            "assessment": "code-observation-overlap",
        })
        _, params = self.cursor.execute.call_args.args
        self.assertEqual(params[:4], ("cluster", "demo", "checkout", self.start))
        self.assertEqual(params[5:10], ("cluster", "demo", "checkout", self.start, self.end))

    def test_ignores_identical_and_ambiguous_deployments(self):
        rows = self.cursor.fetchall.return_value
        later = self.deployed + timedelta(minutes=1)
        rows.append(("identical", later, self.after))
        self.assertEqual(self.correlate(self.observe("order-span", "next", later)), [])
        rows.append(("ambiguous", self.deployed, self.before))
        rows.sort(key=lambda row: (row[1], row[0]))
        self.assertEqual(self.correlate(self.observe("order-span", "tie")), [])

    def test_disabled_or_unbound_environment_never_queries_database(self):
        self.binding["environment"] = "prod"
        self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
        self.binding["environment"] = "dev"
        self.config["code_correlation"]["enabled"] = False
        self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
        self.connect.assert_not_called()

    def test_missing_commit_produces_no_candidate(self):
        self.cursor.fetchall.return_value[-1] = ("current", self.deployed, "f" * 40)
        self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
