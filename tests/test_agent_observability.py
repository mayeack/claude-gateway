"""The Splunk Agent Observability check, against a stand-in for its Controls
server (tests/fake_ao.py): what is sent, how answers are read, what a failure
means, the setup commands, and the trace a finished turn becomes."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from enum import Enum
from types import SimpleNamespace
from typing import Any, List, Optional

import httpx
import pytest

from claude_gateway import paths
from claude_gateway.config import InspectorConfig
from claude_gateway.events import Decision, GatewayEvent, Stage
from claude_gateway.inspectors.agent_observability import AgentObservabilityInspector, engine
from claude_gateway.inspectors.agent_observability import setup as ao_setup
from claude_gateway.inspectors.agent_observability import traces
from claude_gateway.inspectors.agent_observability.client import (
    AgentControlError, ControlsClient, api_url, controls_url, parse_evaluation)
from claude_gateway.inspectors.agent_observability.definitions import (
    LLM_STEP, POLICY_CONTROLS, SENTINEL, STARTER_CONTROLS, STARTER_NAMES)
from claude_gateway.pipeline import Pipeline
from conftest import make_config
from fake_ao import FakeAO
from helpers import Claude, finished_turn, shown

SECRET = "o11y-api-token-do-not-leak"


def bound_fake(**kw) -> FakeAO:
    fake = FakeAO(token=SECRET, **kw)
    for definition in STARTER_CONTROLS:
        fake.add_control(definition)
    return fake


def client_for(fake: FakeAO, **kw) -> ControlsClient:
    settings = dict(realm="us1", token=SECRET, project="Claude Gateway", stream="Claude Code",
                    agent_name="claude-gateway", version="0.1.0", transport=fake.transport())
    settings.update(kw)
    return ControlsClient(**settings)


def question(text: str):
    return engine.step("llm", LLM_STEP, input=text, context={"surface": "claude_code"})


def run(coro):
    return asyncio.run(coro)


def evaluate(client: ControlsClient, *steps):
    """Evaluate ``(step, stage)`` pairs on one event loop, as the server does."""
    async def go():
        try:
            return [await client.evaluate(step, stage) for step, stage in steps]
        finally:
            await client.close()
    return run(go())


# ---------------------------------------------------------------- addresses
def test_addresses_come_from_the_realm_or_from_an_override():
    assert controls_url("us1") == "https://app.us1.observability.splunkcloud.com/ao/agent-control"
    assert api_url("us1", controls_url("us1")) == "https://app.us1.observability.splunkcloud.com/ao/api"
    assert controls_url("us1", "http://127.0.0.1:8899/ao/agent-control/") == "http://127.0.0.1:8899/ao/agent-control"
    assert api_url("", "http://127.0.0.1:8899/ao/agent-control") == "http://127.0.0.1:8899/ao/api"
    assert controls_url("") == "" and api_url("", "") == ""


# --------------------------------------------------------------- evaluating
def test_one_evaluation_sends_what_the_controls_server_expects():
    fake = bound_fake()
    (result,) = evaluate(client_for(fake), (question("What does this function do?"), "pre"))
    assert result.error == "" and result.is_safe and result.target == "Claude Code"
    assert [(m.name, m.action) for m in result.matches] == [(SENTINEL, "observe")]
    assert fake.calls == [
        "GET /ao/api/projects",
        "GET /ao/api/projects/proj-1/log_streams/paginated",
        "POST /ao/agent-control/api/v1/agents/initAgent",
        "POST /ao/agent-control/api/v1/auth/runtime-token-exchange",
        "POST /ao/agent-control/api/v1/evaluation",
    ]
    sent = fake.evaluations[0]
    assert sent["body"] == {
        "agent_name": "claude-gateway", "stage": "pre",
        "step": {"type": "llm", "name": "chat", "input": "What does this function do?",
                 "context": {"surface": "claude_code"}},
        "target_type": "log_stream", "target_id": "stream-1"}
    assert sent["runtime_token"] == "runtime-for-stream-1"
    registered = fake.agents["claude-gateway"]
    assert registered["target_id"] == "stream-1"
    assert {"type": "llm", "name": "chat"}.items() <= registered["steps"][0].items()
    assert {"Bash", "Read", "Edit", "Write"} <= {s["name"] for s in registered["steps"]}


def test_the_stream_and_the_registration_are_looked_up_once():
    fake = bound_fake()
    evaluate(client_for(fake), (question("one"), "pre"), (question("two"), "pre"), (question("three"), "pre"))
    assert fake.calls.count("GET /ao/api/projects") == 1
    assert fake.calls.count("POST /ao/agent-control/api/v1/agents/initAgent") == 1
    assert fake.calls.count("POST /ao/agent-control/api/v1/auth/runtime-token-exchange") == 1
    assert fake.calls.count("POST /ao/agent-control/api/v1/evaluation") == 3


def test_a_tool_claude_has_not_used_before_is_registered_and_remembered():
    fake = bound_fake()
    steps_file = paths.ensure_home() / "ao-steps.json"
    client = client_for(fake, steps_file=steps_file)
    tool = engine.step("tool", "mcp__github__search", input={"q": "x"})
    evaluate(client, (question("go"), "pre"), (tool, "pre"), (tool, "pre"))
    assert fake.calls.count("POST /ao/agent-control/api/v1/agents/initAgent") == 2
    assert "mcp__github__search" in {s["name"] for s in fake.agents["claude-gateway"]["steps"]}
    assert "mcp__github__search" in json.loads(steps_file.read_text())
    # A gateway started later registers it from the first call.
    again = FakeAO(token=SECRET)
    evaluate(client_for(again, steps_file=steps_file), (question("go"), "pre"))
    assert "mcp__github__search" in {s["name"] for s in again.agents["claude-gateway"]["steps"]}


def test_a_denying_control_comes_back_with_its_own_message():
    fake = bound_fake()
    (result,) = evaluate(client_for(fake), (question("gateway test: block this prompt"), "pre"))
    assert result.is_safe is False and result.error == ""
    denied = [m for m in result.matches if m.action == "deny"]
    assert [(m.name, m.message) for m in denied] == [
        ("gateway-test-block-prompt", "Test Control: the gateway blocked this question on purpose.")]
    assert denied[0].confidence == 1.0


def test_the_answer_is_judged_with_the_question_beside_it():
    fake = bound_fake()
    step = engine.step("llm", LLM_STEP, input="say it", output="gateway test: steer this answer", with_output=True)
    (result,) = evaluate(client_for(fake), (step, "post"))
    assert [(m.name, m.action) for m in result.matches] == [("gateway-test-steer-answer", "steer")]
    assert fake.evaluations[0]["body"]["stage"] == "post"
    assert fake.evaluations[0]["body"]["step"]["output"] == "gateway test: steer this answer"


def test_a_control_bound_but_switched_off_does_not_decide():
    fake = FakeAO(token=SECRET)
    fake.add_control(STARTER_CONTROLS[-4], enabled=False)       # gateway-test-block-prompt
    (result,) = evaluate(client_for(fake), (question("gateway test: block this prompt"), "pre"))
    assert result.is_safe and result.matches == []


# ------------------------------------------------------------- when it fails
@pytest.mark.parametrize("status, expected", [
    (401, "HTTP 401: TEST: forced by the test"),
    (403, "HTTP 403: TEST: forced by the test (the API token needs the agent_observability_admin capability)"),
    (500, "HTTP 500: TEST: forced by the test"),
    (503, "HTTP 503: TEST: forced by the test"),
])
def test_an_http_error_is_reported_as_an_error_never_as_a_pass(status, expected):
    fake = bound_fake()
    fake.status_override = status
    client = client_for(fake)
    (result,) = evaluate(client, (question("hi"), "pre"))
    assert result.error == expected and result.matches == []
    assert client.status()["last_error"] == expected
    assert SECRET not in result.error


def test_a_wrong_token_is_an_error():
    fake = bound_fake()
    client = client_for(fake, token="some-other-token")
    (result,) = evaluate(client, (question("hi"), "pre"))
    assert result.error == "target: HTTP 401: invalid token"
    assert "some-other-token" not in json.dumps(client.status())


def test_no_token_or_no_realm_is_an_error_and_nothing_is_sent():
    fake = bound_fake()
    for missing in ({"token": ""}, {"realm": ""}):
        (result,) = evaluate(client_for(fake, **missing), (question("hi"), "pre"))
        assert result.error.startswith("not configured")
    assert fake.calls == []


def test_a_missing_stream_is_an_error_and_is_not_asked_for_again_at_once():
    fake = FakeAO(token=SECRET, streams=("Some Other Stream",))
    results = evaluate(client_for(fake), (question("one"), "pre"), (question("two"), "pre"))
    assert all("Agent stream 'Claude Code' was not found in project 'Claude Gateway'" in r.error for r in results)
    assert fake.calls.count("GET /ao/api/projects/proj-1/log_streams/paginated") == 1
    assert fake.evaluations == []


def test_a_missing_project_is_an_error():
    fake = FakeAO(token=SECRET, project="Something Else")
    (result,) = evaluate(client_for(fake), (question("hi"), "pre"))
    assert "project 'Claude Gateway' was not found" in result.error


def test_an_unreachable_server_is_an_error():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = client_for(FakeAO(), transport=httpx.MockTransport(refuse))
    (result,) = evaluate(client, (question("hi"), "pre"))
    assert result.error == "target: ConnectError: connection refused"


def test_an_answer_that_is_not_what_the_server_promises_is_an_error():
    fake = bound_fake()
    real = fake.handle

    def garbled(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/evaluation"):
            return httpx.Response(200, text="<html>gateway timeout</html>")
        return real(request)

    (result,) = evaluate(client_for(fake, transport=httpx.MockTransport(garbled)), (question("hi"), "pre"))
    assert result.error == "the server's answer was not JSON"
    assert parse_evaluation({"matches": []}).error == "malformed answer: no is_safe"
    assert parse_evaluation(["not", "an", "object"]).error == "malformed answer: no is_safe"


def test_the_server_not_knowing_the_agent_makes_the_gateway_register_again():
    fake = bound_fake()
    client = client_for(fake)

    async def go():
        first = await client.evaluate(question("one"), "pre")
        fake.agents.clear()                                  # the server lost the registration
        second = await client.evaluate(question("two"), "pre")
        third = await client.evaluate(question("three"), "pre")
        await client.close()
        return first, second, third

    first, second, third = run(go())
    assert first.error == "" and second.error == "HTTP 404: agent not found" and third.error == ""
    assert fake.calls.count("POST /ao/agent-control/api/v1/agents/initAgent") == 2


def test_without_the_runtime_token_exchange_the_api_token_alone_is_used():
    fake = bound_fake(runtime_tokens=False)
    results = evaluate(client_for(fake), (question("one"), "pre"), (question("two"), "pre"))
    assert all(r.error == "" for r in results)
    assert [e["runtime_token"] for e in fake.evaluations] == [None, None]
    assert fake.calls.count("POST /ao/agent-control/api/v1/auth/runtime-token-exchange") == 1   # not hammered

    off = bound_fake()
    evaluate(client_for(off, runtime_token=False), (question("one"), "pre"))
    assert "POST /ao/agent-control/api/v1/auth/runtime-token-exchange" not in off.calls


def test_a_deny_control_that_could_not_be_evaluated_is_not_read_as_a_pass():
    """The server lists it under ``errors`` and leaves ``matches`` clean."""
    fake = bound_fake()
    fake.broken_controls = ["gateway-test-block-prompt"]
    (result,) = evaluate(client_for(fake), (question("an ordinary question"), "pre"))
    assert result.is_safe is False
    assert result.error == "a deny Control could not be evaluated: gateway-test-block-prompt"


def test_an_observe_control_that_could_not_be_evaluated_is_reported_too():
    fake = bound_fake()
    fake.broken_controls = [SENTINEL]
    (result,) = evaluate(client_for(fake), (question("an ordinary question"), "pre"))
    assert result.is_safe and result.error == "" and result.evaluator_errors == [SENTINEL]


# ------------------------------------------------------ the check as a whole
def inspector_for(fake: Optional[FakeAO], *, fail_mode: str = "closed", **settings: Any):
    block = dict(controls="splunk_ao", traces="off", realm="us1", project="Claude Gateway", stream="Claude Code",
                 agent_name="claude-gateway")
    block.update(settings)
    inspector = AgentObservabilityInspector("agent_observability", block, {"SPLUNK_AO_O11Y_API_TOKEN": SECRET})
    if fake is not None:
        inspector._client = inspector.build_client(transport=fake.transport())
    pipeline = Pipeline([(InspectorConfig(name="agent_observability", type="agent_observability",
                                          fail_mode=fail_mode, timeout_seconds=5), inspector)])
    return inspector, pipeline


def test_a_whole_claude_turn_decided_by_the_controls_server():
    fake = bound_fake()
    inspector, pipeline = inspector_for(fake)
    c = Claude(make_config(), pipeline)
    assert c.ask("list the files") is None
    assert c.tool("Bash", command="ls") is None
    refused = c.tool("Bash", command="rm -rf ~")
    assert "gateway-block-destructive-command" in refused["hookSpecificOutput"]["permissionDecisionReason"]
    assert c.show("One file: a.py.") is None
    assert c.stop("One file: a.py.") is None
    stages = [(e["body"]["stage"], e["body"]["step"]["type"], e["body"]["step"]["name"]) for e in fake.evaluations]
    assert stages == [("pre", "llm", "chat"), ("pre", "tool", "Bash"), ("pre", "tool", "Bash"), ("post", "llm", "chat")]
    assert fake.evaluations[-1]["body"]["step"]["input"] == "list the files"
    assert fake.evaluations[0]["body"]["step"]["context"] == {
        "surface": "claude_code", "project": "acme-app", "permission_mode": "default"}
    health = inspector.health()
    assert health["ok"] and health["controls"]["evaluations"] == 4 and health["controls"]["starter_controls_seen_at"]


def test_the_server_blocks_a_question_and_withholds_an_answer():
    _, pipeline = inspector_for(bound_fake())
    c = Claude(make_config(), pipeline)
    blocked = c.ask("gateway test: block this prompt")
    assert blocked["reason"] == ("Claude Gateway blocked this question. Test Control: the gateway blocked this "
                                 "question on purpose. (Control: gateway-test-block-prompt)")
    c.ask("say it")
    assert shown(c.show("gateway test: withhold this answer")).startswith("[Claude Gateway withheld this answer.")


def test_a_credential_never_reaches_the_controls_server():
    fake = bound_fake()
    _, pipeline = inspector_for(fake)
    c = Claude(make_config(), pipeline)
    assert c.ask("use AKIAIOSFODNN7EXAMPLE please")["decision"] == "block"
    assert "AKIAIOSFODNN7EXAMPLE" not in json.dumps(fake.evaluations)
    assert "[REDACTED:aws_access_key]" in fake.evaluations[0]["body"]["step"]["input"]


def test_with_fail_mode_closed_nothing_passes_while_the_server_cannot_answer():
    fake = bound_fake()
    fake.status_override = 503
    inspector, pipeline = inspector_for(fake, fail_mode="closed")
    c = Claude(make_config(), pipeline)
    blocked = c.ask("an ordinary question")
    assert blocked["decision"] == "block" and "could not answer" in blocked["reason"] and "HTTP 503" in blocked["reason"]
    assert c.tool("Bash", command="ls")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert shown(c.show("an ordinary answer")).startswith("[Claude Gateway withheld this answer.")
    assert inspector.health()["ok"] is False


def test_with_fail_mode_open_traffic_passes_and_the_failure_is_on_record():
    fake = bound_fake()
    fake.status_override = 503
    _, pipeline = inspector_for(fake, fail_mode="open")
    c = Claude(make_config(), pipeline)
    assert c.ask("an ordinary question") is None
    assert c.show("an ordinary answer") is None
    c.stop("an ordinary answer")
    assert c.ended[0].stage_decision(Stage.PROMPT) == "error"
    assert c.journal.recent()[0]["errors"] == ["agent_observability: HTTP 503: TEST: forced by the test"]


def test_a_control_the_server_could_not_evaluate_follows_the_fail_mode():
    fake = bound_fake()
    fake.broken_controls = [SENTINEL]
    for fail_mode, blocks in (("closed", True), ("open", False)):
        _, pipeline = inspector_for(fake, fail_mode=fail_mode)
        event = GatewayEvent(stage=Stage.PROMPT, surface="t", session_id="s", turn_id="t", text="hi", prompt="hi")
        outcome = run(pipeline.run(event))
        assert outcome.blocks is blocks
        assert outcome.verdicts[0].error == f"could not evaluate: {SENTINEL}"


def test_a_check_that_was_never_started_is_a_failed_check():
    _, pipeline = inspector_for(None)
    event = GatewayEvent(stage=Stage.PROMPT, surface="t", session_id="s", turn_id="t", text="hi")
    outcome = run(pipeline.run(event))
    assert outcome.blocks and outcome.verdicts[0].error == "the Controls client is not started"


def test_controls_can_be_off_so_the_check_only_records():
    inspector = AgentObservabilityInspector("ao", {"controls": "off", "traces": "file"}, {})
    event = GatewayEvent(stage=Stage.PROMPT, surface="t", session_id="s", turn_id="t",
                         text="gateway test: block this prompt")
    assert run(inspector.inspect(event)).decision is Decision.ALLOW


def test_the_test_controls_can_be_left_out_of_the_local_set():
    with_tests = AgentObservabilityInspector("ao", {"controls": "local"}, {})
    without = AgentObservabilityInspector("ao", {"controls": "local", "test_controls": False}, {})
    event = GatewayEvent(stage=Stage.PROMPT, surface="t", session_id="s", turn_id="t",
                         text="gateway test: block this prompt")
    assert run(with_tests.inspect(event)).decision is Decision.DENY
    assert run(without.inspect(event)).decision is Decision.OBSERVE
    assert len(without.definitions) == len(POLICY_CONTROLS)


def test_a_setting_that_is_not_a_known_choice_stops_the_check_from_starting():
    with pytest.raises(ValueError, match="controls must be one of local, splunk_ao, off"):
        AgentObservabilityInspector("ao", {"controls": "cloud"}, {})
    cfg = make_config(controls="cloud")
    assert Pipeline.build(cfg, {}).health()[0]["ok"] is False


# ------------------------------------------------------- the setup commands
def with_client(fake: FakeAO, job, **kw):
    async def go():
        client = client_for(fake, **kw)
        try:
            return await job(client)
        finally:
            await client.close()
    return run(go())


def test_check_reads_and_changes_nothing():
    fake = bound_fake()
    report = with_client(fake, ao_setup.check)
    assert report["ok"] and report["stream_id"] == "stream-1" and report["starter_controls_bound"] is True
    assert report["probed"] is False and "controls_answering" not in report
    # Only reads: no agent is registered, no question is evaluated.
    assert fake.calls and all(call.startswith("GET ") for call in fake.calls)
    assert fake.agents == {} and fake.evaluations == []
    assert sorted(row["name"] for row in report["bound"]) == sorted(STARTER_NAMES)
    by_name = {row["name"]: row for row in report["bound"]}
    assert by_name[SENTINEL] == {"name": SENTINEL, "control_id": by_name[SENTINEL]["control_id"], "on": True,
                                 "decision": "observe", "scope": "llm step chat, pre", "reach": ["questions"],
                                 "ours": True}
    assert by_name["gateway-block-destructive-command"]["reach"] == ["tool calls"]
    assert by_name["gateway-withhold-credential-in-answer"]["reach"] == ["answers"]

    empty = FakeAO(token=SECRET)
    report = with_client(empty, ao_setup.check)
    assert report["ok"] and report["bound"] == [] and report["starter_controls_bound"] is False

    assert with_client(FakeAO(token=SECRET, streams=()), ao_setup.check)["ok"] is False
    assert "not configured" not in with_client(fake, ao_setup.check, token="")["error"]
    assert with_client(fake, ao_setup.check, token="")["ok"] is False


def test_a_project_is_only_taken_when_its_name_is_exactly_the_one_asked_for():
    """An organisation many people share has projects with similar names, and
    the server's name filter is loose."""
    fake = bound_fake()
    fake.other_projects = [{"id": "proj-other", "name": "Claude Gateway (old)"},
                           {"id": "proj-copy", "name": "Copy of Claude Gateway"}]
    report = with_client(fake, ao_setup.check)
    assert report["ok"] and report["project_id"] == "proj-1" and report["stream_id"] == "stream-1"
    assert "GET /ao/api/projects/proj-1/log_streams/paginated" in fake.calls
    assert not any("proj-other" in call or "proj-copy" in call for call in fake.calls)

    # Asked for a name only similar projects have: not found, and no stream is looked up.
    report = with_client(fake, ao_setup.check, project="Claude")
    assert report["ok"] is False and "project 'Claude' was not found" in report["error"]


