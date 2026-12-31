import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

from incident_platform.active_investigation import investigate
from incident_platform.investigation_calibration import ReviewedInvestigation
from incident_platform.investigation_runtime import _investigate
from incident_platform.learned_priority import LearnedPriority, learn_priority
from incident_platform.postgresql import apply_migrations
from incident_platform.probe_priority import ProbePriority

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
IDENTITY = dict(incident_id="current", environment="prod", cluster_id="cluster",
                namespace="shop", service="checkout", symptom="latency")
GOOD = "z-pool:utilization"
WRONG = "a-pool:utilization"
EXPLORE = "x:unmodeled"
SETTINGS = {"minimum_cases": 3}


def observation(key, at):
    subject, signal = key.split(":")
    return dict(evidence_id=subject, service="checkout", subject=subject, signal=signal,
                source="fixture", at=at.isoformat(), value=1, baseline=0)


def reviewed(number, *, age=2, elapsed=0):
    recorded = START - age * DAY
    observations = [observation(key, recorded - DAY) for key in (GOOD, WRONG)]
    return ReviewedInvestigation(
        f"case-{number}", "prod", "cluster", "shop", "checkout", "real", recorded,
        {
            "measurement": {"incident_started_at": (recorded - DAY).isoformat()},
            "observations": observations,
            "findings": [
                dict(family=family, level="likely", role="direct", subject=row["subject"],
                     support_ids=[row["evidence_id"]])
                for row, family in zip(observations, ("exhaustion", "saturation"))
            ],
            "steps": [
                dict(key=key, outcome="success", measured_probe_elapsed_seconds=elapsed)
                for key in (GOOD, WRONG)
            ],
        },
        confirmed_cause="family:exhaustion", cause_reviewed_at=recorded + DAY,
    )


