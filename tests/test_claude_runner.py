from __future__ import annotations

import json
import unittest
from dataclasses import replace
from email.utils import formatdate
from unittest import mock

import anthropic
import httpx
from anthropic.types import Message

from incident_platform.agent_rca import (
    _AGENT_INSTRUCTIONS,
    AgentModelBudgetExceeded,
    AgentModelRefused,
    ClaudeMessagesRunner,
)
from tests.test_agent_rca import (
    NOW,
    SuccessfulFakeRunner,
    prepared_repository,
    service,
)


MODEL = "claude-fable-5-2"


def message(content, stop_reason, *, usage=None):
    """Build the SDK's own response type, so the loop reads real attributes."""

    return Message.model_validate(
        {
            "id": "msg_scripted",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 40,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                **(usage or {}),
            },
        }
    )


def tool_call(call_id, name, tool_input, **kwargs):
    return message(
        [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "tool_use", "id": call_id, "name": name, "input": tool_input},
        ],
        "tool_use",
        **kwargs,
    )


def answer(draft, **kwargs):
    return message([{"type": "text", "text": json.dumps(draft)}], "end_turn", **kwargs)


class ScriptedClient:
    """Stands in for ``anthropic.Anthropic``; no request leaves the process."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.timeouts = []

    def with_options(self, *, timeout):
        self.timeouts.append(timeout)
        return self

    @property
    def messages(self):
        return self

    def create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response()
        return response


def api_error(status, headers=None):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APIStatusError(
        "scripted",
        response=httpx.Response(status, headers=headers, request=request),
        body=None,
    )


class ScriptedClaudeRunner:
    """Run the real loop against a script written for this invocation."""

    model_name = MODEL

    def __init__(self, script, **runner_options):
        self.script = script
        self.runner_options = runner_options
        self.client = None

    def run(self, invocation):
        self.client = ScriptedClient(self.script(invocation))
        runner = ClaudeMessagesRunner(MODEL, client=self.client, **self.runner_options)
        return runner.run(invocation)


def proven_draft(invocation):
    """The draft the fake runner writes, built without touching this run."""

    untouched = replace(
        invocation.tool_runtime,
        tool_events=[],
        inspected_evidence_ids=set(),
        inspected_reference_ids=set(),
        attempted_tool_calls=0,
    )
    return SuccessfulFakeRunner().run(replace(invocation, tool_runtime=untouched)).draft


def investigate_then_answer(invocation):
    reference_id = invocation.references[0]["reference_document_id"]
    return [
        tool_call(
            "toolu_1",
            "inspect_evidence",
            {"candidate_refs": ["E1", "E2"]},
            usage={"cache_creation_input_tokens": 900},
        ),
        tool_call(
            "toolu_2",
            "inspect_reference",
            {"reference_document_id": reference_id},
            usage={"input_tokens": 60, "cache_read_input_tokens": 900},
        ),
        answer(
            proven_draft(invocation),
            usage={"input_tokens": 80, "cache_read_input_tokens": 900, "output_tokens": 500},
        ),
    ]


class ClaudeMessagesRunnerTests(unittest.TestCase):
    def run_service(self, runner):
        repository, incident_id, context_id = prepared_repository()
        self.repository, self.incident_id = repository, incident_id
        return service(repository, runner).run(
            incident_id, context_id=context_id, generated_at=NOW
        )

    def last_audit(self):
        return self.repository.query_agent_runs(self.incident_id, limit=1)[0]

    def test_tool_loop_reaches_a_gated_report(self):
        runner = ScriptedClaudeRunner(investigate_then_answer)
        run = self.run_service(runner)

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(run.report["status"], "conclusive")
        self.assertEqual(run.audit["model"], MODEL)
        self.assertEqual(len(run.audit["inspected_evidence_ids"]), 2)
        self.assertEqual(len(run.audit["inspected_reference_document_ids"]), 1)
        # Cached input is still input: every token the model read is counted.
        self.assertEqual(
            run.audit["usage"],
            {
                **run.audit["usage"],
                "llm_calls": 3,
                "tool_calls": 3,
                "input_tokens": (100 + 900) + (60 + 900) + (80 + 900),
                "output_tokens": 40 + 40 + 500,
                "total_tokens": 2940 + 580,
            },
        )

    def test_requests_use_only_what_the_model_accepts(self):
        runner = ScriptedClaudeRunner(investigate_then_answer)
        self.run_service(runner)
        first, second, third = runner.client.requests

        for request in (first, second, third):
            self.assertEqual(request["model"], MODEL)
            self.assertEqual(request["system"], _AGENT_INSTRUCTIONS)
            self.assertEqual(request["max_tokens"], 8000)
            self.assertEqual(
                request["tool_choice"],
                {"type": "auto", "disable_parallel_tool_use": True},
            )
            self.assertEqual(request["output_config"]["effort"], "low")
            self.assertEqual(request["output_config"]["format"]["type"], "json_schema")
            self.assertEqual(
                [tool["name"] for tool in request["tools"]],
                ["inspect_evidence", "inspect_reference"],
            )
            # Thinking is always on for this model and sampling is fixed;
            # sending either setting is rejected.
            for rejected in ("thinking", "temperature", "top_p", "top_k"):
                self.assertNotIn(rejected, request)

    def test_history_is_append_only_and_returns_blocks_unchanged(self):
        runner = ScriptedClaudeRunner(investigate_then_answer)
        self.run_service(runner)
        first, second, third = (item["messages"] for item in runner.client.requests)

        self.assertEqual(len(first), 1)
        self.assertEqual(second[:1], first)
        self.assertEqual(third[:3], second)
        assistant_turn, tool_results = second[1], second[2]
        self.assertEqual(assistant_turn["role"], "assistant")
        self.assertEqual(
            [block.type for block in assistant_turn["content"]],
            ["thinking", "tool_use"],
        )
        self.assertEqual(tool_results["role"], "user")
        (result,) = tool_results["content"]
        self.assertEqual(result["tool_use_id"], "toolu_1")
        self.assertNotIn("is_error", result)
        self.assertEqual(
            [item["status"] for item in json.loads(result["content"])["results"]],
            ["SUCCEEDED", "SUCCEEDED"],
        )

    def test_rejected_tool_input_is_returned_as_an_error_result(self):
        def script(invocation):
            return [
                tool_call("toolu_1", "inspect_evidence", {"candidate_refs": []}),
                *investigate_then_answer(invocation),
            ]

        runner = ScriptedClaudeRunner(script)
        run = self.run_service(runner)

        (result,) = runner.client.requests[1]["messages"][2]["content"]
        self.assertTrue(result["is_error"])
        self.assertEqual(json.loads(result["content"]), {"status": "INVALID_INPUT"})
        self.assertEqual(run.audit["usage"]["tool_calls"], 3)

    def test_refusal_fails_the_run_without_a_report(self):
        runner = ScriptedClaudeRunner(lambda invocation: [message([], "refusal")])

        with self.assertRaises(AgentModelRefused):
            self.run_service(runner)

        audit = self.last_audit()
        self.assertEqual(audit["status"], "MODEL_FAILED")
        self.assertEqual(audit["reason_code"], "MODEL_EXECUTION_FAILED")
        self.assertEqual(self.repository.get(self.incident_id)["status"], "FAILED")

    def test_truncated_output_is_a_budget_failure(self):
        runner = ScriptedClaudeRunner(
            lambda invocation: [
                message([{"type": "thinking", "thinking": "", "signature": "s"}], "max_tokens")
            ]
        )

        with self.assertRaises(AgentModelBudgetExceeded):
            self.run_service(runner)

        audit = self.last_audit()
        self.assertEqual(audit["status"], "BUDGET_EXHAUSTED")
        self.assertEqual(audit["reason_code"], "MODEL_BUDGET_EXCEEDED")

    def test_turn_budget_stops_a_model_that_never_answers(self):
        runner = ScriptedClaudeRunner(
            lambda invocation: [
                tool_call(f"toolu_{index}", "inspect_evidence", {"candidate_refs": ["E1"]})
                for index in range(10)
            ]
        )

        with self.assertRaises(AgentModelBudgetExceeded):
            self.run_service(runner)

        self.assertEqual(len(runner.client.requests), 6)
        self.assertEqual(self.last_audit()["reason_code"], "MODEL_BUDGET_EXCEEDED")

    def test_each_request_gets_only_the_time_that_is_left(self):
        ticks = iter([0.0, 5.0, 121.0])
        runner = ScriptedClaudeRunner(
            investigate_then_answer, clock=lambda: next(ticks)
        )

        with self.assertRaises(AgentModelBudgetExceeded):
            self.run_service(runner)

        self.assertEqual(runner.client.timeouts, [115.0])
        self.assertEqual(len(runner.client.requests), 1)

    def run_with_time(self, script):
        """Run a script in which waiting is the only thing that takes time."""

        now = [0.0]
        waits = []

        def wait(seconds):
            waits.append(seconds)
            now[0] += seconds

        runner = ScriptedClaudeRunner(
            lambda invocation: script(invocation, now), clock=lambda: now[0]
        )
        with mock.patch("incident_platform.agent_rca.sleep", wait):
            try:
                return runner, waits, self.run_service(runner)
            except Exception as error:
                return runner, waits, error

    def test_retry_gets_only_the_time_that_is_left(self):
        runner, waits, run = self.run_with_time(
            lambda invocation, now: [
                api_error(429, {"retry-after": "20"}),
                *investigate_then_answer(invocation),
            ]
        )

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(waits, [20.0])
        self.assertEqual(runner.client.timeouts[:2], [120.0, 100.0])

    def test_request_is_retried_only_once_and_only_when_it_can_help(self):
        for statuses, requests in (((500, 529), 2), ((400,), 1)):
            with self.subTest(statuses=statuses):
                runner, _, error = self.run_with_time(
                    lambda invocation, now: [api_error(item) for item in statuses]
                )

                self.assertIsInstance(error, anthropic.APIStatusError)
                self.assertEqual(error.status_code, statuses[-1])
                self.assertEqual(len(runner.client.requests), requests)

    def test_api_decides_whether_a_request_is_retried(self):
        for status, instruction, retried in (
            (429, "false", False),
            (529, "false", False),
            (400, "true", True),
        ):
            with self.subTest(status=status, instruction=instruction):
                runner, waits, _ = self.run_with_time(
                    lambda invocation, now: [
                        api_error(
                            status,
                            {"x-should-retry": instruction, "retry-after": "2"},
                        ),
                        *investigate_then_answer(invocation),
                    ]
                )

                self.assertEqual(waits, [2.0] if retried else [])
                self.assertEqual(
                    len(runner.client.requests), 4 if retried else 1
                )

    def test_requested_wait_is_kept_in_every_form(self):
        wall_time = 1_800_000_000
        date = formatdate(wall_time + 30, usegmt=True)
        for headers, expected in (
            ({"retry-after-ms": "2500", "retry-after": "9"}, 2.5),
            ({"retry-after-ms": "soon", "retry-after": "9"}, 9.0),
            ({"retry-after": date}, 30.0),
            ({"retry-after": "90"}, 90.0),
            # Nothing usable was asked for, so the default applies.
            ({}, 1.0),
            ({"retry-after": "soon"}, 1.0),
            ({"retry-after": "nan"}, 1.0),
            ({"retry-after": "0"}, 1.0),
            ({"retry-after": formatdate(wall_time - 30, usegmt=True)}, 1.0),
        ):
            with self.subTest(headers=headers), mock.patch(
                "incident_platform.agent_rca.time", lambda: wall_time
            ):
                runner, waits, run = self.run_with_time(
                    lambda invocation, now: [
                        api_error(429, headers),
                        *investigate_then_answer(invocation),
                    ]
                )

                self.assertEqual(waits, [expected])
                self.assertEqual(runner.client.timeouts[1], 120.0 - expected)
                self.assertEqual(run.incident["status"], "REPORTED")

    def test_wait_that_does_not_fit_the_budget_sends_nothing_more(self):
        wall_time = 1_800_000_000
        for headers in (
            {"retry-after": "120"},
            {"retry-after": "inf"},
            {"retry-after-ms": "120000"},
            {"retry-after": formatdate(wall_time + 3600, usegmt=True)},
        ):
            with self.subTest(headers=headers), mock.patch(
                "incident_platform.agent_rca.time", lambda: wall_time
            ):
                runner, waits, error = self.run_with_time(
                    lambda invocation, now: [api_error(429, headers)]
                )

                self.assertIsInstance(error, AgentModelBudgetExceeded)
                self.assertEqual(waits, [])
                self.assertEqual(len(runner.client.requests), 1)

    def test_wait_is_measured_against_the_time_already_spent(self):
        def script(invocation, now):
            def fail_late():
                now[0] = 100.0
                raise api_error(529, {"retry-after": "30"})

            return [fail_late]

        runner, waits, error = self.run_with_time(script)

        self.assertIsInstance(error, AgentModelBudgetExceeded)
        self.assertEqual(waits, [])
        self.assertEqual(len(runner.client.requests), 1)

    def test_timed_out_request_is_not_sent_again(self):
        def script(invocation, now):
            def time_out():
                now[0] = 120.0
                raise anthropic.APITimeoutError(
                    httpx.Request("POST", "https://api.anthropic.com/v1/messages")
                )

            return [time_out]

        runner, waits, error = self.run_with_time(script)

        self.assertIsInstance(error, AgentModelBudgetExceeded)
        self.assertEqual(len(runner.client.requests), 1)
        self.assertEqual(waits, [])

    def test_real_sdk_client_sends_the_documented_request_shape(self):
        # The real client against an in-process transport: nothing is sent,
        # but the SDK builds and re-serializes every request itself.
        bodies = []

        def script(invocation):
            self.replies = [
                item.model_dump(mode="json") for item in investigate_then_answer(invocation)
            ]
            return []

        def handler(request):
            bodies.append(json.loads(request.content))
            self.assertEqual(request.url.path, "/v1/messages")
            return httpx.Response(200, json=self.replies.pop(0))

        class RealClientRunner(ScriptedClaudeRunner):
            def run(runner, invocation):
                runner.script(invocation)
                client = anthropic.Anthropic(
                    api_key="offline-test-key",
                    max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                )
                return ClaudeMessagesRunner(MODEL, client=client).run(invocation)

        run = self.run_service(RealClientRunner(script))

        self.assertEqual(run.incident["status"], "REPORTED")
        self.assertEqual(len(bodies), 3)
        first, second = bodies[0], bodies[1]
        self.assertEqual(first["model"], MODEL)
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        self.assertEqual(first["output_config"]["effort"], "low")
        self.assertEqual(first["output_config"]["format"]["type"], "json_schema")
        self.assertTrue(all(tool["strict"] for tool in first["tools"]))
        self.assertNotIn("thinking", first)
        self.assertNotIn("stream", first)
        self.assertEqual(
            [block["type"] for block in second["messages"][1]["content"]],
            ["thinking", "tool_use"],
        )
        self.assertEqual(second["messages"][1]["content"][0]["signature"], "sig")
        self.assertEqual(second["messages"][2]["content"][0]["type"], "tool_result")

    def test_unknown_effort_is_rejected_before_any_request(self):
        with self.assertRaises(ValueError):
            ClaudeMessagesRunner(MODEL, effort="extreme")


if __name__ == "__main__":
    unittest.main()
