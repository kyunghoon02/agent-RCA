"""Seasonal SLI queries through the runtime adapter and recovery check."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml

from incident_platform.evidence import CollectionRequest, ResourceScope, format_time
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.recovery import check_period
from incident_platform.sli import SEASONAL_WEEK_SECONDS, SLIAssessmentRequest
from tests.test_sli_rca_pipeline import (
    ADAPTER, FIRED_AT, ONSET, ROOT, FakePrometheus, healthy_telemetry,
)


class SeasonalSLITests(unittest.TestCase):
    def setUp(self):
        raw = yaml.safe_load((ROOT / "config/examples/standalone-adapter.yaml").read_text())
        raw["sli"]["seasonal_weeks"] = 5
        with TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            self.config = load_krca_runtime_config(path)
        self.profile = self.config.profiles[0]
        self.sli = SLIAssessmentRequest(
            "AppServerRequestSlow", "latency", self.profile.alerting_api,
            format_time(FIRED_AT), self.config.sli_policy,
        )
        self.boundary = FIRED_AT - timedelta(seconds=self.sli.policy.onset_lead_seconds)
        self.request = CollectionRequest(
            "seasonal-test", "inc-seasonal-test", self.config.sli_window(self.sli),
            ResourceScope(self.config.namespace, (self.sli.source.service,)), 10,
        )

    def collect(self, *, budget=64, traffic=2, weeks=5, kind="latency"):
        config = replace(self.config, collection=replace(self.config.collection, max_queries=budget))
        sli = replace(self.sli, policy=replace(self.sli.policy, seasonal_weeks=weeks), sli_kind=kind)
        client = self.client(config, traffic)
        batch = config.provider(client, self.profile, sli).collect(self.request)
        comparison = batch.items[0].facts["sli_assessment"]["source"]["comparison"]
        return comparison, client

    def client(self, config, traffic=2):
        service = self.sli.source.service

        def week(timestamp):
            return round((self.boundary.timestamp() - timestamp) / SEASONAL_WEEK_SECONDS)

        def latency(timestamp):
            return {1: 200, 2: 201, 3: 4000, 4: 4000, 5: 4000}.get(
                week(timestamp), 240 if timestamp >= ONSET else 100,
            )

        return FakePrometheus(config, {
            (service, "latency"): latency,
            (service, "qps"): lambda timestamp: 0.01 if week(timestamp) == 4 else traffic,
            (service, "failure_rate"): lambda timestamp: 0.4 if week(timestamp) == 5 else 0.001,
        })

    def test_weekly_offsets_filter_unhealthy_windows_and_resist_an_outlier(self):
        result, client = self.collect()
        self.assertEqual(result["status"], "NOT_DEGRADED")
        self.assertEqual(result["threshold"], 301.5)
        self.assertEqual(result["threshold_basis"], {
            "source": "weekly_seasonal", "weeks_used": [1, 2, 3],
            "local_threshold": 150, "seasonal_threshold": 301.5, "reason": None,
        })
        expected = [
            format_time(self.boundary - timedelta(weeks=week))
            for week in range(1, 6)
        ]
        self.assertEqual([start for start, _ in client.windows[2::3]], expected)

    def test_budget_fallback_keeps_the_disabled_result_and_query_count(self):
        result, client = self.collect(budget=10)
        fixed, disabled = self.collect(weeks=0)
        self.assertEqual(result.pop("threshold_basis")["reason"], "INSUFFICIENT_SEASONAL_HISTORY")
        self.assertEqual(result, fixed)
        self.assertEqual(fixed["status"], "DEGRADED")
        self.assertEqual(len(client.windows), 2)
        self.assertEqual(len(disabled.windows), 2)
        capped, client = self.collect(budget=11)
        self.assertEqual(capped["threshold_basis"]["weeks_used"], [1, 2, 3])
        self.assertEqual(len(client.windows), 11)

    def test_low_traffic_cannot_be_classified_as_normal(self):
        result, _ = self.collect(traffic=0.01)
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        self.assertIn("LOW_TRAFFIC", result["reason_codes"])

    def test_error_rate_reuses_the_health_query_and_preserves_the_fixed_floor(self):
        result, client = self.collect(budget=8, kind="failure_rate")
        self.assertEqual(result["threshold_basis"]["weeks_used"], [1, 2, 3])
        self.assertEqual(result["threshold"], 0.05)
        self.assertEqual(len(client.windows), 8)

    def test_recovery_uses_the_incident_slot_for_the_alerted_sli(self):
        start = FIRED_AT + timedelta(minutes=15)
        client = self.client(self.config)
        verdict, _, signals = check_period(
            client, self.config, self.profile, self.sli, "inc-seasonal-test",
            start=start, end=start + timedelta(minutes=5),
        )
        self.assertEqual(verdict, "RECOVERED")
        failure, latency = signals
        self.assertNotIn("threshold_basis", failure)
        self.assertEqual(latency["threshold_basis"]["weeks_used"], [1, 2, 3])
        self.assertEqual(latency["threshold"], 301.5)
        self.assertEqual(client.windows[6][0], format_time(self.boundary - timedelta(weeks=1)))

    def test_dependency_edges_share_only_the_entrypoint_history(self):
        config = load_krca_runtime_config(ADAPTER)
        profile = config.profiles[0]
        sli = replace(
            self.sli, source=profile.alerting_api,
            policy=replace(config.sli_policy, seasonal_weeks=3),
        )
        request = replace(
            self.request, window=config.sli_window(sli),
            scope=ResourceScope(config.namespace, profile.resource_names),
        )
        client = FakePrometheus(config, healthy_telemetry())
        batch = config.provider(client, profile, sli).collect(request)
        before_incident = sum(
            start < request.window.start for start, _ in client.windows
        )
        self.assertEqual(before_incident, 9)
        self.assertGreater(len(batch.items), 1)
        for item in batch.items:
            assessment = item.facts["sli_assessment"]
            self.assertEqual(
                assessment["source"]["comparison"]["threshold_basis"]["weeks_used"],
                [1, 2, 3],
            )
            self.assertNotIn("threshold_basis", assessment["child"]["latency"])
