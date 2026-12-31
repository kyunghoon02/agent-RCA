from __future__ import annotations

import json
import sys
import unittest
from http import HTTPStatus
from types import ModuleType
from unittest.mock import Mock, patch

from incident_platform.differential_runtime import apply_differential, collect_differential
from incident_platform.viewer_http import (
    IncidentViewerHTTPAPI,
    IncidentViewerWSGI,
    ViewerHTTPConfig,
)


TOKEN = "viewer-test-token-123456"


class StaticViewerService:
    def __init__(self) -> None:
        self.last_query = None
        self.fail = False

    def list_incidents(self, query):
        if self.fail:
            raise RuntimeError("sensitive database failure")
        self.last_query = query
        return {"schema_version": "1.0.0", "items": [], "next_cursor": None}

    def require_incident(self, incident_id: str):
        if incident_id == "inc-notfound01":
            raise KeyError(incident_id)

    def get_incident_detail(self, incident_id: str):
        self.require_incident(incident_id)
        return {
            "schema_version": "1.0.0",
            "incident": {"incident_id": incident_id},
            "evidence": [],
        }

    def get_incident_work_state(self, incident_id: str):
        return {
            "schema_version": "1.0.0",
            "incident_id": incident_id,
            "collection": None,
            "localization": None,
            "analysis": None,
        }


