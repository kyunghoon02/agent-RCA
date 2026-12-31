from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock

from incident_platform.fault_localization import association_localization
from incident_platform.investigation_runtime import _investigate
from incident_platform.viewer_investigation import investigation_payload


START = datetime(2026, 8, 25, 3, tzinfo=timezone.utc)
END = START + timedelta(minutes=5)
SCOPE = {"environment": "prod", "cluster_id": "east", "namespace": "shop"}
EXPIRY = "cache:expiry_rate"
HITS = "cache:hit_rate"
TRAFFIC = "users:request_rate"
REGISTERED_FAMILIES = {
    "exhaustion", "saturation", "dependency", "regression",
    "contention", "traffic", "availability", "performance",
}


def proposal():
    return {
        "title": "Cache Stampede",
        "subject": "cache",
        "checks": [
            {"key": EXPIRY, "expect": "rise", "role": "support"},
            {"key": HITS, "expect": "fall", "role": "support"},
            {"key": TRAFFIC, "expect": "rise", "role": "refute"},
        ],
    }


def ranked_report(tied):
    entry = {"service": "checkout", "operation": "POST /checkout"}
    leaders = ["cache", "inventory"] if tied else ["cache"]
    assessment = {
        **SCOPE,
        "sli_kind": "latency",
        "entrypoint": entry,
        "outcome": "TIED_HOPS" if tied else "ASSOCIATED_HOP",
        "leading_services": leaders,
        "hops": [
            {
                "service": service, "operation": "GET /lookup", "status": "ASSOCIATED",
                "correlation": 0.9, "path": [entry], "evidence_ids": [f"sli-{service}"],
            }
            for service in leaders
        ],
    }
    return {
        "sli_assessment": assessment,
        "fault_localization": association_localization(
            assessment, {"state_paths": [], "source_entity": {}},
        ),
    }


def samples(service, key, source, offset, baseline, values):
    subject, signal = key.split(":")
    return [
        {
            "evidence_id": f"{signal}-{index}", "service": service,
            "subject": subject, "signal": signal, "source": source,
            "at": (START + timedelta(seconds=offset + index * 10)).isoformat(),
            "baseline": baseline, "value": value,
        }
        for index, value in enumerate(values)
    ]


