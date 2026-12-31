from dataclasses import replace
from datetime import timedelta
import unittest
from unittest.mock import Mock, patch

from incident_platform.investigation_calibration import ReviewedInvestigation
from incident_platform.investigation_runtime import _investigate


class DeepRuntimeTests(unittest.TestCase):
    def setUp(self):
        scope = dict(environment="prod", cluster_id="east", namespace="shop")
        self.config = {**scope, "services": {"checkout": {}, "payments": {}}}
        self.incident = {
            "incident_id": "inc-test", "status": "REPORTED", "alert": {"labels": scope},
            "window": {"incident_start": "2026-12-31T00:00:00Z",
                       "incident_end": "2026-12-31T00:05:00Z"},
        }
        entry = {"service": "checkout", "operation": "checkout"}
        api = {"service": "payments", "operation": "charge"}
        self.report = {
            "sli_assessment": {
                "cluster_id": "east", "namespace": "shop", "sli_kind": "latency",
                "entrypoint": entry, "hops": [{**api, "status": "ASSOCIATED"}],
            },
            "fault_localization": {
                "method": "sli-association", "status": "TOP_N_READY", "alerting_api": entry,
                "candidates": [{"rank": 1, "api": api}],
            },
        }
        self.connect = Mock()
        self.history = Mock()
        self.history.get.return_value = None
        self.history.prior_keys.return_value = []
        self.history.prior_proposals.return_value = []

    def probe(self, key, service, start):
        subject, signal = key.split(":")
        return Mock(return_value=[{
            "evidence_id": f"{service}:{key}", "service": service,
            "subject": subject, "signal": signal, "source": "operator-source",
            "at": start.isoformat(), "value": 10, "baseline": 2,
        }])

    def run_runtime(self, factory, planner=None):
        _investigate(
            self.incident, self.report, self.config, "http://prometheus:9090",
            self.connect, planner is not None, probe_factory=factory,
            history_factory=lambda _: self.history, planner_factory=lambda: planner,
        )
        return self.history.save.call_args.kwargs["result"]

    def test_deep_catalog_keeps_existing_probe_and_exposes_only_known_signal_hints(self):
        self.config["deep_probes"] = {"enabled": True}
        collision = "checkout:deep_path_error_count"
        good = "operator-route:deep_new_exception_count"
        broken = "checkout:deep_new_frame_count"
        replacement = Mock(side_effect=AssertionError("collision replaced existing probe"))
        failure = Mock(side_effect=OSError("provider"))
        planner = Mock(return_value={})

        def build(config, *, service, start, end):
            return {collision: replacement, good: self.probe(good, service, start), broken: failure}

        with patch("incident_platform.deep_probes.build_deep_probes", side_effect=build):
            result = self.run_runtime(
                lambda config, service, start, **_: {collision: self.probe(collision, service, start)},
                planner,
            )
        replacement.assert_not_called()
        self.assertCountEqual(result["probe_keys"], [collision, good])
        self.assertEqual(planner.call_args.args[0]["signal_hints"], {
            good: "deep_new_exception_count", broken: "deep_new_frame_count",
        })
        self.assertIn("failure", [step["outcome"] for step in result["steps"]])

    def test_invalid_deep_settings_do_not_block_prometheus_probes(self):
        self.config["deep_probes"] = {"enabled": True}
        key = "checkout:duration_ms"
        with self.assertLogs("incident_platform.investigation_runtime", level="WARNING"):
            result = self.run_runtime(
                lambda config, service, start, **_: {key: self.probe(key, service, start)}
            )
        self.assertEqual(result["probe_keys"], [key])

    def test_cross_service_shares_cost_cap_and_correlates_only_local_observations(self):
        self.config.update(
            multi_service={"enabled": True}, code_correlation={"enabled": True},
            investigation={"priority": {"enabled": True, "default_cost": 0.1,
                                        "max_total_cost": 0.5}},
        )

        def correlate(config, *, service, observations, **kwargs):
            self.assertEqual({row["service"] for row in observations}, {service})
            if service == "payments":
                raise OSError("repository unavailable")
            return [{"service": service}]

        def probes(config, *, service, start, **kwargs):
            return {key: self.probe(key, service, start)
                    for key in (f"s{index}:duration_ms" for index in range(10))}

        with (
            patch("incident_platform.code_correlation.correlate_code", side_effect=correlate) as lookup,
            self.assertLogs("incident_platform.investigation_runtime", level="WARNING"),
        ):
            result = self.run_runtime(probes)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(result["stop_reason"], "cost_budget")
        self.assertEqual(result["code_correlations"], [{"service": "checkout"}])
        rows = {row["service"]: row for row in result["cross_service"]["services"]}
        self.assertEqual(rows["checkout"]["code_correlations"], result["code_correlations"])
        self.assertEqual(rows["payments"]["code_correlations"], [])
        self.assertEqual([len(row["observations"]) for row in rows.values()], [2, 2])
        self.config["investigation"]["priority"].pop("max_total_cost")
        self.config.pop("code_correlation")
        result = self.run_runtime(probes)
        self.assertEqual(sum(len(row["observations"]) for row in result["cross_service"]["services"]), 8)

    def test_calibration_uses_preincident_real_reviews_and_skips_synthetic_incidents(self):
        self.config["investigation"] = {"calibration": {"enabled": True, "lookback_days": 7}}
        finding = {"subject": "checkout", "role": "direct", "level": "likely", "title": "cause"}
        prior = {"findings": [finding]}

        def reviewed(connect, scope):
            self.assertIs(connect, self.connect)
            self.assertEqual(scope.service, "checkout")
            self.assertEqual(scope.cohort, "real")
            self.assertEqual(scope.until.isoformat(), "2026-12-31T00:00:00+00:00")
            self.assertEqual(scope.as_of, scope.until)
            self.assertEqual(scope.until - scope.since, timedelta(days=7))
            case = ReviewedInvestigation(
                "prior", scope.environment, scope.cluster, scope.namespace, scope.service,
                "real", scope.until - timedelta(days=2), prior,
                confirmed_cause="title:different cause", cause_reviewed_at=scope.until - timedelta(days=1),
            )
            return [
                *[replace(case, incident_id=str(index)) for index in range(29)],
                replace(case, incident_id="synthetic", cohort="experiment"),
                replace(case, incident_id="late", cause_reviewed_at=scope.until),
                replace(case, incident_id="prose", confirmed_cause="a different cause was observed"),
            ], {}

        with (
            patch("incident_platform.hypothesis_gate.assess", return_value=[finding]),
            patch("incident_platform.investigation_calibration.load_history", side_effect=reviewed) as load,
        ):
            key = "checkout:duration_ms"

            def probes(config, service, start, **kwargs):
                return {key: self.probe(key, service, start)}

            self.assertEqual(self.run_runtime(probes)["findings"], [finding])
            cases, metadata = reviewed(self.connect, load.call_args.args[1])
            load.side_effect = None
            load.return_value = [*cases, replace(cases[0], incident_id="extra")], metadata
            self.assertEqual(self.run_runtime(probes)["findings"], [{**finding, "level": "suspected"}])
            labels = self.incident["alert"]["labels"]
            for marker, value in (
                ("synthetic", "true"),
                ("verification_id", "verification-test"),
                ("controlled_fault_id", "fault-test"),
                ("experiment_id", "experiment-test"),
                ("replay_cohort", "experiment"),
            ):
                with self.subTest(marker=marker), patch.dict(labels, {marker: value}):
                    self.assertEqual(self.run_runtime(probes)["findings"], [finding])
            self.assertEqual(load.call_count, 2)
            self.report["sli_assessment"]["environment"] = self.config["environment"]
            incident_without_alert = {**self.incident}
            del incident_without_alert["alert"]
            for alert_fields in (
                {},
                {"alert": []},
                {"alert": {}},
                {"alert": {"labels": None}},
                {"alert": {"labels": []}},
            ):
                incident = {**incident_without_alert, **alert_fields}
                with self.subTest(alert_fields=alert_fields), patch.object(self, "incident", incident):
                    self.assertEqual(self.run_runtime(probes)["findings"], [finding])
            self.assertEqual(load.call_count, 2)
            with patch.dict(self.incident, {"alert": {"labels": {}}}):
                self.assertEqual(self.run_runtime(probes)["findings"], [{**finding, "level": "suspected"}])
            self.assertEqual(load.call_count, 3)
            load.side_effect = OSError("history unavailable")
            with self.assertLogs("incident_platform.investigation_runtime", level="WARNING"):
                self.assertEqual(self.run_runtime(probes)["findings"], [finding])
