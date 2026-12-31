import io
import json
import os
from contextlib import redirect_stdout
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from tools.evaluate_investigation_history import main

from incident_platform.investigation_calibration import (
    DowngradePolicy, HistoryScope, ReviewedInvestigation, calibrate_finding,
    evaluate_history, load_history,
)
from incident_platform.postgresql import apply_migrations
from tests.test_hypothesis_gate import exhaustion, results

T0 = datetime(2026, 7, 1, tzinfo=UTC)
DAY = timedelta(days=1)
FINDING = {"subject": "connection_pool", "title": "Pool exhausted", "level": "confirmed",
           "role": "upstream", "support_ids": ["pool-evidence"]}
OBSERVATION = {"evidence_id": "pool-evidence", "subject": "connection_pool", "service": "db"}
CASE = ReviewedInvestigation(
    "i1", "prod", "cluster", "shop", "db", "real", T0,
    {"findings": [FINDING], "observations": [OBSERVATION]},
    "db", T0 + DAY, "title:Pool exhausted", T0 + DAY,
)


class CalibrationTests(unittest.TestCase):
    def test_metrics_and_paired_inputs(self):
        missing = replace(CASE, incident_id="i2", result={"findings": []})
        wrong = replace(CASE, incident_id="i3", confirmed_service="api", confirmed_cause=None)
        experiment = replace(CASE, incident_id="i4", cohort="experiment")
        external = {
            "manual": {
                "i1": {"input_as_of": T0.isoformat(), "result": {
                    "findings": [{**FINDING, "service": "api"}],
                    "measurement": {
                        "incident_started_at": (T0 - 3 * DAY).isoformat(),
                        "detected_at": (T0 - DAY).isoformat(),
                        "identified_at": T0.isoformat(), "cost_usd": 0,
                    },
                }},
                "i2": {"input_as_of": (T0 + DAY).isoformat(), "result": {}},
            },
            "model_without_results": {},
        }
        experimental, real = evaluate_history([CASE, wrong, missing, experiment], external)
        self.assertEqual(experimental["stored"]["cases"], 1)
        service = real["stored"]["targets"]["confirmed_service"]
        self.assertEqual(service["top1"]["rate"], 1 / 3)
        self.assertEqual(service["coverage"]["rate"], 2 / 3)
        self.assertEqual(service["false_confirmation"]["rate"], 1 / 2)
        self.assertEqual(real["stored"]["targets"]["confirmed_cause"]["unreviewed"], 1)
        self.assertIsNone(real["stored"]["measurements"]["cost_usd"]["mean"])
        paired = real["comparisons"]["manual"]
        self.assertEqual(paired["incident_ids"], ["i1"])
        self.assertEqual(paired["rejected"], {"invalid_input_cutoff": 1})
        self.assertEqual(paired["external"]["targets"]["confirmed_service"]["top1"]["rate"], 0)
        self.assertEqual(paired["external"]["targets"]["confirmed_service"]["coverage"]["rate"], 1)
        self.assertEqual(paired["external"]["targets"]["confirmed_service"]["false_confirmation"]["n"], 0)
        self.assertEqual(paired["external"]["targets"]["confirmed_cause"]["top1"]["rate"], 1)
        self.assertEqual(paired["external"]["measurements"], {
            "mttd_seconds": {"n": 1, "mean": 172800},
            "mtti_seconds": {"n": 1, "mean": 86400},
            "cost_usd": {"n": 1, "mean": 0},
        })
        self.assertIsNone(real["comparisons"]["model_without_results"]["external"])

    def test_external_requires_explicit_service_and_stored_fallback_requires_matching_support(self):
        implicit = {"input_as_of": T0.isoformat(), "result": CASE.result}
        mismatched = replace(CASE, result={**CASE.result, "observations": [
            {**OBSERVATION, "service": "other"},
            {**OBSERVATION, "subject": "unrelated_pool"},
        ]})
        report, = evaluate_history([mismatched], {"implicit": {"i1": implicit}})
        for metrics in (report["stored"], report["comparisons"]["implicit"]["external"]):
            self.assertEqual(metrics["targets"]["confirmed_service"]["coverage"]["numerator"], 0)
            self.assertEqual(metrics["targets"]["confirmed_cause"]["top1"]["numerator"], 1)

    def test_cross_service_uses_rank_without_promoting_local_confirmations(self):
        services = [
            {"service": "db", "rank": 1, "role": "possible_independent_origin",
             "findings": [FINDING]},
            {"service": "api", "rank": 1},
            {"service": "cache", "rank": 3},
            {"service": "worker", "rank": 3},
        ]
        for truth, top3 in (("db", 1), ("api", 1), ("cache", 0), ("worker", 0)):
            for order in (services, list(reversed(services))):
                case = replace(CASE, confirmed_service=truth, result={
                    **CASE.result, "cross_service": {"services": order},
                })
                metrics = evaluate_history([case])[0]["stored"]["targets"]
                self.assertEqual(metrics["confirmed_service"]["top1"]["numerator"], 0)
                self.assertEqual(metrics["confirmed_service"]["top3"]["numerator"], top3)
                self.assertEqual(metrics["confirmed_service"]["false_confirmation"]["n"], 0)
                self.assertEqual(metrics["confirmed_cause"]["top1"]["numerator"], 1)

    def test_downgrade_requires_opt_in_and_enough_prior_same_scope_cases(self):
        current = replace(CASE, recorded_at=T0 + 2 * DAY)
        samples = [replace(CASE, incident_id=f"prior-{i}", confirmed_cause="title:Other")
                   for i in range(30)]
        policy = DowngradePolicy(enabled=True)
        later = replace(samples[-1], cause_reviewed_at=current.recorded_at)
        experiment = replace(samples[-1], cohort="experiment")
        self.assertIs(calibrate_finding(FINDING, current, samples), FINDING)
        for last in (later, experiment, samples[0], replace(samples[-1], service="elsewhere")):
            self.assertIs(calibrate_finding(FINDING, current, [*samples[:-1], last], policy), FINDING)
        self.assertEqual(calibrate_finding(FINDING, current, samples, policy)["level"], "suspected")
        self.assertEqual(FINDING["level"], "confirmed")
        unmarked_match = replace(samples[-1], confirmed_cause=FINDING["title"])
        self.assertIs(calibrate_finding(FINDING, current, [*samples[:-1], unmarked_match], policy), FINDING)
        correct = [replace(sample, confirmed_cause=CASE.confirmed_cause) for sample in samples[:25]]
        self.assertIs(calibrate_finding(FINDING, current, [*correct, *samples[25:]], policy), FINDING)

    def test_registered_family_scoring_and_comparable_review_calibration(self):
        assessments = results(*exhaustion())
        finding = assessments["db.pool", "exhaustion"]
        self.assertNotIn("title", finding)
        case = replace(CASE, service="checkout", confirmed_service="checkout",
                       result={"findings": list(assessments.values()), "observations": exhaustion()},
                       confirmed_cause="exhaustion")
        metrics = evaluate_history([case])[0]["stored"]["targets"]
        self.assertEqual(metrics["confirmed_cause"]["top1"]["numerator"], 1)
        self.assertEqual(metrics["confirmed_service"]["top1"]["numerator"], 1)

        current = replace(case, recorded_at=T0 + 2 * DAY)
        policy = DowngradePolicy(enabled=True)
        wrong = [replace(case, incident_id=f"family-{i}", confirmed_cause="family:dependency")
                 for i in range(30)]
        prose = replace(wrong[-1], confirmed_cause="Database got slow after the rollout")
        self.assertIs(calibrate_finding(finding, current, [*wrong[:-1], prose], policy), finding)
        self.assertEqual(calibrate_finding(finding, current, wrong, policy)["level"], "suspected")
        unscorable = evaluate_history([prose])[0]["stored"]["targets"]["confirmed_cause"]
        self.assertEqual(unscorable["unscorable"], 1)
        self.assertEqual(unscorable["top1"]["n"], 0)

    def test_paired_title_metrics_share_review_denominator(self):
        unmarked = replace(CASE, incident_id="i2", confirmed_cause="Different title")
        cases = [CASE, unmarked]
        comparisons = {
            method: {
                case.incident_id: {"input_as_of": T0.isoformat(), "result": {"findings": findings}}
                for case in cases
            }
            for method, findings in (
                ("wrong", [{**FINDING, "title": "Different title"}]),
                ("missing", []),
            )
        }
        report, = evaluate_history(cases, comparisons)
        for method, expected_coverage in (("wrong", 1), ("missing", 0)):
            paired = report["comparisons"][method]
            self.assertEqual(paired["incident_ids"], ["i1", "i2"])
            for side, hits, covered in (("stored", 1, 1), ("external", 0, expected_coverage)):
                with self.subTest(method=method, side=side):
                    metrics = paired[side]["targets"]["confirmed_cause"]
                    self.assertEqual(metrics["reviewed"], 2)
                    self.assertEqual(metrics["unscorable"], 1)
                    for metric, numerator in (("top1", hits), ("top3", hits), ("coverage", covered)):
                        self.assertEqual(metrics[metric]["numerator"], numerator)
                        self.assertEqual(metrics[metric]["n"], 1)


