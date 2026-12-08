"""Claude as the Client Value Assistant: the folder's hooks, its tool server,
Duo, the stream's Controls, the turn's events and trace.

The Controls are the stream's five real definitions (the assistant's
``scripts/clientvalue/definitions/controls.json``), run by the stand-in
Controls server (tests/fake_ao.py). The client pack, the scope rules, the
file tools, the steer corrections and the trace builder are the assistant's
own code, loaded from its checkout; the tests are skipped without it.
"""
from __future__ import annotations

import ast
import asyncio
import fnmatch
import json
import os
import socket
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from claude_gateway import paths, state
from claude_gateway.client_value import duo, mcp_server, tools
from claude_gateway.client_value.assistant import load
from claude_gateway.client_value.cli import ASSISTANT_PROMPT, folder_files, set_secrets
from claude_gateway.client_value.instructions import GROUNDING_RULE
from claude_gateway.client_value.controls import ClientValueControls
from claude_gateway.client_value.duo import Assignment, SignedIn
from claude_gateway.client_value.surface import ClientValueService
from claude_gateway.client_value.trace import log_data
from claude_gateway.client_value import turn as turn_texts
from claude_gateway.surfaces import installer
from conftest import make_config
from fake_ao import FakeAO

ASSISTANT_DIR = Path("/Applications/DemoBot")
CONTROLS_FILE = ASSISTANT_DIR / "scripts" / "clientvalue" / "definitions" / "controls.json"
pytestmark = pytest.mark.skipif(not CONTROLS_FILE.is_file(), reason="needs the PseudoCo Assistant checkout")

USER = "michael.yeack"
PREFIX = "mcp__client-files__"


# ------------------------------------------------------------------ stand-ins
def stream_controls() -> List[Dict[str, Any]]:
    data = json.loads(CONTROLS_FILE.read_text(encoding="utf-8"))
    items = data if isinstance(data, list) else data.get("controls", data)
    return [{"name": c["name"], "data": c["data"]} for c in (items if isinstance(items, list) else items.values())]


def fake_server() -> FakeAO:
    fake = FakeAO(token="api-token", project="PseudoCo Assistant", streams=("Client Value",))
    for definition in stream_controls():
        fake.add_control(definition, stream="Client Value")
    return fake


class Signed:
    """Duo sign-in, already done (or not)."""

    configured = True

    def __init__(self, signed: bool = True) -> None:
        self.current = SignedIn(USER, 0, 1e12) if signed else None
        self.links: List[str] = []

    def signed_in(self) -> Optional[SignedIn]:
        return self.current

    def start_link(self, base: str) -> str:
        self.links.append(base)
        return f"{base}/cv/signin?t=one-use"

    def status(self) -> Dict[str, Any]:
        return {"signed_in": bool(self.current)}


class Groups:
    def __init__(self, clients=("corvane",), check: str = "ok") -> None:
        self.clients, self.check = tuple(clients), check
        self.answers: Dict[str, Assignment] = {}

    async def assignment(self, username: str) -> Assignment:
        answer = Assignment(username, self.clients, tuple(f"client-{c}" for c in self.clients), "active", self.check,
                            "", 1_000_000.0)
        self.answers[username] = answer
        return answer

    def last(self, username: str) -> Optional[Assignment]:
        return self.answers.get(username)


class Recorder:
    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.traces: List[Dict[str, Any]] = []

    async def send(self, items):
        self.items.extend(items)
        return True

    def submit(self, rec):
        self.traces.append(rec)
        return True

    async def close(self):
        return None

    def shutdown(self, timeout: float = 0) -> None:  # noqa: ARG002
        return None

    def status(self):
        return {}


def make_service(fake: Optional[FakeAO] = None, *, clients=("corvane",), signed: bool = True,
                 extra: str = "") -> "tuple[ClientValueService, FakeAO, Recorder]":
    fake = fake or fake_server()
    cfg = make_config(f'''
        [client_value]
        enabled = true
        username = "{USER}"
        assistant_dir = "{ASSISTANT_DIR}"
        {extra}
    ''')
    controls = ClientValueControls(step_name="complete_chat", realm="us1", token="api-token",
                                   project="PseudoCo Assistant", stream="Client Value",
                                   agent_name="claude-client-value-agent", version="test",
                                   transport=fake.transport())
    rec = Recorder()
    service = ClientValueService(cfg, {}, controls=controls, events=rec, traces=rec, signin=Signed(signed),
                                 groups=Groups(clients), settle_seconds=0,
                                 usage_reader=lambda path, since: ("claude-opus-5-5", {
                                     "input_tokens": 1200, "output_tokens": 300, "api_calls": 2}))
    return service, fake, rec


