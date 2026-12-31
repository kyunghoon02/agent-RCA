"""Register CI deployment metadata and correlate it with stored incidents."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .errors import ContractViolation
from .evidence import parse_time
from .postgresql import ConnectionFactory, _connection, _decode_document

MAX_WINDOW = timedelta(hours=24)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,254}")
_CONFIG_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}")
_COLUMNS = "change_id, deployed_at, version, git_commit, changed_config_keys, rollback_of"


def _identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ContractViolation(f"{field} must be a valid identifier")
    return value


def _change_document(row: tuple) -> dict[str, Any]:
    change_id, deployed_at, version, commit, keys, rollback_of = row
    return {
        "change_id": change_id,
        "deployed_at": deployed_at.astimezone(timezone.utc).isoformat(),
        "version": version,
        "git_commit": commit,
        "changed_config_keys": keys,
        "rollback_of": rollback_of,
    }


class PostgreSQLDeploymentChangeRepository:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    def register(
        self, *, change_id: str, cluster_id: str, namespace: str, service: str,
        deployed_at: str, version: str, git_commit: str,
        changed_config_keys: Sequence[str] = (), rollback_of: str | None = None,
    ) -> dict[str, Any]:
        """Use the same scope and CI change ID on retries with identical metadata."""
        scope = (
            _identifier(cluster_id, "cluster_id"),
            _identifier(namespace, "namespace"),
            _identifier(service, "service"),
        )
        _identifier(change_id, "change_id")
        _identifier(version, "version")
        timestamp = parse_time(deployed_at, "deployed_at")
        if not isinstance(git_commit, str) or not re.fullmatch(
            r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", git_commit
        ):
            raise ContractViolation("git_commit must be a full Git commit SHA")
        if (
            not isinstance(changed_config_keys, Sequence)
            or isinstance(changed_config_keys, str)
            or any(not isinstance(key, str) or not _CONFIG_KEY.fullmatch(key)
                   for key in changed_config_keys)
        ):
            raise ContractViolation("changed_config_keys must contain only configuration key names")
        keys = sorted(set(changed_config_keys))
        metadata = (change_id, timestamp, version, git_commit.lower(), keys, rollback_of)
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            if rollback_of is not None:
                _identifier(rollback_of, "rollback_of")
                cursor.execute(
                    """
                    SELECT deployed_at FROM deployment_changes
                    WHERE (cluster_id, namespace, service, change_id) = (%s, %s, %s, %s)
                    """,
                    (*scope, rollback_of),
                )
                target = cursor.fetchone()
                if target is None or target[0] >= timestamp:
                    raise ContractViolation("rollback_of must name an earlier change in the same service and scope")
            cursor.execute(
                """
                INSERT INTO deployment_changes (
                    cluster_id, namespace, service, change_id, deployed_at,
                    version, git_commit, changed_config_keys, rollback_of
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (cluster_id, namespace, service, change_id) DO NOTHING
                """,
                (*scope, *metadata),
            )
            cursor.execute(
                f"""
                SELECT {_COLUMNS} FROM deployment_changes
                WHERE (cluster_id, namespace, service, change_id) = (%s, %s, %s, %s)
                """,
                (*scope, change_id),
            )
            if cursor.fetchone() != metadata:
                raise ContractViolation("change_id already exists with different deployment metadata")
        return dict(_change_document(metadata), cluster_id=cluster_id, namespace=namespace, service=service)

    def correlate(
        self, incident_id: str, *, related_services: Sequence[str] = (),
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Return timeline candidates using the stored alert scope and investigation window."""
        cutoff = datetime.now(timezone.utc)
        if as_of is not None:
            cutoff = min(cutoff, parse_time(as_of, "as_of"))
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT document FROM incidents WHERE incident_id = %s", (incident_id,))
            row = cursor.fetchone()
            if row is None:
                raise ContractViolation("incident not found")
            incident = _decode_document(row[0])
            source = incident["source_entity"]
            labels = incident["alert"]["labels"]
            cluster_id = _identifier(labels.get("cluster_id"), "incident alert cluster_id")
            namespace = _identifier(source["namespace"], "incident namespace")
            if isinstance(related_services, str):
                raise ContractViolation("related_services must be a sequence of service names")
            services = {_identifier(service, "related service") for service in related_services}
            source_service = source["name"] if source["kind"] == "Service" else labels.get("service")
            if source_service:
                services.add(_identifier(source_service, "incident service"))
            if not services:
                raise ContractViolation("incident requires at least one related service")

            window = incident["window"]
            onset = parse_time(window["incident_start"], "incident_start")
            start = max(parse_time(window["baseline_start"], "baseline_start"), onset - MAX_WINDOW)
            end = min(cutoff, onset + MAX_WINDOW)
            declared_end = window.get("recovery_end") or window.get("incident_end")
            if declared_end:
                end = min(end, parse_time(declared_end, "window end"))
            if cutoff < onset:
                raise ContractViolation("as_of must be at or after incident onset")
            cursor.execute(
                f"""
                SELECT service, {_COLUMNS} FROM deployment_changes
                WHERE cluster_id = %s AND namespace = %s AND service = ANY(%s)
                    AND deployed_at BETWEEN %s AND %s AND recorded_at <= %s
                ORDER BY deployed_at, service, change_id
                """,
                (cluster_id, namespace, sorted(services), start, end, cutoff),
            )
            changes = [
                dict(_change_document(change), service=service,
                     onset_offset_seconds=(change[1] - onset).total_seconds())
                for service, *change in cursor.fetchall()
            ]
        return {
            "incident_id": incident_id,
            "cluster_id": cluster_id,
            "namespace": namespace,
            "services": sorted(services),
            "onset_at": onset.isoformat(),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "as_of": cutoff.isoformat(),
            "assessment": "temporal-correlation-only",
            "changes": changes,
        }