@unittest.skipUnless(os.environ.get("POSTGRES_TEST_DSN"), "requires PostgreSQL")
class CalibrationDatabaseTests(unittest.TestCase):
    def test_point_in_time_reviews_and_experiment_exclusion(self):
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb

        dsn = os.environ["POSTGRES_TEST_DSN"]
        schema = sql.Identifier(f"calibration_{uuid4().hex}")
        admin = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def connect():
            return psycopg.connect(dsn, options=sql.SQL("-c search_path={}").format(schema).as_string())

        apply_migrations(connect)
        memory = Jsonb({
            "cluster_id": "cluster", "namespace": "shop", "service": "checkout",
            "occurred_at": (T0 - DAY).isoformat(), "reviewed_at": (T0 + DAY).isoformat(),
            "review_status": "approved", "confirmed_cause": "Pool exhausted",
        })
        stored_result = {**CASE.result, "cross_service": {"services": [
            {"service": "checkout", "rank": 2},
            {"service": "db", "rank": 1, "role": "possible_origin"},
        ]}}
        invalid_documents = {
            "orphan": None,
            "missing-alert": {},
            "null-alert": {"alert": None},
            "missing-labels": {"alert": {}},
            "invalid-labels": {"alert": {"labels": []}},
        }
        with connect() as db:
            documents = {
                "i1": {"alert": {"labels": {}}},
                "i2": {"alert": {"labels": {"experiment_id": "exp"}}},
                "i3": {"alert": {"labels": {}}},
                **invalid_documents,
            }
            for incident, document in documents.items():
                if document is not None:
                    db.execute("INSERT INTO incidents VALUES (%s,%s,'open',%s,%s,%s,%s)",
                               (incident, incident, T0, T0, T0, Jsonb(document)))
                db.execute(
                    "INSERT INTO active_investigations VALUES (%s,'prod','cluster','shop',"
                    "'checkout','latency',%s,%s)", (incident, T0, Jsonb(stored_result)),
                )
            db.execute(
                "INSERT INTO incident_memories VALUES ('i1','doc',2,'retired','cluster',"
                "'shop','checkout',%s,%s,'title','content',%s,%s)",
                (T0, T0 + DAY, "sha256:" + "a" * 64, memory),
            )
            for revision, action, day in ((1, "RECORDED", 1), (2, "RETRACTED", 3)):
                db.execute(
                    "INSERT INTO incident_memory_revisions VALUES ('i1',%s,%s,'operator',NULL,%s,%s)",
                    (revision, action, T0 + day * DAY, memory),
                )
            invalid_review = Jsonb({**memory.obj, "confirmed_cause": "title:Other"})
            for incident in invalid_documents:
                db.execute(
                    "INSERT INTO incident_memories VALUES (%s,%s,1,'approved','cluster',"
                    "'shop','checkout',%s,%s,'title','content',%s,%s)",
                    (incident, incident, T0, T0 + DAY, "sha256:" + "b" * 64, invalid_review),
                )
                db.execute(
                    "INSERT INTO incident_memory_revisions VALUES (%s,1,'RECORDED','operator',NULL,%s,%s)",
                    (incident, T0 + DAY, invalid_review),
                )
            db.execute("INSERT INTO context_packages VALUES ('ctx','i1',%s,'{}')", (T0,))
            db.execute("INSERT INTO rca_reports VALUES ('report','i1','ctx','done',%s,'{}','report')", (T0,))
            for revision, subject, day in ((1, "db", 1), (2, None, 3)):
                db.execute(
                    "INSERT INTO incident_feedback_revisions VALUES "
                    "('i1',%s,'report','cluster','shop','checkout','alert','latency',"
                    "'method',%s,%s,'{}',%s,'operator','reason')",
                    (revision, T0, T0 + day * DAY, subject),
                )

        scope = HistoryScope("cluster", "shop", T0, T0 + DAY, "real",
                             environment="prod", as_of=T0 + 2 * DAY)
        cases, selection = load_history(connect, scope)
        self.assertEqual(selection, {
            "truncated": False, "excluded": {"cohort_mismatch": 1 + len(invalid_documents)},
        })
        self.assertEqual([case.incident_id for case in cases], ["i1", "i3"])
        self.assertEqual(cases[0].confirmed_service, "db")
        self.assertEqual(cases[0].confirmed_cause, "Pool exhausted")
        self.assertIsNone(cases[1].confirmed_cause)
        metrics = evaluate_history(cases)[0]["stored"]["targets"]
        self.assertEqual(metrics["confirmed_service"]["top1"]["numerator"], 1)
        self.assertEqual(metrics["confirmed_cause"]["unscorable"], 1)
        self.assertEqual(metrics["confirmed_cause"]["top1"]["n"], 0)
        current = replace(cases[0], recorded_at=T0 + 2 * DAY)
        prior = [
            replace(cases[0], incident_id=f"prior-{index}", confirmed_cause="title:Other")
            for index in range(29)
        ]
        self.assertIs(
            calibrate_finding(FINDING, current, [*prior, *cases], DowngradePolicy(enabled=True)),
            FINDING,
        )
        retracted, _ = load_history(connect, replace(scope, as_of=T0 + 4 * DAY))
        self.assertIsNone(retracted[0].confirmed_service)
        self.assertIsNone(retracted[0].confirmed_cause)
        with connect() as db:
            db.execute(
                "UPDATE incident_feedback_revisions SET reviewed_at = %s WHERE revision = 1",
                (T0,),
            )
        previously_reviewed, _ = load_history(connect, scope)
        self.assertIsNone(previously_reviewed[0].confirmed_service)

        output = io.StringIO()
        args = ["--cluster", "cluster", "--namespace", "shop", "--environment", "prod",
                "--cohort", "real", "--since", T0.isoformat(), "--until",
                scope.until.isoformat(), "--as-of", scope.as_of.isoformat()]
        with patch("tools.evaluate_investigation_history.connection_factory_from_environment",
                   return_value=connect), redirect_stdout(output):
            self.assertEqual(main(args), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["services"][0]["stored"]["cases"], 2)
        self.assertEqual(report["services"][0]["comparisons"], {})


if __name__ == "__main__":
    unittest.main()
