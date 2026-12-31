"""Exercise the enabled runtime with real probe and viewer projections."""

import json
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from incident_platform.investigation_history import InvestigationHistory
from incident_platform.investigation_runtime import investigation_from_environment
from incident_platform.viewer_investigation import investigation_evidence_detail, investigation_payload
from tests import test_deep_probe_details, test_investigation_runtime


class EvidenceDetailsWireTests(unittest.TestCase):
    def test_enabled_runtime_preserves_probe_details_through_storage_and_viewer(self):
        deep = test_deep_probe_details.DeepProbeDetailTests()
        deep.invalid_baseline = False
        runtime = test_investigation_runtime.InvestigationRuntimeTests()
        runtime.setUp()
        runtime.incident["alert"]["labels"] = deep.scope
        runtime.incident["window"] = {
            "incident_start": deep.start.isoformat(), "incident_end": deep.end.isoformat(),
        }
        runtime.report["sli_assessment"].update(
            cluster_id=deep.scope["cluster_id"], entrypoint={"service": "orders"},
        )
        metric = {"kind": "dependency", "subject": "payment", "signal": "latency_ms"}
        config = {**deep.config, "services": {"orders": [metric]}}

        def telemetry(url, **kwargs):
            target = urlsplit(url)
            if target.hostname in ("loki", "tempo"):
                return deep.response(url, **kwargs)
            self.assertEqual((target.hostname, target.path), ("prometheus", "/api/v1/query_range"))
            first = datetime.fromisoformat(parse_qs(target.query)["start"][0])
            levels = (1, 7.5, 3) if first == deep.start else (1, 2, 1)
            return {"status": "success", "data": {"resultType": "matrix", "result": [{
                "metric": {**deep.scope, **metric, "private_label": "private-metric"},
                "values": [[first.timestamp() + index * 30, str(value)]
                           for index, value in enumerate(levels)],
            }]}}

        database_row = None
        cursor = MagicMock()

        def execute(sql, parameters):
            nonlocal database_row
            if sql.lstrip().startswith("INSERT INTO active_investigations"):
                database_row = (parameters[-1], parameters[4])
            elif sql.lstrip().startswith("SELECT result, service FROM active_investigations"):
                cursor.fetchone.return_value = database_row

        @contextmanager
        def connection(_connect):
            yield Mock(cursor=cursor_session)

        @contextmanager
        def cursor_session():
            yield cursor

        cursor.execute.side_effect = execute
        cursor.fetchall.return_value = []
        connect = Mock()
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {
                "RCA_DEEP_LOKI_URL": "http://loki", "RCA_DEEP_TEMPO_URL": "http://tempo",
            }),
            patch("incident_platform.providers.http.BoundedJSONTransport.get_json", side_effect=telemetry),
            patch("incident_platform.investigation_history._connection", connection),
        ):
            path = Path(directory) / "investigation.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            follow_up = investigation_from_environment({
                "ACTIVE_INVESTIGATION_CONFIG": str(path),
                "PROMETHEUS_URL": "http://prometheus",
                "RCA_EVIDENCE_DETAILS": "1",
            }, connect)
            follow_up(runtime.incident, runtime.report)
            incident_id = runtime.incident["incident_id"]
            stored = InvestigationHistory(connect).get(incident_id)

        self.assertIsNotNone(database_row)
        self.assertIsNotNone(stored)
        public = investigation_payload(incident_id, stored)["investigation"]

        def detail(subject, signal, value, baseline):
            row, = [row for row in public["observations"]
                    if (row["subject"], row["signal"]) == (subject, signal)]
            self.assertEqual((row["value"], row["baseline"]), (value, baseline))
            item = investigation_evidence_detail(stored, row["raw_ref"])
            self.assertEqual(item["evidence_id"], row["evidence_id"])
            self.assertEqual(item["attributes"], row["attributes"])
            self.assertEqual(item["samples"], json.loads(database_row[0])["evidence_details"][
                row["evidence_id"]
            ]["samples"])
            self.assertNotIn("samples", row)
            return item

        logs = detail("orders-route", "deep_path_error_count", 4, 1)
        self.assertEqual(logs["samples"][0]["error_code"], "connection_refused")
        self.assertEqual(logs["samples"][0]["exception_type"], "timeout")
        self.assertNotIn("error_code", logs["samples"][1])
        self.assertNotIn("reason", logs["samples"][0])

        tampered = json.loads(database_row[0])
        tampered_sample = tampered["evidence_details"][logs["evidence_id"]]["samples"][0]
        for field in ("error_code", "exception_type", "reason"):
            tampered_sample[field] = "syntactically_safe_but_unknown"
        sample = investigation_evidence_detail(tampered, logs["raw_ref"])["samples"][0]
        self.assertTrue({"error_code", "exception_type", "reason"}.isdisjoint(sample))

        span = detail("orders-span", "deep_span_p95_ms_increase", 80, 10)
        self.assertEqual(span["attributes"]["alias"], "orders-span")
        self.assertEqual(span["samples"], [{
            "kind": "span", "alias": "orders-span", "operation": "orders-span",
            "timestamp_ns": deep.first_ns, "duration_ms": 80, "trace_id": "a" * 32,
            "span_id": "0102030405060708", "span_kind": "client",
        }])

        metric_detail = detail("payment", "latency_ms", 7.5, 2)
        self.assertEqual(metric_detail["attributes"], {
            "kind": "dependency", "signal": "latency_ms", "aggregation": "max",
            "sample_count": 3, "baseline_count": 3, "truncated": False,
        })
        self.assertEqual(metric_detail["samples"], [
            {"at": (deep.start + timedelta(seconds=index * 30)).isoformat(), "value": value}
            for index, value in enumerate((1, 7.5, 3))
        ])
        for output in (database_row[0], json.dumps([public, logs, span, metric_detail])):
            for private in ("private", "PrivateSpanName"):
                self.assertNotIn(private, output)
