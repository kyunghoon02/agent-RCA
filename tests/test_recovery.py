"""Recorded recovery actions and the SLI checks that follow them."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

import tools.manage_recovery_actions as cli
import tools.run_incident_worker as incident_runtime
from incident_platform.contracts import validate_contract
from incident_platform.errors import (
    ContractViolation,
    PermanentProviderError,
    RetryableProviderError,
    WorkLeaseLost,
)
from incident_platform.evidence import format_time
from incident_platform.incident_memory import validate_past_incident
from incident_platform.incidents import (
    AlertmanagerIngestionService,
    AlertmanagerNormalizer,
)
from incident_platform.krca_runtime import load_krca_runtime_config
from incident_platform.postgresql import PostgreSQLIncidentRepository, apply_migrations
from incident_platform.postgresql_recovery import PostgreSQLRecoveryRepository
from incident_platform.providers.krca_metrics import recent_rate_template
from incident_platform.providers.prometheus import PrometheusHTTPAPI, PrometheusRangeResult
from incident_platform.recovery import (
    INGESTION_DELAY,
    MAXIMUM_ATTEMPTS,
    RecoveryClaim,
    RecoveryPolicy,
    RecoveryVerifier,
    draft_past_actions,
)
from tests.test_sli_rca_pipeline import (
    ADAPTER,
    ERROR_ALERT,
    FIRED_AT,
    NOW,
    FakePrometheus,
    alert_payload,
    healthy_telemetry,
    step,
    until,
)
from tests.test_standalone_runtime import service_environment


ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_krca_runtime_config(ADAPTER)
ACTED = FIRED_AT + timedelta(minutes=20)
# The bookstore adapter excludes the first five minutes after an action.
SETTLED = ACTED + timedelta(minutes=5)
STABLE = timedelta(minutes=10)
FIRST_END = SETTLED + STABLE
LAST_END = SETTLED + timedelta(minutes=60)
LEASE = timedelta(seconds=120)


def incident(**labels):
    payload = alert_payload(ERROR_ALERT)
    payload["alerts"][0]["labels"].update(labels)
    return AlertmanagerNormalizer().normalize(payload, received_at=NOW)[0].incident


def outage(ended=None, *, service="storefront", metric="failure_rate", **changes):
    """Failures that start with the Incident and stop at ``ended``, if ever."""

    before, after = {"failure_rate": (0.001, 0.4), "latency": (100.0, 900.0)}[metric]
    return {
        **healthy_telemetry(),
        (service, metric): step(
            before, after, until=ended.timestamp() if ended is not None else None
        ),
        **{("storefront", name): value for name, value in changes.items()},
    }


def between(first, last, inside, outside):
    """``inside`` from ``first`` until ``last`` and ``outside`` at any other time."""

    def value(timestamp):
        chosen = first.timestamp() <= timestamp < last.timestamp()
        return (inside if chosen else outside)(timestamp)

    return value


class OneClaim:
    """The queue of a single action, kept in memory."""

    def __init__(self, *, document=None, performed_at=ACTED, next_action_at=None):
        self.claim = RecoveryClaim(
            action_id="act-" + "a" * 24,
            incident=document or incident(),
            performed_at=performed_at,
            next_action_at=next_action_at,
            window_end=None,
            claim_token="token",
            attempt_count=0,
        )
        self.available_at = performed_at
        self.results = []
        self.done = False

    def claim_next(self, *, namespace, worker_id, now, lease_duration):
        if self.done or now < self.available_at:
            return None
        self.claim = replace(self.claim, attempt_count=self.claim.attempt_count + 1)
        return self.claim

    def postpone(self, claim, *, window_end, available_at, now, failed):
        self.available_at = available_at
        self.claim = replace(
            claim,
            window_end=window_end,
            attempt_count=claim.attempt_count if failed else 0,
        )

    def finish(self, claim, result, *, window_end, next_end, next_available_at, now):
        validate_contract("recovery-verification.schema.json", result)
        self.results.append(result)
        self.done = next_end is None
        self.available_at = next_available_at
        self.claim = replace(claim, window_end=next_end, attempt_count=0)


def verify(
    telemetry, *, client=None, config=CONFIG, policy=RecoveryPolicy(), now=None, **claim
):
    """Run a worker that is never late, or one that only starts at ``now``."""

    queue = OneClaim(**claim)
    clock = {"now": now or queue.available_at}
    verifier = RecoveryVerifier(
        queue,
        client or FakePrometheus(config, telemetry),
        config,
        incident_runtime._selected_krca_profile,
        worker_id="recovery-test",
        lease_duration=LEASE,
        policy=policy,
        clock=lambda: clock["now"],
    )
    for _ in range(50):
        if queue.done:
            return queue
        clock["now"] = max(clock["now"], queue.available_at)
        record = verifier.process_one()
        if record["status"] == "FAILED":
            raise AssertionError(record)
    raise AssertionError("the verification never ended")


class VerdictTests(unittest.TestCase):
    def assert_never_recovered(self, queue, *reasons):
        self.assertNotIn("RECOVERED", [item["verdict"] for item in queue.results])
        final = queue.results[-1]
        self.assertEqual(final["verdict"], "INSUFFICIENT_DATA", final)
        self.assertLessEqual(set(reasons), set(final["reason_codes"]))

    def test_a_stable_period_is_recovered_and_never_a_cause(self):
        for metric in ("failure_rate", "latency"):
            with self.subTest(metric=metric):
                queue = verify(outage(ACTED, metric=metric))
                (result,) = queue.results
                self.assertEqual(result["verdict"], "RECOVERED", result)
                self.assertIs(result["causality_verified"], False)
                self.assertEqual(
                    result["observed_period"],
                    {"start": format_time(SETTLED), "end": format_time(FIRST_END)},
                )
                self.assertEqual(
                    [item["kind"] for item in result["signals"]],
                    ["failure_rate", "latency"],
                )

    def test_the_thresholds_are_those_of_the_analysis(self):
        failure, latency = verify(outage(ACTED)).results[0]["signals"]
        self.assertEqual(
            failure["threshold"],
            CONFIG.sli_policy.regression_threshold(
                "failure_rate", failure["baseline_value"]
            ),
        )
        self.assertAlmostEqual(latency["threshold"], 150, delta=1)

    def test_a_lasting_regression_is_only_final_at_the_limit(self):
        for metric in ("failure_rate", "latency"):
            with self.subTest(metric=metric):
                queue = verify(outage(metric=metric))
                self.assertEqual(
                    [item["verdict"] for item in queue.results], ["NOT_RECOVERED"] * 6
                )
                self.assertEqual(
                    queue.results[-1]["observed_period"]["end"], format_time(LAST_END)
                )

    def test_a_late_recovery_needs_a_whole_stable_period(self):
        queue = verify(outage(FIRST_END + timedelta(minutes=5)))
        self.assertEqual(
            [item["verdict"] for item in queue.results],
            ["NOT_RECOVERED", "INSUFFICIENT_DATA", "RECOVERED"],
        )
        self.assertIn("NO_STABLE_PERIOD", queue.results[1]["reason_codes"])

    def test_one_normal_sli_is_not_enough(self):
        telemetry = outage(ACTED, latency=step(100.0, 900.0, onset=ACTED.timestamp()))
        queue = verify(telemetry)
        self.assertEqual(queue.results[-1]["verdict"], "NOT_RECOVERED")
        self.assertEqual(
            [item["status"] for item in queue.results[-1]["signals"]],
            ["NORMAL", "DEGRADED"],
        )

    def test_any_breach_inside_the_period_postpones_the_verdict(self):
        spike = between(
            FIRST_END - timedelta(seconds=30),
            FIRST_END + timedelta(seconds=15),
            step(0.4, 0.4),
            step(0.001, 0.4, until=ACTED.timestamp()),
        )
        queue = verify(outage(failure_rate=spike))
        self.assertEqual(
            [item["verdict"] for item in queue.results],
            ["INSUFFICIENT_DATA", "INSUFFICIENT_DATA", "RECOVERED"],
        )

        def flapping(timestamp):
            return 0.4 if int(timestamp) // 15 % 2 else 0.001

        always = between(ACTED, LAST_END + STABLE, flapping, step(0.001, 0.4))
        self.assert_never_recovered(verify(outage(failure_rate=always)), "NO_STABLE_PERIOD")

    def test_silence_is_never_a_recovery(self):
        recovered = {name: value for (service, name), value in outage(ACTED).items()
                     if service == "storefront"}
        cases = [
            ({"qps": step(20.0, 0.0, onset=ACTED.timestamp())}, "LOW_TRAFFIC"),
            (dict.fromkeys(("qps", "latency", "failure_rate")), "MISSING_TRAFFIC_SERIES"),
            *(
                ({name: until(recovered[name], ACTED.timestamp())}, "TOO_FEW_INCIDENT_SAMPLES")
                for name in ("qps", "latency", "failure_rate")
            ),
        ]
        for changes, reason in cases:
            with self.subTest(changed=list(changes), reason=reason):
                queue = verify(outage(**{**recovered, **changes}))
                self.assert_never_recovered(queue, reason)

    def test_a_rate_that_outlives_its_traffic_is_not_a_recovery(self):
        # Half a minute after the last request, rate(...[2m]) is still above half.
        for name, recent, reason in (
            ("stopped", lambda _: 0.0, "TRAFFIC_LOST_BEFORE_END"),
            ("not measured", lambda _: None, "RECENT_TRAFFIC_UNCONFIRMED"),
        ):
            with self.subTest(name):
                prometheus = FakePrometheus(CONFIG, outage(ACTED, recent_traffic=recent))
                queue = verify(None, client=prometheus)
                self.assert_never_recovered(queue, reason)
                for item in queue.results:
                    self.assertEqual(
                        [signal["status"] for signal in item["signals"]],
                        ["INSUFFICIENT_DATA"] * 2,
                    )

    def test_only_the_end_of_the_period_shows_recent_traffic(self):
        # Requests stop at the end of the first period and return right after it.
        paused = between(
            FIRST_END - timedelta(seconds=45),
            FIRST_END + timedelta(seconds=1),
            step(0.0, 0.0),
            step(20.0, 20.0),
        )
        prometheus = FakePrometheus(CONFIG, outage(ACTED, recent_traffic=paused))
        queue = verify(None, client=prometheus)
        self.assertEqual(
            [item["verdict"] for item in queue.results],
            ["INSUFFICIENT_DATA", "RECOVERED"],
        )
        ends = [end for start, end in prometheus.windows if start == end]
        self.assertEqual(ends, [format_time(FIRST_END), format_time(FIRST_END + STABLE)])

    def test_less_traffic_is_still_traffic(self):
        queue = verify(outage(ACTED, recent_traffic=step(0.05, 0.05)))
        self.assertEqual(queue.results[0]["verdict"], "RECOVERED")

    def test_lost_traffic_does_not_hide_a_regression(self):
        queue = verify(outage(recent_traffic=lambda _: 0.0))
        self.assertEqual({item["verdict"] for item in queue.results}, {"NOT_RECOVERED"})

    def test_a_warning_or_a_failure_of_the_last_query_is_not_a_recovery(self):
        class Last(FakePrometheus):
            error = None

            def query_range(self, expression, *, start, end, **options):
                result = super().query_range(expression, start=start, end=end, **options)
                if start != end:
                    return result
                if self.error is not None:
                    raise self.error("offline")
                return replace(result, warnings=("partial",))

        client = Last(CONFIG, outage(ACTED))
        self.assert_never_recovered(verify(None, client=client), "PROMETHEUS_WARNING")
        for client.error in (RetryableProviderError, PermanentProviderError):
            queue = verify(None, client=client)
            self.assert_never_recovered(queue, "TELEMETRY_UNAVAILABLE")

    def test_an_adapter_that_hides_its_range_must_declare_recent_traffic(self):
        def adapter(**queries):
            return replace(CONFIG, query_spec=replace(CONFIG.query_spec, **queries))

        recorded = {"qps_template": "storefront:requests:rate2m{{scope}}"}
        hidden = verify(outage(ACTED), config=adapter(**recorded))
        self.assert_never_recovered(hidden, "RECENT_TRAFFIC_UNCONFIRMED")
        declared = adapter(
            **recorded, recent_traffic_template="sum(rate(requests{{scope}}[3m]))"
        )
        self.assertEqual(declared.query_spec.longest_range_seconds, 180)
        for recent, verdict in ((20.0, "RECOVERED"), (0.0, "INSUFFICIENT_DATA")):
            queue = verify(
                outage(ACTED, recent_traffic=step(recent, recent)), config=declared
            )
            self.assertEqual(queue.results[-1]["verdict"], verdict)
        with self.assertRaisesRegex(ValueError, "scope"):
            adapter(recent_traffic_template="sum(rate(requests[45s]))")

    def test_only_a_rate_of_raw_samples_is_narrowed(self):
        selector = 'requests{route=~"/a[5m]/{id}",{scope}}'
        self.assertEqual(
            recent_rate_template(f"sum by (route) (rate({selector}[2m]))"),
            f"sum by (route) ((rate({selector}[45s]) or (rate({selector}[1m])"
            f" and present_over_time({selector}[30s]))))",
        )
        for template in (
            "requests:rate2m{{scope}}",
            "avg_over_time(requests:rate2m{{scope}}[2m])",
            "rate(requests{{scope}}[2m] offset 5m)",
            "rate(requests{{scope}}[2m] @ end())",
            "max_over_time(rate(requests{{scope}}[2m])[5m:15s])",
            "rate(requests{{scope}}[2m]) or requests:rate2m{{scope}}",
            "rate(requests{{scope}}[2m]) + avg_over_time(other{{scope}}[2m])",
        ):
            with self.subTest(template):
                self.assertIsNone(recent_rate_template(template))

    def test_a_short_or_interrupted_observation_is_not_enough(self):
        healthy = step(0.001, 0.4, until=ACTED.timestamp())

        def gap(first, last):
            return between(first, last, lambda _: None, healthy)

        for name, hole in (
            ("only two minutes", (ACTED, FIRST_END - timedelta(minutes=2))),
            ("a gap", (SETTLED + timedelta(minutes=4), SETTLED + timedelta(minutes=6))),
            ("the end is missing", (FIRST_END - timedelta(minutes=1), FIRST_END + STABLE)),
        ):
            with self.subTest(name):
                queue = verify(outage(failure_rate=gap(*hole)))
                self.assertEqual(queue.results[0]["verdict"], "INSUFFICIENT_DATA")

    def test_without_a_baseline_nothing_is_judged(self):
        def recent(function):
            return lambda timestamp: (
                function(timestamp) if timestamp >= FIRED_AT.timestamp() else None
            )

        telemetry = {key: recent(value) for key, value in outage(ACTED).items()}
        self.assert_never_recovered(verify(telemetry), "NO_USABLE_BASELINE")

    def test_data_from_before_the_action_is_never_used(self):
        # Healthy until the settling time ends, and failing from then on.
        relapse = step(0.001, 0.4, onset=SETTLED.timestamp())
        prometheus = FakePrometheus(CONFIG, outage(failure_rate=relapse))
        queue = verify(None, client=prometheus)
        self.assertEqual(
            {item["verdict"] for item in queue.results}, {"NOT_RECOVERED"}
        )
        incident_start = incident()["window"]["incident_start"]
        for start, end in prometheus.windows:
            self.assertTrue(
                start >= format_time(SETTLED) or end < incident_start, (start, end)
            )

    def test_the_settling_time_covers_the_range_of_the_queries(self):
        self.assertEqual(CONFIG.query_spec.longest_range_seconds, 120)
        wide = replace(
            CONFIG,
            query_spec=replace(
                CONFIG.query_spec, qps_template="sum(rate(requests{{scope}}[1h30m]))"
            ),
        )
        self.assertEqual(wide.query_spec.longest_range_seconds, 5400)

    def test_another_service_changes_nothing_and_is_never_asked_for(self):
        prometheus = FakePrometheus(
            CONFIG, outage(service="payments", failure_rate=step(
                0.001, 0.4, until=ACTED.timestamp()))
        )
        self.assertEqual(
            verify(None, client=prometheus).results[-1]["verdict"], "RECOVERED"
        )
        for expression in prometheus.expressions:
            self.assertIn('service="storefront"', expression)
            self.assertIn('route="POST /orders"', expression)
            self.assertNotIn("payments", expression)

    def test_an_answer_about_another_service_is_refused(self):
        class Confused(FakePrometheus):
            def query_range(self, expression, **options):
                result = super().query_range(expression, **options)
                (series,) = result.series
                return PrometheusRangeResult(
                    ({**series, "metric": {**series["metric"], "service": "payments"}},)
                )

        queue = verify(None, client=Confused(CONFIG, outage(ACTED)))
        self.assert_never_recovered(queue, "TELEMETRY_UNAVAILABLE")

    def test_an_incident_without_a_bound_sli_ends_at_once(self):
        for labels in (
            {"krca_profile": ""},
            {"krca_profile": "unknown"},
            {"service": "payments"},
            {"operation": "GET /health"},
            {"namespace": "staging"},
        ):
            with self.subTest(labels=labels):
                queue = verify(outage(ACTED), document=incident(**labels))
                (result,) = queue.results
                self.assertEqual(result["reason_codes"], ["NO_SLI_BINDING"])
                self.assertIsNone(result["entrypoint"])

    def test_the_next_action_ends_the_observation(self):
        early = verify(outage(ACTED), next_action_at=FIRST_END - timedelta(seconds=1))
        self.assertEqual(early.results[0]["reason_codes"], ["NEXT_ACTION_TOO_SOON"])
        later = FIRST_END + timedelta(minutes=5)
        queue = verify(outage(later), next_action_at=later)
        self.assertEqual(
            [item["verdict"] for item in queue.results], ["NOT_RECOVERED"]
        )

    def test_a_worker_that_starts_late_finds_the_same(self):
        telemetry = outage(FIRST_END + timedelta(minutes=5))
        self.assertEqual(
            verify(telemetry).results,
            verify(telemetry, now=ACTED + timedelta(days=1)).results,
        )

    def test_a_warning_or_a_failing_query_is_not_a_recovery(self):
        class Warned(FakePrometheus):
            def query_range(self, expression, **options):
                return replace(
                    super().query_range(expression, **options), warnings=("partial",)
                )

        queue = verify(None, client=Warned(CONFIG, outage(ACTED)))
        self.assert_never_recovered(queue, "PROMETHEUS_WARNING")

        class Failing(FakePrometheus):
            error, failures, calls = RetryableProviderError, 10**6, 0

            def query_range(self, expression, **options):
                self.calls += 1
                if self.calls <= self.failures:
                    raise self.error("offline")
                return super().query_range(expression, **options)

        client = Failing(CONFIG, outage(ACTED))
        self.assert_never_recovered(verify(None, client=client), "TELEMETRY_UNAVAILABLE")
        self.assertEqual(client.calls, 6 * MAXIMUM_ATTEMPTS)
        client = Failing(CONFIG, outage(ACTED))
        client.failures = 2
        (result,) = verify(None, client=client).results
        self.assertEqual(result["verdict"], "RECOVERED")
        client = Failing(CONFIG, outage(ACTED))
        client.error = PermanentProviderError
        self.assert_never_recovered(verify(None, client=client), "TELEMETRY_UNAVAILABLE")
        self.assertEqual(client.calls, 6)

    def test_changed_settings_never_reach_back_or_read_a_period_again(self):
        minutes = lambda value: timedelta(minutes=value)
        wide_settling = replace(
            CONFIG, sli_policy=replace(CONFIG.sli_policy, onset_lead_seconds=600)
        )
        longer = RecoveryPolicy(1200, 3600)
        for name, stored, config, policy, start, end in (
            ("longer, first", 10, CONFIG, longer, 0, 20),
            ("longer, on the grid", 40, CONFIG, longer, 20, 40),
            ("longer, off the grid", 30, CONFIG, longer, 20, 40),
            ("shorter", 25, CONFIG, RecoveryPolicy(), 20, 30),
            ("settling, first", 10, wide_settling, RecoveryPolicy(), 5, 15),
            ("settling, later", 20, wide_settling, RecoveryPolicy(), 15, 25),
            ("unchanged", 20, CONFIG, RecoveryPolicy(), 10, 20),
        ):
            with self.subTest(name):
                queue = OneClaim()
                # The last attempts were spent on the period of the old settings.
                queue.claim = replace(
                    queue.claim,
                    window_end=SETTLED + minutes(stored),
                    attempt_count=MAXIMUM_ATTEMPTS if stored != end else 0,
                )
                queue.available_at = SETTLED + minutes(stored) + INGESTION_DELAY
                clock = {"now": queue.available_at}
                prometheus = FakePrometheus(config, outage(ACTED))
                verifier = RecoveryVerifier(
                    queue,
                    prometheus,
                    config,
                    incident_runtime._selected_krca_profile,
                    worker_id="recovery-test",
                    lease_duration=LEASE,
                    policy=policy,
                    clock=lambda: clock["now"],
                )
                if stored != end:
                    self.assertEqual(verifier.process_one()["status"], "SCHEDULED")
                    self.assertEqual(prometheus.windows, [])
                    due = SETTLED + minutes(end) + INGESTION_DELAY
                    self.assertEqual(queue.available_at, max(due, clock["now"]))
                    clock["now"] = queue.available_at
                verifier.process_one()
                (result,) = queue.results
                self.assertEqual(result["verdict"], "RECOVERED", result)
                self.assertEqual(
                    result["observed_period"],
                    {
                        "start": format_time(SETTLED + minutes(start)),
                        "end": format_time(SETTLED + minutes(end)),
                    },
                )
                earliest = format_time(SETTLED + minutes(start))
                fired = incident()["window"]["incident_start"]
                for first, last in prometheus.windows:
                    self.assertTrue(first >= earliest or last < fired, (first, last))

    def test_changed_settings_without_room_for_a_period_end_the_wait(self):
        queue = OneClaim()
        queue.claim = replace(queue.claim, window_end=LAST_END)
        prometheus = FakePrometheus(CONFIG, outage(ACTED))
        RecoveryVerifier(
            queue,
            prometheus,
            CONFIG,
            incident_runtime._selected_krca_profile,
            worker_id="recovery-test",
            lease_duration=LEASE,
            policy=RecoveryPolicy(1000, 3600),
            clock=lambda: LAST_END + INGESTION_DELAY,
        ).process_one()
        self.assertEqual(
            queue.results[-1]["reason_codes"], ["OBSERVATION_TIME_EXCEEDED"]
        )
        self.assertEqual(prometheus.windows, [])

    def test_settings_that_cannot_judge_anything_are_refused(self):
        for arguments in ((59, 3600), (600, 599), (600, 86401)):
            with self.subTest(arguments), self.assertRaises(ValueError):
                RecoveryPolicy(*arguments)


class PrometheusHTTPTests(unittest.TestCase):
    """The real client against the wire format of Prometheus."""

    def serve(self, telemetry):
        prometheus = FakePrometheus(CONFIG, telemetry)
        requests = self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = {key: value[0] for key, value in parse_qs(url.query).items()}
                requests.append((self.command, url.path))
                result = prometheus.query_range(
                    query["query"],
                    start=query["start"],
                    end=query["end"],
                    step_seconds=int(query["step"][:-1]),
                    timeout_seconds=1,
                )
                body = json.dumps(
                    {
                        "status": "success",
                        "data": {"resultType": "matrix", "result": list(result.series)},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_each_verdict_over_http(self):
        for telemetry, verdict in (
            (outage(ACTED), "RECOVERED"),
            (outage(), "NOT_RECOVERED"),
            ({}, "INSUFFICIENT_DATA"),
        ):
            with self.subTest(verdict):
                client = PrometheusHTTPAPI(self.serve(telemetry))
                self.assertEqual(
                    verify(None, client=client).results[-1]["verdict"], verdict
                )
                self.assertEqual(set(self.requests), {("GET", "/api/v1/query_range")})


class RuntimeOptInTests(unittest.TestCase):
    def config(self, **settings):
        environment = {
            **service_environment("incident-worker"),
            "INCIDENT_WORKER_KRCA_CONFIG": str(ADAPTER),
            "INCIDENT_WORKER_CLUSTER_ID": CONFIG.cluster_id,
            "INCIDENT_WORKER_TARGET_NAMESPACE": CONFIG.namespace,
            **settings,
        }
        with patch.dict(os.environ, environment, clear=True):
            return incident_runtime.IncidentWorkerRuntimeConfig.from_environment()

    def build(self, config):
        with patch.multiple(
            incident_runtime,
            _postgres_connection_factory=lambda config: None,
            apply_migrations=lambda factory: None,
        ):
            return incident_runtime.build_worker(config)

    def test_the_shipped_settings_verify_nothing(self):
        self.assertIsNone(self.build(self.config())._recovery)

    def test_the_switch_adds_the_verifier(self):
        worker = self.build(
            self.config(
                INCIDENT_WORKER_RECOVERY_VERIFICATION_ENABLED="true",
                INCIDENT_WORKER_RECOVERY_STABLE_SECONDS="300",
            )
        )
        self.assertEqual(worker._recovery._policy, RecoveryPolicy(300, 3600))
        with self.assertRaisesRegex(ValueError, "service adapter"):
            self.build(
                self.config(
                    INCIDENT_WORKER_RECOVERY_VERIFICATION_ENABLED="true",
                    INCIDENT_WORKER_KRCA_CONFIG=str(
                        ROOT / "config/online-boutique-krca.yaml"
                    ),
                    **self.boutique(),
                )
            )

    @staticmethod
    def boutique():
        config = yaml.safe_load(
            (ROOT / "config/online-boutique-krca.yaml").read_text(encoding="utf-8")
        )
        return {
            "INCIDENT_WORKER_CLUSTER_ID": config["cluster_id"],
            "INCIDENT_WORKER_TARGET_NAMESPACE": config["namespace"],
        }


class DraftTests(unittest.TestCase):
    def test_a_draft_is_refused_until_someone_reviewed_it(self):
        example = json.loads(
            (ROOT / "contracts/examples/incident-memory.example.json").read_text("utf-8")
        )
        action = {"description": "Restarted storefront", "detail": "d" * 250}
        history = [
            {
                "action": action,
                "retraction": None,
                "verification": {"verdict": item["verdict"], "checks": [item]},
            }
            for telemetry in (outage(ACTED), outage(), {})
            for item in verify(telemetry).results[-1:]
        ]
        history.append({**history[0], "retraction": {"by": "me"}})
        history.append(
            {
                "action": {"description": "Scaled out"},
                "retraction": None,
                "verification": {"verdict": None, "checks": []},
            }
        )
        draft = draft_past_actions(history)
        self.assertEqual(len(draft["actions"]), 4)
        self.assertTrue(draft["review_required"])
        for item in draft["actions"][:3]:
            self.assertTrue(item["detail"].endswith("not proof of cause."), item)
        self.assertIn("RECOVERED", draft["actions"][0]["detail"])
        self.assertIn("not finished", draft["actions"][3]["detail"])
        now = NOW + timedelta(days=30)
        with self.assertRaises(ContractViolation):
            validate_past_incident({**example, "actions": draft["actions"]}, now=now)
        reviewed = [{**item, "result": "partial"} for item in draft["actions"]]
        validate_past_incident({**example, "actions": reviewed}, now=now)


@unittest.skipUnless(
    os.environ.get("POSTGRES_TEST_DSN"),
    "POSTGRES_TEST_DSN is required for PostgreSQL integration tests",
)
class PostgreSQLRecoveryTests(PrometheusHTTPTests):
    test_each_verdict_over_http = None

    def setUp(self):
        import psycopg

        self.dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = f"recovery_{uuid.uuid4().hex}"
        admin = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.options = f"-c search_path={schema}"
        self.connect = lambda: psycopg.connect(self.dsn, options=self.options)
        apply_migrations(self.connect)
        self.repository = PostgreSQLRecoveryRepository(self.connect)
        self.incident_id = (
            AlertmanagerIngestionService(PostgreSQLIncidentRepository(self.connect))
            .ingest(alert_payload(ERROR_ALERT), received_at=NOW)[0]
            .incident["incident_id"]
        )
        self.now = ACTED + timedelta(minutes=1)

    def query(self, statement, *parameters):
        with self.connect() as connection:
            cursor = connection.execute(statement, parameters)
            return cursor.fetchall() if cursor.description else None

    def record(self, at=ACTED, action="Restarted storefront", **changes):
        return self.repository.record(
            self.incident_id,
            **{
                "performed_at": format_time(at),
                "performed_by": "on-call-operator",
                "description": action,
                "now": max(self.now, at),
                **changes,
            },
        )

    def verifier(self, telemetry, **options):
        return RecoveryVerifier(
            self.repository,
            FakePrometheus(CONFIG, telemetry),
            CONFIG,
            incident_runtime._selected_krca_profile,
            worker_id="recovery-test",
            lease_duration=LEASE,
            clock=lambda: self.now,
            **options,
        )

    def run_until_idle(self, telemetry):
        records = []
        while record := self.verifier(telemetry).process_one():
            self.assertNotEqual(record["status"], "FAILED", record)
            records.append(record)
        return records

    def verifications(self):
        return [
            (item["verification"]["state"], item["verification"]["verdict"])
            for item in self.repository.history(self.incident_id)
        ]

    def claim(self):
        return self.repository.claim_next(
            namespace="bookstore", worker_id="w", now=self.now, lease_duration=LEASE
        )

    def test_a_repeated_command_records_once(self):
        first, second = self.record(), self.record()
        self.assertEqual((first["created"], second["created"]), (True, False))
        self.assertEqual(first["action"], second["action"])
        self.assertEqual(self.query("SELECT count(*) FROM recovery_verifications"), [(1,)])
        with self.assertRaisesRegex(ContractViolation, "another performed_by"):
            self.record(performed_by="someone-else")

    def test_simultaneous_commands_and_workers_act_once(self):
        with ThreadPoolExecutor(max_workers=6) as executor:
            records = list(executor.map(lambda _: self.record(), range(6)))
            claims = list(executor.map(lambda _: self.claim(), range(6)))
        self.assertEqual(sorted(item["created"] for item in records), [False] * 5 + [True])
        self.assertEqual(sum(item is not None for item in claims), 1)

    def test_impossible_or_secret_records_are_refused(self):
        for changes in (
            {"performed_at": format_time(FIRED_AT - timedelta(seconds=1))},
            {"performed_at": format_time(ACTED), "now": ACTED - timedelta(seconds=1)},
            {"performed_at": "2026-12-01T09:20:00"},
            {"performed_by": " "},
            {"detail": "x" * 251},
            {"description": "Set password=hunter22 again"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ContractViolation):
                self.record(**changes)
        with self.assertRaisesRegex(ContractViolation, "does not exist"):
            self.repository.history("inc-missing-0001")
        self.assertEqual(self.repository.history(self.incident_id), [])

    def test_a_check_waits_for_its_period_and_is_stored_once(self):
        self.record()
        telemetry = outage(ACTED)
        due = FIRST_END + INGESTION_DELAY
        self.assertEqual(
            [item["status"] for item in self.run_until_idle(telemetry)], ["SCHEDULED"]
        )
        self.now = due - timedelta(seconds=1)
        self.assertEqual(self.run_until_idle(telemetry), [])
        self.now = due
        self.assertEqual(
            [item["status"] for item in self.run_until_idle(telemetry)], ["PROCESSED"]
        )
        self.assertEqual(self.run_until_idle(telemetry), [])
        (entry,) = self.repository.history(self.incident_id)
        self.assertEqual(entry["verification"]["verdict"], "RECOVERED")
        self.assertEqual(len(entry["verification"]["checks"]), 1)

    def test_an_unfinished_regression_has_no_verdict_yet(self):
        self.record()
        self.now = FIRST_END + INGESTION_DELAY
        self.run_until_idle(outage())
        (entry,) = self.repository.history(self.incident_id)
        verification = entry["verification"]
        self.assertEqual((verification["state"], verification["verdict"]), ("READY", None))
        self.assertEqual(verification["checks"][0]["verdict"], "NOT_RECOVERED")
        self.now = LAST_END + INGESTION_DELAY
        self.run_until_idle(outage())
        self.assertEqual(self.verifications(), [("COMPLETED", "NOT_RECOVERED")])

    def test_only_one_worker_holds_a_check_and_a_stale_one_changes_nothing(self):
        self.record()
        self.now = LAST_END + INGESTION_DELAY
        stale = self.claim()
        self.assertIsNone(self.claim())
        self.now += LEASE
        self.assertEqual(self.claim().attempt_count, 2)
        with self.assertRaises(WorkLeaseLost):
            self.repository.postpone(
                stale,
                window_end=FIRST_END,
                available_at=self.now,
                now=self.now,
                failed=True,
            )
        # Workers that keep dying end in a check that says so.
        self.now += LEASE
        for _ in range(MAXIMUM_ATTEMPTS - 2):
            self.claim()
            self.now += LEASE
        records = self.run_until_idle(outage(ACTED))
        self.assertEqual(records[0]["reason_codes"], ["CHECK_INTERRUPTED"])
        self.assertEqual(self.verifications(), [("COMPLETED", "RECOVERED")])

    def test_workers_of_another_namespace_leave_it_alone(self):
        self.record()
        self.assertIsNone(
            self.repository.claim_next(
                namespace="staging", worker_id="w", now=self.now, lease_duration=LEASE
            )
        )

    def test_an_action_recorded_later_reopens_what_it_overlaps(self):
        self.record()
        telemetry = outage(ACTED)
        self.now = FIRST_END + INGESTION_DELAY
        self.run_until_idle(telemetry)
        self.assertEqual(self.verifications(), [("COMPLETED", "RECOVERED")])
        second = self.record(ACTED + timedelta(minutes=8), "Rolled back")["action"]
        self.now = LAST_END
        self.run_until_idle(telemetry)
        first, other = self.repository.history(self.incident_id)
        self.assertEqual(first["verification"]["verdict"], "INSUFFICIENT_DATA")
        self.assertEqual(
            [item["verdict"] for item in first["verification"]["checks"]],
            ["RECOVERED", "INSUFFICIENT_DATA"],
        )
        self.assertEqual(other["verification"]["verdict"], "RECOVERED")
        # Withdrawing it gives the first action its period back.
        self.repository.retract(
            second["action_id"], actor="me", reason="Never happened", now=self.now
        )
        self.run_until_idle(telemetry)
        self.assertEqual(
            self.verifications(), [("COMPLETED", "RECOVERED"), ("CANCELLED", None)]
        )
        with self.assertRaisesRegex(ContractViolation, "already retracted"):
            self.repository.retract(
                second["action_id"], actor="me", reason="Again", now=self.now
            )
        with self.assertRaisesRegex(ContractViolation, "was retracted"):
            self.record(ACTED + timedelta(minutes=8), "Rolled back")

    def test_an_action_recorded_during_a_check_takes_its_claim(self):
        self.record()
        self.now = FIRST_END + INGESTION_DELAY
        verifier = self.verifier(outage(ACTED))
        original = verifier._client.query_range
        recorded = []

        def query_range(*arguments, **options):
            if not recorded:
                recorded.append(self.record(ACTED + timedelta(minutes=8), "Rolled back"))
            return original(*arguments, **options)

        verifier._client.query_range = query_range
        self.assertEqual(verifier.process_one()["status"], "LEASE_LOST")
        self.assertEqual(self.query("SELECT count(*) FROM recovery_checks"), [(0,)])

    def test_a_later_action_keeps_an_earlier_verdict(self):
        self.record()
        self.now = FIRST_END + INGESTION_DELAY
        self.run_until_idle(outage(ACTED))
        self.record(FIRST_END, "Scaled out")
        self.assertEqual(
            self.verifications(), [("COMPLETED", "RECOVERED"), ("READY", None)]
        )

    def test_the_configured_worker_and_the_operator_commands(self):
        def run(*arguments):
            environment = {"PGOPTIONS": self.options, "POSTGRES_DSN": self.dsn}
            with patch.dict(os.environ, environment), contextlib.redirect_stdout(
                io.StringIO()
            ) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
                code = cli.main(arguments)
            return code, json.loads(output.getvalue()) if code == 0 else errors.getvalue()

        arguments = (
            "record", self.incident_id, "--at", format_time(ACTED), "--by", "me",
            "--action", "Restarted storefront", "--detail", "One replica at a time",
        )
        # The tool compares with the real clock, which may precede the fixture.
        with patch.object(cli, "datetime") as clock:
            clock.now.return_value = LAST_END
            code, recorded = run(*arguments)
            self.assertEqual((code, recorded["created"]), (0, True))
            self.assertFalse(run(*arguments)[1]["created"])
            self.assertEqual(run("record", "inc-missing-0001", *arguments[2:])[0], 1)

        config = RuntimeOptInTests().config(
            INCIDENT_WORKER_RECOVERY_VERIFICATION_ENABLED="true",
            PROMETHEUS_BASE_URL=self.serve(outage(ACTED)),
        )
        with patch.object(
            incident_runtime, "_postgres_connection_factory", lambda _: self.connect
        ):
            worker = incident_runtime.build_worker(config)
        # The Incident itself still comes first; its analysis is not the subject here.
        self.query("DELETE FROM incident_work_items")
        before = self.query("SELECT document FROM incidents")
        worker._clock = worker._recovery._clock = lambda: LAST_END
        result = worker.process_one()
        self.assertEqual(
            (result["status"], result["stage"], result["verdict"], result["reaped"]),
            ("PROCESSED", "RECOVERY", "RECOVERED", 0),
        )
        self.assertEqual(worker.process_one(), {"status": "IDLE", "reaped": 0})
        self.assertEqual(self.query("SELECT document FROM incidents"), before)

        shown = run("show", self.incident_id)[1]["actions"][0]
        self.assertEqual(shown["verification"]["verdict"], "RECOVERED")
        draft = run("export", self.incident_id)[1]
        self.assertIsNone(draft["actions"][0]["result"])
        self.assertTrue(
            re.match("One replica at a time SLI check RECOVERED", draft["actions"][0]["detail"])
        )
        # Exporting writes nothing, so a past case still needs its own command.
        self.assertEqual(self.query("SELECT count(*) FROM incident_memories"), [(0,)])
        action_id = recorded["action"]["action_id"]
        self.assertEqual(run("retract", action_id, "--by", "me", "--reason", "x")[0], 0)
        self.assertEqual(run("export", self.incident_id)[1]["actions"], [])


if __name__ == "__main__":
    unittest.main()