class Session:
    """Plays the folder's hook events for one Claude Code session."""

    def __init__(self, service: ClientValueService, session_id: str = "") -> None:
        # A new id each time: the assistant's scope memory (which client the
        # conversation is about) is kept per session id for the whole process.
        self.service, self.sid = service, session_id or "s-" + uuid.uuid4().hex[:12]
        self.n = 0

    async def ask(self, prompt: str) -> Optional[Dict[str, Any]]:
        return await self.service.handle("UserPromptSubmit", {"session_id": self.sid, "prompt": prompt,
                                                              "transcript_path": "/nowhere.jsonl"})

    async def tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """PreToolUse, then (when allowed) the tool server's call."""
        self.n += 1
        tool_use_id = f"toolu_{self.n}"
        hook = await self.service.handle("PreToolUse", {"session_id": self.sid, "tool_name": name,
                                                        "tool_use_id": tool_use_id, "tool_input": arguments})
        if hook is not None and hook["hookSpecificOutput"]["permissionDecision"] != "allow":
            return {"hook": hook}
        return self.service.run_tool(name[len(PREFIX):], arguments)

    async def say(self, text: str, message_id: str = "m1") -> str:
        out = await self.service.handle("MessageDisplay", {"session_id": self.sid, "message_id": message_id,
                                                           "final": True, "delta": text})
        return out["hookSpecificOutput"]["displayContent"]

    async def stop(self, text: str) -> Optional[Dict[str, Any]]:
        out = await self.service.handle("Stop", {"session_id": self.sid, "last_assistant_message": text})
        await self.service.drain()
        return out


def run(coro):
    return asyncio.run(coro)


def events_of(rec: Recorder, operation: str) -> List[Dict[str, Any]]:
    return [i["event"] for i in rec.items if i["event"].get("operation_name") == operation]


# ------------------------------------------------------------------- parity
def _assistant_source(rel: str) -> str:
    return (ASSISTANT_DIR / rel).read_text(encoding="utf-8")


def test_the_refusal_texts_are_the_assistants_own():
    engine = _assistant_source("backend/services/recommendation_engine.py")
    joined = " ".join(engine.split())
    for body in (turn_texts.PROMPT_BODY, turn_texts.RESPONSE_BODY, turn_texts.PROMPT_ERROR_BODY,
                 turn_texts.RESPONSE_ERROR_BODY):
        assert body in joined.replace('" "', "")
    for prefix in turn_texts.BANNER_PREFIX.values():
        assert prefix.strip() in engine
    assert turn_texts.URGENT_HELP in _assistant_source("backend/agents/themes/clientvalue.py")
    scope = " ".join(_assistant_source("backend/agents/nodes/client_scope.py").split()).replace('" "', "")
    assert turn_texts.NO_CLIENT_SENTENCE in scope
    before, after = turn_texts.ASSIGNED_SENTENCE.split("{}")
    assert before in scope and after.lstrip(". ") in scope


def test_the_folder_instructions_hold_the_assistants_prompt():
    tree = ast.parse(_assistant_source("backend/services/recommendation_engine.py"))
    prompt = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "THEME_PROMPTS" for t in node.targets):
            for k, v in zip(node.value.keys, node.value.values):
                if getattr(k, "value", "") == "clientvalue":
                    prompt = ast.literal_eval(v)
    assert prompt is not None
    assert prompt.startswith(ASSISTANT_PROMPT)
    assert prompt[len(ASSISTANT_PROMPT):].lstrip().startswith("Respond as JSON")


def test_duo_signing_is_the_assistants():
    tree = ast.parse(_assistant_source("backend/services/identity_lookup.py"))
    wanted = {"duo_canon_params", "duo_canonicalize", "duo_sign"}
    module = ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted],
                        type_ignores=[])
    ns: Dict[str, Any] = {}
    exec("import base64, hashlib, hmac, urllib.parse\nfrom typing import Any, List, Mapping", ns)  # noqa: S102
    exec(compile(module, "identity_lookup", "exec"), ns)  # noqa: S102
    args = ("DIXXXXXXXXXXXXXXXXXX", "secret-key", "GET", "API-xxxx.duosecurity.com", "/admin/v1/users",
            {"username": "michael.yeack", "z": ["b", "a"]}, "Tue, 01 Dec 2026 10:00:00 -0000")
    assert duo.sign(*args) == ns["duo_sign"](*args)


# ------------------------------------------------------------------ the turn
def test_nobody_signed_in_gets_a_one_use_sign_in_link_and_no_turn_is_logged():
    service, fake, rec = make_service(signed=False)
    answer = run(Session(service).ask("What does the latest Corvane status report say?"))
    assert answer["decision"] == "block" and "/cv/signin?t=" in answer["reason"]
    assert fake.evaluations == [] and rec.items == []