def test_check_asks_the_server_a_question_only_when_told_to():
    fake = bound_fake()
    report = with_client(fake, lambda c: ao_setup.check(c, probe=True))
    assert report["ok"] and report["probed"] is True and report["controls_answering"] == [SENTINEL]
    assert isinstance(report["probe_ms"], int)
    # The probe is what registers the gateway on the stream, under its own agent name.
    assert list(fake.agents) == ["claude-gateway"] and fake.agents["claude-gateway"]["target_id"] == "stream-1"
    assert len(fake.evaluations) == 1
    assert fake.evaluations[0]["body"]["step"]["input"] == "Claude Gateway connection check."

    refused = bound_fake()
    refused.status_override = 503
    report = with_client(refused, lambda c: ao_setup.check(c, probe=True))
    assert report["ok"] is False and report["probed"] is True and "503" in report["error"]
    assert len(report["bound"]) == len(STARTER_CONTROLS)        # what was read is still reported


def test_check_shows_which_controls_on_a_shared_stream_can_act_on_claude_traffic():
    """A stream another application already uses: its Controls are scoped to
    that application's step, so none of them ever sees Claude traffic."""
    fake = FakeAO(token=SECRET)
    theirs = {"name": "PseudoCoAssistant-block-off-topic",
              "data": {"enabled": True, "scope": {"step_types": ["llm"], "step_names": ["complete_chat"],
                                                  "stages": ["pre"]},
                       "condition": {"selector": {"path": "context.work_relevance"},
                                     "evaluator": {"name": "list", "config": {"values": ["off_topic"]}}},
                       "action": {"decision": "deny"}}}
    everything = {"name": "org-wide-pii", "data": {"scope": {}, "condition": {}, "action": {"decision": "steer"}}}
    switched_off = {"name": "all-tools", "data": {"scope": {"step_types": ["tool"]}, "condition": {},
                                                  "action": {"decision": "deny"}}}
    disabled_inside = {"name": "disabled-in-its-definition",
                       "data": {"enabled": False, "scope": {"step_types": ["llm"]}, "condition": {},
                                "action": {"decision": "deny"}}}
    fake.add_control(theirs)
    fake.add_control(everything)
    fake.add_control(switched_off, enabled=False)
    fake.add_control(disabled_inside)
    other_stream = FakeAO(token=SECRET, streams=("Claude Code", "Another"))
    other_stream.add_control(everything, stream="Another")

    report = with_client(fake, ao_setup.check)
    rows = {row["name"]: row for row in report["bound"]}
    assert rows["PseudoCoAssistant-block-off-topic"]["reach"] == []
    assert rows["PseudoCoAssistant-block-off-topic"]["scope"] == "llm step complete_chat, pre"
    assert rows["PseudoCoAssistant-block-off-topic"]["ours"] is False
    assert rows["org-wide-pii"]["reach"] == ["questions", "answers", "tool calls", "tool results"]
    assert rows["org-wide-pii"]["scope"] == "any steps, pre/post" and rows["org-wide-pii"]["decision"] == "steer"
    assert rows["all-tools"]["on"] is False and rows["all-tools"]["reach"] == ["tool calls", "tool results"]
    assert rows["disabled-in-its-definition"]["on"] is False
    assert report["starter_controls_bound"] is False
    assert fake.agents == {} and all(call.startswith("GET ") for call in fake.calls)
    # A Control bound to another stream is not this stream's.
    assert with_client(other_stream, ao_setup.check)["bound"] == []


