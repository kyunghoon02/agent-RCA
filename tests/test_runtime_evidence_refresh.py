"""Guided investigation refreshes from scoped observation directions."""

from datetime import datetime, timezone
import unittest
from unittest.mock import MagicMock, Mock

from incident_platform.investigation_history import InvestigationHistory
from tests import test_guided_runtime


ANCHOR = "pool:queue_depth"
FOLLOWUP = "pool:wait_ms"
GENERIC = "api:error_rate"
UNRELATED = "worker:cpu_throttle"


def observation(key, *, service="checkout", value=5):
    subject, signal = key.split(":")
    return {
        "evidence_id": key,
        "service": service,
        "subject": subject,
        "signal": signal,
        "value": value,
        "baseline": 1,
        "raw": "example credentials and raw log contents",
    }


class RuntimeEvidenceRefreshTests(unittest.TestCase):
    def test_refresh_is_guided_only_and_projects_observation_rows_once(self):
        for mode in ("guided", "shadow", "off"):
            with self.subTest(mode=mode):
                runtime = test_guided_runtime.GuidedRuntimeTests()
                runtime.setUp()
                runtime.probe_factory.return_value = {ANCHOR: Mock(), FOLLOWUP: Mock(), GENERIC: Mock()}
                runtime.history.guided_keys.side_effect = (
                    {"status": "no_match", "keys": []},
                    {"status": "matched", "keys": [FOLLOWUP, UNRELATED, ANCHOR]},
                )

                def investigate(**kwargs):
                    refresh = kwargs.get("evidence_refresh")
                    ready = kwargs.get("evidence_refresh_ready")
                    if mode != "guided":
                        self.assertIsNone(refresh)
                        self.assertIsNone(ready)
                        return {}
                    self.assertFalse(ready([observation(GENERIC)]))
                    self.assertEqual(refresh([observation(GENERIC)]), [])
                    self.assertTrue(ready([observation(GENERIC), observation(ANCHOR)]))
                    keys = refresh([
                        observation(GENERIC),
                        observation(ANCHOR),
                        observation(FOLLOWUP, service="foreign"),
                        observation(UNRELATED),
                    ])
                    self.assertEqual(keys, [FOLLOWUP])
                    self.assertEqual(refresh([observation(ANCHOR)]), [])
                    return {
                        "memory_guidance": {"suggested_keys": [ANCHOR], "used_keys": [ANCHOR]},
                        "evidence_refresh": {
                            "suggested_keys": [*keys, FOLLOWUP, ANCHOR, UNRELATED],
                            "used_keys": [FOLLOWUP, FOLLOWUP, UNRELATED, GENERIC],
                        },
                    }

                runtime.investigator.side_effect = investigate
                result = runtime.investigate(mode)
                calls = runtime.history.guided_keys.call_args_list
                self.assertEqual(len(calls), {"guided": 2, "shadow": 1, "off": 0}[mode])
                if mode == "guided":
                    self.assertEqual(calls[1].kwargs, {
                        **calls[0].kwargs, "observation_directions": {GENERIC: "rise", ANCHOR: "rise"},
                    })
                    self.assertEqual(result["memory_guidance"]["status"], "matched")
                    self.assertEqual(result["memory_guidance"]["suggested_keys"], [ANCHOR, FOLLOWUP])
                    self.assertEqual(result["memory_guidance"]["used_keys"], [ANCHOR, FOLLOWUP])

    def test_refresh_requires_matching_direction_and_cited_followup(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [({
            "observations": [observation(key) for key in (ANCHOR, FOLLOWUP, GENERIC, UNRELATED)],
            "findings": [
                {"level": "likely", "support_ids": [ANCHOR, FOLLOWUP, GENERIC]},
                {"level": "likely", "support_ids": [UNRELATED]},
            ],
            "probe_keys": [ANCHOR, FOLLOWUP, GENERIC, UNRELATED],
        }, ["checkout error rate rose"])]
        history = InvestigationHistory(Mock(return_value=connection))
        for directions, keys in (
            ({ANCHOR: "rise", GENERIC: "rise"}, [FOLLOWUP]),
            ({ANCHOR: "fall", GENERIC: "rise"}, []),
            ({GENERIC: "rise"}, []),
        ):
            with self.subTest(directions=directions):
                result = history.guided_keys(
                    incident_id="current", environment="prod", cluster_id="east",
                    namespace="shop", service="checkout", symptom="failure_rate",
                    before=datetime(2026, 8, 25, tzinfo=timezone.utc),
                    query_text="checkout error rate rose",
                    available_keys=[ANCHOR, FOLLOWUP, GENERIC, UNRELATED],
                    observation_directions=directions,
                )
                self.assertEqual(result, {
                    "status": "matched" if keys else "no_match", "keys": keys,
                })