class OpenInvestigationIntegrationTests(unittest.TestCase):
    def run_followup(self, *, traffic=(100, 102), hits=(0.42, 0.40), tied=False, prior=False):
        report = ranked_report(tied)
        self.assertEqual(
            [row["api"]["service"] for row in report["fault_localization"]["candidates"]
             if row["rank"] == 1],
            ["cache", "inventory"] if tied else ["cache"],
        )
        incident = {
            "incident_id": "inc-cache",
            "status": "REPORTED",
            "alert": {"labels": SCOPE},
            "window": {"incident_start": START.isoformat(), "incident_end": END.isoformat()},
        }
        config = {
            **SCOPE,
            "prefer_ranked_service": True,
            "services": {"checkout": [], "cache": [], "inventory": []},
        }
        prediction = proposal()
        history = Mock()
        history.get.return_value = None
        history.prior_keys.return_value = [HITS] if prior else []
        history.prior_proposals.return_value = [prediction] if prior else []
        events = []
        planner_states = []

        def plan(state):
            events.append("plan")
            planner_states.append(state)
            return {
                "family": "open", "subject": "cache",
                "keys": [EXPIRY, HITS, TRAFFIC], "proposal": prediction,
            }

        def build_probes(_, *, service, start, end, prometheus_url):
            self.assertEqual((start, end), (START, END))
            if service == "checkout":
                return {TRAFFIC: probe(TRAFFIC, samples(service, TRAFFIC, "edge", 20, 100, traffic))}
            series = {
                EXPIRY: samples(service, EXPIRY, "cache-metrics", 0, 10, (30, 32)),
                HITS: samples(service, HITS, "application-metrics", 20, 0.9, hits),
                TRAFFIC: samples(service, TRAFFIC, "edge", 20, 100, traffic),
            }
            return {key: probe(key, rows) for key, rows in series.items()}

        def probe(key, rows):
            def read():
                events.append(key)
                return rows

            return read

        connect = Mock(side_effect=AssertionError("database I/O is outside this fixture"))
        _investigate(
            incident, report, config, "http://unused.invalid", connect, not tied,
            history_factory=lambda _: history, probe_factory=build_probes,
            planner_factory=lambda: plan,
        )
        connect.assert_not_called()
        service = "checkout" if tied else "cache"
        identity = dict(SCOPE, incident_id="inc-cache", service=service, symptom="latency")
        history.prior_proposals.assert_called_once_with(**identity, before=START)
        history.prior_keys.assert_called_once_with(**identity, before=START)
        history.save.assert_called_once()
        result = history.save.call_args.kwargs["result"]
        history.save.assert_called_once_with(**identity, result=result)
        self.assertEqual(result["stop_reason"], "probes_exhausted")
        self.assertEqual({row["service"] for row in result["observations"]}, {service})
        viewer = investigation_payload("inc-cache", result)["investigation"]
        selection = dict(
            service=service, entrypoint="checkout", reason="entrypoint" if tied else "unique_leader",
        )
        self.assertEqual(result["selection"], selection)
        self.assertEqual(viewer["selection"], selection)
        self.assertEqual(
            set(viewer), {"selection", "findings", "observations", "stop_reason", "attribution"},
        )
        # The fixture reports association and upstream findings without evidence
        # of impact or a direct cause.
        self.assertEqual(viewer["attribution"], {
            "investigated_service": service,
            "affected_services": [],
            "cause_candidates": [],
        })
        self.assertEqual(viewer["stop_reason"], "probes_exhausted")
        self.assertEqual(viewer["observations"], result["observations"])
        registered = [row for row in result["findings"] if row["family"] != "open"]
        self.assertCountEqual([row["family"] for row in registered], REGISTERED_FAMILIES)
        self.assertEqual([row for row in viewer["findings"] if row["family"] != "open"], registered)
        if tied:
            self.assertEqual(events, [TRAFFIC])
            self.assertEqual(result["proposals"], [])
            self.assertEqual(viewer["findings"], registered)
            return None

        self.assertEqual(events, [EXPIRY, TRAFFIC, HITS] if prior else ["plan", EXPIRY, TRAFFIC, HITS])
        if prior:
            self.assertEqual(planner_states, [])
        else:
            (state,) = planner_states
            self.assertEqual(state["rounds"], 0)
            self.assertEqual(state["direction_hints"], {})
            self.assertCountEqual(state["remaining_keys"], [EXPIRY, HITS, TRAFFIC])
        (stored_prediction,) = result["proposals"]
        self.assertEqual(stored_prediction["title"], prediction["title"])
        self.assertEqual(stored_prediction["subject"], prediction["subject"])
        self.assertCountEqual(stored_prediction["checks"], prediction["checks"])
        (finding,) = [row for row in result["findings"] if row["family"] == "open"]
        self.assertIn(finding, viewer["findings"])
        self.assertEqual(finding["title"], "Cache Stampede")
        self.assertEqual(finding["subject"], "cache")
        self.assertEqual(finding["role"], "upstream")
        self.assertIn("Causation remains unconfirmed.", finding["explanation"])
        return finding

    def test_unique_cache_leader_with_independent_corroboration_is_likely(self):
        finding = self.run_followup()
        self.assertEqual(finding["level"], "likely")
        self.assertEqual(finding["support_ids"], ["expiry_rate-0", "expiry_rate-1", "hit_rate-0", "hit_rate-1"])
        self.assertEqual(finding["counter_ids"], [])
        self.assertEqual(finding["missing_signals"], [])

    def test_independent_traffic_rise_rejects_the_model_proposal(self):
        finding = self.run_followup(traffic=(160, 170))
        self.assertEqual(finding["level"], "rejected")
        self.assertEqual(finding["counter_ids"], ["request_rate-0", "request_rate-1"])
        self.assertEqual(finding["missing_signals"], [])

    def test_missing_hit_rate_keeps_the_proposal_suspected(self):
        finding = self.run_followup(hits=())
        self.assertEqual(finding["level"], "suspected")
        self.assertEqual(finding["support_ids"], ["expiry_rate-0", "expiry_rate-1"])
        self.assertEqual(finding["counter_ids"], [])
        self.assertEqual(finding["missing_signals"], [HITS])

    def test_tied_ranking_investigates_checkout(self):
        self.run_followup(tied=True)

    def test_stable_current_hit_rate_rejects_a_prior_support_prediction(self):
        finding = self.run_followup(hits=(0.90, 0.91), prior=True)
        self.assertEqual(finding["level"], "rejected")
        self.assertEqual(finding["support_ids"], ["expiry_rate-0", "expiry_rate-1"])
        self.assertEqual(finding["counter_ids"], ["hit_rate-0", "hit_rate-1"])
        self.assertEqual(finding["missing_signals"], [HITS])