def decode(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


class IncidentViewerHTTPAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = StaticViewerService()
        self.api = IncidentViewerHTTPAPI(
            self.service,
            ViewerHTTPConfig(bearer_token=TOKEN),
        )

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        query_string: str = "",
        authenticated: bool = True,
    ):
        headers = {"x-request-id": "req-viewer-test"}
        if authenticated:
            headers["authorization"] = f"Bearer {TOKEN}"
        return self.api.handle(
            method=method,
            path=path,
            query_string=query_string,
            headers=headers,
        )

    def test_health_is_public_but_viewer_routes_require_authentication(self) -> None:
        health = self.request("/healthz", authenticated=False)
        denied = self.request("/api/v1/incidents", authenticated=False)

        self.assertEqual(health.status, HTTPStatus.OK)
        self.assertEqual(decode(health)["status"], "ok")
        self.assertEqual(denied.status, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(decode(denied)["error"]["code"], "UNAUTHORIZED")

    def test_list_query_is_bounded_and_translated_to_the_service_contract(self) -> None:
        response = self.request(
            "/api/v1/incidents",
            query_string=(
                "status=ANALYZING&status=FAILED&severity=critical&"
                "namespace=online-boutique&search=frontend&limit=25"
            ),
        )

        self.assertEqual(response.status, HTTPStatus.OK)
        self.assertEqual(
            self.service.last_query,
            {
                "schema_version": "1.0.0",
                "statuses": ["ANALYZING", "FAILED"],
                "severities": ["critical"],
                "namespace": "online-boutique",
                "search": "frontend",
                "limit": 25,
                "cursor": None,
            },
        )
        self.assertIn(("Cache-Control", "no-store"), response.headers)
        self.assertIn(("X-Content-Type-Options", "nosniff"), response.headers)

    def test_detail_and_work_routes_are_separate_reads(self) -> None:
        detail = self.request("/api/v1/incidents/inc-viewerhttp01")
        work = self.request("/api/v1/incidents/inc-viewerhttp01/work")

        self.assertEqual(detail.status, HTTPStatus.OK)
        self.assertEqual(
            decode(detail)["incident"]["incident_id"], "inc-viewerhttp01"
        )
        self.assertEqual(work.status, HTTPStatus.OK)
        self.assertEqual(decode(work)["incident_id"], "inc-viewerhttp01")

    def test_detail_projects_current_sli_investigation_without_changing_reports(self):
        path = "/api/v1/incidents/inc-viewerhttp01"
        initial = decode(self.request(path))
        report_id = "rpt-latest01"
        degraded = {"impact": {"status": "DEGRADED"}}
        initial["reports"] = [
            {"report": {"report_id": report_id, "sli_assessment": degraded, "root_cause": None},
             "markdown": "Initial report"},
            {"report": {"report_id": "rpt-older001", "sli_assessment": degraded, "root_cause": None}},
        ]
        self.service.get_incident_detail = lambda _: initial
        observation = {
            "service": "api", "subject": "database", "baseline": 0,
            "at": "2026-08-25T03:05:00+00:00",
        }
        candidate = {
            "resource": "database", "family": "contention", "level": "confirmed",
            "support_ids": ["api-error", "db-lock"],
        }
        finding = {**candidate, "subject": "database", "role": "direct"}
        result = {
            "source_report_id": report_id,
            "stop_reason": "probes_exhausted",
            "steps": [{"outcome": "success"}],
            "observations": [
                {**observation, "evidence_id": "db-lock", "source": "db",
                 "signal": "lock_conflict", "value": 1},
                {**observation, "evidence_id": "api-error", "source": "metrics",
                 "signal": "error_rate", "value": 0.2},
            ],
            "findings": [finding, finding],
            "attribution": {
                "investigated_service": "api",
                "cause_candidates": [{**candidate, "raw": "private"}],
            },
        }
        def read(_):
            if result.get("raise"):
                raise RuntimeError("private backend failure")
            return result

        self.api = IncidentViewerHTTPAPI(
            self.service, ViewerHTTPConfig(bearer_token=TOKEN), investigation_reader=read,
        )
        body = decode(self.request(path))
        self.assertEqual(body.pop("analysis_update"), {
            "report_id": report_id, "status": "confirmed",
            "cause_candidates": [candidate], "stop_reason": "probes_exhausted",
        })
        self.assertEqual(body, initial)
        self.assertNotIn("analysis_update", initial)

        result["stop_reason"] = "sufficient_evidence"
        investigation = decode(self.request(f"{path}/investigation"))
        self.assertEqual(investigation["investigation"]["stop_reason"], "sufficient_evidence")
        self.assertEqual(investigation["status"]["execution"], "completed")
        update = decode(self.request(path))["analysis_update"]
        self.assertEqual(update["stop_reason"], "sufficient_evidence")
        self.assertEqual(update["status"], "confirmed")

        for steps in (None, [], [{"outcome": "missing"}],
                      [{"outcome": "success"}, {"outcome": "failure"}]):
            with self.subTest(steps=steps):
                result["steps"] = steps
                update = decode(self.request(path))["analysis_update"]
                self.assertEqual(update["status"], "suspected")
                self.assertEqual(update["cause_candidates"][0]["level"], "suspected")
        result["steps"] = [{"outcome": "success"}]

        result["findings"].append(dict(finding, level="likely"))
        self.assertEqual(decode(self.request(path))["analysis_update"]["status"], "suspected")
        result["findings"][-1] = dict(finding, missing_signals=["wait_ms"])
        self.assertEqual(decode(self.request(path))["analysis_update"]["status"], "suspected")
        result["findings"].pop()

        result["observations"].append(dict(result["observations"][0], value=0))
        self.assertNotEqual(decode(self.request(path))["analysis_update"]["status"], "confirmed")
        result["observations"].pop()

        for assessment_fields in (
            {"sli_assessment": {"impact": {"status": "NOT_DEGRADED"}}},
            {},
            {"sli_assessment": {}},
        ):
            with self.subTest(assessment_fields=assessment_fields):
                initial["reports"].insert(0, {
                    "report": {"report_id": "rpt-other001", **assessment_fields},
                })
                self.assertEqual(decode(self.request(path)), initial)
                result["source_report_id"] = "rpt-other001"
                self.assertEqual(decode(self.request(path)), initial)
                result["source_report_id"] = report_id
                initial["reports"].pop(0)

        finding["counter_ids"] = ["counter"]
        update = decode(self.request(path))["analysis_update"]
        self.assertEqual(update["status"], "suspected")
        self.assertEqual(update["cause_candidates"][0]["level"], "suspected")
        del finding["counter_ids"]

        result["observations"].pop()
        update = decode(self.request(path))["analysis_update"]
        self.assertEqual(update["status"], "inconclusive")
        self.assertEqual(update["cause_candidates"], [])
        for stop in ("investigation_error", "result_missing"):
            result["stop_reason"] = stop
            self.assertEqual(decode(self.request(path)), initial)
        result["stop_reason"] = "probes_exhausted"

        result["source_report_id"] = "rpt-older001"
        self.assertEqual(decode(self.request(path)), initial)
        del result["source_report_id"]
        self.assertEqual(decode(self.request(path)), initial)
        result["source_report_id"] = report_id

        initial["reports"][1]["report"]["root_cause"] = {"cause_id": "confirmed"}
        self.assertEqual(decode(self.request(path)), initial)
        initial["reports"][1]["report"]["root_cause"] = None
        result["raise"] = True
        self.assertEqual(decode(self.request(path)), initial)

    def test_investigation_requires_authorized_existing_incident(self) -> None:
        requested = []
        self.api = IncidentViewerHTTPAPI(
            self.service,
            ViewerHTTPConfig(bearer_token=TOKEN),
            investigation_reader=requested.append,
        )
        path = "/api/v1/incidents/inc-viewerhttp01/investigation"

        self.assertEqual(self.request(path, authenticated=False).status, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(self.request(path, method="POST").status, HTTPStatus.METHOD_NOT_ALLOWED)
        self.assertEqual(self.request(path, query_string="raw=true").status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(
            self.request("/api/v1/incidents/inc-notfound01/investigation").status,
            HTTPStatus.NOT_FOUND,
        )
        self.assertEqual(requested, [])
        response = self.request(path)
        self.assertEqual(response.status, HTTPStatus.OK)
        self.assertIsNone(decode(response)["investigation"])
        self.assertEqual(requested, ["inc-viewerhttp01"])

    def test_investigation_evidence_detail_is_authorized_and_incident_scoped(self) -> None:
        incident_id = "inc-viewerhttp01"
        path = f"/api/v1/incidents/{incident_id}/investigation"
        ref = "evref-" + "a" * 32
        foreign_ref = "evref-" + "b" * 32
        ambiguous_ref = "evref-" + "c" * 32
        duplicate_id_ref = "evref-" + "d" * 32
        stored = {
            "selection": {"service": "api", "entrypoint": "api", "reason": "entrypoint"},
            "observations": [
                {"evidence_id": key, "service": service, "attributes": {"raw": "secret"}}
                for key, service in (
                    ("valid", "api"), ("foreign", "other"), ("ambiguous-a", "api"),
                    ("ambiguous-b", "api"), ("duplicate", "api"), ("duplicate", "api"),
                    ("both", "api"), ("both", "other"),
                )
            ],
            "evidence_details": {"raw": "secret"},
        }
        safe = {"attributes": {"count": 2}, "samples": [{"duration_ms": 3}]}
        details = ModuleType("incident_platform.evidence_details")
        details.safe_details = Mock(return_value={
            key: dict(safe, raw_ref=value)
            for key, value in (
                ("valid", ref), ("foreign", foreign_ref), ("both", foreign_ref),
                ("ambiguous-a", ambiguous_ref), ("ambiguous-b", ambiguous_ref),
                ("duplicate", duplicate_id_ref),
            )
        })
        reader = Mock(side_effect={incident_id: stored}.get)
        self.api = IncidentViewerHTTPAPI(
            self.service, ViewerHTTPConfig(bearer_token=TOKEN), investigation_reader=reader,
        )

        with patch.dict(sys.modules, {details.__name__: details}):
            url = f"{path}/evidence/{ref}"
            self.assertEqual(self.request(url, authenticated=False).status, HTTPStatus.UNAUTHORIZED)
            self.assertEqual(self.request(url, method="POST").status, HTTPStatus.METHOD_NOT_ALLOWED)
            self.assertEqual(self.request(url, query_string="service=other").status, HTTPStatus.BAD_REQUEST)
            self.assertEqual(
                self.request(url.replace(incident_id, "inc-notfound01")).status, HTTPStatus.NOT_FOUND,
            )
            reader.assert_not_called()
            summary = self.request(path)
            observations = decode(summary)["investigation"]["observations"]
            self.assertEqual(
                [(row["evidence_id"], row["raw_ref"], row["attributes"])
                 for row in observations if "raw_ref" in row],
                [("valid", ref, safe["attributes"])],
            )
            self.assertNotIn(b'"samples"', summary.body)
            self.assertNotIn(b"secret", summary.body)

            response = self.request(url)
            self.assertEqual(response.status, HTTPStatus.OK)
            self.assertEqual(dict(response.headers)["Cache-Control"], "no-store")
            self.assertEqual(decode(response), {"evidence_id": "valid", "raw_ref": ref, **safe})
            self.assertEqual(details.safe_details.call_args.args, (stored, "api"))

            for missing in (foreign_ref, ambiguous_ref, duplicate_id_ref, "evref-" + "e" * 32, ref.upper()):
                with self.subTest(ref=missing):
                    self.assertEqual(self.request(f"{path}/evidence/{missing}").status, HTTPStatus.NOT_FOUND)
            self.assertEqual(
                self.request(url.replace(incident_id, "inc-viewerhttp02")).status, HTTPStatus.NOT_FOUND,
            )

    def test_investigation_exposes_only_public_fields(self) -> None:
        finding = {
            "family": "dependency",
            "subject": "cart",
            "level": "rejected",
            "role": "upstream",
            "support_ids": ["ev-1"],
            "counter_ids": ["ev-2"],
            "missing_signals": ["connection count"],
            "explanation": "Connections stayed healthy.",
        }
        observation = {
            "evidence_id": "ev-2",
            "service": "cart",
            "subject": "cache",
            "signal": "error_rate",
            "source": "metrics",
            "at": "2026-01-01T00:00:00Z",
            "value": 0,
            "baseline": 0,
        }
        selection = {"service": "cart", "entrypoint": "checkout", "reason": "unique_leader"}
        open_finding = dict(
            finding, family="open", title="Cache connection pressure", level="likely",
        )
        self.api = IncidentViewerHTTPAPI(
            self.service,
            ViewerHTTPConfig(bearer_token=TOKEN),
            investigation_reader=lambda _: {
                "planner": {"private": True},
                "rounds": [{"private": True}],
                "proposals": [{"private": True}],
                "memory_guidance": {
                    "status": "matched",
                    "suggested_keys": ["worker:wait_ms", "Bearer private-token:wait_ms"],
                    "used_keys": ["worker:wait_ms"],
                    "countercheck_keys": ["worker:queue_depth"],
                    "missing_keys": ["worker:utilization"],
                    "raw_memory": "private",
                },
                "selection": dict(selection, private=True),
                "attribution": {
                    "investigated_service": "cart", "affected_services": ["checkout", "private"],
                    "cause_candidates": [{
                        "resource": "cart", "family": "open", "level": "confirmed",
                        "support_ids": ["ev-1"],
                    }],
                    "raw": "private",
                },
                "findings": [
                    dict(finding, title="Private for non-open findings", private=True),
                    dict(open_finding, level="confirmed", role="direct", private=True),
                    dict(open_finding, level="highly_likely", private=True),
                ],
                "observations": [dict(observation, payload={"private": True})],
            },
        )
        path = "/api/v1/incidents/inc-viewerhttp01"
        response = self.request(f"{path}/investigation")
        self.assertEqual(decode(response), {
            "schema_version": "1.0.0",
            "incident_id": "inc-viewerhttp01",
            "investigation": {
                "selection": selection,
                "attribution": {
                    "investigated_service": "cart", "affected_services": ["checkout"],
                    "cause_candidates": [],
                },
                "memory_guidance": {
                    "status": "matched",
                    "suggested_keys": ["worker:wait_ms"],
                    "used_keys": ["worker:wait_ms"],
                    "countercheck_keys": ["worker:queue_depth"],
                    "missing_keys": ["worker:utilization"],
                },
                "findings": [finding, open_finding, open_finding],
                "observations": [observation],
            },
        })
        self.assertNotIn("investigation", decode(self.request(path)))

    def test_investigation_projects_scoped_cross_service_and_code_evidence(self) -> None:
        cart = {"service": "cart", "evidence_id": "ev-cart", "subject": "Cart.get"}
        checkout = {"service": "checkout", "evidence_id": "ev-checkout"}
        overlap = {
            "file": "cart/service.py", "function": "Cart.get",
            "before_sha": "a" * 40, "after_sha": "b" * 40,
            "changed_lines": [{"old": [3, 4], "new": [3, 5]}],
            "evidence_ids": ["ev-cart"],
        }
        stored_overlap = dict(
            overlap, service="cart", evidence_ids=["ev-checkout", "ev-cart"],
            changed_lines=[dict(overlap["changed_lines"][0], raw_diff="private")],
            raw_diff="private", repository="C:/private",
        )
        relation = {"source": "cart", "target": "checkout", "reason": "Cart error rate rose first."}
        self.api = IncidentViewerHTTPAPI(
            self.service,
            ViewerHTTPConfig(bearer_token=TOKEN),
            investigation_reader=lambda _: {
                "selection": {"service": "cart", "entrypoint": "checkout", "reason": "unique_leader"},
                "observations": [cart, checkout],
                "code_correlations": [stored_overlap, dict(stored_overlap, file="../secret.py")],
                "cross_service": {
                    "services": [
                        {
                            "service": "cart", "original_rank": 2, "rank": 1,
                            "onset": "2026-01-01T00:00:00Z", "role": "upstream",
                            "observations": [cart, checkout],
                            "findings": [{
                                "role": "direct", "support_ids": ["ev-cart", "ev-checkout"],
                                "counter_ids": ["ev-checkout"], "private": True,
                            }],
                            "code_correlations": [stored_overlap, dict(stored_overlap, service="checkout")],
                            "private": True,
                        },
                        {
                            "service": "checkout", "original_rank": 1, "rank": 1,
                            "role": "independent", "observations": [checkout],
                            "code_correlations": [stored_overlap],
                        },
                    ],
                    "relations": [dict(relation, private=True), dict(relation, target="hidden")],
                    "private": True,
                },
            },
        )
        response = self.request("/api/v1/incidents/inc-viewerhttp01/investigation")
        self.assertEqual(response.status, 200)
        result = decode(response)["investigation"]
        self.assertEqual(result["code_correlations"], [overlap])
        cross = result["cross_service"]
        self.assertEqual(cross["relations"], [relation])
        cart_result, checkout_result = cross["services"]
        self.assertEqual(
            (cart_result["original_rank"], cart_result["rank"], cart_result["role"]),
            (2, 1, "upstream"),
        )
        self.assertEqual(cart_result["onset"], "2026-01-01T00:00:00Z")
        self.assertEqual([item["evidence_id"] for item in cart_result["observations"]], ["ev-cart"])
        self.assertEqual(cart_result["findings"][0]["support_ids"], ["ev-cart"])
        self.assertEqual(cart_result["findings"][0]["counter_ids"], [])
        self.assertEqual(cart_result["code_correlations"], [overlap])
        self.assertEqual(checkout_result["code_correlations"], [])
        self.assertNotIn("private", str(result))

    def test_investigation_exposes_request_collection_summary_from_runtime(self) -> None:
        def failing_collector(*args, **kwargs):
            raise RuntimeError("private backend error")

        summary, comparisons, _ = collect_differential(
            {"investigation": {"differential": {"max_traces": 4, "cost_per_request": 0.5}}},
            entrypoint="api", targets=["api"], symptom="failure_rate",
            start=None, end=None, priority=None, collector=failing_collector,
        )
        stored = apply_differential(
            {"cross_service": {"services": [{"service": "api"}]}}, summary, comparisons,
        )
        self.api = IncidentViewerHTTPAPI(
            self.service, ViewerHTTPConfig(bearer_token=TOKEN),
            investigation_reader=lambda _: stored,
        )
        response = self.request("/api/v1/incidents/inc-viewerhttp01/investigation")
        self.assertEqual(response.status, HTTPStatus.OK)
        cross_service = decode(response)["investigation"]["cross_service"]
        self.assertEqual(cross_service["differential"], {
            "status": "failed", "http_requests": 6, "cost": 3.0,
        })
        self.assertNotIn("differential", cross_service["services"][0])

    def test_investigation_omits_missing_or_invalid_selection(self) -> None:
        for result in (
            {},
            {"selection": ["cart", "checkout"]},
            {"selection": {"service": "cart", "entrypoint": "checkout", "reason": "private"}},
            {"selection": {"service": {}, "entrypoint": "checkout", "reason": "entrypoint"}},
            {"selection": {"service": "cart", "entrypoint": " ", "reason": "entrypoint"}},
        ):
            with self.subTest(result=result):
                self.api = IncidentViewerHTTPAPI(
                    self.service,
                    ViewerHTTPConfig(bearer_token=TOKEN),
                    investigation_reader=lambda _: result,
                )
                response = self.request("/api/v1/incidents/inc-viewerhttp01/investigation")
                self.assertEqual(decode(response)["investigation"], {
                    "findings": [], "observations": [],
                })

    def test_invalid_queries_methods_and_missing_incidents_are_bounded(self) -> None:
        unknown = self.request(
            "/api/v1/incidents", query_string="unexpected=true"
        )
        duplicate = self.request(
            "/api/v1/incidents", query_string="limit=10&limit=20"
        )
        mutation = self.request("/api/v1/incidents", method="POST")
        missing = self.request("/api/v1/incidents/inc-notfound01")

        self.assertEqual(unknown.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(duplicate.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(mutation.status, HTTPStatus.METHOD_NOT_ALLOWED)
        self.assertEqual(missing.status, HTTPStatus.NOT_FOUND)

    def test_internal_errors_and_oversized_responses_do_not_leak_content(self) -> None:
        self.service.fail = True
        failed = self.request("/api/v1/incidents")
        self.assertEqual(failed.status, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.assertNotIn("sensitive", failed.body.decode("utf-8"))

        class LargeService(StaticViewerService):
            def get_incident_detail(self, incident_id: str):
                return {"value": "x" * 2048}

        bounded = IncidentViewerHTTPAPI(
            LargeService(),
            ViewerHTTPConfig(bearer_token=TOKEN, max_response_bytes=1024),
        ).handle(
            method="GET",
            path="/api/v1/incidents/inc-viewerlarge01",
            query_string="",
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        self.assertEqual(bounded.status, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(decode(bounded)["error"]["code"], "RESPONSE_TOO_LARGE")

    def test_wsgi_adapter_returns_the_exact_api_response(self) -> None:
        application = IncidentViewerWSGI(self.api)
        captured = {}

        body = application(
            {
                "REQUEST_METHOD": "GET",
                "PATH_INFO": "/api/v1/incidents",
                "QUERY_STRING": "limit=5",
                "HTTP_AUTHORIZATION": f"Bearer {TOKEN}",
                "HTTP_X_REQUEST_ID": "req-wsgi-viewer",
            },
            lambda status, headers: captured.update(
                {"status": status, "headers": headers}
            ),
        )

        self.assertEqual(captured["status"], "200 OK")
        self.assertEqual(json.loads(body[0])["items"], [])
        self.assertEqual(self.service.last_query["limit"], 5)


if __name__ == "__main__":
    unittest.main()
