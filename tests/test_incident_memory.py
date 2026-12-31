"""Reviewed past Incidents: storage, scoped hybrid search and their use in reports."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import tempfile
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import tests.test_sli_rca_pipeline as pipeline
import tools.manage_incident_memory as cli
import tools.run_agent_worker as agent_runtime
import tools.sync_knowledge_vectors as sync_tool
from incident_platform.agent_rca import AgentToolRuntime, _agent_input
from incident_platform.embeddings import OLLAMA_MODELS, OfflineHashEmbeddingProvider
from incident_platform.errors import ContractViolation, KnowledgeRepositoryError
from incident_platform.incident_memory import (
    PostgreSQLIncidentMemoryRepository,
    _content_hash,
    _reference_document,
    render_past_incident,
    validate_past_incident,
)
from incident_platform.incident_work import InMemoryIncidentAnalysisWorkRepository
from incident_platform.knowledge import (
    OPERATIONAL_DOCUMENT_TYPES,
    PAST_INCIDENT_TYPE,
    BoundedKnowledgeRetriever,
    PastIncidentScope,
)
from incident_platform.postgresql import apply_migrations
from incident_platform.reporting import render_markdown
from incident_platform.sli_reporting import SLIAwareRCAService
from incident_platform.vector_knowledge import (
    DEFAULT_VECTOR_MIGRATIONS_DIR,
    PostgreSQLVectorKnowledgeIndex,
    QueryEmbeddingCache,
    apply_vector_migrations,
)
from tests.test_agent_worker_runtime import config as worker_config
from tests.test_knowledge_retrieval import localized_context
from tests.test_standalone_runtime import service_environment


UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads(
    (ROOT / "contracts/examples/incident-memory.example.json").read_text("utf-8")
)
HYBRID = "entity-key+lexical+vector-rrf"
TERMS = ("checkoutservice", "latency")


def case(number=1, **changes):
    """One approved case in the environment of ``localized_context``."""

    return {
        **copy.deepcopy(EXAMPLE),
        "incident_id": f"inc-past-case-{number:04d}",
        "cluster_id": "gcp-dev-01",
        "namespace": "online-boutique",
        "service": "checkoutservice",
        "occurred_at": "2026-07-01T00:00:00Z",
        "reviewed_at": "2026-07-02T00:00:00Z",
        **changes,
    }


def scope(**changes):
    values = {
        "incident_id": "inc-knowledge-fixture-0001",
        "cluster_id": "gcp-dev-01",
        "namespace": "online-boutique",
        "services": ("checkoutservice",),
        "triggered_at": datetime(2026, 8, 22, 0, 55, tzinfo=UTC),
        "frozen_at": datetime(2026, 8, 22, 0, 59, tzinfo=UTC),
        **changes,
    }
    return PastIncidentScope(**values)


def as_document(record, *, status=None):
    content = render_past_incident(record)
    return _reference_document(
        (
            "ref-" + record["incident_id"],
            1,
            status or record["review_status"],
            record["title"],
            content,
            _content_hash(content),
            record,
        )
    )


class CountingProvider(OfflineHashEmbeddingProvider):
    """The offline embedder, counting what a paid provider would be sent."""

    def __init__(self, dimensions=1536, model_name="offline-hash-v1"):
        self.dimensions = dimensions
        self.model_name = model_name
        self.requests = 0
        self.texts = []
        self.failing = False

    def embed(self, texts):
        if self.failing:
            raise KnowledgeRepositoryError("embedding provider request failed")
        self.requests += 1
        self.texts.extend(texts)
        return super().embed(texts)

    def reset(self):
        self.requests, self.texts = 0, []


class EmptyCorpus:
    def list_documents(self, *, limit):
        return ()


class LeakyRepository:
    """Returns whatever it holds, as a faulty store without a scope would."""

    def __init__(self, *documents, failing=(), neighbours=()):
        self.documents = documents
        self.failing = failing
        self.neighbours = neighbours

    def semantic_neighbours(self, query_text, *, scope, limit):
        if "vector" in self.failing:
            raise KnowledgeRepositoryError("vector index offline")
        return self.neighbours

    def find_documents(self, scope, *, query_terms, include_ids, limit):
        if "store" in self.failing:
            raise KnowledgeRepositoryError("store offline")
        return self.documents


class FailingIndex:
    calls = 0

    def search(self, query_text, *, candidates, limit):
        self.calls += 1
        raise KnowledgeRepositoryError("vector index offline")


def retrieve(past_incidents, *, terms=TERMS, limits=None, corpus=None, **options):
    return BoundedKnowledgeRetriever(
        corpus or EmptyCorpus(), past_incidents=past_incidents, **options
    ).retrieve(
        localized_context_for_service(),
        request_id="kreq-incident-memory-0001",
        allowed_document_types=(*OPERATIONAL_DOCUMENT_TYPES, PAST_INCIDENT_TYPE),
        query_terms=terms,
        past_incident_scope=limits or scope(),
    )


def localized_context_for_service():
    context = localized_context()
    context["source_entity"]["name"] = "checkoutservice"
    return context


def found(run):
    return [item["past_incident"]["incident_id"] for item in run.references]


class ScopeTests(unittest.TestCase):
    def test_only_the_same_service_environment_and_an_earlier_review_pass(self):
        allowed = case(1)
        rejected = [
            case(2, service="cartservice"),
            case(3, namespace="staging"),
            case(4, cluster_id="gcp-prod-01"),
            case(5, incident_id="inc-knowledge-fixture-0001"),
            case(6, occurred_at="2026-08-22T00:55:00Z", reviewed_at="2026-08-22T00:56:00Z"),
            case(7, reviewed_at="2026-08-22T01:00:00Z"),
        ]
        run = retrieve(
            LeakyRepository(
                *(as_document(item) for item in (allowed, *rejected)),
                as_document(case(8), status="draft"),
                as_document(case(9), status="retired"),
            )
        )
        self.assertEqual(found(run), [allowed["incident_id"]])
        self.assertEqual(
            run.audit["excluded_counts"],
            {"past_incident_scope": 6, "draft": 1, "retired": 1},
        )
        reference = run.references[0]
        self.assertEqual(reference["source_class"], "incident-memory")
        self.assertNotIn("evidence_id", reference)

    def test_scope_uses_the_alert_and_the_localized_service(self):
        context = localized_context_for_service()
        context["source_entity"].update(entity_type="Service", name="payments")
        incident = {
            "incident_id": "inc-current-0001",
            "triggered_at": "2026-08-22T00:55:00Z",
            "alert": {"labels": {"service": "storefront"}},
        }
        value = PastIncidentScope.from_incident(incident, context)
        self.assertEqual(value.services, ("payments", "storefront"))
        self.assertEqual((value.cluster_id, value.namespace), ("gcp-dev-01", "online-boutique"))
        # An unknown environment finds nothing instead of searching all of them.
        context["source_entity"]["scope"] = {"namespace": "online-boutique"}
        self.assertIsNone(PastIncidentScope.from_incident(incident, context))

    def test_past_cases_leave_room_for_runbooks(self):
        run = retrieve(LeakyRepository(*(as_document(case(n)) for n in range(1, 8))))
        self.assertEqual(len(run.references), 3)

    def test_nothing_is_searched_unless_a_repository_is_configured(self):
        run = retrieve(None)
        self.assertEqual(run.audit["status"], "NO_MATCH")
        self.assertNotIn("degraded_reasons", run.audit)


class FallbackTests(unittest.TestCase):
    def test_a_vector_outage_falls_back_once_and_is_audited(self):
        for failing, calls in ((("vector",), 0), ((), 1)):
            with self.subTest(failing=failing):
                index = FailingIndex()
                with self.assertLogs("incident_platform.knowledge", "WARNING") as logs:
                    run = retrieve(
                        LeakyRepository(as_document(case()), failing=failing),
                        semantic_index=index,
                        retrieval_method=HYBRID,
                        lexical_fallback=True,
                    )
                self.assertEqual(found(run), ["inc-past-case-0001"])
                self.assertEqual(run.audit["retrieval_method"], "entity-key+lexical")
                self.assertEqual(run.query["retrieval_method"], HYBRID)
                self.assertEqual(
                    run.audit["degraded_reasons"], ["SEMANTIC_INDEX_UNAVAILABLE"]
                )
                # A failure already seen is not paid for a second time.
                self.assertEqual(index.calls, calls)
                self.assertNotIn("checkoutservice", "".join(logs.output))

    def test_without_opting_in_a_vector_outage_still_fails_closed(self):
        with self.assertLogs("incident_platform.knowledge", "WARNING"):
            run = retrieve(
                LeakyRepository(as_document(case()), failing=("vector",)),
                semantic_index=FailingIndex(),
                retrieval_method=HYBRID,
            )
        self.assertEqual(run.audit["status"], "FAILED")
        self.assertEqual(run.references, ())

    def test_a_store_outage_keeps_the_runbooks(self):
        runbooks = pipeline.StaticKnowledgeRepository()
        with self.assertLogs("incident_platform.knowledge", "WARNING"):
            run = retrieve(LeakyRepository(failing=("store",)), corpus=runbooks)
        self.assertEqual(
            [item["document_type"] for item in run.references], ["runbook"]
        )
        self.assertEqual(run.audit["degraded_reasons"], ["INCIDENT_MEMORY_UNAVAILABLE"])


class RecordValidationTests(unittest.TestCase):
    now = datetime(2026, 8, 1, tzinfo=UTC)

    def test_failed_actions_are_shown_and_the_reviewer_is_not(self):
        content = render_past_incident(EXAMPLE)
        self.assertIn("- [failed] Restarted app-server", content)
        self.assertIn("not Evidence", content)
        self.assertNotIn(EXAMPLE["reviewed_by"], content)

    def test_incomplete_untimely_or_secret_records_are_rejected(self):
        for changes in (
            {"reviewed_by": " "},
            {"actions": []},
            {"review_status": "retired"},
            {"confirmed_cause": ""},
            {"occurred_at": "2026-07-03T00:00:00Z"},
            {"reviewed_at": "2026-08-02T00:00:00Z"},
            {"reviewed_at": "2026-07-02T00:00:00"},
            {"confirmed_cause": "The job used password=hunter22 for the pool."},
        ):
            with self.subTest(changes=changes), self.assertRaises(ContractViolation):
                validate_past_incident(case(**changes), now=self.now)
        self.assertEqual(validate_past_incident(case(), now=self.now), case())


class RuntimeOptInTests(unittest.TestCase):
    def config(self, **settings):
        environment = {**service_environment("agent-worker"), **settings}
        with patch.dict(os.environ, environment, clear=True):
            return agent_runtime.AgentWorkerRuntimeConfig.from_environment()

    def test_the_shipped_settings_change_nothing(self):
        config = self.config()
        self.assertFalse(config.incident_memory_enabled)
        with patch.object(
            agent_runtime,
            "embedding_provider_from_environment",
            side_effect=AssertionError,
        ), patch.object(
            agent_runtime, "ReusableConnectionFactory", side_effect=AssertionError
        ):
            retriever = agent_runtime.build_retriever(config)
        self.assertFalse(retriever.searches_past_incidents)
        self.assertEqual(retriever._retrieval_method, "entity-key+lexical")

    def test_hybrid_uses_the_local_model_and_starts_without_it(self):
        config = self.config(AGENT_RCA_KNOWLEDGE_RETRIEVAL="hybrid")
        settings = service_environment("agent-worker")
        self.assertEqual(settings["OLLAMA_BASE_URL"], "http://host.docker.internal:11434")
        with patch.dict(os.environ, settings, clear=True):
            # Neither the model nor the database is contacted here.
            retriever = agent_runtime.build_retriever(config)
        index = retriever._semantic_index
        self.assertEqual(
            (index.embedding_model, index.dimensions),
            ("ollama/qwen3-embedding:0.6b", 1024),
        )
        self.assertTrue(retriever._lexical_fallback)
        self.assertEqual(retriever.timeout_seconds, 5.0)
        with self.assertRaisesRegex(ValueError, "lexical or hybrid"):
            self.config(AGENT_RCA_KNOWLEDGE_RETRIEVAL="vector")


class SpyRunner(pipeline.KoreanAssociationClaimingRunner):
    """Inspects the past case and cites it as a reference."""

    def __init__(self, *, as_evidence=False):
        super().__init__()
        self.as_evidence = as_evidence

    def run(self, invocation):
        run = super().run(invocation)
        self.invocation = invocation
        self.past = [r for r in invocation.references if "past_incident" in r]
        draft = copy.deepcopy(dict(run.draft))
        for reference in self.past:
            reference_id = reference["reference_document_id"]
            invocation.tool_runtime.inspect_reference(reference_id)
            field = (
                "supporting_evidence_ids" if self.as_evidence else "reference_document_ids"
            )
            draft["hypotheses"][0][field].append(reference_id)
        return replace(run, draft=draft)


class SLIReportTests(pipeline.SLIRCAPipelineTests):
    """The real worker path, from collection to a stored Report."""

    def setUp(self):
        super().setUp()
        payload = pipeline.alert_payload(pipeline.ERROR_ALERT)
        payload["alerts"][0]["annotations"]["summary"] = "HTTP 5xx responses for POST /orders"
        with patch.object(pipeline, "alert_payload", return_value=payload):
            self.localized = self.localize(
                pipeline.failing("payments", "orders", "storefront"), pipeline.ERROR_ALERT
            )
        self.latency_record = case(
            cluster_id="bookstore-prod",
            namespace="bookstore",
            service="storefront",
            occurred_at="2026-11-03T02:10:00Z",
            reviewed_at="2026-11-04T01:00:00Z",
        )
        self.record = {
            **self.latency_record,
            "title": "Order submissions returned HTTP 503",
            "symptoms": ["POST /orders returned HTTP 503 from the storefront"],
            "confirmed_cause": "The order worker was unavailable during a rollout.",
            "actions": [
                {"description": "Rolled back the order worker deployment", "result": "succeeded"}
            ],
        }
        self.past_incidents = LeakyRepository(as_document(self.record))

    def report(self, runner, past_incidents=None):
        work = InMemoryIncidentAnalysisWorkRepository(self.incidents)
        work.enqueue(
            self.incident_id,
            context_id=self.localized["context_id"],
            available_at=pipeline.NOW,
        )
        service = SLIAwareRCAService(
            self.incidents,
            BoundedKnowledgeRetriever(
                pipeline.StaticKnowledgeRepository(),
                past_incidents=past_incidents or self.past_incidents,
            ),
            runner,
        )
        result = agent_runtime.AgentWorker(
            worker_config(),
            work,
            service,
            clock=lambda: pipeline.NOW + timedelta(seconds=1),
        ).process_one()
        self.assertEqual(result["status"], "PROCESSED", result)
        report = self.incidents.get_report(result["report_id"])
        return report, self.incidents.get_report_markdown(result["report_id"])

    def assert_reference_only(self, report, markdown):
        (listed,) = report["past_incidents"]
        self.assertEqual(listed["incident_id"], self.record["incident_id"])
        self.assertIs(listed["is_evidence"], False)
        self.assertIsNone(report["root_cause"])
        self.assertNotEqual(report["status"], "conclusive")
        self.assertNotIn(
            listed["reference_document_id"], pipeline.report_evidence_ids(report)
        )
        self.assertIn("Similar past Incidents (reference only)", markdown)
        self.assertIn("비슷한 과거 장애 (참고용)", render_markdown(report, language="ko"))

    def test_the_model_may_cite_a_past_case_only_as_a_reference(self):
        runner = SpyRunner()
        report, markdown = self.report(runner)
        self.assert_reference_only(report, markdown)
        self.assertEqual(len(runner.past), 1)
        package = json.loads(_agent_input(runner.invocation))
        self.assertIn("incident_memory_policy", package["hard_rules"])
        self.assertIn(
            PAST_INCIDENT_TYPE,
            [item["document_type"] for item in package["operational_reference_catalog"]],
        )
        without = replace(runner.invocation, references=())
        self.assertNotIn(
            "incident_memory_policy", json.loads(_agent_input(without))["hard_rules"]
        )

    def test_a_past_case_cited_as_evidence_is_rejected(self):
        runner = SpyRunner(as_evidence=True)
        report, markdown = self.report(runner)
        # The draft is refused; the deterministic report still lists the case.
        self.assertTrue(
            [item for item in report["limitations"] if "GATE_DRAFT_CONTRACT_INVALID" in item]
        )
        self.assert_reference_only(report, markdown)

    def test_a_report_without_a_model_lists_the_case(self):
        self.assert_reference_only(*self.report(None))

    def test_a_latency_case_does_not_match_an_error_alert_for_the_same_service(self):
        runner = SpyRunner()
        report, markdown = self.report(
            runner, LeakyRepository(as_document(self.latency_record))
        )
        self.assertNotIn("past_incidents", report)
        self.assertNotIn("Similar past Incidents", markdown)
        self.assertEqual(runner.past, [])

    def test_an_outage_never_costs_the_report(self):
        with self.assertLogs("incident_platform.knowledge", "WARNING"):
            report, markdown = self.report(None, LeakyRepository(failing=("store",)))
        self.assertNotIn("past_incidents", report)
        self.assertNotIn("Similar past Incidents", markdown)

    def test_a_reference_id_is_refused_by_the_evidence_tool(self):
        runtime = AgentToolRuntime(frozenset(), {}, {}, max_tool_calls=1)
        answer = json.loads(runtime.inspect_evidence("ref-inc-past-case-0001"))
        self.assertEqual(answer["status"], "DENIED")


# Only the inherited helpers are wanted here, not the inherited tests again.
for _name in dir(pipeline.SLIRCAPipelineTests):
    if _name.startswith("test_") and _name not in vars(SLIReportTests):
        setattr(SLIReportTests, _name, None)


@unittest.skipUnless(
    os.environ.get("PGVECTOR_TEST_DSN"),
    "PGVECTOR_TEST_DSN is required for PostgreSQL pgvector integration tests",
)
class PostgreSQLIncidentMemoryTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.dsn = os.environ["PGVECTOR_TEST_DSN"]
        schema = f"incident_memory_{uuid.uuid4().hex}"
        admin = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
        admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.admin = admin
        self.options = f"-c search_path={schema},public"
        self.connect = lambda: psycopg.connect(self.dsn, options=self.options)
        apply_migrations(self.connect)
        self.assertEqual(
            apply_vector_migrations(self.connect),
            [
                "001_pgvector_knowledge.sql",
                "002_embedded_text_hash.sql",
                "003_embedding_dimensions.sql",
            ],
        )
        self.provider = CountingProvider()
        self.index = PostgreSQLVectorKnowledgeIndex(
            self.connect, self.provider, query_cache=QueryEmbeddingCache()
        )
        self.memory = PostgreSQLIncidentMemoryRepository(
            self.connect, vector_index=self.index
        )

    def query(self, statement, *parameters):
        with self.connect() as connection:
            cursor = connection.execute(statement, parameters)
            return cursor.fetchall() if cursor.description else None

    def sync(self):
        result = sync_tool.sync(self.index, self.memory.approved_documents())
        self.memory.prune_vectors()
        return result

    def hybrid(self, *terms, **options):
        return retrieve(
            self.memory,
            terms=terms or TERMS,
            semantic_index=self.index,
            retrieval_method=HYBRID,
            lexical_fallback=True,
            **options,
        )

    def fill(self, count, **changes):
        for number in range(count):
            self.memory.record(case(1000 + number, **changes))

    def test_history_revision_retraction_and_restoration(self):
        self.memory.record(case())
        with self.assertRaisesRegex(ContractViolation, "already recorded"):
            self.memory.record(case())
        self.sync()
        newer = case(reviewed_at="2026-07-03T00:00:00Z", outcome="mitigated")
        for revision, record, message in (
            (2, newer, "is at revision 1"),
            (1, case(), "after the previous review"),
        ):
            with self.assertRaisesRegex(ContractViolation, message):
                self.memory.revise(record, expected_revision=revision, reason="x")
        self.memory.revise(newer, expected_revision=1, reason="Outcome corrected")
        self.assertEqual(
            self.hybrid().references[0]["past_incident"]["outcome"], "mitigated"
        )
        self.memory.retract(
            newer["incident_id"], expected_revision=2, actor="operator", reason="Wrong cause"
        )
        self.assertEqual(self.hybrid().references, ())
        self.assertEqual(
            self.query("SELECT count(*) FROM operational_knowledge_chunks"), [(0,)]
        )
        with self.assertRaisesRegex(ContractViolation, "already retracted"):
            self.memory.retract(
                newer["incident_id"], expected_revision=3, actor="operator", reason="x"
            )
        restored = {**newer, "reviewed_at": "2026-07-04T00:00:00Z"}
        self.memory.revise(restored, expected_revision=3, reason="Reviewed again")
        self.assertEqual(found(self.hybrid()), [newer["incident_id"]])
        stored = self.memory.get(newer["incident_id"])
        self.assertEqual(
            [(item["revision"], item["action"]) for item in stored["history"]],
            [(1, "RECORDED"), (2, "REVISED"), (3, "RETRACTED"), (4, "REVISED")],
        )

    def test_search_reads_only_the_scope(self):
        for number, changes in enumerate(
            (
                {},
                {"service": "cartservice"},
                {"namespace": "staging"},
                {"cluster_id": "gcp-prod-01"},
                {"review_status": "draft"},
                {"reviewed_at": "2026-08-22T01:00:00Z"},
                {"incident_id": "inc-knowledge-fixture-0001"},
            ),
            start=1,
        ):
            self.memory.record(case(number, **changes))
        self.sync()
        run = self.hybrid()
        self.assertEqual(found(run), ["inc-past-case-0001"])
        # PostgreSQL applied the scope, so nothing else was even read.
        self.assertEqual(run.audit["scanned_documents"], 1)
        self.assertEqual(run.audit["excluded_counts"], {})

    def test_an_old_relevant_case_survives_more_than_500_newer_ones(self):
        self.memory.record(
            case(
                title="Certificate expired on the gateway",
                symptoms=["TLS handshake failures"],
                confirmed_cause="The gateway certificate expired.",
                occurred_at="2025-01-01T00:00:00Z",
                reviewed_at="2025-01-02T00:00:00Z",
            )
        )
        self.fill(520)
        self.fill(1, incident_id="inc-other-service-1", service="cartservice")
        self.assertEqual(found(retrieve(self.memory, terms=("certificate",))), ["inc-past-case-0001"])
        self.sync()
        # "certificates" is in no document, so only the vector search can find it.
        run = self.hybrid("certificates", "handshakes")
        self.assertEqual(found(run)[0], "inc-past-case-0001")
        self.assertEqual(run.audit["retrieval_method"], HYBRID)
        self.assertLessEqual(run.audit["scanned_documents"], 100)

    def test_a_repeated_sync_embeds_nothing_and_a_change_only_itself(self):
        long_actions = [
            {"description": f"Step {n}: " + "checked the pool " * 25, "result": "failed"}
            for n in range(10)
        ]
        self.memory.record(case(1, actions=long_actions))
        self.fill(9)
        first = self.sync()
        chunks = first["chunks"]
        self.assertGreater(chunks, 10)
        # Nine cases differ only in their ID, which is part of the text.
        self.assertEqual(first["embedded_chunks"], chunks)
        before = [found(self.hybrid()), found(self.hybrid("pool", "restart"))]

        self.provider.reset()
        self.assertEqual(
            self.sync(),
            {
                "documents": 10,
                "unchanged_documents": 10,
                "chunks": chunks,
                "embedded_chunks": 0,
                "reused_chunks": 0,
            },
        )
        self.assertEqual(self.provider.requests, 0)
        self.assertEqual(
            before, [found(self.hybrid()), found(self.hybrid("pool", "restart"))]
        )

        long_actions[-1]["result"] = "succeeded"
        self.provider.reset()
        self.memory.revise(
            case(1, actions=long_actions, reviewed_at="2026-07-03T00:00:00Z"),
            expected_revision=1,
            reason="The last step worked",
        )
        changed = self.sync()
        self.assertEqual(changed["unchanged_documents"], 9)
        self.assertGreater(changed["reused_chunks"], 0)
        self.assertEqual(len(self.provider.texts), changed["embedded_chunks"])
        self.assertLess(changed["embedded_chunks"], chunks - 9)

    def test_an_incomplete_or_altered_index_is_repaired(self):
        self.fill(3)
        self.sync()
        identity = "WHERE reference_document_id = (SELECT min(reference_document_id) FROM operational_knowledge_chunks)"
        for damage in (
            f"DELETE FROM operational_knowledge_chunks {identity}",
            f"UPDATE operational_knowledge_chunks SET chunk_text = 'x' {identity}",
            f"UPDATE operational_knowledge_chunks SET embedded_text_hash = NULL {identity}",
        ):
            with self.subTest(damage=damage.split()[0:4]):
                self.query(damage)
                result = self.sync()
                self.assertEqual(result["unchanged_documents"], 2)
                self.assertGreater(result["embedded_chunks"], 0)

    def test_models_of_every_dimension_share_the_table_without_mixing(self):
        self.fill(3)
        self.sync()
        cache = QueryEmbeddingCache()
        for dimensions in (1024, 2560):
            # The same name with other dimensions must not match either.
            for name in (f"local-{dimensions}", "offline-hash-v1"):
                with self.subTest(dimensions=dimensions, name=name):
                    provider = CountingProvider(dimensions, name)
                    index = PostgreSQLVectorKnowledgeIndex(
                        self.connect, provider, query_cache=cache
                    )
                    memory = PostgreSQLIncidentMemoryRepository(
                        self.connect, vector_index=index
                    )
                    options = {"semantic_index": index, "retrieval_method": HYBRID}
                    # Nothing of this model is stored, so nothing is asked of it.
                    self.assertNotIn(
                        "degraded_reasons", retrieve(memory, **options).audit
                    )
                    self.assertEqual(provider.requests, 0)
                    if name == "offline-hash-v1":
                        continue
                    first = sync_tool.sync(index, memory.approved_documents())
                    self.assertGreater(first["embedded_chunks"], 0)
                    again = sync_tool.sync(index, memory.approved_documents())
                    self.assertEqual(again["embedded_chunks"], 0)
                    run = retrieve(memory, **options)
                    self.assertEqual(len(run.references), 3)
                    self.assertEqual(run.audit["retrieval_method"], HYBRID)
        # The first model still has everything it stored.
        self.assertEqual(self.sync()["embedded_chunks"], 0)
        self.assertEqual(
            self.query(
                "SELECT embedding_dimensions FROM operational_knowledge_chunks "
                "GROUP BY 1 ORDER BY 1"
            ),
            [(1024,), (1536,), (2560,)],
        )

    def test_an_existing_1536_index_survives_the_upgrade(self):
        import psycopg

        schema = f"incident_memory_old_{uuid.uuid4().hex}"
        self.admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(self.admin.execute, f"DROP SCHEMA {schema} CASCADE")
        options = f"-c search_path={schema},public"
        self.connect = lambda: psycopg.connect(self.dsn, options=options)
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(
                DEFAULT_VECTOR_MIGRATIONS_DIR / "001_pgvector_knowledge.sql", directory
            )
            apply_vector_migrations(self.connect, Path(directory))
        (vector,) = OfflineHashEmbeddingProvider().embed(["stored before"])
        insert = """
            INSERT INTO operational_knowledge_chunks (
                reference_document_id, content_hash, document_version, chunk_index,
                chunk_text, embedding_model, embedding
            ) VALUES (%s, %s, '1', 0, 'text', 'text-embedding-3-small', %s::vector)
        """
        content_hash = "sha256:" + "0" * 64
        self.query(insert, "ref-stored-before-0001", content_hash, str(list(vector)))
        apply_vector_migrations(self.connect)
        ((dimensions, distance),) = self.query(
            "SELECT embedding_dimensions, embedding <=> %s::vector "
            "FROM operational_knowledge_chunks",
            str(list(vector)),
        )
        self.assertEqual((dimensions, round(distance, 6)), (1536, 0.0))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.query(
                "UPDATE operational_knowledge_chunks SET embedding_dimensions = 1024"
            )

    def test_a_repeated_query_is_free_but_its_result_is_read_again(self):
        self.fill(2)
        self.hybrid()
        self.assertEqual(self.provider.requests, 0, "nothing was synced yet")
        self.sync()
        self.provider.reset()
        self.assertEqual(len(self.hybrid().references), 2)
        self.assertEqual(self.provider.requests, 1)
        self.memory.retract(
            "inc-past-case-1000", expected_revision=1, actor="operator", reason="Wrong"
        )
        self.assertEqual(found(self.hybrid()), ["inc-past-case-1001"])
        self.assertEqual(self.hybrid(limits=scope(namespace="staging")).references, ())
        self.assertEqual(self.provider.requests, 1)

    def test_an_empty_scope_sends_nothing(self):
        self.fill(1)
        self.sync()
        self.provider.reset()
        run = self.hybrid(limits=scope(services=("cartservice",)))
        self.assertEqual(run.audit["status"], "NO_MATCH")
        self.assertEqual(self.provider.requests, 0)

    def test_every_vector_failure_leaves_the_lexical_result(self):
        self.fill(2)
        self.sync()
        expected = set(found(retrieve(self.memory)))
        self.provider.failing = True
        with self.assertLogs("incident_platform.knowledge", "WARNING"):
            self.assertEqual(set(found(self.hybrid())), expected)
        self.provider.failing = False
        self.assertNotIn("degraded_reasons", self.hybrid().audit)
        self.query("DROP TABLE operational_knowledge_chunks")
        with self.assertLogs("incident_platform.knowledge", "WARNING"):
            run = self.hybrid()
        self.assertEqual(set(found(run)), expected)
        self.assertEqual(run.audit["degraded_reasons"], ["SEMANTIC_INDEX_UNAVAILABLE"])
        # Retraction does not depend on the optional vector table.
        self.memory.retract(
            "inc-past-case-1000", expected_revision=1, actor="operator", reason="Wrong"
        )

    def test_the_configured_worker_reports_a_synced_case(self):
        self.assert_worker_reports_a_synced_case("offline-hash", "", 1536)

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_OLLAMA_TESTS") == "1",
        "RUN_LOCAL_OLLAMA_TESTS=1 is required to use the installed Ollama models",
    )
    def test_the_configured_worker_with_the_local_models(self):
        for number, (model, dimensions) in enumerate(OLLAMA_MODELS.items()):
            with self.subTest(embedding_model=model):
                if number:
                    # A schema of its own, as another installation would have.
                    self.setUp()
                self.assert_worker_reports_a_synced_case("ollama", model, dimensions)

    def assert_worker_reports_a_synced_case(self, provider, model, dimensions):
        fixture = SLIReportTests("report")
        fixture.setUp()
        self.memory.record(fixture.record)
        environment = {
            "PGOPTIONS": self.options,
            "POSTGRES_DSN": self.dsn,
            "KNOWLEDGE_EMBEDDING_PROVIDER": provider,
            "KNOWLEDGE_EMBEDDING_MODEL": model,
        }
        with patch.dict(os.environ, environment), contextlib.redirect_stdout(
            io.StringIO()
        ) as output:
            self.assertEqual(sync_tool.main(["--source", "all"]), 0)
        printed = json.loads(output.getvalue())
        self.assertEqual(printed["incident_memory"]["documents"], 1)
        self.assertGreaterEqual(printed["documents"], 2)
        self.assertEqual(printed["dimensions"], dimensions)
        self.assertGreater(printed["incident_memory"]["embedded_chunks"], 0)
        self.assertEqual(
            self.query(
                "SELECT DISTINCT embedding_dimensions FROM operational_knowledge_chunks"
            ),
            [(dimensions,)],
        )

        config = replace(
            worker_config(),
            incident_memory_enabled=True,
            knowledge_retrieval="hybrid",
            knowledge_root=str(ROOT / "knowledge"),
            knowledge_index_path=str(ROOT / "knowledge/index.yaml"),
        )
        with patch.dict(os.environ, environment), patch.object(
            agent_runtime,
            "_postgres_connection_factory",
            lambda config, **_: self.connect,
        ):
            retriever = agent_runtime.build_retriever(config)
        self.assertEqual(retriever._semantic_index.dimensions, dimensions)
        for runner in (SpyRunner(), None):
            with self.subTest(model=runner is not None):
                fixture = SLIReportTests("report")
                fixture.setUp()
                with patch(
                    f"{__name__}.BoundedKnowledgeRetriever", return_value=retriever
                ):
                    fixture.assert_reference_only(*fixture.report(runner))
                if runner is not None:
                    self.assertEqual(runner.past[0]["retrieval_method"], HYBRID)

    def test_the_operator_commands(self):
        def run(*arguments):
            with patch.dict(
                os.environ, {"PGOPTIONS": self.options, "POSTGRES_DSN": self.dsn}
            ), contextlib.redirect_stdout(io.StringIO()) as output:
                with contextlib.redirect_stderr(io.StringIO()) as errors:
                    code = cli.main(arguments)
            return code, output.getvalue() or errors.getvalue()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "case.yaml"
            # Unquoted timestamps, as a person writes them.
            text = json.dumps(case(), indent=1)
            for key in ("occurred_at", "reviewed_at"):
                text = text.replace(f'"{case()[key]}"', case()[key])
            path.write_text(text, encoding="utf-8")
            self.assertEqual(run("record", str(path))[0], 0)
            code, message = run("record", str(path))
            self.assertEqual((code, "revise it" in message), (1, True))
        options = ("--expected-revision", "1", "--reason", "Wrong cause")
        self.assertEqual(run("retract", "inc-past-case-0001", "--by", "me", *options)[0], 0)
        code, shown = run("show", "inc-past-case-0001")
        self.assertEqual(json.loads(shown)["review_status"], "retired")
        self.assertEqual(run("show", "inc-missing")[0], 1)


if __name__ == "__main__":
    unittest.main()
