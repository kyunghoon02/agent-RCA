"""Persist active investigations and retrieve probe hints from reviewed incidents."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import datetime

from . import relevance
from .active_investigation import _direction_hints
from .incident_replay import EXPERIMENT_LABELS
from .postgresql import ConnectionFactory, _connection, _decode_document, _json


_MAX_PRIOR_CASES = 10
_MAX_PRIOR_KEYS = 16
_MAX_PRIOR_PROPOSALS = 3
_ELIGIBLE_FINDING_LEVELS = ("confirmed", "highly_likely", "likely", "suspected")
_BROAD_REFRESH_SIGNALS = {
    "errors", "error_rate", "failure_rate", "duration_ms", "latency_ms",
    "request_rate", "timeout_rate",
}
_RELEVANCE_CONFLICTS = {
    "conflicting_service", "conflicting_http_status", "conflicting_failure_pattern",
    "conflicting_endpoint",
}
_EXCLUDE_EXPERIMENT_ORIGINS = """
    AND NOT EXISTS (
        SELECT 1 FROM incidents AS origin
        WHERE origin.incident_id = history.incident_id
          AND (
              origin.document #>> '{alert,labels,replay_cohort}' = 'experiment'
              OR EXISTS (
                  SELECT 1 FROM unnest(%s::text[]) AS marker(key)
                  WHERE (origin.document #> '{alert,labels}') -> marker.key
                        NOT IN ('null', 'false', '0', '""', '[]', '{}')
              )
          )
    )
"""
_VERIFIED_RECOVERY = """
    EXISTS (
        SELECT 1
        FROM recovery_actions AS action
        JOIN recovery_verifications AS verification USING (action_id)
        CROSS JOIN LATERAL (
            SELECT verdict, document
            FROM recovery_checks
            WHERE action_id = action.action_id
              AND checked_at = verification.completed_at
            ORDER BY check_id DESC
            LIMIT 1
        ) AS recovery
        WHERE action.incident_id = history.incident_id
          AND action.retracted_at IS NULL AND action.recorded_at < %s
          AND verification.state = 'COMPLETED' AND verification.completed_at < %s
          AND recovery.verdict = 'RECOVERED'
          AND recovery.document #>> '{entrypoint,cluster_id}' = history.cluster_id
          AND recovery.document #>> '{entrypoint,namespace}' = history.namespace
          AND recovery.document #>> '{entrypoint,service}' = history.service
    )
"""


def _reviewed_proposals(result: dict, title: str, confirmed_cause: str | None) -> Iterator[dict]:
    findings = result.get("findings")
    proposals = result.get("proposals")
    if not isinstance(findings, list) or not isinstance(proposals, list):
        return
    accepted_titles = [
        finding.get("title") for finding in findings
        if isinstance(finding, dict) and finding.get("family") == "open"
        and finding.get("level") in _ELIGIBLE_FINDING_LEVELS
    ]
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        name, subject, checks = (proposal.get(field) for field in ("title", "subject", "checks"))
        if not isinstance(name, str) or not name.strip() or name not in (title, confirmed_cause):
            continue
        if name not in accepted_titles or not isinstance(subject, str) or not subject.strip():
            continue
        if isinstance(checks, list) and checks and all(_valid_proposal_check(check) for check in checks):
            yield {
                "title": name,
                "subject": subject,
                "checks": [{field: check[field] for field in ("key", "expect", "role")}
                           for check in checks],
            }


def _valid_proposal_check(check: object) -> bool:
    if not isinstance(check, dict) or not isinstance(check.get("key"), str):
        return False
    subject, _, signal = check["key"].partition(":")
    return (
        bool(subject.strip() and signal.strip())
        and check.get("expect") in ("rise", "fall", "stable")
        and check.get("role") in ("support", "refute")
    )


def _items(result: dict, field: str) -> list:
    value = result.get(field)
    return value if isinstance(value, list) else []


def _evidence_roles(result: dict, service: str) -> dict[str, list[str]]:
    """Map successful catalog probes to evidence explicitly cited by a finding."""
    observations: dict[str, set[tuple]] = {}
    for row in _items(result, "observations"):
        if not isinstance(row, dict):
            continue
        evidence_id, subject, signal, source_service = (
            row.get(field) for field in ("evidence_id", "subject", "signal", "service")
        )
        if all(isinstance(value, str) and value.strip()
               for value in (evidence_id, subject, signal, source_service)):
            observations.setdefault(evidence_id, set()).add((source_service, subject, signal))

    roles: dict[str, list[str]] = {}
    for field, role in (("support_ids", "support"), ("counter_ids", "counterevidence")):
        for finding in _items(result, "findings"):
            if not isinstance(finding, dict) or finding.get("service", service) != service:
                continue
            level = finding.get("level")
            if level not in _ELIGIBLE_FINDING_LEVELS and not (
                level == "rejected" and role == "counterevidence"
            ):
                continue
            for evidence_id in _items(finding, field):
                if not isinstance(evidence_id, str):
                    continue
                candidates = observations.get(evidence_id, ())
                if len(candidates) != 1:
                    continue
                source_service, subject, signal = next(iter(candidates))
                if source_service == service and ":" not in subject:
                    key_roles = roles.setdefault(f"{subject}:{signal}", [])
                    if role not in key_roles:
                        key_roles.append(role)

    successful = _items(result, "probe_keys")
    return {key: roles[key] for key in successful if isinstance(key, str) and key in roles}


def _guided_learning(result: dict, service: str) -> dict:
    roles = _evidence_roles(result, service)
    levels = Counter(
        finding.get("level")
        for finding in _items(result, "findings")
        if isinstance(finding, dict) and finding.get("level") in (
            *_ELIGIBLE_FINDING_LEVELS, "unknown", "unresolved", "rejected"
        )
    )
    successful = {key for key in _items(result, "probe_keys") if isinstance(key, str)}
    audit = {
        "key_roles": dict(list(roles.items())[:_MAX_PRIOR_KEYS]),
        "useful_probes": len(roles),
        "successful_probes": len(successful),
        "unresolved_findings": levels["unknown"] + levels["unresolved"],
        "rejected_findings": levels["rejected"],
    }
    rounds = result.get("rounds")
    if type(rounds) is int and rounds >= len(successful):
        audit["attempted_probes"] = rounds
    return audit


def _observation_directions(
    rows: Iterable[object], service: str, catalog: set[str],
) -> dict[str, str]:
    """Project observations onto the current catalog and discard ambiguous directions."""
    scoped = []
    for row in rows:
        if not isinstance(row, dict) or row.get("service") != service:
            continue
        subject, signal = row.get("subject"), row.get("signal")
        if not isinstance(subject, str) or not isinstance(signal, str) or ":" in subject:
            continue
        if f"{subject}:{signal}" in catalog and "value" in row and "baseline" in row:
            scoped.append(row)
    return _direction_hints(scoped)


def _refresh_anchors(directions: dict[str, str]) -> set[str]:
    return {
        key for key, direction in directions.items()
        if direction in ("rise", "fall") and key.partition(":")[2] not in _BROAD_REFRESH_SIGNALS
    }


def _refresh_matches(
    result: dict, service: str, catalog: set[str], current_directions: dict[str, str],
) -> Iterator[tuple[str, int]]:
    historical = _observation_directions(_items(result, "observations"), service, catalog)
    anchors = {
        key for key in _refresh_anchors(current_directions)
        if historical.get(key) == current_directions[key]
    }
    if not anchors:
        return
    for finding in _items(result, "findings"):
        roles = _evidence_roles({**result, "findings": [finding]}, service)
        overlap = anchors.intersection(roles)
        if overlap:
            for key in roles.keys() - current_directions.keys():
                if key in catalog:
                    yield key, len(overlap)


def _validated_details(result, service):
    if "evidence_details" not in result:
        return result
    from .evidence_details import safe_details

    result = result.copy()
    details = safe_details(result, service)
    if details:
        result["evidence_details"] = details
    else:
        del result["evidence_details"]
    return result


class InvestigationHistory:
    def __init__(self, connect: ConnectionFactory) -> None:
        self._connect = connect

    def save(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, result: dict,
    ) -> None:
        """Keep the first recorded investigation, including on concurrent retries."""
        result = _validated_details(result, service)
        guidance = result.get("memory_guidance")
        if isinstance(guidance, dict) and guidance.get("status") in (
            "matched", "no_match", "review", "unavailable"
        ):
            result = {**result, "guided_learning": _guided_learning(result, service)}
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO active_investigations (
                    incident_id, environment, cluster_id, namespace, service, symptom, result
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (incident_id) DO NOTHING
                """,
                (incident_id, environment, cluster_id, namespace, service, symptom, _json(result)),
            )

    def get(self, incident_id: str) -> dict | None:
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT result, service FROM active_investigations WHERE incident_id = %s",
                (incident_id,),
            )
            row = cursor.fetchone()
        return _validated_details(_decode_document(row[0]), row[1]) if row else None

    def prior_keys(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, before: datetime,
    ) -> list[str]:
        """Return distinct successful probe keys in reviewed case and probe order."""
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                f"""
                WITH prior_cases AS (
                    SELECT history.incident_id, history.recorded_at, history.result,
                           COALESCE(memory.document ->> 'outcome' = 'resolved', FALSE) AS resolved
                    FROM active_investigations AS history
                    JOIN incident_memories AS memory USING (incident_id)
                    JOIN incident_memory_revisions AS revision
                      ON revision.incident_id = memory.incident_id
                     AND revision.revision = memory.revision
                    WHERE history.environment = %s AND history.cluster_id = %s
                      AND history.namespace = %s AND history.service = %s
                      AND history.symptom = %s AND history.incident_id <> %s
                      AND history.recorded_at < %s
                      AND memory.review_status = 'approved'
                      AND memory.cluster_id = history.cluster_id
                      AND memory.namespace = history.namespace
                      AND memory.service = history.service
                      AND memory.occurred_at < %s AND memory.reviewed_at < %s
                      AND revision.changed_at < %s
                      {_EXCLUDE_EXPERIMENT_ORIGINS}
                      AND jsonb_typeof(history.result -> 'probe_keys') = 'array'
                      AND history.result -> 'probe_keys' <> '[]'::jsonb
                    ORDER BY resolved DESC, history.recorded_at DESC, history.incident_id
                    LIMIT %s
                ),
                probes AS (
                    SELECT probe.value #>> '{{}}' AS key,
                           row_number() OVER (
                               ORDER BY cases.resolved DESC, cases.recorded_at DESC,
                                        cases.incident_id, probe.position
                           ) AS position
                    FROM prior_cases AS cases
                    CROSS JOIN LATERAL jsonb_array_elements(cases.result -> 'probe_keys')
                        WITH ORDINALITY AS probe(value, position)
                    WHERE jsonb_typeof(probe.value) = 'string'
                      AND (probe.value #>> '{{}}') ~ '^[^:]+:.+$'
                )
                SELECT key FROM probes
                GROUP BY key
                ORDER BY min(position)
                LIMIT %s
                """,
                (
                    environment, cluster_id, namespace, service, symptom, incident_id,
                    before, before, before, before, list(EXPERIMENT_LABELS),
                    _MAX_PRIOR_CASES, _MAX_PRIOR_KEYS,
                ),
            )
            return [row[0] for row in cursor.fetchall()]

    def prior_proposals(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, before: datetime,
    ) -> list[dict]:
        """Return operator-reviewed open hypotheses with a verified recovery."""
        proposals = []
        seen = set()
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT history.result, memory.title, memory.document ->> 'confirmed_cause'
                FROM active_investigations AS history
                JOIN incident_memories AS memory USING (incident_id)
                JOIN incident_memory_revisions AS revision
                  ON revision.incident_id = memory.incident_id
                 AND revision.revision = memory.revision
                WHERE history.environment = %s AND history.cluster_id = %s
                  AND history.namespace = %s AND history.service = %s
                  AND history.symptom = %s AND history.incident_id <> %s
                  AND history.recorded_at < %s
                  AND memory.review_status = 'approved'
                  AND memory.document ->> 'outcome' = 'resolved'
                  AND memory.cluster_id = history.cluster_id
                  AND memory.namespace = history.namespace
                  AND memory.service = history.service
                  AND memory.occurred_at < %s AND memory.reviewed_at < %s
                  AND revision.changed_at < %s
                  {_EXCLUDE_EXPERIMENT_ORIGINS}
                  AND jsonb_typeof(history.result -> 'proposals') = 'array'
                  AND history.result -> 'proposals' <> '[]'::jsonb
                  AND {_VERIFIED_RECOVERY}
                ORDER BY history.recorded_at DESC, history.incident_id
                """,
                (environment, cluster_id, namespace, service, symptom, incident_id,
                 before, before, before, before, list(EXPERIMENT_LABELS), before, before),
            )
            for result, title, confirmed_cause in cursor:
                for proposal in _reviewed_proposals(_decode_document(result), title, confirmed_cause):
                    identity = (proposal["title"], proposal["subject"])
                    if identity not in seen:
                        seen.add(identity)
                        proposals.append(proposal)
                        if len(proposals) == _MAX_PRIOR_PROPOSALS:
                            return proposals
        return proposals

    def guided_keys(
        self, *, incident_id: str, environment: str, cluster_id: str,
        namespace: str, service: str, symptom: str, before: datetime,
        query_text: str, available_keys: Iterable[str],
        observation_directions: dict[str, str] | None = None,
    ) -> dict:
        """Return only available evidence probes from symptom-relevant, verified cases."""
        empty = {"status": "no_match", "keys": []}
        if not isinstance(query_text, str) or not query_text.strip():
            return empty
        available = set(available_keys)
        if not available:
            return empty
        with _connection(self._connect) as connection, connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT history.result, memory.document -> 'symptoms'
                FROM active_investigations AS history
                JOIN incident_memories AS memory USING (incident_id)
                JOIN incident_memory_revisions AS revision
                  ON revision.incident_id = memory.incident_id
                 AND revision.revision = memory.revision
                WHERE history.environment = %s AND history.cluster_id = %s
                  AND history.namespace = %s AND history.service = %s
                  AND history.symptom = %s AND history.incident_id <> %s
                  AND history.recorded_at < %s
                  AND memory.review_status = 'approved'
                  AND memory.document ->> 'outcome' = 'resolved'
                  AND memory.cluster_id = history.cluster_id
                  AND memory.namespace = history.namespace
                  AND memory.service = history.service
                  AND memory.occurred_at < %s AND memory.reviewed_at < %s
                  AND revision.changed_at < %s
                  AND revision.action <> 'RETRACTED'
                  AND revision.document = memory.document
                  {_EXCLUDE_EXPERIMENT_ORIGINS}
                  AND {_VERIFIED_RECOVERY}
                ORDER BY history.recorded_at DESC, history.incident_id
                LIMIT %s
                """,
                (environment, cluster_id, namespace, service, symptom, incident_id,
                 before, before, before, before, list(EXPERIMENT_LABELS), before, before,
                 _MAX_PRIOR_CASES),
            )
            rows = cursor.fetchall()
        keys: dict[str, None] = {}
        matches: dict[str, tuple[int, float]] = {}
        needs_review = False
        for result, symptoms in rows:
            if not isinstance(symptoms, list) or not symptoms or not all(
                isinstance(item, str) and item.strip() for item in symptoms
            ):
                continue
            assessment = relevance.assess(
                query_text, "\n".join(symptoms), service=service, verified=True
            )
            if observation_directions is not None:
                if _RELEVANCE_CONFLICTS.isdisjoint(assessment.reasons):
                    for key, overlap in _refresh_matches(
                        _decode_document(result), service, available, observation_directions
                    ):
                        score = (overlap, assessment.score)
                        matches[key] = max(matches.get(key, score), score)
                continue
            decision = assessment.decision
            needs_review |= decision == "review"
            if decision != "accept":
                continue
            for key in _evidence_roles(_decode_document(result), service):
                if key in available:
                    keys[key] = None
                if len(keys) == _MAX_PRIOR_KEYS:
                    return {"status": "matched", "keys": list(keys)}
        if matches:
            ranked = sorted(matches, key=lambda key: (-matches[key][0], -matches[key][1], key))
            return {"status": "matched", "keys": ranked[:_MAX_PRIOR_KEYS]}
        if keys:
            return {"status": "matched", "keys": list(keys)}
        return {"status": "review", "keys": []} if needs_review else empty