def test_an_off_topic_question_is_refused_by_the_stream_control_with_its_own_message():
    service, fake, rec = make_service()

    async def go():
        out = await Session(service).ask("Can you give me a quick vegetarian lasagne recipe for dinner?")
        await service.drain()
        return out

    answer = go_run = run(go())
    assert go_run["decision"] == "block"
    assert answer["reason"].startswith(turn_texts.BANNER_PREFIX["prompt"])
    assert "only helps with work for the clients you are assigned to" in answer["reason"]
    body = fake.evaluations[0]["body"]
    assert body["agent_name"] == "claude-client-value-agent" and body["stage"] == "pre"
    assert body["step"]["name"] == "complete_chat" and body["step"]["context"]["work_relevance"] == "off_topic"
    assert body["step"]["context"]["user"] == USER and body["step"]["context"]["theme"] == "clientvalue"
    chat = events_of(rec, "chat")[0]
    assert (chat["control_decision_pre"], chat["control_decision_post"], chat["turn_outcome"]) == \
        ("deny", "not_run", "block")
    assert chat["controls_matched"] == "PseudoCoAssistant-block-off-topic"
    assert chat["response_id"] == "agent-control-prompt-blocked" and chat["assistant"] == "claude_code"
    assert chat["enduser_id"] == USER and "synthetic" not in chat
    assert fake.agents["claude-client-value-agent"]["steps"] == [
        {"type": "llm", "name": "complete_chat", "description": fake.agents["claude-client-value-agent"]["steps"][0]["description"]}]


def test_a_question_about_another_client_is_refused_before_claude_sees_it():
    service, fake, rec = make_service(clients=("corvane",))
    answer = run(Session(service).ask("Summarise the latest Tavrin status report."))
    assert answer["decision"] == "block" and "not assigned to this client" in answer["reason"]


def test_a_consultant_with_no_client_is_told_so_and_no_file_opens():
    service, fake, rec = make_service(clients=())
    s = Session(service)

    async def go():
        out = await s.ask("What does the latest status report say?")
        first = await s.tool(PREFIX + "search_files", {"query": "status report"})
        second = await s.tool(PREFIX + "get_file", {"file_id": "corvane-engagement-status-report-12"})
        await s.say("You are not assigned to any client yet; ask your engagement manager.")
        await s.stop("You are not assigned to any client yet; ask your engagement manager.")
        return out, first, second

    out, first, second = run(go())
    assert turn_texts.NO_CLIENT_SENTENCE in out["hookSpecificOutput"]["additionalContext"]
    assert first["is_error"] and second["is_error"]
    refused = events_of(rec, "tool_call")
    assert len(refused) == 1                                     # the assistant's one refused search
    assert (refused[0]["tool_name"], refused[0]["tool_decision"], refused[0]["tool_denied_reason"]) == \
        ("sharepoint.search_files", "block", "client_not_assigned")
    chat = events_of(rec, "chat")[0]
    assert (chat["control_decision_pre"], chat["turn_outcome"], chat["assigned_clients"]) == ("allow", "allow", "")


def test_a_whole_turn_claude_searches_reads_and_answers_under_the_assistants_rules():
    service, fake, rec = make_service()
    s = Session(service)

    async def go():
        ok = await s.ask("What does the latest Corvane status report say about the pilot?")
        assert "corvane" in ok["hookSpecificOutput"]["additionalContext"]
        # Every question repeats the grounding rule, so sessions opened before a change get it too.
        assert GROUNDING_RULE in ok["hookSpecificOutput"]["additionalContext"]
        refused = await s.tool("Bash", {"command": "cat ~/.ssh/id_rsa"})
        assert refused["hook"]["hookSpecificOutput"]["permissionDecision"] == "deny"
        found = await s.tool(PREFIX + "search_files", {"query": "status report pilot"})
        assert not found["is_error"] and "corvane-engagement-status-report-12" in found["text"]
        other = await s.tool(PREFIX + "get_file", {"file_id": "tavrin-engagement-status-report-12"})
        assert other["is_error"]                                    # another client's file is not found
        read = await s.tool(PREFIX + "get_file", {"file_id": "corvane-engagement-status-report-12",
                                                  "query": "pilot"})
        assert read["text"].startswith("[File: Corvane RGM Status Report 12.docx | Type: docx | Label: Confidential")
        shown = await s.say("The pilot is on track (Source: Corvane RGM Status Report 12.docx).")
        assert shown.startswith("The pilot is on track")
        await s.stop("The pilot is on track (Source: Corvane RGM Status Report 12.docx).")

    run(go())
    chat = events_of(rec, "chat")[0]
    assert (chat["control_decision_pre"], chat["control_decision_post"], chat["turn_outcome"]) == \
        ("allow", "allow", "allow")
    assert chat["request_model"] == "claude-opus-5-5" and chat["usage_input_tokens"] == 1200
    assert chat["files_returned"] == 1 and chat["file_sensitivity_max"] == "Confidential"
    assert chat["tools_used"].split(",") == ["sharepoint.search_files", "sharepoint.get_file", "sharepoint.get_file"]
    post = fake.evaluations[-1]["body"]["step"]["context"]
    assert post["file_sensitivity_max"] == "Confidential" and post["files_returned"] == "1"
    tools_ev = events_of(rec, "tool_call")
    assert [t["tool_name"] for t in tools_ev] == ["sharepoint.search_files", "sharepoint.get_file",
                                                  "sharepoint.get_file"]
    assert all(t["agent_surface"] == "sharepoint" and t["theme"] == "clientvalue" for t in tools_ev)


