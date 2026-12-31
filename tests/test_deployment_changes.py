from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from incident_platform.deployment_changes import PostgreSQLDeploymentChangeRepository
from incident_platform.errors import ContractViolation
from incident_platform.incidents import AlertmanagerNormalizer
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations


class DeploymentChangeValidationTests(unittest.TestCase):
    def test_config_values_rejected_before_connecting(self):
        repository = PostgreSQLDeploymentChangeRepository(
            lambda: self.fail("invalid input opened a database connection")
        )
        for keys in (["TOKEN=example"], {"TOKEN": "example"}, "TOKEN"):
            with self.subTest(keys=keys), self.assertRaisesRegex(ContractViolation, "key names"):
                repository.register(
                    change_id="run-1", cluster_id="test", namespace="shop", service="checkout",
                    deployed_at="2026-01-01T12:00:00Z", version="v1", git_commit="a" * 40,
                    changed_config_keys=keys,
                )


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires disposable PostgreSQL")
class PostgreSQLDeploymentChangeTests(unittest.TestCase):
    def test_stored_incident_timeline(self):
        import psycopg
        from psycopg import sql

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"deployment_changes_{uuid.uuid4().hex}"
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        def connect():
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

        self.assertIn("014_deployment_changes.sql", apply_migrations(connect))
        self.assertEqual(apply_migrations(connect), [])
        incident_repository = PostgreSQLIncidentRepository(connect)
        repository = PostgreSQLDeploymentChangeRepository(connect)
        onset = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)

        def at(minutes):
            return (onset + timedelta(minutes=minutes)).isoformat()

        def store_incident(cluster):
            labels = {"alertname": "CheckoutErrors", "namespace": "shop",
                      "service": "checkout", "severity": "warning"}
            if cluster:
                labels["cluster_id"] = cluster
            alert = {"status": "resolved", "labels": labels, "startsAt": at(0),
                     "endsAt": at(10), "fingerprint": uuid.uuid4().hex}
            incident = AlertmanagerNormalizer().normalize(
                {"alerts": [alert]}, received_at=onset + timedelta(minutes=10)
            )[0].incident
            incident_repository.create_or_get_by_deduplication_key(incident)
            return incident["incident_id"]

        def register(change_id, minutes, **overrides):
            fields = dict(
                change_id=change_id, deployed_at=at(minutes), cluster_id="production",
                namespace="shop", service="checkout", version="v1", git_commit="a" * 40,
                changed_config_keys=["TIMEOUT", "CACHE_SIZE", "TIMEOUT"],
            )
            return repository.register(**dict(fields, **overrides))

        incident_id = store_incident("production")
        deploy = register("deploy", -5)
        self.assertEqual(deploy["changed_config_keys"], ["CACHE_SIZE", "TIMEOUT"])
        self.assertEqual(deploy, register("deploy", -5, changed_config_keys=["CACHE_SIZE", "TIMEOUT"]))
        with self.assertRaisesRegex(ContractViolation, "different deployment metadata"):
            register("deploy", -5, version="v2")
        register("rollback", 5, rollback_of="deploy")
        register("dependency", -7, service="payments")
        register("outside-baseline", -31)
        register("after-resolution", 11)
        register("future", 120)
        register("other-cluster", -3, cluster_id="staging")
        register("other-namespace", -3, namespace="other")
        register("unrelated", -4, service="search")
        with self.assertRaisesRegex(ContractViolation, "earlier change"):
            register("wrong-target", 5, rollback_of="other-cluster")
        with self.assertRaisesRegex(ContractViolation, "earlier change"):
            register("backwards", -6, rollback_of="deploy")

        result = repository.correlate(incident_id, related_services=["payments"])
        self.assertEqual(result["assessment"], "temporal-correlation-only")
        timeline = result["changes"]
        self.assertEqual([row["change_id"] for row in timeline], ["dependency", "deploy", "rollback"])
        self.assertEqual([row["onset_offset_seconds"] for row in timeline], [-420, -300, 300])
        self.assertEqual(timeline[-1]["rollback_of"], "deploy")

        cli_environment = dict(os.environ, POSTGRES_DSN=dsn, PGOPTIONS=f"-c search_path={schema}")
        cli = [sys.executable, "tools/manage_deployment_changes.py"]
        registration = subprocess.run(
            [*cli, "register", "--change-id", "cli-run", "--cluster-id", "production",
             "--namespace", "shop", "--service", "checkout", "--deployed-at", at(1),
             "--version", "v1", "--git-commit", "a" * 40, "--config-key", "TIMEOUT"],
            env=cli_environment, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(registration.stdout)["changed_config_keys"], ["TIMEOUT"])
        correlation = subprocess.run(
            [*cli, "correlate", incident_id, "--related-service", "payments"],
            env=cli_environment, capture_output=True, text=True, check=True,
        )
        self.assertEqual(
            [row["change_id"] for row in json.loads(correlation.stdout)["changes"]],
            ["dependency", "deploy", "cli-run", "rollback"],
        )

        with connect() as connection:
            connection.execute(
                "UPDATE deployment_changes SET recorded_at = %s WHERE change_id = %s",
                (at(-4), "deploy"),
            )
        historical = repository.correlate(incident_id, as_of=at(6))
        self.assertEqual([row["change_id"] for row in historical["changes"]], ["deploy"])
        with self.assertRaisesRegex(ContractViolation, "incident not found"):
            repository.correlate("unknown")
        with self.assertRaisesRegex(ContractViolation, "incident alert cluster_id"):
            repository.correlate(store_incident(None))