class LearnedPriorityTests(unittest.TestCase):
    def learn(self, cases, settings=None, labels=None):
        with patch("incident_platform.learned_priority.load_history", return_value=(cases, {})):
            return learn_priority(SETTINGS if settings is None else settings,
                                  {} if labels is None else labels, IDENTITY,
                                  START, None, (GOOD, WRONG))

    def test_votes_are_bounded_deduplicated_and_decay_with_age_and_cost(self):
        fresh = [reviewed(i) for i in range(3)]
        weights = self.learn(fresh).weights
        self.assertGreater(weights[GOOD], 1)
        self.assertLessEqual(weights[GOOD], 1.2)
        self.assertLess(weights[WRONG], 1)
        self.assertGreaterEqual(weights[WRONG], 0.8)
        self.assertLess(self.learn([reviewed(i, age=40) for i in range(3)]).weights[GOOD], weights[GOOD])
        self.assertLess(self.learn([reviewed(i, elapsed=2) for i in range(3)]).weights[GOOD], weights[GOOD])
        self.assertEqual(self.learn(fresh[:1] * 4).weights, {})
        self.assertEqual(self.learn(fresh, labels={"synthetic": "true"}), None)

    def test_requires_exact_scope_review_and_post_change_incident(self):
        cases = [reviewed(i) for i in range(2)]
        invalid = [
            replace(reviewed(2), environment="stage"),
            replace(reviewed(3), cluster="other"),
            replace(reviewed(4), namespace="other"),
            replace(reviewed(5), service="other"),
            replace(reviewed(6), cohort="experiment"),
            replace(reviewed(7), cause_reviewed_at=START),
            replace(reviewed(8), cause_reviewed_at=None),
        ]
        self.assertEqual(self.learn(cases + invalid).reviewed_cases, 2)
        self.assertEqual(self.learn(cases + invalid).weights, {})
        changed = (START - 2.5 * DAY).isoformat()
        result = self.learn(cases + [reviewed(9)], {**SETTINGS, "architecture_changed_at": changed})
        self.assertEqual(result.reviewed_cases, 0)
        with patch("incident_platform.learned_priority.load_history") as load:
            unscoped = learn_priority(SETTINGS, {}, {**IDENTITY, "symptom": None},
                                      START, None, (GOOD, WRONG))
        self.assertEqual(unscoped.weights, {})
        load.assert_not_called()

    def test_refutations_help_only_when_successful_and_not_for_the_reviewed_cause(self):
        cases = [reviewed(i) for i in range(3)]
        for case in cases:
            finding = case.result["findings"][1]
            finding.update(level="rejected", counter_ids=finding.pop("support_ids"))
        self.assertGreater(self.learn(cases).weights[WRONG], 1)
        for case in cases:
            case.result["findings"][1]["family"] = "exhaustion"
        self.assertNotIn(WRONG, self.learn(cases).weights)
        for case in cases:
            case.result["findings"][1]["family"] = "saturation"
            case.result["steps"][1]["outcome"] = "failure"
        self.assertNotIn(WRONG, self.learn(cases).weights)

    def test_legacy_successful_checks_vote_only_when_linked_to_reviewed_evidence(self):
        cases = [reviewed(i) for i in range(3)]
        for case in cases:
            case.result.pop("steps")
            case.result["probe_keys"] = [GOOD, GOOD, WRONG]
            case.result["findings"].pop()
        weights = self.learn(cases).weights
        self.assertGreater(weights[GOOD], 1)
        self.assertNotIn(WRONG, weights)
        verified = [replace(case, verified_recovery=True) for case in cases]
        self.assertGreater(self.learn(verified).weights[GOOD], weights[GOOD])

    def test_family_weights_and_signal_reliability_require_repeated_cases(self):
        cases = [reviewed(i) for i in range(3)]
        for case in cases:
            case.result["steps"].append(dict(key=EXPLORE, outcome="missing"))
        with patch("incident_platform.learned_priority.load_history", return_value=(cases, {})):
            learned = learn_priority(SETTINGS, {}, IDENTITY, START, None, (GOOD, WRONG, EXPLORE))
        self.assertGreater(learned.family_weights["exhaustion"][GOOD], 1)
        self.assertLess(learned.family_weights["exhaustion"][WRONG], 1)
        self.assertGreater(learned.signal_reliability["utilization"], 1)
        self.assertLess(learned.signal_reliability["unmodeled"], 1)
        self.assertEqual(self.learn(cases[:2]).family_weights, {})
        self.assertEqual(self.learn(cases[:2]).signal_reliability, {})

    def test_order_changes_without_bypassing_exploration_cost_or_assessment(self):
        learned = self.learn([reviewed(i) for i in range(3)])
        probes = {key: (lambda key=key: [observation(key, START)]) for key in (WRONG, GOOD, EXPLORE)}
        arguments = dict(service="checkout", start=START, end=START + DAY, probes=probes,
                         priority_config={"enabled": True, "max_total_cost": 2},
                         assessor=lambda *args, **kwargs: [])
        baseline = investigate(**arguments)
        changed = investigate(**arguments, learned_priority=learned)
        self.assertEqual(baseline["probe_keys"], [EXPLORE, WRONG])
        self.assertEqual(changed["probe_keys"], [EXPLORE, GOOD])
        self.assertEqual(changed["stop_reason"], "cost_budget")
        self.assertEqual(changed["findings"], baseline["findings"])
        self.assertEqual(changed["priority_learning"]["estimated_total_cost"], 2)
        self.assertEqual(changed["priority_learning"]["successful_probes"], 2)

    def test_family_adjustment_changes_order_without_changing_information_gain(self):
        keys = [WRONG, GOOD]
        baseline = ProbePriority(keys, (), {}).rank(keys, {})
        family_hint = LearnedPriority({}, 3, family_weights={"exhaustion": {GOOD: 1.05}})
        adjusted = ProbePriority(keys, (), {}, family_hint).rank(keys, {})
        self.assertEqual(list(baseline), keys)
        self.assertEqual(list(adjusted), keys[::-1])
        self.assertEqual(adjusted, baseline)

    def test_runtime_opt_in_and_history_failure(self):
        history = Mock()
        history.get.return_value = None
        history.prior_keys.return_value = []
        history.prior_proposals.return_value = []
        labels = {key: IDENTITY[key] for key in ("environment", "cluster_id", "namespace")}
        incident = {
            "status": "REPORTED", "incident_id": "current", "alert": {"labels": labels},
            "window": {"incident_start": START.isoformat(), "incident_end": (START + DAY).isoformat()},
        }
        report = {"sli_assessment": {"entrypoint": {"service": "checkout"}, "sli_kind": "latency"}}
        priority = {"enabled": True, "max_total_cost": 1}
        config = {**labels, "services": {"checkout": {}}, "investigation": {"priority": priority}}
        probes = {key: (lambda key=key: [observation(key, START)]) for key in (WRONG, GOOD)}

        def run():
            _investigate(incident, report, config, "", None, False, history_factory=lambda _: history,
                         probe_factory=lambda *args, **kwargs: probes)
            return history.save.call_args.kwargs["result"]

        with patch("incident_platform.learned_priority.load_history",
                   return_value=([reviewed(i) for i in range(3)], {})) as load:
            self.assertEqual(run()["probe_keys"], [WRONG])
            load.assert_not_called()
            priority["learning"] = {"enabled": True, **SETTINGS}
            result = run()
            self.assertEqual(result["probe_keys"], [GOOD])
            self.assertEqual(result["priority_learning"]["reviewed_cases"], 3)
            self.assertNotIn(GOOD, result["priority_learning"])
            self.assertEqual(load.call_args.args[1].as_of, START)
            load.side_effect = RuntimeError("history unavailable")
            with self.assertLogs("incident_platform.investigation_runtime", level="WARNING"):
                self.assertEqual(run()["probe_keys"], [WRONG])


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires PostgreSQL")
class LearnedPriorityDatabaseTests(unittest.TestCase):
    def test_loads_only_point_in_time_real_same_scope_reviews(self):
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier(f"learned_priority_{uuid4().hex}")
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def connect():
            options = sql.SQL("-c search_path={}").format(schema).as_string()
            return psycopg.connect(dsn, options=options)

        apply_migrations(connect)
        cases = [reviewed(i) for i in range(7)]
        cases[3] = replace(cases[3], cause_reviewed_at=START)
        cases[4] = replace(cases[4], environment="stage")
        with connect() as db:
            for case in cases:
                label = {"verification_id": "experiment"} if case == cases[5] else {}
                db.execute(
                    "INSERT INTO incidents VALUES (%s,%s,'open',%s,%s,%s,%s)",
                    (case.incident_id, case.incident_id, case.recorded_at, case.recorded_at,
                     case.recorded_at, Jsonb({"alert": {"labels": label}})),
                )
                db.execute(
                    "INSERT INTO active_investigations VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (case.incident_id, case.environment, case.cluster, case.namespace,
                     case.service, "error_rate" if case == cases[6] else "latency",
                     case.recorded_at, Jsonb(case.result)),
                )
                revision = Jsonb({
                    "cluster_id": case.cluster, "namespace": case.namespace, "service": case.service,
                    "occurred_at": (case.recorded_at - DAY).isoformat(),
                    "reviewed_at": case.cause_reviewed_at.isoformat(),
                    "review_status": "approved", "confirmed_cause": case.confirmed_cause,
                    "outcome": "resolved",
                })
                db.execute(
                    "INSERT INTO incident_memories VALUES (%s,%s,1,'approved',%s,%s,%s,"
                    "%s,%s,'title','content',%s,%s)",
                    (case.incident_id, case.incident_id, case.cluster, case.namespace,
                     case.service, case.recorded_at - DAY, case.cause_reviewed_at,
                     "sha256:" + "a" * 64, revision),
                )
                db.execute(
                    "INSERT INTO incident_memory_revisions VALUES (%s,1,'RECORDED',"
                    "'operator',NULL,%s,%s)", (case.incident_id, case.cause_reviewed_at, revision),
                )

        learned = learn_priority(SETTINGS, {}, IDENTITY, START, connect, (GOOD, WRONG))
        self.assertEqual(learned.reviewed_cases, 3)
        self.assertGreater(learned.weights[GOOD], 1)
        self.assertLess(learned.weights[WRONG], 1)
        with connect() as db:
            db.execute("INSERT INTO recovery_actions VALUES "
                       "('action','case-0',%s,%s,'{}',NULL,NULL,NULL)", (START - DAY, START - DAY))
            db.execute(
                "INSERT INTO recovery_verifications (action_id, state, available_at, completed_at) "
                "VALUES ('action','COMPLETED',%s,%s)", (START - DAY, START),
            )
            db.execute(
                "INSERT INTO recovery_checks (action_id, checked_at, verdict, document) "
                "VALUES ('action',%s,'RECOVERED',%s)",
                (START, Jsonb({"entrypoint": {**IDENTITY, "service": "other"}})),
            )
        self.assertEqual(learn_priority(SETTINGS, {}, IDENTITY, START, connect, (GOOD, WRONG)), learned)
        with connect() as db:
            checked = START - timedelta(seconds=1)
            db.execute("UPDATE recovery_verifications SET completed_at = %s", (checked,))
            db.execute("UPDATE recovery_checks SET checked_at = %s", (checked,))
        self.assertEqual(learn_priority(SETTINGS, {}, IDENTITY, START, connect, (GOOD, WRONG)), learned)
        with connect() as db:
            db.execute("UPDATE recovery_checks SET document = %s", (Jsonb({"entrypoint": IDENTITY}),))
        verified = learn_priority(SETTINGS, {}, IDENTITY, START, connect, (GOOD, WRONG))
        self.assertGreater(verified.weights[GOOD], learned.weights[GOOD])
        self.assertEqual(verified.weights[WRONG], learned.weights[WRONG])
        with connect() as db:
            action_at = START - DAY
            db.execute("UPDATE recovery_checks SET verdict = 'NOT_RECOVERED', document = %s",
                       (Jsonb({"entrypoint": IDENTITY, "observed_period": {
                           "start": action_at.isoformat(), "end": checked.isoformat(),
                       }}),))
        unsuccessful = learn_priority(SETTINGS, {}, IDENTITY, START, connect, (GOOD, WRONG))
        self.assertLess(unsuccessful.weights[GOOD], learned.weights[GOOD])
        self.assertGreater(unsuccessful.weights[GOOD], 1)
        self.assertEqual(unsuccessful.weights[WRONG], learned.weights[WRONG])
