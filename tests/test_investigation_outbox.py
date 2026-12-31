import unittest
from unittest.mock import MagicMock, Mock, patch

from incident_platform.investigation_outbox import InvestigationOutbox
from incident_platform.postgresql import PostgreSQLIncidentRepository


class InvestigationOutboxTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.connect = Mock(return_value=self.connection)

    def test_ambiguous_enqueue_retries_and_duplicate_acknowledges(self):
        incident = {"incident_id": "incident"}
        report = {"report_id": "report"}
        self.cursor.fetchall.return_value = [("report", incident, report)]
        enqueue = Mock(side_effect=[OSError, False])
        outbox = InvestigationOutbox(self.connect, enqueue)

        with self.assertLogs("incident_platform.investigation_outbox", level="WARNING"):
            outbox.deliver_batch()
        statements = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertIn("SKIP LOCKED", statements[0])
        self.assertIn("LIMIT %s", statements[0])
        self.assertIn("UPDATE investigation_outbox", statements[1])

        self.cursor.execute.reset_mock()
        outbox.deliver_batch()
        self.assertIn("DELETE FROM investigation_outbox", self.cursor.execute.call_args.args[0])
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_called_with(incident, report)

    def test_marker_is_exclusive_to_new_opted_in_sli_reports(self):
        for enabled, inserted, report_fields, expected_marker in (
            (True, True, {"sli_assessment": {"sli_kind": "latency"}}, True),
            (True, False, {"sli_assessment": {"sli_kind": "latency"}}, False),
            (False, True, {"sli_assessment": {"sli_kind": "latency"}}, False),
            (True, True, {}, False),
            (True, True, {
                "sli_assessment": {"impact": {"status": "DEGRADED"}},
                "root_cause": {"cause_id": "cause"},
            }, False),
            (True, True, {"sli_assessment": {"impact": {"status": "NOT_DEGRADED"}}}, False),
            (True, True, {"sli_assessment": {"outcome": "NO_SLI_REGRESSION"}}, False),
            (True, True, {"sli_assessment": {"impact": {"status": "INSUFFICIENT_DATA"}}}, True),
        ):
            with self.subTest(enabled=enabled, inserted=inserted, report_fields=report_fields):
                self.cursor.execute.reset_mock()
                report = {
                    "report_id": "report",
                    "incident_id": "incident",
                    "context_id": "context",
                    "status": "conclusive",
                    "generated_at": "2026-12-31T00:00:00Z",
                    **report_fields,
                }
                self.cursor.fetchone.side_effect = [
                    ("incident", {"evidence_ids": []}),
                    ("report",) if inserted else None,
                    (report, "markdown"),
                ]
                repository = PostgreSQLIncidentRepository(
                    self.connect, investigation_outbox=enabled
                )
                self.connect.reset_mock()
                with (
                    patch.object(repository, "_locked_incident", return_value={"status": "ANALYZING"}),
                    patch("incident_platform.postgresql.validate_contract"),
                    patch("incident_platform.postgresql.report_evidence_ids", return_value=set()),
                ):
                    repository.store_report(report, "markdown")

                self.connect.assert_called_once_with()
                statements = [call.args[0] for call in self.cursor.execute.call_args_list]
                self.assertIn("INSERT INTO rca_reports", statements[1])
                has_marker = any("INSERT INTO investigation_outbox" in sql for sql in statements)
                self.assertEqual(has_marker, expected_marker)
