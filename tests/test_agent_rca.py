from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from incident_platform.agent_rca import (
    AgentInvestigationView,
    AgentInvocation,
    AgentModelRun,
    AgentRCAPolicy,
    AgentRCAService,
    AgentToolRuntime,
    EvidenceCandidateSelector,
    AgentModelBudgetExceeded,
    AgentModelRefused,
    AgentRCADraft,
    ClaudeMessagesRunner,
    _AGENT_TOOLS,
    _compact_evidence_batch,
    _run_agent_tool,
    _agent_input,
)
from incident_platform.evidence import (
    CollectionRequest,
    EvidenceBuilder,
    EvidenceDraft,
    EvidenceWindow,
    ResourceScope,
)
from incident_platform.errors import ContractViolation
from incident_platform.incidents import AlertmanagerNormalizer
from incident_platform.knowledge import (
    BoundedKnowledgeRetriever,
    ReferenceDocument,
)
from incident_platform.repository import InMemoryIncidentRepository
from incident_platform.stategraph import EntityIdentity


UTC = timezone.utc
NOW = datetime(2026, 8, 22, 2, 0, tzinfo=UTC)
ENTITY_ID = EntityIdentity.kubernetes_resource(
    cluster_id="gcp-dev-01", uid="pod-checkoutservice-0001"
).entity_id


class StaticKnowledgeRepository:
    def __init__(self) -> None:
        content = "Kubernetes kubernetes-event prometheus checkoutservice failure triage"
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        self._documents = (
            ReferenceDocument(
                {
                    "schema_version": "1.0.0",
                    "reference_document_id": "ref-agent-runbook-document-0001",
                    "document_type": "runbook",
                    "title": "Checkout Kubernetes triage",
                    "source_class": "operational-knowledge",
                    "source_kind": "git-path",
                    "source_path_or_uri": "documents/agent-test.md",
                    "version": "1.0.0",
                    "valid_from": "2026-08-01T00:00:00Z",
                    "valid_to": None,
                    "entity_keys": ["domain:kubernetes"],
                    "content_hash": f"sha256:{digest}",
                    "review_status": "approved",
                    "sensitivity": "internal",
                },
                content,
            ),
        )

    def list_documents(self, *, limit: int):
        return self._documents


class SuccessfulFakeRunner:
    model_name = "fake-agent-model"

    def __init__(
        self,
        *,
        inspect_second: bool = True,
        invented: bool = False,
        single_evidence: bool = False,
        exhaust_tool_budget: bool = False,
    ):
        self.inspect_second = inspect_second
        self.invented = invented
        self.single_evidence = single_evidence
        self.exhaust_tool_budget = exhaust_tool_budget

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        evidence_ids = [item["evidence_id"] for item in invocation.evidence]
        invocation.tool_runtime.inspect_evidence(evidence_ids[0])
        if self.inspect_second:
            invocation.tool_runtime.inspect_evidence(evidence_ids[1])
        reference_id = invocation.references[0]["reference_document_id"]
        invocation.tool_runtime.inspect_reference(reference_id)
        if self.exhaust_tool_budget:
            for _ in range(invocation.policy.max_tool_calls):
                invocation.tool_runtime.inspect_evidence(evidence_ids[0])
        cited_second = (
            "ev-invented-evidence-0001" if self.invented else evidence_ids[1]
        )
        supporting_ids = (
            [evidence_ids[0]]
            if self.single_evidence
            else [evidence_ids[0], cited_second]
        )
        draft = {
            "schema_version": "1.1.0",
            "incident_id": invocation.context["incident_id"],
            "context_id": invocation.context["context_id"],
            "decision": "CONCLUSIVE",
            "root_cause": {
                "cause_id": "kubernetes.container-oomkilled",
                "summary": "The workload failure is supported by runtime state and metrics.",
                "entity_id": ENTITY_ID,
                "supporting_evidence_ids": supporting_ids,
                "contradicting_evidence_ids": [],
                "reference_document_ids": [reference_id],
            },
            "hypotheses": [
                {
                    "rank": 1,
                    "cause_id": "kubernetes.container-oomkilled",
                    "summary": "Runtime state and metrics identify the same failure.",
                    "entity_id": ENTITY_ID,
                    "confidence": 0.9,
                    "status": "supported",
                    "supporting_evidence_ids": supporting_ids,
                    "contradicting_evidence_ids": [],
                    "reference_document_ids": [reference_id],
                    "missing_evidence": [],
                }
            ],
            "remediation": {
                "suggestions": ["Apply an operator-reviewed change through source control."],
                "verification_conditions": ["The workload becomes Ready and the alert resolves."],
            },
            "limitations": ["The Agent used a frozen, bounded Context."],
            "read_only": True,
        }
        return AgentModelRun(draft, 3, 900, 240, 1140)


class MisattributedFakeRunner(SuccessfulFakeRunner):
    def __init__(self, *, decision="CONCLUSIVE", leading_only=False):
        super().__init__()
        self.decision = decision
        self.leading_only = leading_only

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        unrelated = next(
            item for item in invocation.investigation_view.package["entity_catalog"]
            if item["name"] == "unrelated"
        )
        draft["decision"] = self.decision
        if not self.leading_only:
            draft["root_cause"]["entity_id"] = unrelated["entity_id"]
        draft["hypotheses"][0]["entity_id"] = unrelated["entity_id"]
        draft["root_cause"]["summary"] = "untrusted-draft-marker"
        draft["hypotheses"][0]["summary"] = "untrusted-draft-marker"
        return AgentModelRun(
            draft, model_run.llm_calls, model_run.input_tokens,
            model_run.output_tokens, model_run.total_tokens,
        )


class AbstainingFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["decision"] = "INCONCLUSIVE"
        draft["root_cause"] = None
        draft["hypotheses"][0].update(
            cause_id=None, status="unresolved", supporting_evidence_ids=[],
            missing_evidence=["No accepted entity-bound root cause."],
        )
        draft["remediation"]["suggestions"] = []
        return AgentModelRun(
            draft, model_run.llm_calls, model_run.input_tokens,
            model_run.output_tokens, model_run.total_tokens,
        )