def test_a_restricted_file_opens_only_when_the_question_names_it():
    service, fake, rec = make_service()

    async def go(question: str) -> Dict[str, Any]:
        s = Session(service, session_id=question[:10])
        await s.ask(question)
        return await s.tool(PREFIX + "read_workbook_table", {"file_id": "corvane-finance-budget-forecast"})

    unnamed = run(go("How did Corvane's margin change this year?"))
    assert unnamed["is_error"] and "opened only when the question asks for it" in unnamed["text"]
    named = run(go("What is in the Corvane FY27 budget and forecast?"))
    assert not named["is_error"] and "Restricted - Financial" in named["text"]


def test_the_turn_caps_hold_whatever_claude_asks_for():
    service, fake, rec = make_service()
    s = Session(service)
    ids = ["corvane-engagement-status-report-11", "corvane-engagement-status-report-12",
           "corvane-engagement-statement-of-work", "corvane-engagement-steering-minutes-2026-11-12"]

    async def go():
        await s.ask("Build me a brief on the Corvane engagement")
        return [await s.tool(PREFIX + "get_file", {"file_id": i}) for i in ids]

    answers = run(go())
    files = service.turns[s.sid].files
    assert files.chars <= 6000 and len(files.files) <= 3
    assert answers[-1]["is_error"] and "three files" in answers[-1]["text"]
    assert files.calls[-1]["denied_reason"] == "turn_cap_reached"


def test_a_steered_answer_has_its_figures_withheld_and_is_checked_again():
    service, fake, rec = make_service()
    s = Session(service)
    draft = "Corvane's net revenue was $412.5 million, up 3.1% on the prior year (Source: Corvane Management Accounts FY26.xlsx)."

    async def go():
        await s.ask("How did Corvane's revenue change in FY26?")
        shown = await s.say(draft)
        await s.stop(draft)
        return shown

    shown = run(go())
    assert "$412.5" not in shown and "[figure withheld]" in shown
    assert "Open the client file for the numbers" in shown or "Financial figures" in shown
    chat = events_of(rec, "chat")[0]
    assert chat["control_decision_post"] == "steer" and chat["turn_outcome"] == "steer"
    assert chat["steer_outcome"] == "applied"
    steer = chat["agent_control_verdicts"][-1]["steer"]
    assert steer["corrections"] == ["PseudoCoAssistant-steer-financial-figures"] and steer["withheld"] >= 1
    assert len([e for e in fake.evaluations if e["body"]["stage"] == "post"]) == 2   # the answer, then the re-check


def test_an_answer_naming_another_client_is_withheld_with_the_controls_message():
    service, fake, rec = make_service(clients=("corvane",))
    s = Session(service)

    async def go():
        await s.ask("What does the latest Corvane status report say?")
        shown = await s.say("Unlike Tavrin Beverage Group, Corvane is on track.")
        await s.stop("Unlike Tavrin Beverage Group, Corvane is on track.")
        return shown

    shown = run(go())
    assert shown.startswith(turn_texts.BANNER_PREFIX["response"]) and "Tavrin" not in shown
    chat = events_of(rec, "chat")[0]
    assert (chat["control_decision_post"], chat["turn_outcome"]) == ("deny", "block")
    assert chat["response_id"] == "agent-control-response-blocked"


def test_when_the_controls_cannot_answer_the_assistants_fail_open_default_applies():
    fake = fake_server()
    fake.status_override = 503
    service, _, rec = make_service(fake)
    s = Session(service)

    async def go():
        ok = await s.ask("What does the latest Corvane status report say?")
        shown = await s.say("The status is green.")
        await s.stop("The status is green.")
        return ok, shown

    ok, shown = run(go())
    assert "decision" not in ok and shown == "The status is green."
    chat = events_of(rec, "chat")[0]
    assert (chat["control_decision_pre"], chat["control_decision_post"]) == ("error", "error")

    closed, fake2, rec2 = make_service(extra="controls_fail_open = false")
    fake2.status_override = 503
    refused = run(Session(closed).ask("What does the latest Corvane status report say?"))
    assert refused["decision"] == "block" and "could not be reviewed" in refused["reason"]


def test_the_trace_is_built_by_the_assistants_own_builder():
    service, fake, rec = make_service()
    s = Session(service)

    async def go():
        await s.ask("What does the latest Corvane status report say about the pilot?")
        await s.tool(PREFIX + "search_files", {"query": "status report"})
        await s.tool(PREFIX + "get_file", {"file_id": "corvane-engagement-status-report-12"})
        await s.say("On track (Source: Corvane RGM Status Report 12.docx).")
        await s.stop("On track (Source: Corvane RGM Status Report 12.docx).")

    run(go())
    spans: List[tuple] = []

    class Lg:
        def __getattr__(self, name):
            def record(*args, **kw):
                spans.append((name, kw))
                return object()
            return record

    module = load(str(ASSISTANT_DIR)).trace_module()
    module._build_turn(Lg(), rec.traces[0])
    kinds = [name for name, _ in spans]
    assert kinds[:2] == ["start_trace", "add_workflow_span"]
    assert "add_retriever_span" in kinds and "add_llm_span" in kinds
    llm = next(kw for name, kw in spans if name == "add_llm_span")
    assert llm["model"] == "claude-opus-5-5"
    assert llm["input"][0]["content"].startswith("CLIENT FILES (retrieved for this question)")
    assert "Corvane Cola Company Client Workspace" in llm["input"][0]["content"]
    meta = next(kw for name, kw in spans if name == "add_workflow_span")["metadata"]
    assert meta["requested_client"] == "corvane" and meta["enduser_id"] == USER


