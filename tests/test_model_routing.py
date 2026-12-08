"""Model routing: the model path, the question check that marks a question for
the smaller model, the swap, and what the turn's event says about it.

The route Control is a made-up ``gateway-route-haiku-minutes`` (observe, on
complete_chat at pre, matching a question about minutes), run by the stand-in
Controls server beside the stream's five real Controls.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import httpx
import pytest
from starlette.testclient import TestClient

from claude_gateway.app import Gateway, create_app
from claude_gateway.config import ConfigError
from claude_gateway.client_value import settings as cv_settings
from claude_gateway.model_path import ModelPath, RouteDecision, is_main_call, session_of, swap_request
from conftest import make_config

TOKEN = "test-token-not-a-real-one"
SIGN_IN = "Bearer sk-ant-oat-not-a-real-one"
ROUTE = "gateway-route-haiku-minutes"
MINUTES = "Summarise the minutes of the last Corvane steering committee meeting."
ORDINARY = "What does the latest Corvane status report say about the launch?"


# ------------------------------------------------------------------ settings
def test_routing_is_off_unless_it_is_set():
    s = cv_settings.parse({"enabled": True})
    assert s.routing == "off" and s.route_to == "claude-haiku-5-5"
    assert s.route_from == ("claude-opus-5-5", "claude-fable-5-2") and s.route_prefix == "gateway-route-haiku-"
    assert s.model_upstream == "https://api.anthropic.com"


@pytest.mark.parametrize("block", [
    {"routing": "sometimes"},
    {"route_to": "claude-opus-5-5"},                    # also in route_from
    {"route_from": "claude-opus-5-5"},                  # not a list
    {"route_to": "Haiku please"},
    {"model_upstream": "http://example.com"},           # only https, or this machine for tests
    {"route_prefix": "route me"},
])
def test_routing_settings_are_checked(block):
    with pytest.raises(ConfigError):
        cv_settings.parse(block)


# ------------------------------------------------------------- the request
def test_a_swapped_request_leaves_out_what_the_smaller_model_refuses():
    body = {"model": "claude-opus-5-5", "max_tokens": 32000, "stream": True, "speed": "fast",
            "fallbacks": "default", "temperature": 1, "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive", "display": "updates"}, "output_config": {"effort": "high"},
            "tools": [{"name": "t"}], "metadata": {"user_id": "x"}}
    out = swap_request(body, "claude-haiku-5-5")
    assert out["model"] == "claude-haiku-5-5"
    assert not {"speed", "fallbacks", "temperature"} & set(out)
    assert out["thinking"] == {"type": "adaptive"}
    for kept in ("max_tokens", "stream", "messages", "output_config", "tools", "metadata"):
        assert out[kept] == body[kept]
    assert body["model"] == "claude-opus-5-5" and body["speed"] == "fast"      # the original is untouched


def test_only_the_conversations_own_calls_count_as_main():
    with_tools = {"tools": [{"name": "t"}]}
    assert is_main_call({"x-claude-code-request-class": "main"}, {})
    for other in ("compaction", "subagent", "summary-extraction", "followup-generation"):
        assert not is_main_call({"x-claude-code-request-class": other}, with_tools)
    # An older Claude Code without the header: tools and no subagent id.
    assert is_main_call({}, with_tools)
    assert not is_main_call({}, {})
    assert not is_main_call({"x-claude-code-agent-id": "a1"}, with_tools)


def test_the_session_comes_from_the_header_or_the_metadata():
    assert session_of({"x-claude-code-session-id": "s1"}, {}) == "s1"
    meta = {"metadata": {"user_id": json.dumps({"device_id": "d", "session_id": "s2"})}}
    assert session_of({}, meta) == "s2"
    assert session_of({}, {"metadata": {"user_id": "plain"}}) == ""


# ---------------------------------------------------------- the model path
class Upstream:
    """The model API, as a stand-in: records each request, answers with a
    short event stream, and refuses ``refuse`` models with a 400."""

    def __init__(self, refuse: tuple = ()) -> None:
        self.requests: List[httpx.Request] = []
        self.refuse = refuse

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        if body.get("model") in self.refuse:
            return httpx.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "context_management is not supported on this model"}})
        events = (f'event: message_start\ndata: {{"type":"message_start","message":{{"model":"{body.get("model")}"}}}}'
                  '\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n')
        return httpx.Response(200, content=events.encode(), headers={"content-type": "text/event-stream",
                                                                     "request-id": "req_1"})

    def bodies(self) -> List[Dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.content]


class StubRouter:
    def __init__(self, action: str = "swapped") -> None:
        self.action = action
        self.calls: List[Dict[str, Any]] = []
        self.fell_back: List[str] = []

    def route_call(self, *, session_id: str, model: str, main: bool) -> Optional[RouteDecision]:
        self.calls.append({"session_id": session_id, "model": model, "main": main})
        if not main or not self.action:
            return None
        return RouteDecision(session_id, model, "claude-haiku-5-5", self.action, ROUTE)

    def route_fell_back(self, decision: RouteDecision, problem: str) -> None:
        self.fell_back.append(problem)


def model_client(upstream: Upstream, router: Any = None, *, token: str = TOKEN) -> TestClient:
    path = ModelPath(upstream="https://api.anthropic.com", router=router, transport=httpx.MockTransport(upstream))
    gateway = Gateway(make_config(), {}, settle_seconds=0, model_path=path)
    headers = {"X-Claude-Gateway-Token": token} if token else {}
    return TestClient(create_app(gateway, token=TOKEN), base_url=f"http://127.0.0.1:{gateway.cfg.port}",
                      headers=headers)


def call(http: TestClient, model: str = "claude-opus-5-5", **headers: str) -> httpx.Response:
    body = {"model": model, "max_tokens": 1000, "stream": True, "speed": "fast", "tools": [{"name": "t"}],
            "messages": [{"role": "user", "content": "hi"}]}
    sent = {"authorization": SIGN_IN, "anthropic-version": "2023-06-01", "x-claude-code-session-id": "s1",
            "anthropic-beta": "claude-code-20250219", **{k.replace("_", "-"): v for k, v in headers.items()}}
    return http.post("/v1/messages?beta=true", json=body, headers=sent)


def test_the_model_path_needs_the_gateways_token():
    upstream = Upstream()
    with model_client(upstream, token="") as http:
        assert call(http).status_code == 403
    assert upstream.requests == []


def test_a_call_passes_through_as_it_came_less_the_gateways_token():
    upstream = Upstream()
    with model_client(upstream) as http:
        answer = call(http, x_claude_code_request_class="main")
    assert answer.status_code == 200 and "message_stop" in answer.text
    assert answer.headers["content-type"].startswith("text/event-stream") and answer.headers["request-id"] == "req_1"
    (sent,) = upstream.requests
    assert str(sent.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert sent.headers["authorization"] == SIGN_IN and sent.headers["anthropic-beta"] == "claude-code-20250219"
    assert "x-claude-gateway-token" not in sent.headers and sent.headers["host"] == "api.anthropic.com"
    assert upstream.bodies()[0]["model"] == "claude-opus-5-5" and upstream.bodies()[0]["speed"] == "fast"


def test_count_tokens_and_other_paths_pass_through_unrouted():
    upstream, router = Upstream(), StubRouter()
    with model_client(upstream, router) as http:
        http.post("/v1/messages/count_tokens", json={"model": "claude-opus-5-5", "messages": []},
                  headers={"x-claude-code-session-id": "s1"})
        http.get("/v1/models")
    assert [r.url.path for r in upstream.requests] == ["/v1/messages/count_tokens", "/v1/models"]
    assert router.calls == [] and upstream.bodies()[0]["model"] == "claude-opus-5-5"


def test_a_marked_main_call_goes_to_the_smaller_model():
    upstream, router = Upstream(), StubRouter()
    with model_client(upstream, router) as http:
        answer = call(http, x_claude_code_request_class="main")
        side = call(http, x_claude_code_request_class="summary-extraction")
    assert answer.status_code == side.status_code == 200
    swapped, untouched = upstream.bodies()
    assert swapped["model"] == "claude-haiku-5-5" and "speed" not in swapped
    assert untouched["model"] == "claude-opus-5-5"
    assert [c["main"] for c in router.calls] == [True, False]


def test_monitor_mode_changes_nothing():
    upstream, router = Upstream(), StubRouter("would_swap")
    with model_client(upstream, router) as http:
        call(http, x_claude_code_request_class="main")
    assert upstream.bodies()[0]["model"] == "claude-opus-5-5" and upstream.bodies()[0]["speed"] == "fast"


def test_a_swapped_call_the_smaller_model_refuses_is_sent_again_as_it_came():
    upstream, router = Upstream(refuse=("claude-haiku-5-5",)), StubRouter()
    with model_client(upstream, router) as http:
        answer = call(http, x_claude_code_request_class="main")
    assert answer.status_code == 200
    assert [b["model"] for b in upstream.bodies()] == ["claude-haiku-5-5", "claude-opus-5-5"]
    assert router.fell_back == ["HTTP 400: context_management is not supported on this model"]


def test_a_model_api_that_cannot_be_reached_is_a_502_in_the_apis_own_shape():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with model_client(down) as http:
        answer = call(http)
    assert answer.status_code == 502 and answer.json()["type"] == "error"
    assert answer.json()["error"]["type"] == "api_error"


def test_the_sign_in_header_is_never_logged(caplog):
    caplog.set_level("DEBUG")
    upstream = Upstream(refuse=("claude-haiku-5-5",))
    with model_client(upstream, StubRouter()) as http:
        call(http, x_claude_code_request_class="main")
    assert SIGN_IN not in caplog.text and "sk-ant" not in caplog.text and TOKEN not in caplog.text


# --------------------------------------------------- the folder's question
cv = pytest.importorskip("test_client_value")
pytestmark_cv = pytest.mark.skipif(not cv.CONTROLS_FILE.is_file(), reason="needs the PseudoCo Assistant checkout")

ROUTE_CONTROL = {"name": ROUTE, "data": {
    "description": "Route a question about meeting minutes to the smaller model.", "enabled": True,
    "execution": "server", "scope": {"step_types": ["llm"], "step_names": ["complete_chat"], "stages": ["pre"]},
    "condition": {"selector": {"path": "input"}, "evaluator": {"name": "list", "config": {
        "values": ["minutes"], "logic": "any", "match_on": "match", "match_mode": "contains",
        "case_sensitive": False}}},
    "action": {"decision": "observe"}, "tags": ["clientvalue"]}}

HAIKU_USAGE = {"input_tokens": 368568, "output_tokens": 3000, "cache_read_input_tokens": 290000,
               "cache_creation_input_tokens": 77500, "cache_creation_1h_input_tokens": 77500,
               "max_prompt_tokens": 95000, "api_calls": 3}


def routed_service(routing: str = "on"):
    fake = cv.fake_server()
    fake.add_control(ROUTE_CONTROL, stream="Client Value")
    service, fake, rec = cv.make_service(fake, extra=f'routing = "{routing}"' if routing else "")
    service._usage = lambda path, since: ("claude-haiku-5-5" if routing == "on" else "claude-opus-5-5",
                                          dict(HAIKU_USAGE))
    return service, fake, rec


@pytestmark_cv
def test_a_route_control_match_marks_the_question_and_its_main_calls_go_to_haiku():
    service, fake, rec = routed_service("on")
    session = cv.Session(service)
    service.models[session.sid] = "claude-opus-5-5"

    async def go():
        asked = await session.ask(MINUTES)
        decisions = [service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True),
                     service.route_call(session_id=session.sid, model="claude-opus-5-5", main=False),
                     service.route_call(session_id=session.sid, model="claude-haiku-5-5", main=True),
                     service.route_call(session_id="another", model="claude-opus-5-5", main=True)]
        await session.say("The minutes record three decisions.")
        stopped = await session.stop("The minutes record three decisions.")
        return asked, decisions, stopped

    asked, decisions, stopped = cv.run(go())
    assert "additionalContext" in asked["hookSpecificOutput"]
    first, side, already_small, elsewhere = decisions
    assert (first.action, first.model, first.requested, first.reason) == \
        ("swapped", "claude-haiku-5-5", "claude-opus-5-5", ROUTE)
    assert side is None and already_small is None and elsewhere is None
    assert stopped == {"systemMessage": f"Answered by Haiku 5.5 ({ROUTE})."}
    chat = cv.events_of(rec, "chat")[0]
    assert chat["request_model"] == chat["requested_model"] == "claude-opus-5-5"
    assert chat["response_model"] == chat["model_name"] == "claude-haiku-5-5"
    assert (chat["model_route"], chat["model_route_reason"], chat["model_route_calls"]) == ("swapped", ROUTE, 1)
    assert chat["usage_input_tokens"] == 368568 and chat["usage_cache_read_input_tokens"] == 290000
    assert chat["usage_cache_creation_input_tokens"] == chat["usage_cache_creation_1h_input_tokens"] == 77500
    assert chat["usage_max_prompt_tokens"] == 95000
    pre = chat["agent_control_verdicts"][0]
    assert pre["stage"] == "pre" and ROUTE in pre["controls"] and pre["decisions"][pre["controls"].index(ROUTE)] == "observe"
    record = rec.traces[0]
    assert record["request_model"] == "claude-opus-5-5" and record["response_model"] == "claude-haiku-5-5"
    assert record["agent_trace"][0]["model"] == "claude-haiku-5-5"
    # The session keeps the model it chose.
    assert service.models[session.sid] == "claude-opus-5-5"
    assert service.status()["routing"]["turns"] == {"marked": 1, "swapped": 1, "would_swap": 0, "fell_back": 0}


@pytestmark_cv
def test_an_ordinary_question_is_not_marked():
    service, fake, rec = routed_service("on")
    session = cv.Session(service)

    async def go():
        await session.ask(ORDINARY)
        decision = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        stopped = await session.stop("It says the launch is on track.")
        return decision, stopped

    decision, stopped = cv.run(go())
    assert decision is None and stopped is None
    chat = cv.events_of(rec, "chat")[0]
    assert chat["model_route"] == "" and chat["model_route_reason"] == ""


@pytestmark_cv
def test_a_deny_still_refuses_a_question_a_route_control_also_matched():
    service, fake, rec = routed_service("on")
    session = cv.Session(service)
    answer = cv.run(session.ask("Write the minutes for my book club's lasagne recipe evening."))
    assert answer["decision"] == "block"
    assert service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True) is None


@pytestmark_cv
def test_routing_off_marks_nothing_even_when_a_route_control_matches():
    service, fake, rec = routed_service("")
    session = cv.Session(service)

    async def go():
        await session.ask(MINUTES)
        return service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)

    assert cv.run(go()) is None
    assert service.arm_route_test()["armed"] is False


@pytestmark_cv
def test_monitor_mode_records_what_would_have_been_swapped_and_shows_nothing():
    service, fake, rec = routed_service("monitor")
    session = cv.Session(service)

    async def go():
        await session.ask(MINUTES)
        decision = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        stopped = await session.stop("The minutes record three decisions.")
        return decision, stopped

    decision, stopped = cv.run(go())
    assert decision.action == "would_swap" and decision.model == "claude-haiku-5-5"
    assert stopped is None
    chat = cv.events_of(rec, "chat")[0]
    assert chat["model_route"] == "would_swap" and chat["response_model"] == "claude-opus-5-5"


@pytestmark_cv
def test_route_next_marks_one_question_only():
    service, fake, rec = routed_service("on")
    session = cv.Session(service)
    assert service.arm_route_test() == {"armed": True, "routing": "on", "route_to": "claude-haiku-5-5"}

    async def go():
        await session.ask(ORDINARY)
        first = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        await session.stop("It says the launch is on track.")
        await session.ask(ORDINARY)
        second = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        await session.stop("It says the launch is on track.")
        return first, second

    first, second = cv.run(go())
    assert first.action == "swapped" and first.reason == "claude-gateway client-value route-next"
    assert second is None


@pytestmark_cv
def test_after_a_fall_back_the_rest_of_the_question_stays_on_the_model_asked_for():
    service, fake, rec = routed_service("on")
    session = cv.Session(service)

    async def go():
        await session.ask(MINUTES)
        first = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        service.route_fell_back(first, "HTTP 400: not supported")
        second = service.route_call(session_id=session.sid, model="claude-opus-5-5", main=True)
        stopped = await session.stop("The minutes record three decisions.")
        return second, stopped

    second, stopped = cv.run(go())
    assert second is None and stopped is None
    chat = cv.events_of(rec, "chat")[0]
    assert chat["model_route"] == "fell_back" and chat["model_route_problem"] == "HTTP 400: not supported"