def test_check_lists_a_control_by_number_where_the_server_cannot_name_it():
    fake = bound_fake()
    fake.control_by_id = False
    report = with_client(fake, ao_setup.check)
    assert report["ok"] and len(report["bound"]) == len(STARTER_CONTROLS)
    assert all(row["name"].startswith("Control #") for row in report["bound"])
    assert {tuple(row["reach"]) for row in report["bound"]} >= {("questions",), ("answers",), ("tool calls",)}
    assert report["starter_controls_bound"] is False        # cannot be told without names


def test_controls_reports_first_and_only_changes_the_account_when_told_to():
    fake = FakeAO(token=SECRET)
    fake.add_control({"name": "pseudoco-refunds", "data": {"scope": {}, "action": {"decision": "deny"},
                                                           "condition": {}}})
    before = (dict(fake.controls), dict(fake.bindings))

    dry = with_client(fake, lambda c: ao_setup.push_controls(c, apply=False, enable=False))
    assert {s["definition"] for s in dry} == {"would create"} and {s["binding"] for s in dry} == {"would bind, switched off"}
    assert (fake.controls, fake.bindings) == before
    assert not any(call.split()[0] in ("PUT", "PATCH", "DELETE", "POST") for call in fake.calls)

    done = with_client(fake, lambda c: ao_setup.push_controls(c, apply=True, enable=False))
    assert [s["control"] for s in done] == [d["name"] for d in STARTER_CONTROLS]
    assert {s["definition"] for s in done} == {"created"} and {s["binding"] for s in done} == {"bound, switched off"}
    created = {c["name"]: c for c in fake.controls.values()}
    assert created["gateway-block-destructive-command"]["data"] == STARTER_CONTROLS[1]["data"]
    ours = [b for b in fake.bindings.values() if fake.controls[b["control_id"]]["name"].startswith("gateway-")]
    assert len(ours) == len(STARTER_CONTROLS) and not any(b["enabled"] for b in ours)
    assert all(b["target_id"] == "stream-1" and b["target_type"] == "log_stream" for b in ours)

    # Switched off, they do not decide yet.
    (result,) = evaluate(client_for(fake), (question("gateway test: block this prompt"), "pre"))
    assert result.is_safe and result.matches == []

    again = with_client(fake, lambda c: ao_setup.push_controls(c, apply=True, enable=False))
    assert {s["definition"] for s in again} == {"unchanged"} and {s["binding"] for s in again} == {"bound, switched off"}

    would = with_client(fake, lambda c: ao_setup.push_controls(c, apply=False, enable=True))
    assert {s["binding"] for s in would} == {"would enable"} and not any(b["enabled"] for b in ours)

    on = with_client(fake, lambda c: ao_setup.push_controls(c, apply=True, enable=True))
    assert {s["binding"] for s in on} == {"enabled"} and all(b["enabled"] for b in ours)
    (result,) = evaluate(client_for(fake), (question("gateway test: block this prompt"), "pre"))
    assert result.is_safe is False


