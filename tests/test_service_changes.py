"""Runtime metrics and log counts compared around a user-facing regression."""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

import tests.test_standalone_runtime as standalone
from incident_platform.errors import (
    ContractViolation,
    PermanentProviderError,
    RetryableProviderError,
)
from incident_platform.evidence import format_time
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.providers.loki import LokiHTTPAPI
from incident_platform.providers.prometheus import PrometheusRangeResult
from incident_platform.providers.service_changes import LogCountProvider
from incident_platform.reporting import render_markdown
from incident_platform.service_changes import (
    CHANGE_FEATURE_SETS,
    ComparisonWindow,
    LogPattern,
    LogPolicy,
    SignalPolicy,
    compare_log_counts,
    compare_signal,
    incomplete_changes,
    is_change_evidence,
    reported_changes,
)
from incident_platform.sli_reporting import SLIAwareEvidenceCandidateSelector
from tests.test_krca_runtime import CONFIG as BOUTIQUE_CONFIG
from tests.test_sli_rca_pipeline import (
    ADAPTER as BOOKSTORE,
    ERROR_ALERT,
    ONSET,
    SERVICES,
    AssociationClaimingRunner,
    FakePrometheus,
    alert_payload,
    failing,
    step,
)


STEP = 15
WINDOW = ComparisonWindow(
    start=0.0, boundary=1200.0, end=1800.0, step_seconds=STEP, minimum_baseline_samples=40
)
# Also sent to a real Loki when this list changes: every entry must be valid RE2.
SHARED_PATTERNS = (
    "(?i)connection refused",
    r"\b(?:[\w.$]+\.)?\w+(?:Exception|Error)\b",
    r"^\[(?P<level>WARN|ERROR)\]\s+\S{3,40}?",
    r"took [1-9]\d{3,} ?ms$",
    r"[^]a-z\d\-]+x[]\[]",
    r"\{\"level\":\"error\"\}|\x41{2}\tq\+\+",
    "(?s:a.b)|시간 초과",
    r"\Astart\B",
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
            (
                {**series(lambda _: 1, end=1185), 1500.0: 900.0},
                "TOO_FEW_INCIDENT_SAMPLES",
            ),
        ):
            change = compare_signal(MEMORY, samples, WINDOW)
            self.assertEqual(change["status"], "INSUFFICIENT_DATA")
            self.assertIn(reason, change["reason_codes"])
            self.assertIsNone(change["incident_value"])
        once = SignalPolicy("restarts", "count", "increase", 1, minimum_samples=1)
        change = compare_signal(once, {**series(lambda _: 0, end=1185), 1500.0: 1.0}, WINDOW)
        self.assertEqual(change["status"], "CHANGED")


    def test_a_metric_that_stops_during_the_incident_is_not_unchanged(self):
        for end, status in ((1785, "UNCHANGED"), (1770, "INSUFFICIENT_DATA")):
            change = compare_signal(MEMORY, series(lambda _: 500, end=end), WINDOW)
            self.assertEqual(change["status"], status)
        self.assertEqual(change["reason_codes"], ["SERIES_LOST_BEFORE_END"])
        self.assertIsNone(change["incident_value"])
        # A change seen before the loss remains one.
        change = compare_signal(
            MEMORY, series(lambda time: 900 if time >= 1500 else 500, end=1700), WINDOW
        )
        self.assertEqual(change["status"], "CHANGED")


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

    def test_nothing_after_the_last_match_influences_the_report(self):
        counts = {1515.0: 5.0, 1530.0: 1.0}
        whole = self.compare(counts)
        # The last match counts, although it is below the threshold of a single step.
        noisy = self.compare({**series(lambda _: 1, start=STEP, end=1200), 1215.0: 40.0,
                              **series(lambda _: 1, start=1230, end=1800), 1500.0: 90.0})
        self.assertEqual(noisy["last_change_at"], "1970-01-01T00:30:00Z")
        self.assertEqual(whole["last_change_at"], "1970-01-01T00:25:30Z")
        self.assertEqual(whole["incident_value"], 12)
        shorter = compare_log_counts(
            "pattern", counts, self.lines, replace(WINDOW, end=1530.0), LogPolicy()
        )
        self.assertEqual(shorter, whole)

    def test_a_spread_out_increase_still_has_an_onset(self):
        window = ComparisonWindow(0.0, 65.0, 120.0, STEP, 4)
        counts = {15.0: 1.0, 30.0: 1.0, 45.0: 1.0, 75.0: 2.0, 90.0: 2.0, 105.0: 2.0, 120.0: 2.0}
        lines = dict.fromkeys(window.count_times(), 10.0)
        for ratio, status in ((3, "UNCHANGED"), (2.5, "CHANGED")):
            change = compare_log_counts(
                "pattern", counts, lines, window, LogPolicy(minimum_rate_ratio=ratio)
            )
            self.assertEqual(change["status"], status)
        # 60-75s crosses the boundary at 65s, so it belongs to neither side.
        self.assertEqual(change["matches"], 6)
        self.assertEqual(change["baseline_value"], 3)
        self.assertEqual(change["onset_at"], "1970-01-01T00:01:15Z")

    def test_only_steps_wholly_inside_the_window_count(self):
        window = ComparisonWindow(4.0, 60.0, 118.0, STEP, 1)
        self.assertEqual(window.count_times(), (30, 45, 60, 75, 90, 105))
        self.assertEqual(ComparisonWindow(4.0, 8.0, 12.0, STEP, 1).count_times(), ())

    def test_a_rate_equal_to_the_threshold_is_a_change(self):
        baseline = dict.fromkeys((15.0, 30.0, 45.0, 60.0), 1.0)
        change = self.compare(
            {**baseline, **dict.fromkeys(range(1215, 1305, STEP), 1.0)}
        )
        self.assertEqual((change["matches"], change["threshold"]), (6, 0.6))
        self.assertEqual(change["status"], "CHANGED")
        self.assertEqual(change["onset_at"], "1970-01-01T00:20:00Z")
        exact = SignalPolicy("ratio", "ratio", "increase", minimum_change=0.2)
        samples = series(lambda time: 0.3 if time >= 1500 else 0.1)
        self.assertEqual(compare_signal(exact, samples, WINDOW)["status"], "CHANGED")

    def test_a_large_value_needs_its_whole_minimum_change(self):
        for direction, sign in (("increase", 1), ("decrease", -1)):
            policy = SignalPolicy("started_at", "seconds", direction, minimum_change=1)
            for moved, status in ((0, "UNCHANGED"), (0.5, "UNCHANGED"), (1, "CHANGED")):
                with self.subTest(direction=direction, moved=moved):
                    samples = series(
                        lambda time: 1767225600 + (sign * moved if time >= 1500 else 0)
                    )
                    change = compare_signal(policy, samples, WINDOW)
                    self.assertEqual(change["status"], status)

    def test_logs_that_stop_during_the_incident_are_not_normal(self):
        change = self.compare({}, lines=series(lambda _: 10, start=STEP, end=1200))
        self.assertEqual(change["status"], "INSUFFICIENT_DATA")
        self.assertEqual(change["reason_codes"], ["NO_INCIDENT_LOG_LINES"])

    def test_patterns_use_only_syntax_that_re2_shares(self):
        for match in SHARED_PATTERNS:
            self.assertEqual(LogPattern("pattern", match).match, match)
        for match in (
            r"(?<=a)b", r"a(?=b)", r"a(?!b)", r"(\w+)\1", r"(?P<a>b)(?P=a)", "a++",
            "a{2}+", "(?>a)b", r"\p{L}+", r"end\Z", "[[:alpha:]]+", "a{,3}", "(?#note)a",
            r"(?x)a b", r"\N{BULLET}", r"\u0041", "a{0,501}", "a{02}", "a{1,02}",
        ):
            with self.subTest(match=match):
                with self.assertRaisesRegex(ValueError, "RE2 and Python share"):
                    LogPattern("pattern", match)
        started = time.monotonic()
        with self.assertRaises(ValueError):
            LogPattern("pattern", "[^a]" * 120 + "(?=")
        self.assertLess(time.monotonic() - started, 1)

    def test_a_pattern_must_read_a_character(self):
        started = time.monotonic()
        for match in (
            "", ".*", "a?", "a??", "a{0,3}", "a|", "|a", "(?:a|b*)c?", "(a?|b)", r"^$",
            r"\b", r"(?i)\b(?:a?)", r"(?:a?|b?){24}\b", "(?:a+){0}", "((a*)*)*",
        ):
            with self.subTest(match=match):
                with self.assertRaisesRegex(ValueError, "without reading a character"):
                    LogPattern("pattern", match)
        # Trying some of these on an empty line would backtrack for a second or more.
        self.assertLess(time.monotonic() - started, 0.5)
        for match in (
            "a+?", "a{2}?", "a{1,}", "(?:a|b)c?", "(?i)x*y", r"\{0\}", "[*]", r"\*",
            "(?:(?:a|b?)c)+", "(?i:a|bc)", "}", "a?(b)",
        ):
            with self.subTest(match=match):
                self.assertEqual(LogPattern("pattern", match).match, match)

    def test_policies_reject_values_that_cannot_work(self):
        with self.assertRaisesRegex(ValueError, "not a valid regex"):
            LogPattern("pattern", "(")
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
        for error_type, shown in (
            ("bad_data", "bad_data"), ("user@example.com", "unknown"), (["x"], "unknown"),
        ):
            with self.assertRaisesRegex(PermanentProviderError, f"failed: {shown}$"):
                self.count({"status": "error", "errorType": error_type})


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
                if isinstance(found, list):  # Fails once per listed error, then works.
                    if len(found) > 1:
                        raise found.pop(0)
                    found = found[0]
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