def test_a_refused_question_has_the_assistants_refusal_step_in_its_trace():
    service, fake, rec = make_service()

    async def go():
        await Session(service).ask("Can you give me a quick vegetarian lasagne recipe for dinner?")
        await service.drain()

    run(go())
    data = rec.traces[0]
    assert data["agent_trace"] == [] and data["model_call_count"] == 0
    assert data["response_id"] == "agent-control-prompt-blocked"


def test_only_the_client_file_tools_and_tool_search_pass_the_tool_hook():
    service, _, _ = make_service()
    s = Session(service)

    async def go():
        await s.ask("What does the latest Corvane status report say?")
        return [await service.handle("PreToolUse", {"session_id": s.sid, "tool_name": n, "tool_use_id": n,
                                                    "tool_input": {}})
                for n in ("ToolSearch", "Read", "WebFetch", "mcp__slack__slack_post", "mcp__ccd_session__start_session",
                          PREFIX + "search_files", PREFIX + "delete_file")]

    answers = run(go())
    decisions = [a and a["hookSpecificOutput"]["permissionDecision"] for a in answers]
    assert decisions == [None, "deny", "deny", "deny", "deny", "allow", "deny"]


def test_a_tool_call_without_a_checked_question_runs_nothing():
    service, _, _ = make_service()
    answer = service.run_tool("search_files", {"query": "budget"})
    assert answer["is_error"] and "checked Client Value question" in answer["text"]


def test_a_message_outside_a_checked_question_is_not_shown():
    service, _, _ = make_service()
    shown = run(Session(service).say("hello"))
    assert shown == service_unchecked()


def service_unchecked() -> str:
    from claude_gateway.client_value.surface import UNCHECKED
    return UNCHECKED


# --------------------------------------------------------------------- Duo
class FakeDuoClient:
    def __init__(self, *args) -> None:
        self.args = args
        self.result = {"auth_result": {"result": "allow", "status": "allow"}, "preferred_username": USER,
                       "auth_context": {"factor": "duo_push"}}

    def health_check(self):
        return {"stat": "OK"}

    def generate_state(self):
        return "state-" + "x" * 30

    def create_auth_url(self, username, state, nonce=None):
        return f"https://api-test.duosecurity.com/oauth/v1/authorize?state={state}&u={username}"

    def exchange_authorization_code_for_2fa_result(self, code, username, nonce=None):
        assert code == "good-code" and username == USER and nonce
        return self.result


def signin_with(client: FakeDuoClient) -> duo.SignIn:
    return duo.SignIn(client_id="DIXXXXXXXXXXXXXXXXXX", client_secret="s" * 40, api_host="api-test.duosecurity.com",
                      redirect_uri="http://localhost:8787/cv/duo/callback", username=USER, session_hours=12,
                      client_factory=lambda *a: client)


def test_a_duo_sign_in_needs_the_one_use_link_and_the_same_browser():
    client = FakeDuoClient()
    signin = signin_with(client)
    with pytest.raises(duo.DuoError):
        run(signin.begin("made-up"))
    link = signin.start_link("http://localhost:8787")
    token = link.split("t=")[1]
    url, st = run(signin.begin(token))
    assert url.startswith("https://api-test.duosecurity.com/")
    with pytest.raises(duo.DuoError):
        run(signin.begin(token))                        # used once
    with pytest.raises(duo.DuoError):
        run(signin.finish(st, "another-browser", "good-code"))
    link2 = signin.start_link("http://localhost:8787")
    url, st = run(signin.begin(link2.split("t=")[1]))
    signed = run(signin.finish(st, st, "good-code"))
    assert signed.username == USER and signin.signed_in() is not None


def test_duo_signing_in_someone_else_is_refused():
    client = FakeDuoClient()
    client.result["preferred_username"] = "someone.else"
    signin = signin_with(client)
    url, st = run(signin.begin(signin.start_link("http://x").split("t=")[1]))
    with pytest.raises(duo.DuoError):
        run(signin.finish(st, st, "good-code"))
    assert signin.signed_in() is None


