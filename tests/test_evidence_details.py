"""Evidence detail admission, capture and persistence boundaries."""

from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from incident_platform.evidence_details import EvidenceDetails, safe_details
from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_runtime import _investigate, investigation_from_environment
from tests import test_investigation_runtime


OBSERVATION = {
    "evidence_id": "ev-checkout", "service": "checkout", "subject": "redis",
    "source": "prometheus", "signal": "latency_ms", "at": "2026-08-25T03:01:00Z",
    "value": 10, "baseline": 2,
}
REF = "evref-" + "a" * 32


class EvidenceDetailTests(unittest.TestCase):
    def test_projects_only_bounded_typed_values(self):
        result = {
            "observations": [OBSERVATION],
            "evidence_details": {"ev-checkout": {
                "raw_ref": REF,
                "attributes": {
                    "alias": "redis", "signal": "latency_ms", "aggregation": "max",
                    "sample_count": 0, "baseline_count": True, "truncated": False,
                    "operation": "GET /checkout?key=secret", "exception_type": "SecretToken",
                    "duration_ms": -1, "reason": "some-secret", "value": float("inf"),
                    "unknown": "secret", "trace_id": "a" * 32,
                },
                "samples": [
                    {"value": index, "at": "2026-08-25T03:01:00Z", "alias": "secret"}
                    for index in range(5)
                ],
            }},
        }
        self.assertEqual(safe_details(result, "checkout"), {"ev-checkout": {
            "raw_ref": REF,
            "attributes": {
                "alias": "redis", "signal": "latency_ms", "aggregation": "max",
                "sample_count": 0, "truncated": False, "trace_id": "a" * 32,
            },
            "samples": [
                {"value": index, "at": "2026-08-25T03:01:00Z"} for index in range(3)
            ],
        }})
        self.assertEqual(safe_details(result, "payments"), {})

    def test_rejects_orphans_ambiguous_rows_and_invalid_refs(self):
        for rows, ref in (
            ([], REF),
            ([OBSERVATION, OBSERVATION], REF),
            ([OBSERVATION, {**OBSERVATION, "service": "payments"}], REF),
            ([OBSERVATION, {"evidence_id": "ev-checkout"}], REF),
            ([OBSERVATION], REF.upper()),
            ([OBSERVATION], "https://collector/raw"),
        ):
            with self.subTest(rows=rows, ref=ref):
                result = {
                    "observations": rows,
                    "evidence_details": {"ev-checkout": {"raw_ref": ref, "attributes": {"value": 1}}},
                }
                self.assertEqual(safe_details(result, "checkout"), {})

    def test_capture_matches_final_observation_and_uses_random_refs(self):
        result = {"observations": [OBSERVATION]}
        collector = EvidenceDetails("checkout")
        for mismatch in (
            {"service": "payments"}, {"subject": "other"}, {"source": "loki"},
            {"evidence_id": "other"}, {"signal": "error_rate"}, {"value": 11},
        ):
            with self.subTest(mismatch=mismatch):
                invalid = EvidenceDetails("checkout")
                invalid.capture({**OBSERVATION, **mismatch}, {"value": 10}, [])
                self.assertIs(invalid.attach(result), result)
        collector.capture(OBSERVATION, {"value": 10}, [{"value": 10}])
        first, second = (collector.attach(result)["evidence_details"]["ev-checkout"] for _ in range(2))
        self.assertRegex(first["raw_ref"], r"^evref-[0-9a-f]{32}$")
        self.assertNotEqual(first["raw_ref"], second["raw_ref"])
        collector.capture(OBSERVATION, {"value": 20}, [])
        self.assertIs(collector.attach(result), result)

    def test_history_revalidates_write_and_read(self):
        result = {
            "observations": [OBSERVATION],
            "evidence_details": {"ev-checkout": {
                "raw_ref": REF, "attributes": {"sample_count": 1, "body": "secret"}, "samples": [],
            }},
        }
        cursor = Mock()
        cursor.fetchone.return_value = (json.dumps(result), "checkout")

        @contextmanager
        def connection(_):
            yield Mock(cursor=lambda: cursor_session())

        @contextmanager
        def cursor_session():
            yield cursor

        expected = {**result, "evidence_details": safe_details(result, "checkout")}
        history = InvestigationHistory(Mock())
        with patch("incident_platform.investigation_history._connection", connection):
            history.save(
                incident_id="incident", environment="prod", cluster_id="east",
                namespace="shop", service="checkout", symptom="latency", result=result,
            )
            self.assertEqual(json.loads(cursor.execute.call_args.args[1][-1]), expected)
            self.assertEqual(history.get("incident"), expected)