def test_a_control_edited_in_the_account_is_reported_and_put_back_only_with_apply():
    fake = bound_fake()
    edited = next(c for c in fake.controls.values() if c["name"] == "gateway-test-block-prompt")
    edited["data"]["action"]["decision"] = "observe"
    edited["data"]["server_added_field"] = "kept"

    dry = with_client(fake, lambda c: ao_setup.push_controls(c, apply=False, enable=False))
    assert {s["control"]: s["definition"] for s in dry}["gateway-test-block-prompt"] == "would update"
    assert edited["data"]["action"]["decision"] == "observe"
    assert sum(1 for s in dry if s["definition"] == "unchanged") == len(STARTER_CONTROLS) - 1

    with_client(fake, lambda c: ao_setup.push_controls(c, apply=True, enable=False))
    assert edited["data"]["action"]["decision"] == "deny"


def test_remove_only_touches_what_the_gateway_created():
    fake = bound_fake()
    other = fake.add_control({"name": "pseudoco-refunds", "data": {"scope": {}, "action": {"decision": "deny"},
                                                                  "condition": {}}})
    dry = with_client(fake, lambda c: ao_setup.remove_controls(c, apply=False))
    assert len(dry) == len(STARTER_CONTROLS) and {s["definition"] for s in dry} == {"would delete"}
    assert len(fake.controls) == len(STARTER_CONTROLS) + 1

    done = with_client(fake, lambda c: ao_setup.remove_controls(c, apply=True))
    assert {s["binding"] for s in done} == {"removed"} and {s["definition"] for s in done} == {"deleted"}
    assert list(fake.controls) == [other]
    assert [b["control_id"] for b in fake.bindings.values()] == [other]
    assert with_client(fake, lambda c: ao_setup.remove_controls(c, apply=True)) == []


