from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

from incident_platform.investigation_runtime import _investigate, investigation_memory_mode
from incident_platform.knowledge import OPERATIONAL_DOCUMENT_TYPES
from incident_platform.sli_reporting import SLIAwareRCAService


class GuidedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.scope = {"environment": "prod", "cluster_id": "east", "namespace": "shop"}
        self.config = {**self.scope, "services": {"checkout": {}, "payments": {}}}
        self.incident = {
            "incident_id": "inc-current",
            "status": "REPORTED",
            "alert": {
                "name": "Slow checkout",
                "annotations": {"summary": "Checkout requests are slow"},
                "labels": self.scope,
            },
            "window": {
                "incident_start": "2026-08-25T03:00:00Z",
                "incident_end": "2026-08-25T03:15:00Z",
            },
        }
        self.report = {
            "past_incidents": [{"summary": "historical text"}],
            "sli_assessment": {
                **self.scope,
                "entrypoint": {"service": "checkout", "operation": "POST /checkout"},
                "sli_kind": "latency",
                "impact": {"status": "DEGRADED", "reason_codes": ["BASELINE_EXCEEDED"]},
            },
        }
        self.history = Mock()
        self.history.get.return_value = None
        self.history.prior_keys.return_value = ["legacy"]
        self.history.prior_proposals.return_value = [{"note": "historical proposal"}]
        self.history.guided_keys.return_value = {
            "status": "matched", "keys": ["queue", "foreign", "queue", {}],
        }
        self.probe_factory = Mock(return_value={"queue": Mock(), "cpu": Mock()})
        self.investigator = Mock(return_value={})

    def investigate(self, mode):
        _investigate(
            self.incident, self.report, self.config, "http://prometheus:9090",
            Mock(), False, memory_mode=mode, history_factory=Mock(return_value=self.history),
            probe_factory=self.probe_factory, investigator=self.investigator,
            signal_hint_factory=Mock(return_value={}),
        )
        return self.history.save.call_args.kwargs["result"]

    def test_guided_uses_current_query_and_only_available_keys(self):
        self.investigator.return_value = {"memory_guidance": {
            "status": "engine_status", "used_keys": ["queue"], "countercheck_keys": ["cpu"],
            "missing_keys": [],
        }}
        result = self.investigate("guided")
        lookup = self.history.guided_keys.call_args.kwargs
        self.assertEqual(lookup, {
            **self.scope, "incident_id": "inc-current", "service": "checkout",
            "symptom": "latency", "before": datetime(2026, 8, 25, 3, tzinfo=timezone.utc),
            "query_text": "latency checkout Slow checkout Checkout requests are slow POST /checkout DEGRADED BASELINE_EXCEEDED",
            "available_keys": ["queue", "cpu"],
        })
        passed = self.investigator.call_args.kwargs
        self.assertEqual(passed["memory_keys"], ["queue"])
        self.assertEqual(passed["prior_keys"], ["queue"])
        self.assertEqual(passed["prior_proposals"], [])
        self.history.prior_keys.assert_not_called()
        self.history.prior_proposals.assert_not_called()
        self.assertEqual(result["memory_guidance"], {
            "status": "matched", "suggested_keys": ["queue"], "used_keys": ["queue"],
            "countercheck_keys": ["cpu"], "missing_keys": [],
        })

    def test_guided_continues_with_empty_memory_when_lookup_fails(self):
        self.history.guided_keys.side_effect = OSError("unavailable")
        with self.assertLogs("incident_platform.investigation_runtime", level="WARNING"):
            result = self.investigate("guided")
        self.assertEqual(self.investigator.call_args.kwargs["memory_keys"], [])
        self.assertEqual(self.investigator.call_args.kwargs["prior_keys"], [])
        self.assertEqual(result["memory_guidance"]["status"], "unavailable")

    def test_shadow_preserves_legacy_investigator_inputs(self):
        result = self.investigate("shadow")
        passed = self.investigator.call_args.kwargs
        self.assertEqual(passed["prior_keys"], ["legacy"])
        self.assertEqual(passed["prior_proposals"], [{"note": "historical proposal"}])
        self.assertNotIn("memory_keys", passed)
        self.assertEqual(result["memory_guidance"], {
            "status": "shadow", "suggested_keys": ["queue"], "used_keys": [],
            "countercheck_keys": [], "missing_keys": [],
        })

    def test_guided_never_uses_unreviewed_or_out_of_scope_suggestions(self):
        for lookup, expected in (
            ({"status": "review", "keys": ["queue"]}, "review"),
            ({"status": "no_match", "keys": []}, "no_match"),
            ({"status": "matched", "keys": ["foreign"]}, "no_match"),
        ):
            with self.subTest(lookup=lookup):
                self.history.guided_keys.return_value = lookup
                result = self.investigate("guided")
                self.assertEqual(self.investigator.call_args.kwargs["memory_keys"], [])
                self.assertEqual(result["memory_guidance"]["status"], expected)

    def test_off_skips_guided_lookup(self):
        self.assertEqual(investigation_memory_mode({}), "off")
        result = self.investigate("off")
        self.history.guided_keys.assert_not_called()
        self.assertNotIn("memory_guidance", result)

    def test_cross_service_keeps_each_targets_guidance_separate(self):
        from incident_platform.fault_localization import association_localization

        assessment = self.report["sli_assessment"]
        assessment.update(outcome="ASSOCIATED_HOP", leading_services=["payments"], hops=[{
            "service": "payments", "operation": "POST /charge", "status": "ASSOCIATED",
            "correlation": 0.9, "path": [assessment["entrypoint"]], "evidence_ids": ["ev-1"],
            "signal": {"kind": "latency", "status": "DEGRADED", "reason_codes": ["CHARGE_DELAY"]},
        }])
        self.report["fault_localization"] = association_localization(
            assessment, {"state_paths": [], "source_entity": {}}
        )
        self.config.update(prefer_ranked_service=True, multi_service={"enabled": True})
        self.history.guided_keys.side_effect = lambda *, service, **scope: {
            "status": "matched", "keys": ["cpu" if service == "payments" else "queue"],
        }
        result = self.investigate("guided")
        rows = {row["service"]: row for row in result["cross_service"]["services"]}
        self.assertEqual(rows["payments"]["memory_guidance"]["suggested_keys"], ["cpu"])
        self.assertEqual(rows["checkout"]["memory_guidance"]["suggested_keys"], ["queue"])
        queries = {
            call.kwargs["service"]: call.kwargs["query_text"]
            for call in self.history.guided_keys.call_args_list
        }
        self.assertIn("CHARGE_DELAY", queries["payments"])
        self.assertNotIn("Checkout requests are slow", queries["payments"])
        self.assertNotIn("CHARGE_DELAY", queries["checkout"])

    def test_report_retrieval_keeps_operational_documents_without_past_incidents(self):
        retriever = Mock(searches_past_incidents=True)
        service = SLIAwareRCAService(Mock(), retriever, Mock(), include_past_incidents=False)
        context = {"context_id": "ctx-current"}
        service._retrieve(context, (), datetime.now(timezone.utc), incident=self.incident)
        query = retriever.retrieve.call_args.kwargs
        self.assertEqual(query["allowed_document_types"], OPERATIONAL_DOCUMENT_TYPES)
        self.assertIsNone(query["past_incident_scope"])
        self.assertIn("checkout", query["query_terms"])
        self.assertEqual(service._past_incidents(self.incident, context, ()), ())
        retriever.retrieve.assert_called_once()