class FailingFakeRunner:
    model_name = "fake-agent-model"

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        raise RuntimeError("model unavailable")


class MaxTurnsFakeRunner:
    model_name = "fake-agent-model"

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        invocation.tool_runtime.inspect_evidence(invocation.evidence[0]["evidence_id"])
        raise AgentModelBudgetExceeded("Agent turn budget was exhausted")


class UnsupportedRemediationFakeRunner(SuccessfulFakeRunner):
    """Return advice without an accepted root cause, as a model may attempt."""

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = dict(model_run.draft)
        draft["decision"] = "INCONCLUSIVE"
        draft["root_cause"] = None
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class MismatchedTaxonomyFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["hypotheses"][0]["cause_id"] = "kubernetes.image-pull-failure"
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class UnsupportedCauseEvidenceFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["root_cause"]["cause_id"] = "kubernetes.image-pull-failure"
        draft["hypotheses"][0]["cause_id"] = "kubernetes.image-pull-failure"
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class InvalidConfidenceFakeRunner(SuccessfulFakeRunner):
    """Return a draft with a value that must never be persisted in the audit."""

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["hypotheses"][0]["confidence"] = 1.25
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class MissingDraftFieldsFakeRunner(SuccessfulFakeRunner):
    """Return a structurally incomplete draft after bounded tool inspection."""

    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        return AgentModelRun(
            {"schema_version": "1.1.0"},
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class ImagePullFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["root_cause"]["cause_id"] = "kubernetes.image-pull-failure"
        draft["hypotheses"][0]["cause_id"] = "kubernetes.image-pull-failure"
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class PartialProofFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["decision"] = "PARTIAL"
        draft["limitations"].append(
            "One collector returned partial coverage for the incident window."
        )
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


class UnsupportedCompetingHypothesisFakeRunner(SuccessfulFakeRunner):
    def run(self, invocation: AgentInvocation) -> AgentModelRun:
        model_run = super().run(invocation)
        draft = copy.deepcopy(dict(model_run.draft))
        draft["decision"] = "INCONCLUSIVE"
        draft["root_cause"] = None
        draft["hypotheses"][0]["status"] = "competing"
        draft["hypotheses"][0]["supporting_evidence_ids"] = []
        draft["remediation"]["suggestions"] = []
        return AgentModelRun(
            draft,
            model_run.llm_calls,
            model_run.input_tokens,
            model_run.output_tokens,
            model_run.total_tokens,
        )


def prepared_repository(
    *,
    agent_enabled: bool = False,
    evidence_profile: str = "oom",
    collector_failures=(),
    second_pod: bool = False,
) -> tuple[InMemoryIncidentRepository, str, str]:
    labels = {
        "alertname": "AgentRCAFixture",
        "namespace": "online-boutique",
        "service": "checkoutservice",
        "severity": "critical",
    }
    if agent_enabled:
        labels["agent_rca_enabled"] = "true"
    incident = AlertmanagerNormalizer().normalize(
        {
            "alerts": [
                {
                    "status": "firing",
                    "labels": labels,
                    "annotations": {},
                    "startsAt": "2026-08-22T01:50:00Z",
                    "endsAt": "0001-01-01T00:00:00Z",
                    "fingerprint": "agent-rca-fixture-0001",
                }
            ]
        },
        received_at=NOW,
    )[0].incident
    incident_id = incident["incident_id"]
    repository = InMemoryIncidentRepository()
    repository.create_or_get_by_deduplication_key(incident, occurred_at=NOW)
    repository.transition(
        incident_id,
        expected_status="RECEIVED",
        next_status="COLLECTING",
        occurred_at=NOW,
    )
    repository.replace_collector_statuses(
        incident_id,
        [
            {
                "collector": "kubernetes",
                "status": "SUCCEEDED",
                "attempts": 1,
                "started_at": "2026-08-22T01:58:00Z",
                "ended_at": "2026-08-22T01:58:01Z",
                "error": None,
            },
            {
                "collector": "prometheus",
                "status": "SUCCEEDED",
                "attempts": 1,
                "started_at": "2026-08-22T01:58:00Z",
                "ended_at": "2026-08-22T01:58:01Z",
                "error": None,
            },
        ],
        occurred_at=NOW,
    )
    request = CollectionRequest(
        request_id="req-agent-rca-fixture-0001",
        incident_id=incident_id,
        window=EvidenceWindow(
            start="2026-08-22T01:45:00Z", end="2026-08-22T01:59:00Z"
        ),
        scope=ResourceScope(
            namespace="online-boutique", resource_names=("checkoutservice",)
        ),
        timeout_seconds=1.0,
    )
    subject = {
        "cluster_id": "gcp-dev-01",
        "api_version": "v1",
        "kind": "Pod",
        "namespace": "online-boutique",
        "name": "checkoutservice",
        "uid": "pod-checkoutservice-0001",
        "exists": True,
    }
    if evidence_profile == "oom":
        drafts = (
            EvidenceDraft(
                source="kubernetes",
                kind="resource-state",
                observed_at="2026-08-22T01:58:30Z",
                subject=subject,
                summary="The checkout container last terminated with OOMKilled.",
                facts={"last_termination_reason": "OOMKilled"},
                provider="kubernetes-test",
                query="pod state for checkoutservice",
                locator=(
                    "kubernetes://gcp-dev-01/online-boutique/checkoutservice/state"
                ),
            ),
            EvidenceDraft(
                source="prometheus",
                kind="metric-summary",
                observed_at="2026-08-22T01:58:30Z",
                subject=subject,
                summary="The same checkout Pod UID recorded one restart.",
                facts={"metric": "restart_count_delta", "peak_delta": 1.0},
                provider="prometheus-test",
                query="restart_count_delta{pod=checkoutservice}",
                locator="prometheus://gcp-dev-01/checkoutservice/restart-delta",
            ),
        )
    elif evidence_profile == "image-pull":
        drafts = (
            EvidenceDraft(
                source="kubernetes",
                kind="resource-state",
                observed_at="2026-08-22T01:58:30Z",
                subject=subject,
                summary="The checkout container is waiting in ImagePullBackOff.",
                facts={
                    "waiting_reason": "ImagePullBackOff",
                    "image": "invalid.example/checkout:v1",
                },
                provider="kubernetes-test",
                query="pod state for checkoutservice",
                locator=(
                    "kubernetes://gcp-dev-01/online-boutique/checkoutservice/state"
                ),
            ),
            EvidenceDraft(
                source="kubernetes",
                kind="kubernetes-event",
                observed_at="2026-08-22T01:58:30Z",
                subject=subject,
                summary="Kubernetes recorded ImagePullBackOff for checkoutservice.",
                facts={"message_code": "ImagePullBackOff"},
                provider="kubernetes-test",
                query="events for checkoutservice",
                locator=(
                    "kubernetes://gcp-dev-01/online-boutique/checkoutservice/events"
                ),
            ),
        )
    else:
        raise ValueError(f"unsupported Evidence profile: {evidence_profile}")
    evidence = [
        EvidenceBuilder().build(item, request, collected_at=NOW) for item in drafts
    ]
    repository.store_evidence(incident_id, evidence)
    repository.transition(
        incident_id,
        expected_status="COLLECTING",
        next_status="LOCALIZING",
        occurred_at=NOW,
    )
    entity = {
        "entity_id": ENTITY_ID,
        "entity_type": "Pod",
        "domain": "kubernetes",
        "name": "checkoutservice",
        "scope": {"cluster_id": "gcp-dev-01", "namespace": "online-boutique"},
        "external_ref": "pod-checkoutservice-0001",
        "exists": True,
    }
    context = {
        "schema_version": "1.0.0",
        "context_id": "ctx-agent-rca-fixture-0001",
        "incident_id": incident_id,
        "frozen_at": "2026-08-22T01:59:00Z",
        "source_entity": entity,
        "scope": {
            "incident_id": incident_id,
            "seed_entity_ids": [ENTITY_ID],
            "domains": ["kubernetes"],
            "correlation_keys": {},
            "relation_types": ["RUNS_ON"],
            "time_window": {
                "start": "2026-08-22T01:45:00Z",
                "end": "2026-08-22T01:59:00Z",
            },
            "max_entities": 1,
            "max_depth": 1,
        },
        "state_paths": [
            {
                "path_id": "path-agent-rca-fixture-0001",
                "entities": [entity],
                "relations": [],
                "evidence_ids": [item["evidence_id"] for item in evidence],
            }
        ],
        "evidence_ids": [item["evidence_id"] for item in evidence],
        "recent_change_evidence_ids": [],
        "missing_evidence": [],
        "collector_failures": list(collector_failures),
        "localization": {
            "strategy": "stategraph",
            "candidate_entities_before": 1,
            "candidate_entities_after": 1,
            "context_completeness": 1.0,
        },
    }
    if second_pod:
        unrelated = {
            **entity,
            "entity_id": EntityIdentity.kubernetes_resource(
                cluster_id="gcp-dev-01", uid="pod-unrelated-0001"
            ).entity_id,
            "name": "unrelated",
            "external_ref": "pod-unrelated-0001",
        }
        context["scope"]["max_entities"] = 2
        context["localization"]["candidate_entities_before"] = 2
        context["localization"]["candidate_entities_after"] = 2
        context["state_paths"].append({
            "path_id": "path-agent-unrelated-0001",
            "entities": [unrelated],
            "relations": [],
            "evidence_ids": list(context["evidence_ids"]),
        })
    repository.store_context(context)
    repository.transition(
        incident_id,
        expected_status="LOCALIZING",
        next_status="ANALYZING",
        occurred_at=NOW,
    )
    return repository, incident_id, context["context_id"]


def service(repository, runner):
    return AgentRCAService(
        repository,
        BoundedKnowledgeRetriever(
            StaticKnowledgeRepository(), utc_now=lambda: NOW
        ),
        runner,
    )


class AgentRCAServiceTests(unittest.TestCase):
    def test_optional_evidence_batch_round_trips_only_shared_scope(self) -> None:
        payload = {
            "incident_id": "inc-fixture",
            "subject": {"name": "checkout", "namespace": "a-long-fixture-namespace"},
            "window": {"start": "2026-08-22T01:45:00Z", "end": "2026-08-22T01:59:00Z"},
            "source": "prometheus",
            "facts": {"peak": 1},
        }
        results = [
            {"status": "SUCCEEDED", "result": {**payload, "evidence_id": f"ev-fixture-{i}"}}
            for i in range(3)
        ]
        original = json.dumps({"results": results}, separators=(",", ":"))
        text = _compact_evidence_batch(results, original)
        self.assertLess(len(text.encode("utf-8")), len(original.encode("utf-8")))
        compact = json.loads(text)
        self.assertEqual(
            [
                {**item, "result": {**compact["shared_evidence_fields"], **item["result"]}}
                for item in compact["results"]
            ],
            results,
        )
        alternatives = (
            results[:1],
            [results[0], {"status": "DENIED", "result": {}}],
            [results[0], {**results[1], "result": {**payload, "evidence_id": "ev-fixture-other", "window": {}}}],
            [results[0], {**results[1], "result": {**payload, "evidence_id": "ev-fixture-other", "source": "logs"}}],
        )
        for alternative in alternatives:
            original = json.dumps({"results": alternative}, separators=(",", ":"))
            self.assertEqual(_compact_evidence_batch(alternative, original), original)

    def test_sdk_runner_logs_only_token_categories_and_preserves_totals(self) -> None:
        sdk_runner = ClaudeMessagesRunner("fake-agent-model", client=object())

        class CaptureRunner(SuccessfulFakeRunner):
            def run(self, invocation):
                self.invocation = invocation
                return super().run(invocation)

        capture = CaptureRunner()
        repository, incident_id, context_id = prepared_repository()
        service(repository, capture).run(
            incident_id, context_id=context_id, generated_at=NOW
        )
        response = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=7,
                cache_creation_input_tokens=13,
                cache_read_input_tokens=23,
                output_tokens=5,
            ),
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text='{"private": "response text"}')],
        )
        with patch.object(sdk_runner, "_request", return_value=response):
            with self.assertLogs("incident_platform.agent_rca.token_usage", "INFO") as logs:
                result = sdk_runner.run(capture.invocation)
        self.assertEqual(
            (result.input_tokens, result.output_tokens, result.total_tokens),
            (43, 5, 48),
        )
        self.assertEqual(
            [json.loads(record.getMessage()) for record in logs.records],
            [{
                "event": "agent_rca_token_usage",
                "turn": 1,
                "uncached_input_tokens": 7,
                "cache_creation_input_tokens": 13,
                "cache_read_input_tokens": 23,
                "output_tokens": 5,
            }],
        )
        with (
            patch.dict("os.environ", {"AGENT_RCA_LOG_TOKEN_USAGE": "1"}),
            patch.object(sdk_runner, "_request", return_value=response),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            sdk_runner.run(capture.invocation)
        self.assertEqual(json.loads(stderr.getvalue()), json.loads(logs.records[0].getMessage()))

    def test_sdk_runner_disables_context_bearing_failure_logs(self) -> None:
        ClaudeMessagesRunner("fake-agent-model")

        self.assertTrue(logging.getLogger("anthropic").disabled)

    def test_sdk_runner_uses_explicit_strict_contract_aligned_output_schema(
        self,
    ) -> None:
        output_format = ClaudeMessagesRunner("fake-agent-model").output_format
        generated = AgentRCADraft.model_json_schema()
        frozen = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "contracts/schemas/agent-rca-draft.schema.json"
            ).read_text(encoding="utf-8")
        )

        self.assertEqual(output_format["type"], "json_schema")
        self.assertIs(output_format["schema"]["additionalProperties"], False)
        # The API cannot express upper item limits; the Gate's contract does.
        self.assertNotIn("maxItems", output_format["schema"]["properties"]["hypotheses"])
        self.assertEqual(
            generated["properties"]["incident_id"]["pattern"],
            frozen["properties"]["incident_id"]["pattern"],
        )
        self.assertEqual(
            generated["properties"]["context_id"]["pattern"],
            frozen["properties"]["context_id"]["pattern"],
        )
        self.assertEqual(
            generated["properties"]["hypotheses"]["minItems"],
            frozen["properties"]["hypotheses"]["minItems"],
        )
        self.assertEqual(
            generated["properties"]["hypotheses"]["maxItems"],
            frozen["properties"]["hypotheses"]["maxItems"],
        )
        self.assertEqual(
            generated["properties"]["limitations"]["maxItems"],
            frozen["properties"]["limitations"]["maxItems"],
        )

        generated_root = generated["$defs"]["DraftRootCause"]["properties"]
        generated_hypothesis = generated["$defs"]["DraftHypothesis"][
            "properties"
        ]
        generated_remediation = generated["$defs"]["DraftRemediation"][
            "properties"
        ]
        frozen_root = frozen["$defs"]["rootCause"]["properties"]
        frozen_hypothesis = frozen["$defs"]["hypothesis"]["properties"]
        frozen_remediation = frozen["$defs"]["remediation"]["properties"]

        self.assertEqual(
            generated_root["entity_id"]["pattern"],
            frozen_root["entity_id"]["pattern"],
        )
        self.assertEqual(
            generated_hypothesis["entity_id"]["pattern"],
            frozen_hypothesis["entity_id"]["pattern"],
        )
        for property_name in (
            "supporting_evidence_ids",
            "contradicting_evidence_ids",
        ):
            self.assertEqual(
                generated_root[property_name]["maxItems"],
                frozen["$defs"]["evidenceIds"]["maxItems"],
            )
            self.assertEqual(
                generated_root[property_name]["items"]["pattern"],
                frozen["$defs"]["evidenceIds"]["items"]["pattern"],
            )
            self.assertEqual(
                generated_hypothesis[property_name]["maxItems"],
                frozen["$defs"]["evidenceIds"]["maxItems"],
            )
        self.assertEqual(
            generated_root["reference_document_ids"]["maxItems"],
            frozen["$defs"]["referenceIds"]["maxItems"],
        )
        self.assertEqual(
            generated_hypothesis["missing_evidence"]["maxItems"],
            frozen_hypothesis["missing_evidence"]["maxItems"],
        )
        self.assertEqual(
            generated_remediation["suggestions"]["maxItems"],
            frozen_remediation["suggestions"]["maxItems"],
        )
        self.assertEqual(
            generated_remediation["verification_conditions"]["maxItems"],
            frozen_remediation["verification_conditions"]["maxItems"],
        )
        # Conditional semantics and uniqueness are intentionally enforced by
        # the frozen contract/Evidence Gate because the API strict subset does
        # not support the contract's allOf/if/then or uniqueItems keywords.
        self.assertNotIn("allOf", generated)
        self.assertIn("allOf", frozen)
        self.assertNotIn(
            "uniqueItems", generated_root["supporting_evidence_ids"]
        )
        self.assertTrue(frozen["$defs"]["evidenceIds"]["uniqueItems"])

    def test_evidence_tool_accepts_only_a_bounded_batch(self) -> None:
        tool = next(item for item in _AGENT_TOOLS if item["name"] == "inspect_evidence")
        candidate_refs = tool["input_schema"]["properties"]["candidate_refs"]

        self.assertTrue(tool["strict"])
        self.assertEqual(candidate_refs["type"], "array")
        self.assertEqual(candidate_refs["items"]["enum"][0], "E1")
        self.assertEqual(candidate_refs["items"]["enum"][-1], "E12")

        # The batch size is enforced when the call runs, before any read.
        runtime = AgentToolRuntime(
            context_evidence_ids=frozenset(),
            evidence_by_id={},
            reference_by_id={},
            max_tool_calls=12,
        )
        for refs in ([], ["E1", "E2", "E3", "E4", "E5"], ["E13"]):
            result, is_error = _run_agent_tool(
                runtime, "inspect_evidence", {"candidate_refs": refs}
            )
            self.assertTrue(is_error)
            self.assertEqual(json.loads(result), {"status": "INVALID_INPUT"})
        self.assertEqual(runtime.attempted_tool_calls, 0)
        self.assertEqual(
            _run_agent_tool(runtime, "run_shell", {"command": "id"}),
            ('{"status":"UNKNOWN_TOOL"}', True),
        )

    def test_evidence_batch_preserves_unicode_audit_and_budget(self) -> None:
        evidence_id = "ev-candidate-0001"
        summary = "체크아웃 컨테이너 종료"
        runtime = AgentToolRuntime(
            context_evidence_ids=frozenset({evidence_id}),
            evidence_by_id={
                evidence_id: {"evidence_id": evidence_id, "summary": summary},
            },
            reference_by_id={},
            max_tool_calls=2,
            evidence_id_by_candidate_ref={"E1": evidence_id},
        )

        response, is_error = _run_agent_tool(
            runtime, "inspect_evidence", {"candidate_refs": ["E1", "E2", "E1"]}
        )

        self.assertFalse(is_error)
        self.assertIn(summary, response)
        success, denied, exhausted = json.loads(response)["results"]
        self.assertEqual(success["status"], "SUCCEEDED")
        self.assertEqual(success["result"]["evidence_id"], evidence_id)
        self.assertEqual(success["result"]["summary"], summary)
        self.assertEqual(denied, {"status": "DENIED", "result": {}})
        self.assertEqual(exhausted, {"status": "BUDGET_EXHAUSTED"})
        self.assertEqual(runtime.attempted_tool_calls, 3)
        self.assertEqual(runtime.inspected_evidence_ids, {evidence_id})
        self.assertEqual(
            [event["requested_id"] for event in runtime.tool_events], ["E1", "E2"]
        )
        for result, event in zip((success, denied), runtime.tool_events, strict=True):
            canonical = json.dumps(
                result, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            )
            digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()
            self.assertEqual(event["result_hash"], f"sha256:{digest}")

    def test_real_agent_boundary_persists_a_gated_report_and_audit(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        run = service(repository, SuccessfulFakeRunner()).run(
            incident_id, context_id=context_id, generated_at=NOW
        )

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(run.report["status"], "conclusive")
        self.assertEqual(run.audit["status"], "SUCCEEDED")
        self.assertNotIn("contract_failure", run.audit)
        self.assertEqual(len(run.audit["candidate_evidence_ids"]), 2)
        self.assertEqual(run.audit["budget"]["max_evidence_candidates"], 8)
        self.assertEqual(run.audit["input_projection"]["candidate_evidence"], 2)
        self.assertEqual(len(run.audit["inspected_evidence_ids"]), 2)
        self.assertEqual(len(run.audit["inspected_reference_document_ids"]), 1)
        self.assertEqual(
            run.report["root_cause"]["reference_document_ids"],
            ["ref-agent-runbook-document-0001"],
        )
        self.assertEqual(
            repository.get_agent_run(run.audit["agent_run_id"]), run.audit
        )

    def test_root_cause_rejects_evidence_for_another_entity(self) -> None:
        repository, incident_id, context_id = prepared_repository(second_pod=True)
        with self.assertRaisesRegex(ContractViolation, "claimed Entity"):
            service(repository, MisattributedFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(audit["reason_code"], "GATE_PROOF_INSUFFICIENT")
        self.assertEqual(repository.query_reports(incident_id=incident_id, limit=10), [])
        self.assertEqual(repository.get(incident_id)["status"], "FAILED")
        self.assertNotIn("untrusted-draft-marker", json.dumps(audit))

    def test_partial_root_rejects_evidence_for_another_entity(self) -> None:
        repository, incident_id, context_id = prepared_repository(second_pod=True)
        with self.assertRaisesRegex(ContractViolation, "claimed Entity") as raised:
            service(repository, MisattributedFakeRunner(decision="PARTIAL")).run(
                incident_id, context_id=context_id, generated_at=NOW
            )
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(audit["reason_code"], "GATE_PROOF_INSUFFICIENT")
        self.assertEqual(repository.query_reports(incident_id, limit=10), [])
        self.assertNotIn("untrusted-draft-marker", json.dumps(audit))
        self.assertNotIn("untrusted-draft-marker", str(raised.exception))

    def test_root_and_leading_entity_must_align_with_safe_failure_audit(self) -> None:
        repository, incident_id, context_id = prepared_repository(second_pod=True)
        with self.assertRaisesRegex(ContractViolation, "Entity must match") as raised:
            service(repository, MisattributedFakeRunner(leading_only=True)).run(
                incident_id, context_id=context_id, generated_at=NOW
            )
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(audit["reason_code"], "GATE_ROOT_LEADING_MISMATCH")
        self.assertEqual(repository.query_reports(incident_id, limit=10), [])
        self.assertNotIn("untrusted-draft-marker", json.dumps(audit))
        self.assertNotIn("untrusted-draft-marker", str(raised.exception))

    def test_rootless_abstention_remains_valid(self) -> None:
        repository, incident_id, context_id = prepared_repository()
        run = service(repository, AbstainingFakeRunner()).run(
            incident_id, context_id=context_id, generated_at=NOW
        )
        self.assertEqual(run.audit["status"], "SUCCEEDED")
        self.assertEqual(run.report["status"], "inconclusive")
        self.assertIsNone(run.report["root_cause"])
        self.assertEqual(run.report["remediation"]["suggestions"], [])

    def test_invalid_draft_audit_records_only_safe_contract_coordinates(
        self,
    ) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(
            ContractViolation, "frozen output contract"
        ):
            service(repository, InvalidConfidenceFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(
            audit["reason_code"], "GATE_DRAFT_CONTRACT_INVALID"
        )
        self.assertEqual(
            audit["contract_failure"],
            {
                "schema_name": "agent-rca-draft.schema.json",
                "instance_pointer": "/hypotheses/0/confidence",
                "schema_pointer": (
                    "/properties/hypotheses/items/properties/confidence/maximum"
                ),
                "keyword": "maximum",
                "error_count": 1,
            },
        )
        serialized = json.dumps(audit, sort_keys=True)
        self.assertNotIn("1.25", serialized)
        self.assertNotIn("greater than the maximum", serialized)

    def test_an_invalid_draft_of_a_later_contract_keeps_its_audit(self) -> None:
        class LaterContractRunner(InvalidConfidenceFakeRunner):
            def run(self, invocation: AgentInvocation) -> AgentModelRun:
                run = super().run(invocation)
                run.draft["schema_version"] = version  # type: ignore[index]
                return run

        for version, schema_name in (
            ("1.2.0", "agent-rca-draft-v1.2.schema.json"),
            ("1.3.0", "agent-rca-draft-v1.3.schema.json"),
        ):
            with self.subTest(version=version):
                repository, incident_id, context_id = prepared_repository()
                with self.assertRaisesRegex(
                    ContractViolation, "frozen output contract"
                ):
                    service(repository, LaterContractRunner()).run(
                        incident_id, context_id=context_id, generated_at=NOW
                    )
                (audit,) = repository.query_agent_runs(incident_id, limit=2)
                self.assertEqual(
                    audit["reason_code"], "GATE_DRAFT_CONTRACT_INVALID"
                )
                self.assertEqual(
                    audit["contract_failure"]["schema_name"], schema_name
                )
                self.assertNotIn("1.25", json.dumps(audit["contract_failure"]))

    def test_structurally_invalid_draft_still_persists_failure_audit(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(
            ContractViolation, "frozen output contract"
        ):
            service(repository, MissingDraftFieldsFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(
            audit["reason_code"], "GATE_DRAFT_CONTRACT_INVALID"
        )
        self.assertEqual(audit["contract_failure"]["instance_pointer"], "")
        self.assertEqual(audit["contract_failure"]["keyword"], "required")
        self.assertEqual(audit["cited_evidence_ids"], [])
        self.assertEqual(audit["cited_reference_document_ids"], [])

    def test_evidence_gate_rejects_an_invented_evidence_id(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "outside frozen Context"):
            service(repository, SuccessfulFakeRunner(invented=True)).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(
            audit["reason_code"], "GATE_UNKNOWN_EVIDENCE_CITATION"
        )

    def test_collector_failure_rejects_conclusive_with_specific_reason(self) -> None:
        repository, incident_id, context_id = prepared_repository(
            collector_failures=(
                {
                    "collector": "kubernetes",
                    "error": "bounded Event coverage was partial",
                },
            )
        )

        with self.assertRaisesRegex(ContractViolation, "collector failures"):
            service(repository, SuccessfulFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(
            audit["reason_code"], "GATE_CONCLUSIVE_COLLECTOR_FAILURE"
        )
        self.assertNotIn("bounded Event coverage", str(audit))

    def test_partial_result_accepts_proven_root_with_collector_failure(self) -> None:
        repository, incident_id, context_id = prepared_repository(
            collector_failures=(
                {
                    "collector": "kubernetes",
                    "error": "bounded Event coverage was partial",
                },
            )
        )

        run = service(repository, PartialProofFakeRunner()).run(
            incident_id, context_id=context_id, generated_at=NOW
        )

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(run.report["status"], "partial")
        self.assertEqual(
            run.report["root_cause"]["cause_id"],
            "kubernetes.container-oomkilled",
        )

    def test_competing_hypothesis_requires_positive_supporting_evidence(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "supporting Evidence"):
            service(repository, UnsupportedCompetingHypothesisFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "GATE_REJECTED")
        self.assertEqual(
            audit["reason_code"], "GATE_HYPOTHESIS_SUPPORT_MISSING"
        )

    def test_evidence_gate_requires_root_and_leading_taxonomy_alignment(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "leading hypothesis"):
            service(repository, MismatchedTaxonomyFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_evidence_gate_rejects_taxonomy_label_without_registered_proof(
        self,
    ) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "registered Evidence policy"):
            service(repository, UnsupportedCauseEvidenceFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_evidence_gate_accepts_complementary_channels_from_one_source(
        self,
    ) -> None:
        repository, incident_id, context_id = prepared_repository(
            evidence_profile="image-pull"
        )

        run = service(repository, ImagePullFakeRunner()).run(
            incident_id, context_id=context_id, generated_at=NOW
        )

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(
            run.report["root_cause"]["cause_id"],
            "kubernetes.image-pull-failure",
        )

    def test_evidence_gate_requires_tool_inspection_before_citation(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "without tool inspection"):
            service(repository, SuccessfulFakeRunner(inspect_second=False)).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_model_failure_is_audited_and_marks_incident_failed(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(RuntimeError, "model unavailable"):
            service(repository, FailingFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_max_turns_failure_is_audited_as_budget_exhaustion(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaises(AgentModelBudgetExceeded):
            service(repository, MaxTurnsFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        self.assertEqual(audit["status"], "BUDGET_EXHAUSTED")
        self.assertEqual(audit["reason_code"], "MODEL_BUDGET_EXCEEDED")
        self.assertEqual(audit["usage"]["tool_calls"], 1)
        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_conclusive_result_requires_a_complete_registered_proof(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "registered Evidence policy"):
            service(repository, SuccessfulFakeRunner(single_evidence=True)).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_rootless_result_cannot_recommend_remediation(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaises(ContractViolation):
            service(repository, UnsupportedRemediationFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_tool_attempts_beyond_the_budget_are_rejected(self) -> None:
        repository, incident_id, context_id = prepared_repository()

        with self.assertRaisesRegex(ContractViolation, "investigation budget"):
            service(repository, SuccessfulFakeRunner(exhaust_tool_budget=True)).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

        self.assertEqual(repository.get(incident_id)["status"], "FAILED")

    def test_non_analyzing_incident_cannot_skip_the_lifecycle(self) -> None:
        repository, incident_id, context_id = prepared_repository()
        repository.transition(
            incident_id,
            expected_status="ANALYZING",
            next_status="FAILED",
            occurred_at=NOW,
        )

        with self.assertRaisesRegex(Exception, "requires ANALYZING"):
            service(repository, SuccessfulFakeRunner()).run(
                incident_id, context_id=context_id, generated_at=NOW
            )

    def test_candidate_selector_is_deterministic_and_preserves_source_diversity(
        self,
    ) -> None:
        context = {
            "source_entity": {
                "entity_id": ENTITY_ID,
                "entity_type": "Pod",
                "domain": "kubernetes",
                "name": "checkoutservice",
                "scope": {
                    "cluster_id": "gcp-dev-01",
                    "namespace": "online-boutique",
                },
            },
            "evidence_ids": [f"ev-candidate-{index:04d}" for index in range(1, 10)],
            "recent_change_evidence_ids": ["ev-candidate-0009"],
            "state_paths": [],
        }
        sources_and_kinds = (
            ("kubernetes", "resource-state"),
            ("kubernetes", "kubernetes-event"),
            ("prometheus", "metric-summary"),
            ("loki", "log-pattern"),
            ("deployment", "deployment-change"),
            ("trace", "trace-summary"),
            ("network", "network-flow-summary"),
            ("hubble", "network-flow-summary"),
            ("deployment", "state-diff"),
        )
        evidence = []
        for index, (source, kind) in enumerate(sources_and_kinds, start=1):
            evidence.append(
                {
                    "evidence_id": f"ev-candidate-{index:04d}",
                    "source": source,
                    "kind": kind,
                    "observed_at": "2026-08-22T01:58:30Z",
                    "subject": {
                        "cluster_id": "gcp-dev-01",
                        "kind": "Pod",
                        "namespace": "online-boutique",
                        "name": "checkoutservice",
                    },
                    "summary": f"candidate {index}",
                    "quality": {
                        "freshness": "recent",
                        "completeness": 1.0,
                        "confidence": 0.9,
                    },
                }
            )
        selector = EvidenceCandidateSelector()

        selected = selector.select(context, evidence, max_candidates=4)
        selected_reversed = selector.select(
            context, list(reversed(evidence)), max_candidates=4
        )

        self.assertEqual(selected, selected_reversed)
        self.assertEqual(selected[0], "ev-candidate-0009")
        self.assertEqual(len(selected), 4)
        selected_sources = {
            next(item["source"] for item in evidence if item["evidence_id"] == item_id)
            for item_id in selected
        }
        self.assertEqual(len(selected_sources), 4)

    def test_candidate_selector_prioritizes_registered_proof_pairs(self) -> None:
        subject = {
            "cluster_id": "gcp-dev-01",
            "kind": "Pod",
            "namespace": "online-boutique",
            "name": "checkoutservice",
            "uid": "pod-checkoutservice-0001",
        }
        evidence = [
            {
                "evidence_id": f"ev-causal-priority-{index:04d}",
                "source": "deployment",
                "kind": "deployment-change",
                "observed_at": "2026-08-22T01:58:30Z",
                "subject": subject,
                "summary": f"high-ranking distractor {index}",
                "facts": {},
                "quality": {
                    "freshness": "live",
                    "completeness": 1.0,
                    "confidence": 1.0,
                },
            }
            for index in range(1, 7)
        ]
        evidence.extend(
            (
                {
                    "evidence_id": "ev-causal-priority-0007",
                    "source": "kubernetes",
                    "kind": "resource-state",
                    "observed_at": "2026-08-22T01:58:20Z",
                    "subject": subject,
                    "summary": "OOMKilled termination",
                    "facts": {"last_termination_reason": "OOMKilled"},
                    "quality": {
                        "freshness": "recent",
                        "completeness": 0.8,
                        "confidence": 0.8,
                    },
                },
                {
                    "evidence_id": "ev-causal-priority-0008",
                    "source": "prometheus",
                    "kind": "metric-summary",
                    "observed_at": "2026-08-22T01:58:20Z",
                    "subject": subject,
                    "summary": "same-UID restart delta",
                    "facts": {
                        "metric": "restart_count_delta",
                        "peak_delta": 1.0,
                    },
                    "quality": {
                        "freshness": "recent",
                        "completeness": 0.8,
                        "confidence": 0.8,
                    },
                },
            )
        )
        context = {
            "source_entity": {
                "entity_id": ENTITY_ID,
                "entity_type": "Pod",
                "domain": "kubernetes",
                "name": "checkoutservice",
                "scope": {
                    "cluster_id": "gcp-dev-01",
                    "namespace": "online-boutique",
                },
            },
            "evidence_ids": [item["evidence_id"] for item in evidence],
            "recent_change_evidence_ids": ["ev-causal-priority-0001"],
            "state_paths": [],
        }
        selector = EvidenceCandidateSelector()

        selected = selector.select(context, evidence, max_candidates=4)
        selected_reversed = selector.select(
            context, list(reversed(evidence)), max_candidates=4
        )

        self.assertEqual(selected, selected_reversed)
        self.assertEqual(
            selected[:2],
            ("ev-causal-priority-0007", "ev-causal-priority-0008"),
        )

    def test_investigation_view_deduplicates_paths_and_omits_full_payloads(
        self,
    ) -> None:
        repository, incident_id, context_id = prepared_repository()
        context = repository.get_context(context_id)
        evidence = repository.list_evidence(incident_id)
        repeated = copy.deepcopy(context["state_paths"][0])
        context["state_paths"] = []
        for index in range(42):
            path = copy.deepcopy(repeated)
            path["path_id"] = f"path-repeated-{index:04d}"
            context["state_paths"].append(path)
        candidate_ids = EvidenceCandidateSelector().select(
            context, evidence, max_candidates=8
        )

        view = AgentInvestigationView.build(context, evidence, candidate_ids)
        candidate_set = set(candidate_ids)
        invocation = AgentInvocation(
            context=context,
            evidence=tuple(evidence),
            references=(),
            tool_runtime=AgentToolRuntime(
                context_evidence_ids=frozenset(candidate_ids),
                evidence_by_id={
                    item["evidence_id"]: item
                    for item in evidence
                    if item["evidence_id"] in candidate_set
                },
                reference_by_id={},
                max_tool_calls=12,
            ),
            policy=AgentRCAPolicy(),
            investigation_view=view,
        )
        serialized = json.dumps(view.package, sort_keys=True)
        model_input = _agent_input(invocation)
        decoded_input = json.loads(model_input)
        legacy = json.dumps(
            {"frozen_context": context, "evidence_catalog": evidence},
            sort_keys=True,
        )

        self.assertEqual(view.total_state_paths, 42)
        self.assertEqual(view.included_state_paths, 1)
        self.assertLess(view.serialized_bytes, len(legacy.encode("utf-8")) // 2)
        self.assertIn('"investigation_view":', model_input)
        self.assertEqual(
            decoded_input["hard_rules"]["allowed_root_cause_ids"],
            [
                "kubernetes.container-oomkilled",
                "kubernetes.image-pull-failure",
                "kubernetes.missing-configmap",
                "network.policy-denied-dependency",
            ],
        )
        self.assertEqual(
            decoded_input["hard_rules"]["allowed_claim_entity_ids"],
            sorted(
                item["entity_id"]
                for item in decoded_input["investigation_view"]["entity_catalog"]
            ),
        )
        self.assertTrue(
            decoded_input["hard_rules"][
                "claim_entity_id_must_come_from_entity_catalog"
            ]
        )
        self.assertTrue(
            decoded_input["hard_rules"][
                "root_cause_matches_rank_one_hypothesis"
            ]
        )
        self.assertEqual(
            decoded_input["hard_rules"]["hypothesis_status_policy"],
            {
                "supported_requires_supporting_evidence": True,
                "competing_requires_supporting_evidence": True,
                "no_positive_cause_evidence_status": "unresolved",
                "contradicted_status": "rejected",
            },
        )
        self.assertEqual(
            decoded_input["hard_rules"][
                "conclusive_minimum_distinct_evidence_channels"
            ],
            2,
        )
        self.assertEqual(
            decoded_input["hard_rules"][
                "conclusive_minimum_context_completeness"
            ],
            0.7,
        )
        self.assertEqual(
            decoded_input["hard_rules"]["context_completeness_policy"],
            {
                "conclusive_forbidden_below_minimum": True,
                "proof_complete_decision": "PARTIAL",
                "proof_incomplete_decision": "INCONCLUSIVE",
            },
        )
        self.assertEqual(
            decoded_input["hard_rules"]["collector_failure_policy"],
            {
                "conclusive_forbidden": True,
                "proof_complete_decision": "PARTIAL",
                "proof_incomplete_decision": "INCONCLUSIVE",
            },
        )
        self.assertTrue(
            decoded_input["hard_rules"]["evidence_tool_uses_candidate_refs"]
        )
        catalog = decoded_input["investigation_view"][
            "candidate_evidence_catalog"
        ]
        self.assertEqual(
            [item["candidate_ref"] for item in catalog],
            [f"E{index}" for index in range(1, len(candidate_ids) + 1)],
        )
        self.assertTrue(all("evidence_id" not in item for item in catalog))
        self.assertEqual(
            decoded_input["hard_rules"]["registered_cause_evidence_requirements"]
            ["kubernetes.container-oomkilled"],
            [
                "An exact Pod-scoped OOMKilled termination or kernel memcg OOM signature",
                "Prometheus restart_count_delta at or above 1 for the same Pod UID",
            ],
        )
        self.assertNotIn('"frozen_context":', model_input)
        self.assertNotIn('"facts"', serialized)
        self.assertNotIn('"provenance"', serialized)

    def test_tool_runtime_denies_evidence_outside_the_candidate_catalog(self) -> None:
        runtime = AgentToolRuntime(
            context_evidence_ids=frozenset({"ev-candidate-0001"}),
            evidence_by_id={
                "ev-candidate-0001": {"evidence_id": "ev-candidate-0001"},
                "ev-candidate-0002": {"evidence_id": "ev-candidate-0002"},
            },
            reference_by_id={},
            max_tool_calls=2,
        )

        denied = json.loads(runtime.inspect_evidence("ev-candidate-0002"))

        self.assertEqual(denied["status"], "DENIED")
        self.assertNotIn("ev-candidate-0002", runtime.inspected_evidence_ids)

    def test_tool_runtime_resolves_short_candidate_ref_to_exact_evidence_id(
        self,
    ) -> None:
        content_digest = "a" * 64
        runtime = AgentToolRuntime(
            context_evidence_ids=frozenset({"ev-candidate-0001"}),
            evidence_by_id={
                "ev-candidate-0001": {
                    "evidence_id": "ev-candidate-0001",
                    "provenance": {
                        "provider": "fixture-provider",
                        "content_hash": f"sha256:{content_digest}",
                    },
                },
            },
            reference_by_id={},
            max_tool_calls=2,
            evidence_id_by_candidate_ref={"E1": "ev-candidate-0001"},
        )

        result = json.loads(runtime.inspect_candidate("E1"))

        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(result["result"]["evidence_id"], "ev-candidate-0001")
        self.assertEqual(
            result["result"]["provenance"],
            {"provider": "fixture-provider"},
        )
        self.assertNotIn(content_digest, json.dumps(result, sort_keys=True))
        self.assertEqual(runtime.inspected_evidence_ids, {"ev-candidate-0001"})
        self.assertEqual(runtime.tool_events[0]["requested_id"], "E1")

    def test_candidate_budget_must_support_distinct_evidence_channels(self) -> None:
        with self.assertRaisesRegex(ValueError, "between 2 and 12"):
            AgentRCAPolicy(max_evidence_candidates=1)
        with self.assertRaisesRegex(ValueError, "candidate budget"):
            AgentRCAPolicy(
                max_evidence_candidates=2,
                minimum_conclusive_evidence_channels=3,
            )


if __name__ == "__main__":
    unittest.main()