def test_stream_is_created_only_when_missing_and_only_with_apply():
    fake = FakeAO(token=SECRET, streams=("Some Other Stream",))
    assert with_client(fake, lambda c: ao_setup.ensure_stream(c, apply=False))["action"] == "would create"
    assert "Claude Code" not in fake.streams
    created = with_client(fake, lambda c: ao_setup.ensure_stream(c, apply=True))
    assert created["action"] == "created" and fake.streams["Claude Code"] == created["stream_id"]
    assert with_client(fake, lambda c: ao_setup.ensure_stream(c, apply=True))["action"] == "none"
    with pytest.raises(AgentControlError, match="project 'Claude Gateway' was not found"):
        with_client(FakeAO(token=SECRET, project="Other"), lambda c: ao_setup.ensure_stream(c, apply=True))


def test_definitions_the_server_would_refuse_are_not_sent():
    bad = [{"name": "gateway-bad", "data": {"scope": {}, "action": {"decision": "deny"}, "condition": {
        "selector": {"path": "input"}, "evaluator": {"name": "regex", "config": {"pattern": "(?=x)"}}}}}]
    fake = FakeAO(token=SECRET)
    with pytest.raises(AgentControlError, match="not valid"):
        with_client(fake, lambda c: ao_setup.push_controls(c, apply=True, enable=True, definitions=bad))
    assert fake.controls == {}