class EvidenceDetailRuntimeTests(unittest.TestCase):
    def test_environment_requires_exact_opt_in_value(self):
        fixture = test_investigation_runtime.InvestigationRuntimeTests()
        fixture.setUp()
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps(fixture.config), encoding="utf-8")
            environment = {
                "ACTIVE_INVESTIGATION_CONFIG": str(config), "PROMETHEUS_URL": "http://prometheus",
            }
            with patch("incident_platform.investigation_runtime._investigate") as run:
                for switch in ("", "0", "true", "1"):
                    follow_up = investigation_from_environment(
                        {**environment, "RCA_EVIDENCE_DETAILS": switch}, Mock(),
                    )
                    follow_up(fixture.incident, fixture.report)
                    self.assertIs(run.call_args.kwargs["evidence_details"], switch == "1")

    def test_capture_is_opt_in_and_does_not_reach_investigator(self):
        for enabled, custom_factory in ((False, False), (True, False), (True, True)):
            with self.subTest(enabled=enabled, custom_factory=custom_factory):
                self.check_runtime(enabled, custom_factory)

    def check_runtime(self, enabled, custom_factory):
        fixture = test_investigation_runtime.InvestigationRuntimeTests()
        fixture.setUp()
        fixture.config["deep_probes"] = {"enabled": True}
        deep_observation = {**OBSERVATION, "source": "loki", "evidence_id": "ev-loki"}

        def factory(key, row):
            def build(config, **kwargs):
                def probe():
                    if "detail_sink" in kwargs:
                        kwargs["detail_sink"](row, {"alias": "redis"}, [{"value": 10}])
                    return [row]

                return {key: probe}

            return Mock(side_effect=build)

        default, deep = factory("default", OBSERVATION), factory("deep", deep_observation)

        def investigate(**kwargs):
            self.assertNotIn("detail_sink", kwargs)
            return {
                "observations": [row for probe in kwargs["probes"].values() for row in probe()],
                "evidence_details": {"ev-checkout": {"raw_ref": REF, "attributes": {"value": 5}}},
            }

        with (
            patch("incident_platform.investigation_probes.build_probes", default),
            patch("incident_platform.deep_probes.build_deep_probes", deep),
        ):
            _investigate(
                fixture.incident, fixture.report, fixture.config, "http://prometheus:9090",
                Mock(), False, history_factory=Mock(return_value=fixture.history),
                investigator=investigate, signal_hint_factory=fixture.signal_hints,
                probe_factory=default if custom_factory else None, evidence_details=enabled,
            )
        self.assertEqual("detail_sink" in default.call_args.kwargs, enabled and not custom_factory)
        self.assertEqual("detail_sink" in deep.call_args.kwargs, enabled)
        saved = fixture.history.save.call_args.kwargs["result"]
        self.assertEqual(saved["observations"], [OBSERVATION, deep_observation])
        self.assertEqual("evidence_details" in saved, enabled)
        self.assertEqual(
            set(saved.get("evidence_details", {})),
            ({"ev-loki"} if custom_factory else {"ev-loki", "ev-checkout"}) if enabled else set(),
        )
        if enabled and not custom_factory:
            self.assertNotEqual(saved["evidence_details"]["ev-checkout"]["raw_ref"], REF)
