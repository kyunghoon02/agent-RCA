"""Read scoped evidence availability and names through the command line."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tools import agent_rca_cli as cli
from tools import rca_investigation_setup as setup
from incident_platform.errors import ProviderError


class EvidenceCatalogTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        environment = patch.dict(os.environ, {"ACTIVE_INVESTIGATION_CONFIG": ""})
        environment.start()
        self.addCleanup(environment.stop)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["init", "--project-dir", str(self.project)]), 0)
        config, adapter = cli.load_project(self.project)
        self.scope = dict(setup._scope(config, adapter, "app-server"), service="app-server")
        self.options = ["--service", "app-server", "--start", "2026-01-01T00:00:00Z",
                        "--end", "2026-01-01T00:01:00Z"]
        self.discovery = patch("incident_platform.investigation_probes.discover_catalog",
                               create=True, return_value=[])
        self.discover = self.discovery.start()
        self.addCleanup(self.discovery.stop)
        metadata = patch("incident_platform.providers.http.BoundedJSONTransport.get_json")
        self.metadata = metadata.start()
        self.addCleanup(metadata.stop)

    def run_catalog(self, *options):
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["evidence-catalog", "--project-dir", str(self.project), "--json",
                             *self.options, *options])
        text = output.getvalue()
        self.assertNotIn("hidden", text)
        return code, json.loads(text)

    def test_catalog_refreshes_and_keeps_only_public_recording_fields(self):
        setup.configure(self.project, {"memory_mode": "off", "payload": {
            **{k: v for k, v in self.scope.items() if k != "service"},
            "services": {"app-server": []}, "open_signals": {}, "discovery": {"enabled": True},
        }})
        before = {p.name: p.read_bytes() for p in self.project.iterdir()}
        row = {"key": "checkout:duration_ms", "subject": "checkout", "kind": "function",
               "signal": "duration_ms", "discovered": False}
        self.discover.side_effect = [[dict(row, samples=["hidden"], endpoint="https://hidden")], []]
        code, result = self.run_catalog()
        self.assertEqual(code, 0)
        self.assertEqual(result["scope"], self.scope)
        self.assertEqual(result["recording_catalog"]["items"], [row])
        self.assertEqual(result["metadata_candidates"], {"status": "disabled"})
        self.assertEqual(self.run_catalog()[1]["recording_catalog"]["items"], [])
        self.assertEqual(self.discover.call_count, 2)
        self.assertTrue(self.discover.call_args.args[0]["discovery"]["enabled"])
        self.metadata.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in self.project.iterdir()}, before)

    def test_deep_aliases_exclude_matches_tenant_urls_and_other_services(self):
        file = self.project.parent / "investigation.json"
        file.write_text(json.dumps({
            **{k: v for k, v in self.scope.items() if k != "service"},
            "services": {"app-server": []},
            "deep_probes": {"enabled": True, "tenant": "hidden-tenant", "services": {
                "app-server": {"path": {"/hidden": "checkout"}, "span": {"hidden": "db_span"}},
                "other": {"path": {"/private": "other"}},
            }},
        }), encoding="utf-8")
        with patch.dict(os.environ, {"ACTIVE_INVESTIGATION_CONFIG": str(file),
                                     "RCA_DEEP_LOKI_URL": "https://hidden",
                                     "RCA_DEEP_TEMPO_URL": "https://hidden"}):
            code, result = self.run_catalog()
        self.assertEqual(code, 0)
        self.assertEqual(result["approved_deep_aliases"], {
            "loki": [{"kind": "path", "alias": "checkout"}],
            "tempo": [{"kind": "span", "alias": "db_span"}],
        })
        self.metadata.assert_not_called()

    def test_opt_in_requests_scoped_metadata_and_reports_unapproved_names(self):
        self.metadata.return_value = {"status": "success", "data": {
            "resultType": "vector", "result": [
                {"metric": dict(self.scope, __name__="http_requests_total"), "value": ["hidden"]},
            ],
        }}
        code, result = self.run_catalog("--metadata-candidates", "--metric-prefix", "http_")
        self.assertEqual(code, 0)
        candidates = result["metadata_candidates"]
        self.assertEqual(candidates["prometheus"]["items"], [{"name": "http_requests_total", "approved": False}])
        self.assertEqual(candidates["loki"]["status"], "unsupported")
        self.assertEqual(candidates["tempo"]["status"], "unsupported")
        self.assertEqual(result["recording_catalog"]["items"], [])
        url = urlsplit(self.metadata.call_args.args[0])
        self.assertEqual(url.path, "/api/v1/query")
        params = parse_qs(url.query)
        for key, value in self.scope.items():
            self.assertIn(f'{key}="{value}"', params["query"][0])
        self.assertIn("[60000ms]", params["query"][0])
        self.assertEqual(params["time"], ["2026-01-01T00:01:00.000+00:00"])
        self.assertEqual(params["limit"], ["25"])
        self.assertEqual(self.metadata.call_args.kwargs["timeout_seconds"], 2)

    def test_fails_closed_for_out_of_scope_results_and_provider_errors(self):
        self.discover.side_effect = ProviderError("https://hidden")
        self.metadata.return_value = {"status": "success", "data": {
            "resultType": "vector", "result": [
                {"metric": dict(self.scope, __name__="http_hidden", namespace="other")},
            ],
        }}
        options = ("--metadata-candidates", "--metric-prefix", "http_")
        code, result = self.run_catalog(*options)
        self.assertEqual(code, 0)
        self.assertEqual(result["recording_catalog"]["status"], "unavailable")
        self.assertEqual(result["metadata_candidates"]["prometheus"]["items"], [])
        self.metadata.side_effect = ProviderError("hidden")
        self.assertEqual(self.run_catalog(*options)[1]["metadata_candidates"]["prometheus"]["status"],
                         "unavailable")

    def test_rejects_scope_window_and_query_shaped_prefix_before_telemetry(self):
        cases = [
            ("--service", "other"),
            ("--end", "2026-01-01T02:00:00Z"),
            ("--metadata-candidates", "--metric-prefix", "http_.*"),
            ("--metric-prefix", "http_"),
        ]
        for options in cases:
            with self.subTest(options=options):
                self.assertEqual(self.run_catalog(*options)[0], 1)
        file = self.project.parent / "wrong-scope.json"
        file.write_text(json.dumps(dict(self.scope, namespace="other", services={})), encoding="utf-8")
        with patch.dict(os.environ, {"ACTIVE_INVESTIGATION_CONFIG": str(file)}):
            self.assertEqual(self.run_catalog()[0], 1)
        self.discover.assert_not_called()
        self.metadata.assert_not_called()

    def test_metadata_truncation_or_warnings_suppress_all_candidates(self):
        valid = {"metric": dict(self.scope, __name__="http_requests_total")}
        for response in (
            {"status": "success", "warnings": ["hidden"],
             "data": {"resultType": "vector", "result": [valid]}},
            {"status": "success", "data": {"resultType": "vector", "result": [valid] * 25}},
        ):
            self.metadata.return_value = response
            code, report = self.run_catalog("--metadata-candidates", "--metric-prefix", "http_")
            self.assertEqual(code, 0)
            prometheus = report["metadata_candidates"]["prometheus"]
            self.assertEqual((prometheus["status"], prometheus["items"]), ("unavailable", []))