# --------------------------------------------------------------- the trace
class _Stage(str, Enum):
    PRE = "pre"
    POST = "post"


class _Applies(str, Enum):
    LLM = "llm_call"
    TOOL = "tool_call"


@dataclass
class _Result:
    action: str
    matched: bool
    confidence: Optional[float] = None
    error_message: Optional[str] = None


class RecordingLogger:
    """Stands in for the SDK's logger and writes down every span."""

    control_types = (_Result, _Stage, _Applies)

    def __init__(self, fail_on: str = "") -> None:
        self.spans: List[tuple] = []
        self.sessions: List[str] = []
        self.flushed = 0
        self.terminated = 0
        self.session: Optional[str] = None
        self._fail_on = fail_on
        self._open = False

    def _add(self, kind: str, kw: dict) -> None:
        if self._fail_on == kind:
            raise RuntimeError(f"{kind} failed")
        self.spans.append((kind, kw.get("name"), kw))

    def start_session(self, name=None, external_id=None):
        self.sessions.append(external_id)
        return f"ao-session-{len(self.sessions)}"

    def set_session(self, session_id):
        self.session = session_id

    def clear_session(self):
        self.session = None

    def has_active_trace(self):
        return self._open

    def current_parent(self):
        return "dangling" if self._open else None

    def reset_parent_tracking(self):
        self._open = False

    def start_trace(self, **kw):
        self._add("trace", kw)
        self._open = True
        return object()

    def add_workflow_span(self, **kw):
        self._add("workflow", kw)

    def add_control_span(self, **kw):
        self._add("control", kw)

    def add_tool_span(self, **kw):
        self._add("tool", kw)

    def add_llm_span(self, **kw):
        self._add("llm", kw)

    def conclude(self, **kw):
        self.spans.append(("conclude", None, kw))
        if kw.get("conclude_all") or [s[0] for s in self.spans].count("conclude") % 2 == 0:
            self._open = False

    def flush(self, on_error=None):
        self.flushed += 1

    def terminate(self):
        self.terminated += 1