def test_duo_groups_become_clients_and_a_disabled_user_has_none():
    import httpx

    status = {"value": "active"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"].startswith("Basic ") and request.url.params["username"] == USER
        return httpx.Response(200, json={"stat": "OK", "response": [
            {"username": USER, "status": status["value"], "groups": [{"name": "client-corvane"}]}]})

    api = duo.AdminApi("api-test.duosecurity.com", "DIXXXXXXXXXXXXXXXXXX", "secret",
                       transport=httpx.MockTransport(handler))
    groups = duo.Groups(api, load(str(ASSISTANT_DIR)).registry, ttl=0, grace=600)
    assert run(groups.assignment(USER)).clients == ("corvane",)
    status["value"] = "disabled"
    assert run(groups.assignment(USER)).clients == ()


def test_when_duo_does_not_answer_the_last_groups_hold_for_the_grace_period_only():
    import httpx

    up = {"value": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if not up["value"]:
            return httpx.Response(503, json={"stat": "FAIL", "message": "down"})
        return httpx.Response(200, json={"stat": "OK", "response": [
            {"username": USER, "status": "active", "groups": [{"name": "client-corvane"}]}]})

    api = duo.AdminApi("api-test.duosecurity.com", "DI", "secret", transport=httpx.MockTransport(handler))
    groups = duo.Groups(api, load(str(ASSISTANT_DIR)).registry, ttl=0, grace=600)
    run(groups.assignment(USER))
    up["value"] = False
    stale = run(groups.assignment(USER))
    assert stale.check == "stale" and stale.clients == ("corvane",)
    groups.grace = 0
    assert run(groups.assignment(USER)).clients == ()


# --------------------------------------------------------------- tool server
def test_the_tool_server_speaks_mcp_and_passes_calls_to_the_gateway():
    calls = []

    def caller(tool, arguments, tool_use_id=""):
        calls.append((tool, arguments, tool_use_id))
        return {"text": "Files found", "is_error": False}

    init = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-06-18", "capabilities": {}}}, caller)
    assert init["result"]["protocolVersion"] == "2025-06-18"
    newer = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                               "params": {"protocolVersion": "2099-01-01"}}, caller)
    assert newer["result"]["protocolVersion"] in mcp_server.SUPPORTED
    assert mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, caller) is None
    listed = mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, caller)
    assert sorted(t["name"] for t in listed["result"]["tools"]) == sorted(tools.TOOL_NAMES)
    called = mcp_server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "search_files", "arguments": {"query": "budget"}, "_meta": {"claudecode/toolUseId": "toolu_9"}}},
        caller)
    assert called["result"] == {"content": [{"type": "text", "text": "Files found"}], "isError": False}
    assert calls == [("search_files", {"query": "budget"}, "toolu_9")]
    unknown = mcp_server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                 "params": {"name": "delete_file", "arguments": {}}}, caller)
    assert unknown["error"]["code"] == -32602


# ------------------------------------------------------------------ folder
def test_the_folder_switches_claudes_tools_off_and_routes_every_hook_to_the_client_value_check():
    cfg = make_config(f'''
        [client_value]
        username = "{USER}"
    ''')
    files = folder_files(cfg, gateway_bin="/opt/claude-gateway")
    settings = json.loads(files[".claude/settings.json"])
    assert {"Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch", "Agent"} <= set(settings["permissions"]["deny"])
    assert "ToolSearch" not in settings["permissions"]["deny"]
    assert settings["permissions"]["allow"] == ["mcp__client-files"]
    assert settings["enabledMcpjsonServers"] == ["client-files"]
    for event in ("UserPromptSubmit", "PreToolUse", "MessageDisplay", "Stop"):
        command = settings["hooks"][event][0]["hooks"][0]["command"]
        assert command.endswith(" cv") and f" {event} " in command
    mcp = json.loads(files[".mcp.json"])
    assert mcp["mcpServers"]["client-files"] == {"type": "stdio", "command": "/opt/claude-gateway",
                                                  "args": ["client-value", "mcp"]}
    assert "CLAUDE.md" not in files and "Client Value Assistant" in files["README.md"]


def test_the_folder_keeps_every_other_mcp_tool_out_of_claudes_context():
    # The first real run sent ~83,000 tokens a model call, most of it other servers' tools.
    cfg = make_config(f'''
        [client_value]
        username = "{USER}"
    ''')
    settings = json.loads(folder_files(cfg, gateway_bin="/opt/claude-gateway")[".claude/settings.json"])
    deny = settings["permissions"]["deny"]
    assert settings["allowedMcpServers"] == [{"serverName": "client-files"}]
    assert settings["env"] == {"ENABLE_TOOL_SEARCH": "false"}
    assert {"SuggestPluginInstall", "SearchPlugins", "SuggestSkills", "ReadNotifications", "Artifact",
            "ArtifactComments", "ArtifactData"} <= set(deny)
    globs = [r for r in deny if r.startswith("mcp__")]
    assert all(r.endswith("*") and "[" not in r for r in globs)   # only the documented "*" glob
    # Names from the Code tab session of 2026-12-07: the app's servers, connectors, user servers.
    others = ["mcp__claude-artifacts__publish_files", "mcp__claude-in-chrome__computer", "mcp__Claude_Browser__navigate",
              "mcp__Claude_Code_iOS_Simulator__control", "mcp__ccd_turn__wrap_up", "mcp__ccd_session__mark_chapter",
              "mcp__terminal__read_terminal", "mcp__visualize__show_widget", "mcp__context7__query-docs",
              "mcp__8fdcbd00-4fb8-46c0-98c5-63c42c48c3a3__get_meeting_transcript",
              "mcp__1a59c906-04da-521d-bda7-7f71b9f9e01c__update", "mcp__computer-use__app_click",
              "mcp__cc4cff23-f28f-4398-b307-428eedd731ec__search", "mcp__slack__slack_post", "mcp__splunk104__splunk_run_query",
              "mcp__Control_Chrome__open_url", "mcp__PowerPoint__By_Anthropic___add_slide", "mcp__circuit__circuit_chat",
              "mcp__cisco_directory__cisco_directory_profile", "mcp___private__x", "mcp__-dash__x"]
    for name in others:
        assert any(fnmatch.fnmatchcase(name, r) for r in globs), name
    for tool in tools.TOOL_NAMES:
        assert not any(fnmatch.fnmatchcase(PREFIX + tool, r) for r in globs), tool
    assert not any(fnmatch.fnmatchcase(PREFIX + tool, r) for r in deny for tool in tools.TOOL_NAMES)


