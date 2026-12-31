import json
import os
import sys
import threading
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from incident_platform.active_investigation import investigate, make_planner_from_environment
from incident_platform.open_hypotheses import assess_open


class ActiveInvestigationTests(unittest.TestCase):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def row(self, key, evidence_id=None):
        subject, signal = key.split(":")
        return {
            "evidence_id": evidence_id or key,
            "service": "api",
            "subject": subject,
            "signal": signal,
            "source": "private-source",
            "at": self.now.isoformat(),
            "value": 2718,
            "baseline": 10,
        }

    def run_investigation(self, probes, assessor=None, **options):
        return investigate(
            service="api", start=self.now, end=self.now, probes=probes,
            assessor=assessor or Mock(return_value=[]), **options,
        )

    def test_model_selection_is_followed_by_an_independent_probe(self):
        probes = {key: Mock(return_value=[self.row(key)]) for key in
                  ("api:errors", "api:latency", "db:connections")}
        planner = Mock(return_value={
            "family": "performance", "subject": "api",
            "keys": ["api:latency", "api:latency"],
        })
        result = self.run_investigation(probes, planner=planner, max_probes=2)
        self.assertEqual(result["probe_keys"], ["api:latency", "db:connections"])
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(json.loads(json.dumps(result["steps"])), [
            {"family": "performance", "key": "api:latency", "method": "model",
             "outcome": "success"},
            {"family": None, "key": "db:connections", "method": "fallback",
             "outcome": "success"},
        ])
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["stop_reason"], "probe_budget")
        probes["api:errors"].assert_not_called()

    def test_bad_plan_falls_back_and_prior_only_changes_order(self):
        keys = ("api:errors", "db:latency")
        probes = {key: Mock(return_value=[self.row(key)]) for key in keys}
        planner = Mock(return_value={
            "family": "performance", "subject": "api",
            "keys": ["api:errors", "outside:secret"],
        })
        result = self.run_investigation(
            probes, prior_keys=("outside:secret", "db:latency", "db:latency"),
            planner=planner,
        )
        self.assertEqual(result["probe_keys"], ["db:latency", "api:errors"])
        self.assertEqual(result["stop_reason"], "probes_exhausted")
        planner.assert_called_once()
        for probe in probes.values():
            probe.assert_called_once()

    def test_plan_must_match_subject_of_first_key(self):
        planner = Mock(return_value={
            "family": "performance", "subject": "api",
            "keys": ["db:latency", "api:errors"],
        })
        result = self.run_investigation(
            {"api:errors": Mock(return_value=[]), "db:latency": Mock(return_value=[])},
            planner=planner,
        )
        planner.assert_called_once()
        self.assertEqual(result["probe_keys"], [])
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["steps"], [
            {"family": None, "key": key, "method": "fallback", "outcome": "missing"}
            for key in ("api:errors", "db:latency")
        ])

    def test_fallback_seeks_missing_signals(self):
        keys = ("api:errors", "api:latency", "api:saturation")
        probes = {key: Mock(return_value=[self.row(key)]) for key in keys}
        assessor = Mock(return_value=[{
            "family": "performance", "subject": "api", "level": "suspected",
            "missing_signals": ["saturation"], "explanation": "Needs saturation.",
        }])
        result = self.run_investigation(probes, assessor, max_probes=2)
        self.assertEqual(result["probe_keys"], ["api:errors", "api:saturation"])
        self.assertEqual(assessor.call_args.kwargs, {
            "service": "api", "start": self.now, "end": self.now,
        })

    def test_failure_and_conflicting_evidence_cannot_confirm(self):
        row = self.row("api:errors", "shared")
        probes = {
            "api:errors": Mock(return_value=[row, dict(row)]),
            "api:latency": Mock(return_value=[self.row("api:latency", "shared")]),
            "db:latency": Mock(side_effect=RuntimeError("collector failed")),
        }
        finding = {
            "family": "availability", "subject": "api", "level": "confirmed",
            "support_ids": ["shared"], "counter_ids": [], "missing_signals": [],
            "explanation": "Evidence indicates an outage.", "role": "direct",
        }
        result = self.run_investigation(probes, Mock(return_value=[finding]))
        self.assertEqual(result["observations"], [row])
        self.assertEqual(result["probe_keys"], ["api:errors"])
        self.assertEqual(result["rounds"], 3)
        self.assertEqual([step["outcome"] for step in result["steps"]],
                         ["success", "failure", "failure"])
        self.assertEqual(result["findings"][0]["level"], "likely")
        self.assertEqual(finding["level"], "confirmed")

    def test_deadline_stops_a_blocking_collector(self):
        release = threading.Event()
        next_probe = Mock(return_value=[])
        with patch("incident_platform.active_investigation._TIME_BUDGET_SECONDS", 0.05):
            try:
                result = self.run_investigation({
                    "api:errors": release.wait,
                    "db:latency": next_probe,
                })
            finally:
                release.set()
        self.assertEqual(result["stop_reason"], "time_budget")
        self.assertEqual(result["probe_keys"], [])
        self.assertEqual(result["steps"][0]["outcome"], "failure")
        next_probe.assert_not_called()

    def test_open_plan_reserves_support_and_refutation_before_fallback(self):
        keys = ("api:lag", "api:wait", "db:errors", "db:load")
        probes = {key: Mock(return_value=[self.row(key)]) for key in keys}
        proposal = {
            "title": "Worker delay", "subject": "api",
            "checks": [
                {"key": "api:lag", "expect": "rise", "role": "support"},
                {"key": "api:wait", "expect": "rise", "role": "support"},
                {"key": "db:errors", "expect": "rise", "role": "refute"},
            ],
        }
        planner = Mock(return_value={
            "family": "open", "subject": "api", "keys": list(keys[:3]), "proposal": proposal,
        })
        gate = Mock(wraps=assess_open)
        module = SimpleNamespace(assess_open=gate)
        with patch.dict(sys.modules, {"incident_platform.open_hypotheses": module}):
            result = self.run_investigation(probes, planner=planner, max_probes=3)
            self.assertEqual(result["probe_keys"], ["api:lag", "db:errors", "api:wait"])
            saved = result["proposals"]
            scope = dict(service="api", start=self.now, end=self.now, allowed_keys=keys)
            self.assertEqual(result["findings"], assess_open(saved, result["observations"], **scope))
            self.assertEqual(result["findings"][0]["title"], proposal["title"])
            self.assertEqual(gate.call_count, 2)
            gate.assert_called_with(saved, result["observations"], **scope)
            probes["db:load"].assert_not_called()
            planner.assert_called_once()
            for probe in probes.values():
                probe.reset_mock()
            def fail_on_evidence(proposals, observations, **scope):
                if observations:
                    raise ValueError("assessment failed")
                return assess_open(proposals, observations, **scope)

            gate.side_effect = fail_on_evidence
            registered = {"family": "performance", "subject": "api", "level": "suspected"}
            result = self.run_investigation(
                probes, Mock(return_value=[registered]), prior_proposals=saved, max_probes=2,
            )
            self.assertEqual(result["proposals"], [])
            self.assertEqual(result["findings"], [registered])
            result = self.run_investigation(
                probes, Mock(return_value=[registered]), prior_proposals=saved, max_probes=3,
            )
            self.assertEqual(result["probe_keys"], ["api:lag", "db:errors", "api:wait"])
            self.assertEqual(result["findings"], [registered])
            gate.side_effect = ValueError("admission failed")
            result = self.run_investigation(
                probes, Mock(return_value=[registered]), prior_proposals=saved, max_probes=3,
            )
            self.assertEqual(result["proposals"], [])
            self.assertEqual(result["findings"], [registered])
            self.assertTrue(all(step["family"] is None for step in result["steps"]))

    def test_open_plan_rejects_duplicate_and_unregistered_checks(self):
        probes = {key: Mock(return_value=[]) for key in ("api:lag", "db:errors")}
        for key in ("api:lag", "outside:secret"):
            with self.subTest(key=key):
                planner = Mock(return_value={
                    "family": "open", "subject": "api", "keys": ["api:lag", key],
                    "proposal": {
                        "title": "Worker delay", "subject": "api",
                        "checks": [
                            {"key": "api:lag", "expect": "rise", "role": "support"},
                            {"key": key, "expect": "rise", "role": "refute"},
                        ],
                    },
                })
                result = self.run_investigation(probes, planner=planner)
                self.assertEqual(result["proposals"], [])
                self.assertEqual([step["method"] for step in result["steps"]], ["fallback"] * 2)

    def test_gate_rejects_invalid_model_and_prior_proposals_before_execution(self):
        keys = ("api:lag", *(f"db:metric{i}" for i in range(6)))
        checks = [
            {"key": "api:lag", "expect": "rise", "role": "support"},
            *({"key": key, "expect": "rise", "role": "refute"} for key in keys[1:]),
        ]
        proposal = {"title": "Worker delay", "subject": "api", "checks": checks[:2]}
        invalid = [
            {**proposal, "title": title}
            for title in ("A", "A" + " b" * 32, "Worker_delay", "Token leak", "Verified delay")
        ] + [
            {**proposal, "checks": checks},
            {**proposal, "checks": [{**checks[0], "expect": "stable"}, checks[1]]},
        ]
        for candidate in invalid:
            plan = {
                "family": "open", "subject": "api", "proposal": candidate,
                "keys": [check["key"] for check in candidate["checks"]],
            }
            for options in ({"planner": Mock(return_value=plan)}, {"prior_proposals": [candidate]}):
                with self.subTest(title=candidate["title"], checks=candidate["checks"], path=tuple(options)):
                    result = self.run_investigation(
                        dict.fromkeys(keys, lambda: []), max_probes=len(keys), **options,
                    )
                    self.assertEqual(result["proposals"], [])
                    self.assertTrue(all(step["family"] is None for step in result["steps"]))

    def test_gate_skips_duplicate_titles_and_limits_saved_proposals(self):
        proposals = [
            {
                "title": title, "subject": f"worker{i}",
                "checks": [
                    {"key": f"worker{i}:lag", "expect": "rise", "role": "support"},
                    {"key": f"worker{i}:errors", "expect": "rise", "role": "refute"},
                ],
            }
            for i, title in enumerate(("Worker delay", "worker  delay", "Queue delay",
                                       "Request delay", "Network delay"))
        ]
        probes = {check["key"]: lambda: [] for proposal in proposals for check in proposal["checks"]}
        result = self.run_investigation(probes, prior_proposals=proposals, max_probes=len(probes))
        self.assertEqual(result["proposals"], [proposals[i] for i in (0, 2, 3)])
        self.assertEqual(sum(step["family"] == "open" for step in result["steps"]), 6)

    def test_environment_planner_sends_only_opaque_metadata(self):
        response = SimpleNamespace(content=[SimpleNamespace(
            type="text", text='{"family":"performance","subject":"0","keys":["0"]}',
        )])
        client = Mock()
        client.messages.create.return_value = response
        context = Mock()
        context.__enter__ = Mock(return_value=client)
        context.__exit__ = Mock(return_value=False)
        sdk = SimpleNamespace(Anthropic=Mock(return_value=context))
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(make_planner_from_environment())
        with patch.dict(os.environ, {
            "ACTIVE_INVESTIGATION_MODEL_ENABLED": "true", "ANTHROPIC_API_KEY": "fake",
        }), patch.dict(sys.modules, {"anthropic": sdk}):
            planner = make_planner_from_environment()
            result = planner({
                "remaining_keys": ["internal-prod:private-metric", "core-db:latency_ms"],
                "remaining_budget": 1,
                "observations": [self.row("api:errors")],
                "findings": [{
                    "family": "performance", "subject": "internal-prod",
                    "level": "suspected", "missing_signals": ["private-metric", "latency_ms"],
                    "explanation": "raw diagnosis",
                }],
            })
        self.assertEqual(result, {
            "family": "performance", "subject": "internal-prod",
            "keys": ["internal-prod:private-metric"],
        })
        payload = client.messages.create.call_args.kwargs["messages"][0]["content"]
        self.assertEqual(json.loads(payload), {
            "catalog": [
                {"key": "0", "subject": "0", "signal": "0"},
                {"key": "1", "subject": "1", "signal": "latency_ms"},
            ],
            "findings": [{
                "family": "performance", "subject": "0", "level": "suspected",
                "missing_signals": ["0", "latency_ms"],
            }],
            "remaining_budget": 1,
        })

        response.content[0].text = json.dumps({
            "family": "open", "subject": "0", "keys": ["0", "1"],
            "proposal": {
                "title": "Worker delay", "subject": "0",
                "checks": [
                    {"key": "0", "expect": "rise", "role": "support"},
                    {"key": "1", "expect": "fall", "role": "refute"},
                ],
            },
        })
        with patch.dict(sys.modules, {"anthropic": sdk}):
            result = planner({
                "remaining_keys": ["internal-prod:private-metric", "core-db:private-count"],
                "signal_hints": {
                    "internal-prod:private-metric": "worker_delay",
                    "core-db:private-count": "Unsafe Raw Label",
                },
                "direction_hints": {"internal-prod:another-private-metric": "rise"},
                "remaining_budget": 2,
                "findings": [],
            })
        self.assertEqual(result["proposal"], {
            "title": "Worker delay", "subject": "internal-prod",
            "checks": [
                {"key": "internal-prod:private-metric", "expect": "rise", "role": "support"},
                {"key": "core-db:private-count", "expect": "fall", "role": "refute"},
            ],
        })
        payload = json.loads(client.messages.create.call_args.kwargs["messages"][0]["content"])
        self.assertEqual(payload["catalog"], [
            {"key": "0", "subject": "0", "signal": "worker_delay"},
            {"key": "1", "subject": "1", "signal": "1"},
            {"key": "2", "subject": "0", "signal": "2", "available": False, "direction": "rise"},
        ])