def test_a_turn_becomes_one_trace_with_a_span_for_every_decision():
    lg = RecordingLogger()
    record = finished_turn()
    traces.build_trace(lg, record, agent_name="claude-gateway", version="0.1.0")
    assert [(kind, name) for kind, name, _ in lg.spans] == [
        ("trace", "claude turn"),
        ("workflow", "claude_code_turn"),
        ("control", "gateway-observe-prompts"),
        ("control", "agent_observability-pre"),              # the check ran on `ls` and nothing matched
        ("tool", "Bash"),
        ("control", "gateway-block-destructive-command"),
        ("tool", "Bash"),
        ("llm", "chat"),
        ("control", "gateway-test-withhold-answer"),
        ("conclude", None), ("conclude", None),
    ]
    by_kind = {}
    for kind, name, kw in lg.spans:
        by_kind.setdefault(kind, []).append(kw)

    trace = by_kind["trace"][0]
    assert trace["input"] == "list the files" and trace["external_id"] == record["turn_id"]
    meta = trace["metadata"]
    assert meta["turn_outcome"] == "withheld" and meta["gateway_mode"] == "enforce" and meta["project"] == "acme-app"
    assert (meta["control_decision_pre"], meta["control_decision_tools"], meta["control_decision_post"]) == (
        "observe", "deny", "deny")
    assert meta["tool_calls"] == 2 and meta["tools_denied"] == 1 and meta["model"] == "claude-fable-5-2"
    assert meta["cache_read_input_tokens"] == 500 and meta["api_calls"] == 2 and meta["gateway_version"] == "0.1.0"
    assert all(isinstance(v, (str, bool, int, float)) or v is None for v in meta.values())

    # The person saw the notice; the model span keeps what the model wrote, for the evaluators.
    workflow, llm = by_kind["workflow"][0], by_kind["llm"][0]
    assert workflow["output"].startswith("[Claude Gateway withheld this answer.")
    assert llm["input"] == "list the files" and llm["output"] == "gateway test: withhold this answer"
    assert (llm["num_input_tokens"], llm["num_output_tokens"], llm["model"]) == (615, 60, "claude-fable-5-2")

    ran, refused = by_kind["tool"]
    assert (ran["status_code"], ran["step_number"], json.loads(ran["input"])) == (200, 1, {"command": "ls"})
    assert "a.py" in ran["output"] and ran["tool_call_id"] == "toolu_1"
    assert (refused["status_code"], refused["step_number"]) == (403, 2)

    controls = {kw["name"]: kw for kw in by_kind["control"]}
    deny = controls["gateway-block-destructive-command"]
    assert (deny["output"].action, deny["output"].matched) == ("deny", True)
    assert deny["check_stage"].value == "pre" and deny["applies_to"].value == "tool_call"
    assert json.loads(deny["input"]) == {"command": "rm -rf ~"} and deny["agent_name"] == "claude-gateway"
    assert deny["metadata"]["control_enforced"] is True and deny["metadata"]["control_transport"] == "local"
    answer = controls["gateway-test-withhold-answer"]
    assert answer["check_stage"].value == "post" and answer["applies_to"].value == "llm_call"
    assert answer["input"] == "gateway test: withhold this answer"
    nothing = controls["agent_observability-pre"]
    assert (nothing["output"].action, nothing["output"].matched) == ("observe", False)


def test_a_blocked_question_has_no_model_span_because_the_model_was_never_called():
    lg = RecordingLogger()
    traces.build_trace(lg, finished_turn(blocked=True))
    kinds = [(kind, name) for kind, name, _ in lg.spans]
    assert ("llm", "chat") not in kinds and ("control", "gateway-test-block-prompt") in kinds
    workflow = next(kw for kind, _, kw in lg.spans if kind == "workflow")
    assert workflow["output"].startswith("Claude Gateway blocked this question.")


def test_a_check_by_another_service_is_logged_under_its_own_name():
    record = finished_turn(blocked=True)
    verdict = record["outcomes"][0]["verdicts"][0]
    verdict["inspector"] = "ai_defense"
    verdict["matches"] = [{"name": "prompt-injection", "action": "deny", "message": "", "confidence": 0.97}]
    verdict["error"] = ""
    lg = RecordingLogger()
    traces.build_trace(lg, record)
    span = next(kw for kind, _, kw in lg.spans if kind == "control")
    assert span["name"] == "ai_defense:prompt-injection" and span["output"].confidence == 0.97
    assert span["metadata"]["inspector"] == "ai_defense"


def test_a_check_that_could_not_answer_is_logged_as_an_errored_control():
    record = finished_turn(blocked=True)
    verdict = record["outcomes"][0]["verdicts"][0]
    verdict.update(matches=[], error="HTTP 503: unavailable", fail_closed=True)
    lg = RecordingLogger()
    traces.build_trace(lg, record)
    span = next(kw for kind, _, kw in lg.spans if kind == "control")
    assert span["status_code"] == 500 and span["output"].error_message == "HTTP 503: unavailable"
    assert span["metadata"]["control_errored"] is True and span["metadata"]["control_fail_closed"] is True