def text_time(value):
    return format_time(datetime.fromtimestamp(value, tz=timezone.utc))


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
    """Counts per pattern; a line can never be returned.

    As the real one does, it evaluates on multiples of the step whatever it is asked.
    """

    def __init__(self, counts, *, services=("app-server",), error=None, failing=""):
        self.counts, self.services, self.error = counts, services, error
        self.failing = failing
        self.lines = lambda _: 20
        self.queries = []

    def count_range(self, expression, *, start, end, step_seconds, **window):
        self.queries.append(expression)
        if self.error is not None and self.failing in expression:
            raise self.error
        start, end = (
            datetime.fromisoformat(item.replace("Z", "+00:00")).timestamp()
            for item in (start, end)
        )
        window.update(
            start=text_time(start // step_seconds * step_seconds),
            end=text_time(-(-end // step_seconds) * step_seconds),
            step_seconds=step_seconds,
        )
        found = []
        for service in self.services:
            if quoted(service) not in expression:
                continue
            if "|~" in expression:
                found += [
                    ({"service": service}, value)
                    for key, value in self.counts.items()
                    if json.dumps(key) in expression
                ]
            else:
                found.append(({"service": service}, self.lines))
        return tuple(
            {
                "metric": labels,
                "values": [
                    [time, str(round(float(count)))]
                    for time, count in sampled(value, **window)
                ],
            }
            for labels, value in found
        )


LOGS = {
    "labels": {"namespace": "namespace", "service": "service"},
    "patterns": [
        {"pattern_id": "connection-refused", "match": "(?i)connection refused"},
        {"pattern_id": "timeouts", "match": "TimeoutError"},
        {"pattern_id": "handled", "match": "HandledError"},
    ],
}


class ServiceChangePipelineTests(standalone.StandaloneWorkerCase):
    """The real worker entrypoint, from an alert to a rendered report."""

    def run_adapter(self, signals, loki=None, *, logs=None, latency=None, **settings):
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
            if loki:
                settings["LOKI_BASE_URL"] = "http://loki:3100"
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
                    "TimeoutError": step(0, 3, onset=ONSET - 30),
                    "HandledError": step(2, 2),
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
            ["timeouts", "resident_memory", "connection-refused"],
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
            assessment["incomplete_changes"],
        )
        self.assertNotIn(
            "resident_memory", " ".join(assessment["incomplete_changes"])
        )

    def test_nothing_is_said_when_every_comparison_found_nothing(self):
        report = self.report(
            {
                "resident_memory": {"app-server": step(4e8, 4e8)},
                "process_restarts": {"app-server": step(0, 0)},
            }
        )
        self.assertEqual(report["sli_assessment"]["incomplete_changes"], [])
        self.assertNotIn("What else changed", render_markdown(report))

    def test_a_missing_comparison_is_shown_beside_a_proven_root_cause(self):
        report = self.report({"resident_memory": {}, "process_restarts": {}})
        hypothesis = report["hypotheses"][0]
        self.assertNotIn("resident_memory", json.dumps(hypothesis["missing_evidence"]))
        report["root_cause"] = {
            "cause_id": "kubernetes.container-oomkilled",
            "summary": "Proven elsewhere.",
            "entity": hypothesis["entity"],
            "supporting_evidence_ids": hypothesis["supporting_evidence_ids"],
            "reference_document_ids": [],
        }
        report["hypotheses"] = [{**hypothesis, "missing_evidence": []}]
        for language, heading in (
            ("en", "Not compared, or compared with incomplete data:"),
            ("ko", "비교하지 못했거나 자료가 부족한 항목:"),
        ):
            shown = render_markdown(report, language=language)
            self.assertIn(heading, shown)
            self.assertIn("app-server resident", shown.replace("\\", ""))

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
        self.assertEqual(statuses["logs"], "PARTIAL")
        self.assertEqual(
            [item["change_id"] for item in report["sli_assessment"]["changes"]],
            ["process_restarts"],
        )
        limitations = " ".join(report["limitations"])
        self.assertIn("Collector logs was incomplete", limitations)
        self.assertIn("resident_memory: bad query", limitations)
        missing = report["sli_assessment"]["incomplete_changes"]
        for change_id in ("resident_memory", "connection-refused", "timeouts", "handled"):
            self.assertIn(f"Usable data for app-server {change_id}: QUERY_FAILED", missing)

    def test_a_passing_error_is_retried_and_a_lasting_one_costs_only_itself(self):
        busy = RetryableProviderError("provider HTTP request failed with status 503")
        report = self.report(
            {
                "resident_memory": [busy, {"app-server": step(4e8, 9e8)}],
                "process_restarts": busy,
            },
            Loki(
                {"(?i)connection refused": step(0, 4)}, error=busy, failing="TimeoutError"
            ),
            logs=LOGS,
        )
        self.assertEqual(
            {item["change_id"] for item in report["sli_assessment"]["changes"]},
            {"resident_memory", "connection-refused"},
        )
        missing = " ".join(report["sli_assessment"]["incomplete_changes"])
        for change_id in ("process_restarts", "timeouts"):
            self.assertIn(f"app-server {change_id}: QUERY_FAILED", missing)

    def test_a_model_cannot_cite_a_change_as_support(self):
        for feature_set in CHANGE_FEATURE_SETS:
            with self.subTest(feature_set=feature_set):
                runner = AssociationClaimingRunner()
                runner.cites = lambda facts: facts.get("feature_set") == feature_set
                localized = self.run_adapter(
                    {"resident_memory": {"app-server": step(4e8, 9e8)}},
                    Loki({"TimeoutError": step(0, 4)}),
                    logs=LOGS,
                )
                result, report = self.analyze(localized, runner)
                self.assertEqual(result["analysis_mode"], "deterministic")
                run = self.incidents.get_agent_run(result["agent_run_id"])
                self.assertEqual(run["reason_code"], "GATE_CHANGE_EVIDENCE_AS_SUPPORT")
                self.assertEqual(len(report["sli_assessment"]["changes"]), 2)

    def test_evidence_names_a_pattern_without_quoting_it(self):
        logs = {**LOGS, "patterns": [{"pattern_id": "one-user", "match": "user@example.com"}]}
        self.report({}, Loki({"user@example.com": step(0, 4)}), logs=logs)
        stored = json.dumps(self.incidents.list_evidence(self.incident_id))
        self.assertIn("|~ <one-user>", stored)
        self.assertNotIn("user@example", stored)

    def test_a_change_without_baseline_logs_says_so(self):
        loki = Loki({"TimeoutError": step(0, 4, onset=ONSET - 30)})
        loki.lines = step(0, 20, onset=ONSET - 30)
        report = self.report({}, loki, logs=LOGS)
        assessment = report["sli_assessment"]
        self.assertEqual([item["change_id"] for item in assessment["changes"]], ["timeouts"])
        self.assertIn(
            "Usable data for app-server timeouts: NO_BASELINE_LOG_LINES",
            assessment["incomplete_changes"],
        )
        self.assertIn(
            "before the regression (no log lines in the baseline period)",
            render_markdown(report),
        )
        self.assertIn("(기준 구간에 log 없음)", render_markdown(report, language="ko"))

    def test_an_unforeseen_error_costs_one_query_and_is_not_quoted(self):
        class Malformed(Loki):
            def count_range(self, expression, **window):
                if "TimeoutError" in expression:
                    return ({"metric": {"service": "app-server"}, "values": [{}]},)
                if "HandledError" in expression:
                    raise RuntimeError("user@example.com")
                return super().count_range(expression, **window)

        report = self.report(
            {}, Malformed({"(?i)connection refused": step(0, 4)}), logs=LOGS
        )
        self.assertEqual(
            [item["change_id"] for item in report["sli_assessment"]["changes"]],
            ["connection-refused"],
        )
        limitations = " ".join(report["limitations"])
        self.assertIn("timeouts: series sample is malformed", limitations)
        self.assertIn("handled: unexpected RuntimeError", limitations)
        self.assertNotIn("user@example", json.dumps(report))

    def test_a_query_that_hangs_leaves_time_for_the_rest(self):
        released = threading.Event()
        self.addCleanup(released.set)

        class Hanging(Loki):
            def count_range(self, expression, **window):
                if "HandledError" in expression:
                    released.wait(30)
                return super().count_range(expression, **window)

        loki = Hanging({"(?i)connection refused": step(0, 4)})
        report = self.report(
            {}, loki, logs=LOGS, INCIDENT_WORKER_PROVIDER_TIMEOUT_SECONDS="1"
        )
        self.assertEqual(self.collected["collector_statuses"]["logs"], "PARTIAL")
        assessment = report["sli_assessment"]
        self.assertEqual(
            [item["change_id"] for item in assessment["changes"]], ["connection-refused"]
        )
        self.assertIn(
            "Usable data for app-server handled: QUERY_FAILED",
            assessment["incomplete_changes"],
        )

    def test_an_impossible_count_costs_only_its_own_pattern(self):
        for count in (
            "NaN", "+Inf", "-3", "1.5", "1e308", "4.9999999999999999", "-1e-999",
            "9007199254740993", "", "4\n", "\u0664", 4, True, None,
        ):
            with self.subTest(count=count):

                class Impossible(Loki):
                    def count_range(self, expression, **window):
                        found = super().count_range(expression, **window)
                        if "HandledError" in expression:
                            found[0]["values"][-1][1] = count
                        return found

                loki = Impossible(
                    {"(?i)connection refused": step(0, 4), "HandledError": step(2, 2)}
                )
                report = self.report({}, loki, logs=LOGS)
                assessment = report["sli_assessment"]
                self.assertEqual(
                    [item["change_id"] for item in assessment["changes"]],
                    ["connection-refused"],
                )
                self.assertIn(
                    "Usable data for app-server handled: QUERY_FAILED",
                    assessment["incomplete_changes"],
                )

    def test_a_failing_comparison_costs_only_itself(self):
        # Finite samples, but the reported threshold is beyond what a float can hold.
        report = self.report(
            {
                "resident_memory": {"app-server": lambda _: 1.7e308},
                "process_restarts": {"app-server": step(0, 1)},
            }
        )
        assessment = report["sli_assessment"]
        self.assertEqual(
            [item["change_id"] for item in assessment["changes"]], ["process_restarts"]
        )
        self.assertIn(
            "Usable data for app-server resident_memory: QUERY_FAILED",
            assessment["incomplete_changes"],
        )

    def test_only_an_adapter_with_logs_reads_the_loki_address(self):
        self.run_adapter({}, LOKI_BASE_URL="loki:3100")

    def test_only_counts_are_asked_of_loki(self):
        loki = Loki({})
        self.report({}, loki, logs=LOGS)
        self.assertEqual(len(loki.queries), 4)
        for query in loki.queries:
            self.assertRegex(query, r"^sum by \(service\) \(count_over_time\(")
            self.assertIn('{namespace="app",service=~"^(?:app\\\\-server)$"}', query)

    def test_logs_need_an_endpoint(self):
        with self.assertRaisesRegex(ValueError, "LOKI_BASE_URL is required"):
            self.run_adapter({}, None, logs=LOGS)

    def bookstore_assessment(self, *, failing_logs_of=None, telemetry=None):
        """The report of a regression that starts in payments, two hops downstream."""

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
        raw["logs"] = LOGS
        collect = LogCountProvider.collect

        def fail_for_some(provider, request):
            if failing_logs_of in request.scope.resource_names:
                raise RetryableProviderError("collector failed")
            return collect(provider, request)

        with patch.object(LogCountProvider, "collect", fail_for_some), tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            localized = self.run_incident(
                path,
                None,
                alert_payload(ERROR_ALERT),
                prometheus=Telemetry(
                    load_krca_runtime_config(path),
                    telemetry or failing("payments", "orders", "storefront"),
                    {
                        "open_connections": {
                            name: step(5, 80 if name == "payments" else 5)
                            for name in SERVICES
                        }
                    },
                ),
                loki=Loki({}, services=SERVICES),
                LOKI_BASE_URL="http://loki:3100",
            )
        self.assertEqual(localized["status"], "PROCESSED", localized)
        self.localized = localized
        return self.analyze(localized)[1]["sli_assessment"]

    def test_the_suspected_downstream_service_is_compared_as_well(self):
        assessment = self.bookstore_assessment()
        self.assertNotIn("left no Evidence", " ".join(assessment["incomplete_changes"]))
        self.assertEqual(assessment["leading_services"], ["payments"])
        self.assertEqual(
            [(item["service"], item["change_id"]) for item in assessment["changes"]],
            [("payments", "open_connections")],
        )

    def test_the_service_ranked_first_is_compared_when_propagation_misses_it(self):
        # Only its latency regressed, by too little of the caller's for that score.
        telemetry = failing("orders", "storefront")
        telemetry[("payments", "latency")] = step(50.0, 5000.0)

        assessment = self.bookstore_assessment(telemetry=telemetry)

        self.assertEqual(assessment["leading_services"], ["payments"])
        self.assertEqual(
            [(item["service"], item["change_id"]) for item in assessment["changes"]],
            [("payments", "open_connections")],
        )
        self.assertNotIn("payments", " ".join(assessment["incomplete_changes"]))
        # The model is offered both comparisons even in the smallest useful catalog.
        context = self.incidents.get_context(self.localized["context_id"])
        evidence = self.incidents.list_evidence(self.incident_id)
        names = {item["evidence_id"]: item for item in evidence}
        catalog = SLIAwareEvidenceCandidateSelector().select(
            context, evidence, max_candidates=8
        )
        self.assertEqual(len(catalog), len(set(catalog)))
        self.assertLessEqual(len(catalog), 8)
        self.assertEqual(
            {
                names[item]["facts"]["feature_set"]
                for item in catalog
                if names[item]["subject"]["name"] == "payments"
                and is_change_evidence(names[item])
            },
            CHANGE_FEATURE_SETS,
        )

    def test_a_ranked_service_that_was_not_selected_is_named(self):
        collected = [
            {"collector": name, "status": "SUCCEEDED"}
            for name in ("prometheus", "prometheus-signals", "logs")
        ]
        incident = {
            "source_entity": {"name": "storefront"},
            "collector_statuses": collected,
        }
        downstream = {
            "selection": {"services": ["orders"]},
            "collector_statuses": collected,
        }
        for selected in (None, downstream):
            missing = incomplete_changes(
                incident, [], selected, associated=["inventory", "orders"]
            )
            for name in ("runtime metrics", "log patterns"):
                self.assertIn(
                    f"A comparison of the declared {name} for inventory: the service "
                    "was not selected for detailed collection",
                    missing,
                )
            self.assertEqual(
                any("for orders: the service" in item for item in missing),
                selected is None,
            )
        incident["collector_statuses"] = collected[:1]
        self.assertEqual(
            incomplete_changes(incident, [], associated=["inventory"]), []
        )

    def test_a_failed_collector_is_missing_for_the_services_it_was_asked_about(self):
        for failed, compared in (("storefront", "payments"), ("payments", "storefront")):
            with self.subTest(failed=failed):
                missing = self.bookstore_assessment(failing_logs_of=failed)["incomplete_changes"]
                text = "A comparison of the declared log patterns for {}: collector logs left no Evidence"
                self.assertIn(text.format(failed), missing)
                self.assertNotIn(text.format(compared), missing)


class AdapterConfigurationTests(unittest.TestCase):
    def load(self, change):
        raw = yaml.safe_load(standalone.SINGLE.read_text(encoding="utf-8"))
        raw["logs"] = json.loads(json.dumps(LOGS))
        change(raw)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            return load_krca_runtime_config(path)

    def test_invalid_declarations_fail_when_loading(self):
        signals = "prometheus", "signals"

        def signal(**values):
            return lambda raw: raw[signals[0]][signals[1]][0].update(values)

        for change, message in (
            (signal(query="up without scope"), "scope"),
            (signal(signal_id="process_restarts"), "unique"),
            (signal(direction="sideways"), "direction"),
            (lambda raw: raw["logs"]["patterns"][0].update(match="("), "regex"),
            (lambda raw: raw["logs"]["patterns"][0].update(match=".*"), "without reading"),
            (lambda raw: raw["logs"].pop("patterns"), "patterns"),
            (lambda raw: raw["logs"].update(patterns=[]), "logs"),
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
