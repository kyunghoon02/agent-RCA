import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from incident_platform.code_change_metadata import local_commit_metadata
from incident_platform.code_correlation import _GitBudget, correlate_code
from incident_platform.deployment_changes import PostgreSQLDeploymentChangeRepository
from incident_platform.postgresql import apply_migrations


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
            ("previous", self.start - timedelta(hours=1), self.before, "v1"),
            ("current", self.deployed, self.after, "v2"),
        ]

    def git(self, *args):
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], env=env, timeout=5,
        ).decode().strip()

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

    def test_local_metadata_enriches_only_existing_scoped_observations(self):
        after = self.commit(
            "def place_order():\n    for item in items:\n        query(item)\n"
        )
        self.cursor.fetchall.return_value[-1] = ("current", self.deployed, after, "v2")
        self.binding["functions"][0]["operations"] = ["checkout.place"]
        self.binding["revisions"] = [
            {"kind": "config", "key": "checkout-mode", "subjects": ["runtime"]}
        ]
        self.binding["runtime_metadata_env"] = "KRCA_FIXTURE_METADATA"
        metadata = self.repo / "runtime.json"
        self.enterContext(patch.dict(os.environ, KRCA_FIXTURE_METADATA=str(metadata)))
        event = self.observe("change", "change-1")
        runtime = self.observe("runtime", "span-1", self.deployed + timedelta(seconds=1))
        event_metadata = {
            **self.scope, **event,
            "revision_change": {
                "kind": "config", "key": "checkout-mode", "before": "r1", "after": "r2",
                "value": "private-config-sentinel",
            },
        }
        runtime_metadata = {
            **self.scope, **runtime,
            "trace_operation": "checkout.place",
            "stack_frame": {"file": "orders.py", "function": "place_order"},
            "sql_call_counts": {
                "calls": 6, "requests": 2, "baseline_calls": 2, "baseline_requests": 2,
                "sql": "private-sql-sentinel",
            },
            "runtime_revisions": {"config": {"checkout-mode": "r2"}},
        }
        metadata.write_text(json.dumps([
            event_metadata, runtime_metadata, dict(runtime_metadata, evidence_id="invented")
        ]), encoding="utf-8")
        revision, code = self.correlate(event, runtime)
        self.assertEqual(revision["evidence_ids"], ["change-1", "span-1"])
        self.assertEqual(code["after_sha"], after)
        self.assertEqual(code["evidence_ids"], ["span-1"])
        self.assertEqual(code["runtime_matches"], ["trace-operation", "stack-frame"])
        self.assertEqual(code["hypothesis"], "n-plus-one-loop")
        self.assertEqual(code["sql_evidence_ids"], ["span-1"])
        self.assertNotIn("private-", repr((revision, code)))
        self.assertNotIn("trace_operation", runtime)

        for field, wrong in (
            ("environment", "prod"), ("cluster_id", "other"), ("namespace", "other"),
            ("service", "other"), ("subject", "other"), ("evidence_id", "other"),
            ("at", self.end.isoformat()),
        ):
            with self.subTest(field=field):
                metadata.write_text(json.dumps([
                    event_metadata, {**runtime_metadata, field: wrong}
                ]), encoding="utf-8")
                self.assertEqual(self.correlate(event, runtime), [])

        for payload in (
            json.dumps([runtime_metadata, runtime_metadata]), json.dumps([{}] * 257),
            " " * (256 * 1024 + 1), '[{"at":0,"at":1}]', "invalid",
        ):
            with self.subTest(payload_length=len(payload)):
                metadata.write_text(payload, encoding="utf-8")
                self.assertEqual(self.correlate(event, runtime), [])

        metadata.write_text(json.dumps([runtime_metadata]), encoding="utf-8")
        self.assertEqual(self.correlate(event, runtime, runtime), [])
        self.assertEqual(self.correlate(dict(runtime, trace_operation="native.other")), [])
        self.binding.pop("runtime_metadata_env")
        self.assertEqual(self.correlate(event, runtime), [])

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
        rows.append(("identical", later, self.after, "v3"))
        self.assertEqual(self.correlate(self.observe("order-span", "next", later)), [])
        rows.append(("ambiguous", self.deployed, self.before, "v1"))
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
        self.cursor.fetchall.return_value[-1] = ("current", self.deployed, "f" * 40, "v2")
        self.assertEqual(self.correlate(self.observe("order-span", "span")), [])

    def test_runtime_trace_and_sql_only_label_changed_python_loop_call(self):
        self.binding["functions"][0]["operations"] = ["checkout.place"]
        self.before = self.commit(
            "def place_order(items):\n    for item in items:\n        cache.get(item)\n"
        )
        self.after = self.commit(
            "def place_order(items):\n    for item in items:\n        db.get(item)\n"
        )
        self.cursor.fetchall.return_value = [
            ("previous", self.start, self.before, "v1"),
            ("current", self.deployed, self.after, "v2"),
        ]
        counts = {"calls": 18, "requests": 3, "baseline_calls": 10, "baseline_requests": 10}
        result, = self.correlate(
            self.observe("route", "op", trace_operation="checkout.place", sql_call_counts=counts,
                         version="v2", statement="SELECT private_source"),
            self.observe("exception", "frame", stack_frame={
                "file": "orders.py", "function": "place_order", "raw_stack": "private_source",
            }),
            self.observe("route", "wrong-version", trace_operation="checkout.place", version="v1"),
            self.observe("route", "too-early", self.start, trace_operation="checkout.place"),
        )
        self.assertEqual(result["runtime_matches"], ["trace-operation", "stack-frame"])
        self.assertEqual(result["hypothesis"], "n-plus-one-loop")
        self.assertEqual(set(result["evidence_ids"]), {"op", "frame"})
        self.assertNotIn("private_source", str(result))

        result, = self.correlate(self.observe(
            "route", "volume-only", trace_operation="checkout.place",
            sql_call_counts={**counts, "baseline_calls": 60},
        ))
        self.assertNotIn("hypothesis", result)
        after = self.commit(
            "def place_order(items):\n    for item in items:\n        cache.get(item)\n"
            "    return db.all()\n"
        )
        self.cursor.fetchall.return_value[-1] = ("current", self.deployed, after, "v2")
        result, = self.correlate(self.observe(
            "route", "outside-loop", trace_operation="checkout.place", sql_call_counts=counts,
        ))
        self.assertNotIn("hypothesis", result)

    def test_revision_overlaps_need_active_matching_revision_and_scope(self):
        self.binding.pop("repository_env")
        for kind in ("feature_flag", "config"):
            with self.subTest(kind=kind):
                self.binding["revisions"] = [{"kind": kind, "key": "load-mode", "subjects": ["route"]}]
                later = self.deployed + timedelta(minutes=1)
                event = {"kind": kind, "key": "load-mode", "before": "rev-a", "after": "rev-b"}
                usage = {kind: {"load-mode": "rev-b"}}
                result, = self.correlate(
                    self.observe("change", "change-a", revision_change=event),
                    self.observe("route", "before", self.start, runtime_revisions=usage),
                    self.observe("route", "wrong-scope", namespace="other", runtime_revisions=usage),
                    self.observe("route", "runtime", runtime_revisions=usage),
                    self.observe("change", "change-b", later, revision_change={**event, "after": "rev-c"}),
                    self.observe("route", "stale", later, runtime_revisions=usage),
                )
                self.assertEqual(result["assessment"], "revision-observation-overlap")
                self.assertEqual(result["revision_kind"], kind)
                self.assertEqual(result["evidence_ids"], ["change-a", "runtime"])
                self.assertNotIn("rev-b", str(result))
        self.connect.assert_not_called()

    def test_local_commit_metadata_supports_github_gitlab_and_linked_worktrees(self):
        linked = self.repo / "linked"
        self.git("worktree", "add", "--detach", str(linked), self.before)
        for host in ("github", "gitlab"):
            with self.subTest(host=host):
                self.git("config", "remote.origin.url", f"https://private-token@{host}.com/owner/repo")
                self.assertEqual(local_commit_metadata(linked, [self.before, "f" * 40]), {
                    "provider": host,
                    "commits": [
                        {"sha": self.before, "available": True},
                        {"sha": "f" * 40, "available": False},
                    ],
                })
        self.assertIsNone(local_commit_metadata(linked, ["HEAD"]))
        self.assertIsNone(local_commit_metadata(linked, [self.before] * 17))
        subfolder = linked / "nested"
        subfolder.mkdir()
        self.assertIsNone(local_commit_metadata(subfolder, [self.before]))

    def test_observation_budget_fails_closed(self):
        rows = [self.observe("order-span", f"obs-{index}") for index in range(257)]
        self.assertEqual(self.correlate(*rows), [])
        self.connect.assert_not_called()

    def test_invalid_lookback_never_queries_database(self):
        for invalid in (-1, 86401, True, "1800", 1.5):
            with self.subTest(invalid=invalid):
                self.config["code_correlation"]["lookback_seconds"] = invalid
                self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
        self.connect.assert_not_called()

    def test_change_count_includes_lookback_but_excludes_predecessor(self):
        self.config["code_correlation"]["lookback_seconds"] = 1800
        self.cursor.fetchall.return_value.extend(
            (f"change-{offset}", self.start - timedelta(seconds=offset), self.after, "v2")
            for offset in range(1, 17)
        )
        with patch("incident_platform.code_correlation.subprocess.run") as git:
            git.return_value.stdout = os.fsencode(self.repo) + b"\n"
            self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
        git.assert_called_once()

    def test_file_budget_caps_distinct_file_pairs(self):
        self.binding["functions"] = [
            {"file": f"module_{offset}.py", "function": "place_order", "subjects": ["order-span"]}
            for offset in range(20)
        ]
        with patch("incident_platform.code_correlation._correlate_file", return_value=()) as compare:
            self.assertEqual(self.correlate(self.observe("order-span", "span")), [])
        self.assertEqual(compare.call_count, 16)

    def test_git_budget_caps_calls_and_child_timeout(self):
        with patch("incident_platform.code_correlation._MAX_GIT_CALLS", 1), patch(
            "incident_platform.code_correlation.time.monotonic", side_effect=[100, 129, 129],
        ), patch("incident_platform.code_correlation.subprocess.run") as run:
            git = _GitBudget(self.repo)
            git("rev-parse", "--show-toplevel")
            self.assertEqual(run.call_args.kwargs["timeout"], 1)
            self.assertIsNone(git("rev-parse", "--show-toplevel"))
            run.assert_called_once()

    def test_git_budget_trusts_only_fixed_linux_checkout(self):
        checkout = "/run/agent-rca/git/checkout"
        for platform, repo, config in (
            ("linux", checkout, ["-c", f"safe.directory={checkout}"]),
            ("linux", f"{checkout}-other", []),
            ("linux", f"{checkout}/nested", []),
            ("linux", str(self.repo), []),
            ("darwin", checkout, []),
            ("win32", checkout, []),
        ):
            with self.subTest(platform=platform, repo=repo), patch(
                "incident_platform.code_correlation.sys.platform", platform,
            ), patch("incident_platform.code_correlation.subprocess.run") as run, patch.dict(
                os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0="*", GIT_DIR="/other/.git",
            ):
                _GitBudget(repo)("rev-parse", "--show-toplevel")
                self.assertEqual(
                    run.call_args.args[0],
                    ["git", "-C", repo, *config, "rev-parse", "--show-toplevel"],
                )
                env = run.call_args.kwargs["env"]
                self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
                self.assertNotIn("GIT_CONFIG_COUNT", env)
                self.assertNotIn("GIT_CONFIG_KEY_0", env)
                self.assertNotIn("GIT_CONFIG_VALUE_0", env)
                self.assertNotIn("GIT_DIR", env)

    @unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires disposable PostgreSQL")
    def test_postgresql_lookback_uses_visible_predecessor_and_observation_version(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"correlation_{uuid.uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        def connect():
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

        self.connect = connect
        self.assertIn("014_deployment_changes.sql", apply_migrations(connect))
        repository = PostgreSQLDeploymentChangeRepository(connect)
        self.deployed = self.start - timedelta(minutes=30)

        def register(change_id, at, sha, version, namespace="demo"):
            repository.register(
                change_id=change_id, cluster_id="cluster", namespace=namespace,
                service="checkout", deployed_at=at.isoformat(), version=version, git_commit=sha,
            )

        register("previous", self.deployed - timedelta(minutes=10), self.before, "v1")
        register("wrong-scope", self.deployed - timedelta(minutes=1), self.after, "v2", "other")
        register("future-record", self.deployed - timedelta(seconds=1), self.after, "v2")
        register("current", self.deployed, self.after, "v2")
        register("next", self.start + timedelta(minutes=1), self.after, "v3")
        with connect() as connection:
            connection.execute(
                "UPDATE deployment_changes SET recorded_at = CASE "
                "WHEN change_id = 'future-record' THEN now() + interval '1 hour' "
                "ELSE now() - interval '1 hour' END"
            )

        observations = (
            self.observe("order-span", "outside-window", self.deployed, version="v2"),
            self.observe("order-span", "wrong-version", self.start, version="v1"),
            self.observe("order-span", "at-start", self.start, version="v2"),
            self.observe("order-span", "next-version", self.start + timedelta(minutes=1), version="v2"),
        )
        for lookback in (0, 1799):
            self.config["code_correlation"]["lookback_seconds"] = lookback
            self.assertEqual(self.correlate(*observations), [])

        self.config["code_correlation"]["lookback_seconds"] = 1800
        result, = self.correlate(*observations)
        self.assertEqual(result["previous_change_id"], "previous")
        self.assertEqual(result["before_sha"], self.before)
        self.assertEqual(result["after_sha"], self.after)
        self.assertEqual(result["evidence_ids"], ["at-start"])