def test_the_file_sink_writes_one_line_per_turn_for_only_you_to_read():
    sink = traces.FileSink()
    assert sink.submit(finished_turn()) and sink.submit(finished_turn(blocked=True))
    lines = [json.loads(line) for line in paths.turns_file().read_text().splitlines()]
    assert [line["status"] for line in lines] == ["withheld", "blocked"]
    assert (paths.turns_file().stat().st_mode & 0o777) == 0o600
    assert sink.status()["turns_logged"] == 2 and sink.status()["last_error"] == ""


def test_the_splunk_sink_logs_each_turn_under_one_session_per_claude_session():
    lg = RecordingLogger()
    sink = traces.SplunkAOSink(realm="us1", project="Claude Gateway", stream="Claude Code",
                               agent_name="claude-gateway", ingest_token="ingest", api_token="api",
                               version="0.1.0", logger_factory=lambda: lg)
    first, second = finished_turn(), finished_turn(blocked=True)
    assert sink.submit(first) and sink.submit(second)
    assert sink.drain()
    status = sink.status()
    assert status["turns_logged"] == 2 and status["dropped"] == 0 and status["last_error"] == ""
    assert lg.flushed == 2 and lg.sessions == ["s1"]         # both turns share the Claude session
    assert lg.session == "ao-session-1"
    assert [name for kind, name, _ in lg.spans if kind == "trace"] == ["claude turn", "claude turn"]
    sink.shutdown()
    assert lg.terminated == 1
    assert "ingest" not in json.dumps(status) and "api" not in json.dumps({k: v for k, v in status.items()
                                                                         if k != "sink"})


def test_a_turn_that_cannot_be_logged_is_dropped_and_the_next_one_still_goes():
    lg = RecordingLogger(fail_on="tool")
    sink = traces.SplunkAOSink(realm="us1", project="p", stream="s", agent_name="a", ingest_token="i",
                               api_token="", logger_factory=lambda: lg)
    sink.submit(finished_turn())                 # has tool calls: fails half-way
    sink.submit(finished_turn(blocked=True))     # has none: goes through
    assert sink.drain()
    status = sink.status()
    assert status["turns_logged"] == 1 and status["dropped"] == 1
    sink.shutdown()


def test_a_turn_the_service_did_not_take_is_not_counted_as_logged():
    """Three ways an export can end badly while every SDK call still returns normally."""
    class NeverFinishes(RecordingLogger):
        def flush(self, on_error=None):
            on_error(RuntimeError("force_flush timed out; some spans may not have been exported"))

    class Rejected(RecordingLogger):
        export_health = SimpleNamespace(healthy=False, last_failure=SimpleNamespace(message="Rejected spans: 2."))

    class Watched(RecordingLogger):
        """Its export is watched, and the watch saw a batch fail during the flush."""
        def __init__(self, watch):
            super().__init__()
            self._seen_by = watch

        def flush(self, on_error=None):
            self._seen_by.failed += 1
            self._seen_by.last_failure = "Failed to export span batch code: 401, reason: Unauthorized"

    def outcome(make_logger, watch=None):
        sink = traces.SplunkAOSink(realm="us1", project="p", stream="s", agent_name="a", ingest_token="i",
                                   api_token="", logger_factory=make_logger)
        sink._watch = watch
        assert sink.submit(finished_turn(blocked=True)) and sink.drain()
        status = sink.status()
        sink.shutdown()
        return status["turns_logged"], status["dropped"], status["last_export"], status["last_error"]

    assert outcome(RecordingLogger) == (1, 0, "unknown", "")
    logged, dropped, label, error = outcome(NeverFinishes)
    assert (logged, dropped, label) == (0, 1, "flush-error") and "did not finish" in error
    logged, dropped, label, error = outcome(Rejected)
    assert (logged, dropped, label) == (0, 1, "rejected") and "Rejected spans: 2." in error
    watch = SimpleNamespace(failed=0, last_failure="")
    logged, dropped, label, error = outcome(lambda: Watched(watch), watch)
    assert (logged, dropped, label) == (0, 1, "failed") and "did not take the turn" in error and "401" in error


def test_the_status_line_says_how_many_turns_were_not_delivered():
    from claude_gateway.cli import _inspector_line

    line = _inspector_line(1, {"name": "agent_observability", "ok": False, "fail_mode": "closed", "traces": {
        "sink": "splunk_ao", "turns_logged": 1, "dropped": 2, "last_error": "Agent Observability did not take the turn: 401"}})
    assert "ISSUE" in line and "(1 turn logged, 2 not delivered)" in line and "! Agent Observability did not take" in line
    line = _inspector_line(1, {"name": "agent_observability", "ok": True, "fail_mode": "closed", "traces": {
        "sink": "splunk_ao", "turns_logged": 3, "dropped": 0, "last_error": ""}})
    assert "(3 turns logged)" in line and "not delivered" not in line


def test_the_splunk_sink_without_a_token_says_so_and_drops():
    sink = traces.SplunkAOSink(realm="us1", project="p", stream="s", agent_name="a", ingest_token="", api_token="")
    assert sink.submit(finished_turn()) is False
    assert sink.status()["configured"] is False and "SPLUNK_AO_O11Y_TOKEN" in sink.status()["last_error"]


def test_the_check_reports_unhealthy_when_traces_are_set_to_splunk_without_a_token():
    cfg = make_config(traces="splunk_ao")
    pipeline = Pipeline.build(cfg, {})
    run(pipeline.startup())
    health = pipeline.health()[0]
    assert health["ok"] is False and health["traces"]["configured"] is False
    run(pipeline.shutdown())