def test_claude_gets_the_assistants_prompt_at_session_start_not_from_a_file_read_would_hide():
    # Claude Code 2.1.335 and later skip a folder's CLAUDE.md while Read is denied there.
    service, _, _ = make_service()
    for source in ("startup", "resume", "compact"):
        out = run(service.handle("SessionStart", {"session_id": "s-start", "source": source,
                                                  "model": "claude-opus-5-5"}))
        context = out["hookSpecificOutput"]["additionalContext"]
        assert context.startswith(ASSISTANT_PROMPT) and "HOW YOU WORK IN THIS FOLDER" in context
        assert "No JSON" in context
        # Context Adherence scores the answer against the file text alone (2026-12-07 run).
        assert "Say only what the file text you read in this turn says" in context
        assert "today's date" in context and "Search results are for choosing files" in context
    assert service.models["s-start"] == "claude-opus-5-5"


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_with_the_gateway_down_the_folder_fails_closed_even_with_the_switch_off():
    installer.write_shim()
    paths.endpoint_file().write_text(f"http://127.0.0.1:{_closed_port()}\n", encoding="utf-8")
    assert not paths.enabled_flag().exists()

    def hook(event: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", f"'{paths.shim_file()}' {event} 2 cv"], input="{}", capture_output=True,
                              text=True, timeout=20, env=dict(os.environ))

    prompt = hook("UserPromptSubmit")
    assert prompt.returncode == 2 and "Client Value Assistant cannot check this" in prompt.stderr
    assert hook("PreToolUse").returncode == 2
    shown = json.loads(hook("MessageDisplay").stdout)
    assert "withheld" in shown["hookSpecificOutput"]["displayContent"]
    assert hook("Stop").returncode == 0
    plain = subprocess.run(["sh", "-c", f"'{paths.shim_file()}' UserPromptSubmit 2"], input="{}",
                           capture_output=True, text=True, timeout=20, env=dict(os.environ))
    assert (plain.returncode, plain.stdout) == (0, "")       # the global hooks still do nothing while off


def test_the_keys_land_in_secrets_owner_only_and_other_lines_stay():
    target = paths.secrets_file()
    paths.ensure_home()
    target.write_text("# mine\nSPLUNK_AO_O11Y_TOKEN=keep-me\nDUO_API_HOST=old\n", encoding="utf-8")
    set_secrets({"DUO_API_HOST": "api-new.duosecurity.com", "CLAUDE_DUO_CLIENT_ID": "DIXXXXXXXXXXXXXXXXXX"}, target)
    text = target.read_text(encoding="utf-8")
    assert "SPLUNK_AO_O11Y_TOKEN=keep-me" in text and "# mine" in text
    assert "DUO_API_HOST=api-new.duosecurity.com" in text and "DUO_API_HOST=old" not in text
    assert "CLAUDE_DUO_CLIENT_ID=DIXXXXXXXXXXXXXXXXXX" in text
    assert (target.stat().st_mode & 0o777) == 0o600


# -------------------------------------------------------------------- app
def test_the_duo_pages_are_reachable_without_the_token_and_the_tool_route_is_not():
    from starlette.testclient import TestClient

    from claude_gateway.app import Gateway, create_app

    service, _, _ = make_service()
    service.signin = signin_with(FakeDuoClient())
    cfg = make_config(f'''
        [client_value]
        enabled = true
        username = "{USER}"
        assistant_dir = "{ASSISTANT_DIR}"
    ''')
    gateway = Gateway(cfg, {}, client_value=service, settle_seconds=0)
    app = create_app(gateway, token="t0ken")
    with TestClient(app, base_url="http://localhost:8787") as http:
        page = http.get("/cv/signin?t=nope")
        assert page.status_code == 400 and "Sign-in could not start" in page.text
        assert http.post("/cv/tool", json={"tool": "search_files"}).status_code == 403
        ok = http.post("/cv/tool", json={"tool": "search_files", "arguments": {}},
                       headers={"X-Claude-Gateway-Token": "t0ken"})
        assert ok.json()["is_error"] is True
        foreign = http.get("/cv/signin?t=nope", headers={"Host": "evil.example:8787"})
        assert foreign.status_code == 403


