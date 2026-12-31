"""Exercise guided investigation across the runtime, engine, and PostgreSQL."""

import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from incident_platform.evidence import parse_time
from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_runtime import _investigate
from tests import test_investigation_history as fixtures
from tests.test_incident_memory import case


QUERY = "Checkout connection pool exhausted"
POOL = "pool:utilization"
WAIT = "pool:wait_ms"
QUEUE = "pool:queue_depth"
LOCK = "db:lock_conflict"
UNUSED = "pool:opaque"
BROAD = "api:error_rate"


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires a PostgreSQL test DB")
class GuidedEndToEndTests(unittest.TestCase):
    setUp = fixtures.InvestigationHistoryTests.setUp
    database_time = fixtures.InvestigationHistoryTests.database_time

    def run_episode(self, incident_id, start, *, mode="guided", contradictory=False, refresh=False):
        scope = {key: fixtures.SCOPE[key] for key in ("environment", "cluster_id", "namespace")}
        service = fixtures.SCOPE["service"]
        incident = {
            "incident_id": incident_id,
            "status": "REPORTED",
            "alert": {"name": "Checkout error rate rose" if refresh else QUERY, "labels": scope},
            "window": {
                "incident_start": start.isoformat(),
                "incident_end": (start + timedelta(minutes=1)).isoformat(),
            },
        }
        report = {
            "sli_assessment": {
                **scope,
                "entrypoint": {"service": service, "operation": "POST /checkout"},
                "sli_kind": fixtures.SCOPE["symptom"],
            },
        }
        config = {**scope, "services": {service: {}}}

        def observation(key, value, *, suffix=""):
            subject, signal = key.split(":")
            episode = "current" if contradictory else "prior"
            return {
                "evidence_id": f"{episode}:{key}{suffix}",
                "service": service,
                "subject": subject,
                "signal": signal,
                "source": signal,
                "at": start.isoformat(),
                "value": value,
                "baseline": 0,
            }

        rows = {
            POOL: [observation(POOL, 1)],
            WAIT: [observation(WAIT, 20)],
            QUEUE: [observation(QUEUE, 5)],
            LOCK: [observation(LOCK, 0)],
            UNUSED: [observation(UNUSED, 10)],
        }
        if contradictory:
            rows[POOL].append(observation(POOL, 0.2, suffix=":normal"))
        if refresh:
            rows = {BROAD: [observation(BROAD, 5)], POOL: rows[POOL], WAIT: rows[WAIT]}

        def build_probes(*args, **kwargs):
            return {key: self.probe_callback(batch) for key, batch in rows.items()}

        _investigate(
            incident, report, config, "http://unused", self.connect, False,
            memory_mode=mode, probe_factory=build_probes,
        )
        result = self.history.get(incident_id)
        self.assertIsNotNone(result)
        return result

    @staticmethod
    def probe_callback(rows):
        def collect():
            return rows

        return collect

    def approve_and_record_recovery(self, memory):
        from psycopg.types.json import Jsonb

        self.memory.record(memory)
        incident_id = memory["incident_id"]
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO incidents VALUES
                   (%s, %s, 'RESOLVED', now(), now(), now(), '{}')""",
                (incident_id, incident_id),
            )
            connection.execute(
                """INSERT INTO recovery_actions
                   (action_id, incident_id, performed_at, recorded_at, document)
                   VALUES (%s, %s, now(), now(), '{}')""",
                (incident_id, incident_id),
            )
            connection.execute(
                """INSERT INTO recovery_verifications
                   (action_id, state, available_at, completed_at)
                   VALUES (%s, 'COMPLETED', now(), now())""",
                (incident_id,),
            )
            connection.execute(
                """INSERT INTO recovery_checks (action_id, checked_at, verdict, document)
                   VALUES (%s, now(), 'RECOVERED', %s)""",
                (incident_id, Jsonb({"entrypoint": fixtures.SCOPE})),
            )

    def test_reviewed_recovery_guides_next_episode_without_inheriting_confidence(self):
        memory = case(symptoms=[QUERY], confirmed_cause=QUERY)
        prior_start = parse_time(memory["occurred_at"], "Prior incident start")
        prior = self.run_episode(memory["incident_id"], prior_start)
        self.assertEqual(prior["memory_guidance"]["status"], "no_match")
        exhaustion = next(finding for finding in prior["findings"]
                          if (finding["subject"], finding["family"]) == ("pool", "exhaustion"))
        self.assertEqual(exhaustion["level"], "confirmed")
        self.assertCountEqual(exhaustion["support_ids"],
                              [f"prior:{key}" for key in (POOL, WAIT, QUEUE)])
        self.assertIn(UNUSED, prior["probe_keys"])
        roles = prior["guided_learning"]["key_roles"]
        self.assertEqual(roles, {
            POOL: ["support"], WAIT: ["support"], QUEUE: ["support"], LOCK: ["counterevidence"],
        })

        self.approve_and_record_recovery(memory)
        current_start = self.database_time()
        current = self.run_episode("guided-current", current_start, contradictory=True)
        expected_keys = [key for key in prior["probe_keys"] if key in roles]
        guidance = current["memory_guidance"]
        self.assertEqual(guidance["status"], "matched")
        self.assertEqual(guidance["suggested_keys"], expected_keys)
        self.assertTrue(guidance["used_keys"])
        self.assertTrue(set(guidance["used_keys"]).issubset(expected_keys))

        exhaustion = next(finding for finding in current["findings"]
                          if (finding["subject"], finding["family"]) == ("pool", "exhaustion"))
        self.assertEqual(exhaustion["level"], "suspected")
        self.assertCountEqual(exhaustion["support_ids"],
                              [f"current:{key}" for key in (POOL, WAIT, QUEUE)])
        self.assertEqual(exhaustion["counter_ids"], [f"current:{POOL}:normal"])
        self.assertTrue(all(row["at"] == current_start.isoformat()
                            for row in current["observations"]))
        self.assertEqual(current["guided_learning"]["key_roles"][POOL],
                         ["support", "counterevidence"])

        shadow = self.run_episode("shadow-current", current_start, mode="shadow", contradictory=True)
        off = self.run_episode("off-current", current_start, mode="off", contradictory=True)
        self.assertNotIn("memory_guidance", off)
        self.assertNotIn("guided_learning", off)
        self.assertEqual(shadow.pop("memory_guidance"), {
            "status": "shadow", "suggested_keys": expected_keys, "used_keys": [],
            "countercheck_keys": [], "missing_keys": [],
        })
        for result in (shadow, off):
            for step in result["steps"]:
                step.pop("measured_probe_elapsed_seconds", None)
        self.assertEqual(shadow, off)

    def test_generic_rise_defers_refresh_until_a_specific_rise(self):
        memory = case(symptoms=[QUERY], confirmed_cause=QUERY)
        prior_start = parse_time(memory["occurred_at"], "Prior incident start")
        self.run_episode(memory["incident_id"], prior_start)
        self.approve_and_record_recovery(memory)

        with patch.object(InvestigationHistory, "guided_keys", autospec=True,
                          side_effect=InvestigationHistory.guided_keys) as lookup:
            current = self.run_episode("refresh-current", self.database_time(), refresh=True)

        self.assertEqual(lookup.call_count, 2)
        initial, refreshed = lookup.call_args_list
        self.assertNotIn("observation_directions", initial.kwargs)
        self.assertEqual(refreshed.kwargs["observation_directions"], {BROAD: "rise", WAIT: "rise"})
        self.assertEqual(current["probe_keys"], [BROAD, WAIT, POOL])
        self.assertEqual(current["evidence_refresh"], {
            "status": "matched", "suggested_keys": [POOL], "used_keys": [POOL],
        })
        self.assertEqual(current["memory_guidance"], {
            "status": "matched", "suggested_keys": [POOL], "used_keys": [POOL],
            "countercheck_keys": [], "missing_keys": [],
        })
