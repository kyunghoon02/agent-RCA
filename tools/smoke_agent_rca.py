#!/usr/bin/env python3
"""Run one bounded live Agent RCA call against an isolated fixture Incident."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from time import monotonic
from pathlib import Path

from dotenv import load_dotenv
from anthropic import APIStatusError

from incident_platform.agent_rca import (
    AgentModelBudgetExceeded,
    AgentModelRefused,
    AgentRCAService,
    ClaudeMessagesRunner,
)
from incident_platform.errors import ContractViolation
from incident_platform.knowledge import BoundedKnowledgeRetriever
from tests.test_agent_rca import StaticKnowledgeRepository, prepared_repository


ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    load_dotenv(ROOT / ".env")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit(
            "ANTHROPIC_API_KEY is not configured in the environment or .env"
        )

    repository, incident_id, context_id = prepared_repository()
    runner = ClaudeMessagesRunner()
    service = AgentRCAService(
        repository,
        BoundedKnowledgeRetriever(StaticKnowledgeRepository()),
        runner,
    )
    started = monotonic()

    def elapsed_ms() -> int:
        return int((monotonic() - started) * 1000)

    try:
        result = service.run(
            incident_id,
            context_id=context_id,
            generated_at=datetime.now(timezone.utc),
        )
    except APIStatusError as error:
        # The API reports {"type": "error", "error": {"type": ..., "message": ...}}.
        code = None
        if isinstance(error.body, dict) and isinstance(error.body.get("error"), dict):
            code = error.body["error"].get("type")
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "error_type": type(error).__name__,
                    "http_status": error.status_code,
                    "error_code": code,
                },
                sort_keys=True,
            )
        )
        return 2
    except (AgentModelBudgetExceeded, AgentModelRefused) as error:
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        print(
            json.dumps(
                {
                    "status": audit["status"],
                    "error_type": type(error).__name__,
                    "reason_code": audit["reason_code"],
                    "detail": str(error),
                    "model": runner.model_name,
                    "effort": runner.effort,
                    "elapsed_ms": elapsed_ms(),
                },
                sort_keys=True,
            )
        )
        return 4
    except ContractViolation:
        audit = repository.query_agent_runs(incident_id, limit=1)[0]
        print(
            json.dumps(
                {
                    "status": "GATE_REJECTED",
                    "error_type": "ContractViolation",
                    "error_code": "EVIDENCE_GATE_REJECTED",
                    "reason_code": audit.get("reason_code"),
                    "usage": audit.get("usage"),
                    "elapsed_ms": elapsed_ms(),
                },
                sort_keys=True,
            )
        )
        return 3
    print(
        json.dumps(
            {
                "status": result.incident["status"],
                "report_status": result.report["status"],
                "model": result.audit["model"],
                "effort": runner.effort,
                "elapsed_ms": elapsed_ms(),
                "report_schema_version": result.report["schema_version"],
                "has_korean_prose": any(key.endswith("_ko") for key in result.report),
                "llm_calls": result.audit["usage"]["llm_calls"],
                "tool_calls": result.audit["usage"]["tool_calls"],
                "input_tokens": result.audit["usage"]["input_tokens"],
                "output_tokens": result.audit["usage"]["output_tokens"],
                "cited_evidence_count": len(result.audit["cited_evidence_ids"]),
                "cited_reference_count": len(
                    result.audit["cited_reference_document_ids"]
                ),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