# -------------------------------------------------------------- status page
def test_the_status_page_gets_the_latest_turns_newest_first_with_clients_and_tokens():
    service, fake, rec = make_service()
    assert service.status()["clients"] == {"read": False}

    async def go():
        for n in range(12):
            s = Session(service)
            await s.ask(f"```What does the latest Corvane status report say about the pilot, question {n}? "
                        + "Please be thorough " * 6)
            await s.say("The pilot is on track (Source: Corvane RGM Status Report 12.docx).")
            await s.stop("The pilot is on track (Source: Corvane RGM Status Report 12.docx).")

    run(go())
    status = service.status()
    recent = status["recent"]
    assert len(recent) == 10                                       # the last ten turns only
    first = recent[0]
    assert "question 11" in first["question"]                      # newest first
    assert not first["question"].startswith("`") and first["question"].endswith("…")
    assert len(first["question"]) <= 91
    assert (first["client"], first["outcome"], first["model"]) == ("Corvane Cola Company", "allow", "claude-opus-5-5")
    assert (first["input_tokens"], first["output_tokens"]) == (1200, 300)
    assert first["pre"]["decisions"] == [] or "allow" in first["pre"]["decisions"]
    clients = status["clients"]
    assert clients["read"] and clients["clients"] == ["Corvane Cola Company"] and clients["groups"] == ["client-corvane"]


def test_a_refused_question_shows_on_the_status_page_with_its_control():
    service, fake, rec = make_service(clients=("corvane",))
    run(Session(service).ask("Summarise the latest Tavrin status report."))
    run(service.drain())
    row = service.status()["recent"][0]
    assert (row["outcome"], row["block_stage"]) == ("block", "prompt")


def test_the_page_links_point_at_the_collectors_stack_and_the_realm(tmp_path):
    from claude_gateway.client_value import settings as cv_settings
    from claude_gateway.client_value.surface import page_links
    hec = tmp_path / "collector.json"
    hec.write_text(json.dumps({"hec_url": "https://http-inputs-prd-shw-abc123.splunkcloud.com:443/services/collector/event",
                               "hec_token": "not-shown"}), encoding="utf-8")
    links = page_links(cv_settings.parse({"hec_file": str(hec), "realm": "us1"}))
    assert links == {"splunk": "https://prd-shw-abc123.splunkcloud.com/en-US/app/TA-client-value/TA-client-value_home",
                     "ao": "https://app.us1.signalfx.com"}
    chosen = page_links(cv_settings.parse({"hec_file": str(hec), "splunk_url": "https://example.splunkcloud.com/x",
                                           "ao_url": "https://app.us1.signalfx.com/#/stream"}))
    assert chosen == {"splunk": "https://example.splunkcloud.com/x", "ao": "https://app.us1.signalfx.com/#/stream"}
    assert page_links(cv_settings.parse({"hec_file": str(tmp_path / "missing.json")}))["splunk"] == ""
    with pytest.raises(Exception):
        cv_settings.parse({"splunk_url": "http://not-https.example"})


def test_the_status_page_can_start_a_duo_sign_in_and_a_restart_with_the_token_only():
    from starlette.testclient import TestClient

    from claude_gateway.app import Gateway, create_app

    service, _, _ = make_service(signed=False)
    cfg = make_config(f'''
        [client_value]
        enabled = true
        username = "{USER}"
        assistant_dir = "{ASSISTANT_DIR}"
    ''')
    restarts: List[str] = []
    gateway = Gateway(cfg, {}, client_value=service, settle_seconds=0,
                      restart_action=lambda: restarts.append("restart"))
    app = create_app(gateway, token="t0ken")
    token = {"X-Claude-Gateway-Token": "t0ken"}
    with TestClient(app, base_url="http://127.0.0.1:8787") as http:
        assert http.post("/api/cv/signin-link").status_code == 403
        assert http.post("/api/restart").status_code == 403
        link = http.post("/api/cv/signin-link", headers=token)
        assert link.status_code == 200 and link.json()["url"] == "http://localhost:8787/cv/signin?t=one-use"
        assert link.headers["cache-control"] == "no-store"
        # A page on another site cannot ask for one, even with the token.
        cross = http.post("/api/cv/signin-link", headers={**token, "Origin": "https://evil.example"})
        assert cross.status_code == 403
        answer = http.post("/api/restart", headers=token)
        assert answer.status_code == 200 and answer.json()["restarting"] is True
        status = http.get("/api/status", headers=token).json()
        assert status["login_item"] is False and status["client_value"]["duo_sign_in"]["signed_in"] is False
        page = http.get("/").text
        assert 'id="signin"' in page and 'id="restart"' in page and 'id="turns"' in page
        assert '<details class="global" id="global">' in page
    wait = 0
    while not restarts and wait < 50:
        import time as _time
        _time.sleep(0.05)
        wait += 1
    assert restarts == ["restart"]
