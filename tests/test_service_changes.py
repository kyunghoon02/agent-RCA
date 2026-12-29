"""Runtime metrics and log counts compared around a user-facing regression."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

import tests.test_standalone_runtime as standalone
from incident_platform.errors import (
    ContractViolation,
    PermanentProviderError,
    RetryableProviderError,
)
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.providers.loki import LokiHTTPAPI
from incident_platform.providers.prometheus import PrometheusRangeResult
from incident_platform.reporting import render_markdown
from incident_platform.service_changes import (
    ComparisonWindow,
    LogPattern,
    LogPolicy,
    SignalPolicy,
    compare_log_counts,
    compare_signal,
    reported_changes,
)
from tests.test_krca_runtime import CONFIG as BOUTIQUE_CONFIG
from tests.test_sli_rca_pipeline import (
    ADAPTER as BOOKSTORE,
    ERROR_ALERT,
    ONSET,
    SERVICES,
    FakePrometheus,
    alert_payload,
    failing,
    step,
)


STEP = 15
WINDOW = ComparisonWindow(
    start=0.0, boundary=1200.0, end=1800.0, step_seconds=STEP, minimum_baseline_samples=40
)
MEMORY = SignalPolicy("memory", "bytes", "increase", minimum_change=100.0)


def series(value, *, start=0, end=1800):
    return {float(time): float(value(time)) for time in range(start, end + 1, STEP)}


class SignalComparisonTests(unittest.TestCase):
    def test_a_sustained_change_has_a_value_and_an_onset(self):
        change = compare_signal(
            MEMORY, series(lambda time: 900 if time >= 1500 else 500), WINDOW
        )
        self.assertEqual(change["status"], "CHANGED")
        self.assertEqual((change["baseline_value"], change["incident_value"]), (500, 900))
        self.assertEqual(change["onset_at"], "1970-01-01T00:25:00Z")
        self.assertEqual(change["last_change_at"], "1970-01-01T00:30:00Z")

    def test_direction_ratio_and_duration_decide(self):
        falling = SignalPolicy("workers", "count", "decrease", minimum_change=2)
        ratio = SignalPolicy(
            "memory", "bytes", "increase", minimum_change=100, minimum_change_ratio=1.0
        )
        restart = SignalPolicy(
            "restarts", "count", "increase", minimum_change=1, minimum_samples=1
        )

        def spike(time):
            return 1 if time == 1500 else 0

        for policy, value, status in (
            (falling, lambda time: 1 if time >= 1500 else 8, "CHANGED"),
            (falling, lambda time: 80 if time >= 1500 else 8, "UNCHANGED"),
            (ratio, lambda time: 900 if time >= 1500 else 500, "UNCHANGED"),
            (restart, spike, "CHANGED"),
            (SignalPolicy("blips", "count", "increase", minimum_change=1), spike, "UNCHANGED"),
        ):
            with self.subTest(policy=policy.signal_id, status=status):
                change = compare_signal(policy, series(value), WINDOW)
                self.assertEqual(change["status"], status)
                self.assertEqual(change["onset_at"] is None, status == "UNCHANGED")

    def test_missing_samples_are_not_read_as_normal(self):
        for samples, reason in (
            (series(lambda _: 1, start=900), "NO_USABLE_BASELINE"),
            (series(lambda _: 1, end=1100), "NO_INCIDENT_SAMPLES"),
            ({}, "NO_USABLE_BASELINE"),
        ):
            change = compare_signal(MEMORY, samples, WINDOW)
            self.assertEqual(change["status"], "INSUFFICIENT_DATA")
            self.assertIn(reason, change["reason_codes"])
            self.assertIsNone(change["incident_value"])


class LogComparisonTests(unittest.TestCase):
    lines = series(lambda _: 10, start=STEP)

    def compare(self, counts, lines=None, **policy):
        return compare_log_counts(
            "pattern", counts, self.lines if lines is None else lines, WINDOW, LogPolicy(**policy)
        )

    def test_new_and_much_more_frequent_matches_are_changes(self):
        fresh = self.compare({1515.0: 3.0, 1530.0: 4.0})
        self.assertEqual(fresh["status"], "CHANGED")
        self.assertEqual((fresh["baseline_value"], fresh["matches"]), (0, 7))
        # A count covers the step before its timestamp.
        self.assertEqual(fresh["onset_at"], "1970-01-01T00:25:00Z")

        noisy = series(lambda time: 8 if time > 1500 else 1, start=STEP)
        change = self.compare(noisy)
        self.assertEqual((change["status"], change["baseline_value"]), ("CHANGED", 4))
        self.assertEqual(change["onset_at"], "1970-01-01T00:25:00Z")

    def test_a_few_or_equally_frequent_matches_are_not(self):
        self.assertEqual(self.compare({1515.0: 4.0})["status"], "UNCHANGED")
        steady = self.compare(series(lambda _: 2, start=STEP))
        self.assertEqual(steady["status"], "UNCHANGED")
        self.assertIsNone(steady["onset_at"])

    def test_no_match_means_nothing_without_any_line(self):
        silent = self.compare({}, lines={})
        self.assertEqual(silent["status"], "INSUFFICIENT_DATA")
        self.assertEqual(silent["reason_codes"], ["NO_LOG_LINES"])
        late = self.compare({1515.0: 9.0}, lines={1515.0: 9.0})
        self.assertEqual(late["status"], "CHANGED")
        self.assertEqual(late["reason_codes"], ["NO_BASELINE_LOG_LINES"])

    def test_policies_reject_values_that_cannot_work(self):
        for match in ("(", ".*", "a|"):
            with self.assertRaises(ValueError):
                LogPattern("pattern", match)
        for arguments in ({"minimum_matches": 0}, {"minimum_rate_ratio": 1}):
            with self.assertRaises(ValueError):
                LogPolicy(**arguments)
        with self.assertRaises(ValueError):
            SignalPolicy("memory", "bytes", "increase", minimum_change=0)


class ReportedChangeTests(unittest.TestCase):
    def report(self, *changes, end=None):
        items = [
            {
                "evidence_id": f"ev-{index}",
                "source": "prometheus",
                "subject": {"name": "app"},
                "facts": {
                    "feature_set": "service-signals-v1",
                    "changes": [
                        {
                            "change_id": name,
                            "unit": "count",
                            "status": "CHANGED",
                            "reason_codes": [],
                            "baseline_value": 0,
                            "incident_value": 1,
                            "onset_at": onset,
                            "last_change_at": last,
                        }
                    ],
                },
            }
            for index, (name, onset, last) in enumerate(changes)
        ]
        return reported_changes(
            {"window": {"incident_end": end, "recovery_end": None}},
            items,
            regression_onset="2026-01-01T00:10:00Z",
        )

    def test_what_changed_just_before_comes_first(self):
        listed = self.report(
            ("after", "2026-01-01T00:10:30Z", "2026-01-01T00:12:00Z"),
            ("long-before", "2026-01-01T00:06:00Z", "2026-01-01T00:12:00Z"),
            ("just-before", "2026-01-01T00:09:15Z", "2026-01-01T00:12:00Z"),
        )
        self.assertEqual(
            [(item["change_id"], item["onset_offset_seconds"]) for item in listed],
            [("just-before", -45), ("long-before", -240), ("after", 30)],
        )

    def test_a_change_that_outlasts_a_known_end_is_left_out(self):
        listed = self.report(
            ("within", "2026-01-01T00:09:00Z", "2026-01-01T00:11:00Z"),
            ("beyond", "2026-01-01T00:09:00Z", "2026-01-01T00:13:00Z"),
            end="2026-01-01T00:12:00Z",
        )
        self.assertEqual([item["change_id"] for item in listed], ["within"])


class CapturingTransport:
    def __init__(self, payload):
        self.payload = payload

    def get_json(self, url, *, timeout_seconds, headers=None):
        self.query = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        return self.payload


class LokiCountTests(unittest.TestCase):
    def client(self, payload):
        self.transport = CapturingTransport(payload)
        return LokiHTTPAPI("http://loki:3100", transport=self.transport)

    def count(self, payload):
        return self.client(payload).count_range(
            "sum(count_over_time({a=\"b\"}[15s]))",
            start="2026-01-01T00:00:00Z",
            end="2026-01-01T00:10:00Z",
            step_seconds=15,
            timeout_seconds=1,
        )

    def test_only_numbers_are_requested_and_accepted(self):
        entry = {"metric": {"service": "app"}, "values": [[1767225600, "3"]]}
        payload = {"status": "success", "data": {"resultType": "matrix", "result": [entry]}}
        self.assertEqual(self.count(payload), (entry,))
        self.assertEqual(self.transport.query["step"], "15s")
        self.assertNotIn("limit", self.transport.query)
        payload["data"]["resultType"] = "streams"
        with self.assertRaisesRegex(PermanentProviderError, "did not return matrix"):
            self.count(payload)

    def test_errors_keep_their_class(self):
        with self.assertRaises(RetryableProviderError):
            self.count({"status": "error", "errorType": "timeout"})
        with self.assertRaises(PermanentProviderError):
            self.count({"status": "error", "errorType": "bad_data"})


class Telemetry(FakePrometheus):
    """Adds the declared runtime metrics to the SLI series of one adapter."""

    def __init__(self, adapter, telemetry, signals):
        super().__init__(adapter, telemetry)
        self.adapter, self.signals = adapter, signals
        self.signal_queries = []

    def query_range(self, expression, **window):
        for signal in self.adapter.signals:
            prefix, suffix = signal.query.expression_template.split("{scope}")
            if expression.startswith(prefix) and expression.endswith(suffix):
                self.signal_queries.append(expression)
                found = self.signals.get(signal.policy.signal_id, {})
                if isinstance(found, Exception):
                    raise found
                return PrometheusRangeResult(
                    tuple(
                        {
                            "metric": {"namespace": self.adapter.namespace, "service": name},
                            "values": sampled(value, **window),
                        }
                        for name, value in found.items()
                        if quoted(name) in expression
                    )
                )
        return super().query_range(expression, **window)


def quoted(service):
    """A service name as it appears inside a quoted regular expression."""

    return json.dumps(re.escape(service))[1:-1]


def sampled(value, *, start, end, step_seconds, **_):
    first, last = (
        datetime.fromisoformat(item.replace("Z", "+00:00")).timestamp()
        for item in (start, end)
    )
    values = []
    while first <= last:
        if value(first) is not None:
            values.append([first, str(value(first))])
        first += step_seconds
    return values


class Loki:
    """Counts per pattern; a line can never be returned."""

    def __init__(self, counts, *, services=("app-server",), error=None):
        self.counts, self.services, self.error = counts, services, error
        self.queries = []

    def count_range(self, expression, **window):
        self.queries.append(expression)
        if self.error is not None:
            raise self.error
        found = []
        for service in self.services:
            if quoted(service) not in expression:
                continue
            if "error_name" in expression:
                named = {
                    key.split(":", 1)[1]: value
                    for key, value in self.counts.items()
                    if key.startswith("error:")
                }
                found += [
                    ({"service": service, "error_name": name}, value)
                    for name, value in named.items()
                ]
            elif "|~" in expression:
                found += [
                    ({"service": service}, value)
                    for key, value in self.counts.items()
                    if json.dumps(key) in expression
                ]
            else:
                found.append(({"service": service}, lambda _: 20))
        return tuple(
            {"metric": labels, "values": sampled(value, **window)}
            for labels, value in found
        )


LOGS = {
    "labels": {"namespace": "namespace", "service": "service"},
    "patterns": [{"pattern_id": "connection-refused", "match": "(?i)connection refused"}],
}


class ServiceChangePipelineTests(standalone.StandaloneWorkerCase):
    """The real worker entrypoint, from an alert to a rendered report."""

    def run_adapter(self, signals, loki=None, *, logs=None, latency=None):
        raw = yaml.safe_load(standalone.SINGLE.read_text(encoding="utf-8"))
        if logs is not None:
            raw["logs"] = logs
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            adapter = load_krca_runtime_config(path)
            self.telemetry = Telemetry(
                adapter,
                standalone.single_telemetry(latency or step(100.0, 900.0)),
                signals,
            )
            settings = {"LOKI_BASE_URL": "http://loki:3100"} if loki else {}
            return self.run_incident(
                path,
                None,
                standalone.single_payload(),
                prometheus=self.telemetry,
                loki=loki,
                **settings,
            )

    def report(self, *arguments, **options):
        localized = self.run_adapter(*arguments, **options)
        self.assertEqual(localized["status"], "PROCESSED", localized)
        return self.analyze(localized)[1]

    def test_report_lists_what_changed_and_when(self):
        report = self.report(
            {
                "resident_memory": {
                    "app-server": step(4e8, 9e8, onset=ONSET - 60)
                },
                "process_restarts": {"app-server": step(0, 0)},
            },
            Loki(
                {
                    "(?i)connection refused": step(0, 4, onset=ONSET + 30),
                    "error:java.net.ConnectException": step(0, 3, onset=ONSET - 30),
                    "error:HandledError": step(2, 2),
                }
            ),
            logs=LOGS,
        )

        self.assertEqual(
            self.collected["collector_statuses"],
            {
                "prometheus": "SUCCEEDED",
                "prometheus-api": "SUCCEEDED",
                "prometheus-signals": "SUCCEEDED",
                "logs": "SUCCEEDED",
            },
        )
        assessment = report["sli_assessment"]
        self.assertEqual(
            [item["change_id"] for item in assessment["changes"]],
            ["error:java.net.ConnectException", "resident_memory", "connection-refused"],
        )
        offsets = [item["onset_offset_seconds"] for item in assessment["changes"]]
        self.assertTrue(offsets[0] < 0 and offsets[1] < 0 < offsets[2], offsets)
        self.assertIsNone(report["root_cause"])
        cited = {item["evidence_id"] for item in assessment["changes"]}
        self.assertLessEqual(cited, set(assessment["evidence_ids"]))
        self.assertFalse(cited & set(report["hypotheses"][0]["supporting_evidence_ids"]))
        context = self.incidents.get_context(report["context_id"])
        self.assertLessEqual(cited, set(context["recent_change_evidence_ids"]))
        for language, expected in (
            ("en", "resident_memory: 381.5 MiB → 858.3 MiB, 60s before the regression"),
            ("ko", "resident_memory: 381.5 MiB → 858.3 MiB, 악화 60초 전부터"),
        ):
            self.assertIn(expected, render_markdown(report, language=language))

    def test_nothing_changed_and_nothing_known_are_told_apart(self):
        report = self.report(
            {"resident_memory": {"app-server": step(4e8, 4e8)}, "process_restarts": {}}
        )
        assessment = report["sli_assessment"]
        self.assertEqual(assessment["changes"], [])
        self.assertIn(
            "Usable data for app-server process_restarts: "
            "NO_USABLE_BASELINE, NO_INCIDENT_SAMPLES",
            assessment["missing_evidence"],
        )
        self.assertNotIn(
            "resident_memory", " ".join(assessment["missing_evidence"])
        )
        self.assertNotIn("What else changed", render_markdown(report))

    def test_one_broken_source_does_not_hide_the_others(self):
        report = self.report(
            {
                "resident_memory": PermanentProviderError("bad query"),
                "process_restarts": {"app-server": step(0, 1)},
            },
            Loki({}, error=RetryableProviderError("provider HTTP request failed")),
            logs=LOGS,
        )
        statuses = self.collected["collector_statuses"]
        self.assertEqual(statuses["prometheus-signals"], "PARTIAL")
        self.assertEqual(statuses["logs"], "FAILED")
        self.assertEqual(
            [item["change_id"] for item in report["sli_assessment"]["changes"]],
            ["process_restarts"],
        )
        limitations = " ".join(report["limitations"])
        self.assertIn("Collector logs was incomplete", limitations)
        self.assertIn("resident_memory: bad query", limitations)

    def test_only_counts_are_asked_of_loki(self):
        loki = Loki({})
        self.report({}, loki, logs=LOGS)
        self.assertEqual(len(loki.queries), 3)
        for query in loki.queries:
            self.assertRegex(query, r"^sum by \(service(, error_name)?\) \(count_over_time\(")
            self.assertIn('{namespace="app",service=~"^(?:app\\\\-server)$"}', query)

    def test_logs_need_an_endpoint(self):
        with self.assertRaisesRegex(ValueError, "LOKI_BASE_URL is required"):
            self.run_adapter({}, None, logs=LOGS)

    def test_the_suspected_downstream_service_is_compared_as_well(self):
        raw = yaml.safe_load(BOOKSTORE.read_text(encoding="utf-8"))
        raw["prometheus"]["signals"] = [
            {
                "signal_id": "open_connections",
                "query": "sum by (namespace, service) (open_connections{{scope}})",
                "unit": "count",
                "direction": "increase",
                "minimum_change": 10,
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            localized = self.run_incident(
                path,
                None,
                alert_payload(ERROR_ALERT),
                prometheus=Telemetry(
                    load_krca_runtime_config(path),
                    failing("payments", "orders", "storefront"),
                    {
                        "open_connections": {
                            name: step(5, 80 if name == "payments" else 5)
                            for name in SERVICES
                        }
                    },
                ),
            )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        assessment = self.analyze(localized)[1]["sli_assessment"]
        self.assertEqual(assessment["leading_services"], ["payments"])
        self.assertEqual(
            [(item["service"], item["change_id"]) for item in assessment["changes"]],
            [("payments", "open_connections")],
        )


class AdapterConfigurationTests(unittest.TestCase):
    def load(self, change):
        raw = yaml.safe_load(standalone.SINGLE.read_text(encoding="utf-8"))
        raw["logs"] = json.loads(json.dumps(LOGS))
        change(raw)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            return load_krca_runtime_config(path)

    def test_error_names_are_counted_unless_switched_off(self):
        self.assertTrue(self.load(lambda raw: None).logs.count_error_names)
        off = self.load(lambda raw: raw["logs"].update(error_names=False))
        self.assertFalse(off.logs.count_error_names)

    def test_invalid_declarations_fail_when_loading(self):
        signals = "prometheus", "signals"

        def signal(**values):
            return lambda raw: raw[signals[0]][signals[1]][0].update(values)

        for change, message in (
            (signal(query="up without scope"), "scope"),
            (signal(signal_id="process_restarts"), "unique"),
            (signal(direction="sideways"), "direction"),
            (lambda raw: raw["logs"]["patterns"][0].update(match="("), "regex"),
            (lambda raw: raw["logs"]["patterns"][0].update(match=".*"), "every line"),
            (lambda raw: raw["logs"].update(patterns=[], error_names=False), "needs a pattern"),
            (lambda raw: raw["logs"]["labels"].update(service="namespace"), "distinct"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ContractViolation, message):
                    self.load(change)

    def test_propagation_profiles_reject_both_sections(self):
        for section, value in (("logs", LOGS), ("signals", [])):
            raw = yaml.safe_load(BOUTIQUE_CONFIG.read_text(encoding="utf-8"))
            (raw if section == "logs" else raw["prometheus"])[section] = value
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "adapter.yaml"
                path.write_text(yaml.safe_dump(raw), encoding="utf-8")
                with self.assertRaises(ContractViolation):
                    load_krca_runtime_config(path)


if __name__ == "__main__":
    unittest.main()
