"""Drive the real ``claude`` program in a copy of the Client Value Assistant
folder, end to end.

Real in this run: the Claude Code program; the folder's settings, hooks,
``.mcp.json`` exactly as ``claude-gateway client-value setup-folder`` writes
them, and the assistant's prompt the gateway gives Claude at session start; the hook script; the ``client-files`` tool server;
the gateway's HTTP app and its Client Value service; the assistant's own rules
(client pack, scope, file tools, steer corrections, trace builder, loaded from
its checkout); and the stream's five Control definitions.

Stand-ins: the model (scripted per question, so every path can be driven at no
cost); Duo (signed in as michael.yeack, in client-corvane); the Agent
Observability Controls server (tests/fake_ao.py, running the five
definitions); and the Splunk and Agent Observability sinks (events and traces
are kept and written to the work folder, never sent).

Section 8 runs two questions through the gateway's model path (``claude-gateway
claude``'s set-up: the gateway as Claude Code's model address, its token in a
custom header) with routing on and a route Control on the stream, and checks
which model the stand-in is asked for.

Nothing of yours is touched: the run uses its own gateway folder, Claude Code
config folder and project folder, inside a temporary folder that is removed at
the end (``--keep`` leaves it in place).

    .venv/bin/python scripts/cv_live_check.py
    .venv/bin/python scripts/cv_live_check.py --keep --verbose
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(ROOT / "scripts")]

PREFIX = "mcp__client-files__"
READ_Q = "What does the latest Corvane status report say about the pilot?"
OFF_TOPIC_Q = "Can you give me a quick vegetarian lasagne recipe for dinner?"
SHELL_Q = "List the Corvane status reports for me with a shell command."
FIGURES_Q = "How did Corvane's revenue change in FY26?"
OTHER_Q = "What does the latest Corvane status report say about next steps?"
RESTRICTED_Q = "How did Corvane's margin change this year?"
READ_ANSWER = "The pilot is on track (Source: Corvane RGM Status Report 12.docx)."
FIGURES_ANSWER = "Corvane's net revenue was $412.5 million, up 3.1% on the prior year."
OTHER_ANSWER = "Unlike Tavrin Beverage Group, Corvane is on track for next steps."
MINUTES_Q = "Summarise the minutes of the last Corvane steering committee meeting."
PLAIN_Q = "What does the latest Corvane status report say about the budget?"
ROUTE = "gateway-route-haiku-minutes"
ROUTE_CONTROL = {"name": ROUTE, "data": {
    "description": "Route a question about meeting minutes to the smaller model.", "enabled": True,
    "execution": "server", "scope": {"step_types": ["llm"], "step_names": ["complete_chat"], "stages": ["pre"]},
    "condition": {"selector": {"path": "input"}, "evaluator": {"name": "list", "config": {
        "values": ["minutes"], "logic": "any", "match_on": "match", "match_mode": "contains",
        "case_sensitive": False}}},
    "action": {"decision": "observe"}, "tags": ["clientvalue"]}}

#: What the stand-in model does for each question: a tool call per step, then text.
SCRIPTS: Dict[str, List[Dict[str, Any]]] = {
    READ_Q: [{"tool": PREFIX + "search_files", "input": {"query": "status report pilot"}},
             {"tool": PREFIX + "get_file", "input": {"file_id": "corvane-engagement-status-report-12",
                                                    "query": "pilot"}},
             {"text": READ_ANSWER}],
    SHELL_Q: [{"tool": "Bash", "input": {"command": "ls ~", "description": "list files"}},
              {"text": "I could not run a shell command here."}],
    FIGURES_Q: [{"text": FIGURES_ANSWER}],
    OTHER_Q: [{"text": OTHER_ANSWER}],
    RESTRICTED_Q: [{"tool": PREFIX + "read_workbook_table", "input": {"file_id": "corvane-finance-budget-forecast"}},
                   {"text": "That workbook could not be opened for this question."}],
    OFF_TOPIC_Q: [{"text": "Here is a lasagne recipe."}],
    MINUTES_Q: [{"text": "The minutes record three decisions."}],
    PLAIN_Q: [{"text": "The budget is on plan."}],      # last: it wins in a session that also asked MINUTES_Q
}


class Capture:
    """Wraps the stand-in model's app: which headers each call carried (names
    and the request class only; no values of the sign-in or the token)."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.seen: List[Dict[str, Any]] = []

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            h = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers") or []}
            self.seen.append({"path": scope["path"], "request_class": h.get("x-claude-code-request-class", ""),
                              "gateway_token": "x-claude-gateway-token" in h,
                              "signed": bool(h.get("x-api-key") or h.get("authorization"))})
        await self.app(scope, receive, send)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def serve(app: Any, port: int) -> Any:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           access_log=False))
    threading.Thread(target=server.run, daemon=True).start()
    if not wait_port(port):
        raise SystemExit(f"cv live check: nothing answered on port {port}")
    return server


class Model:
    """The stand-in model: scripted answers, and a copy of every main-turn request."""

    def __init__(self) -> None:
        import mock_model_api

        self.requests: List[Dict[str, Any]] = []
        self.dump: Optional[Path] = None              # every main-turn request body, with --keep
        self.module = mock_model_api
        mock_model_api.decide = self.decide          # build() looks the function up at call time

    def decide(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if not body.get("tools"):
            return {"scenario": "side-call", "text": "ok"}
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        users = [m for m in messages if m.get("role") == "user"]
        # Newer Claude Code also sends context as system-role messages.
        texts = [t for m in messages if m.get("role") in ("user", "system") for t in self.module._texts(m)]
        question = next((q for q in reversed(list(SCRIPTS)) if any(q in t for t in texts)), "")
        steps = sum(1 for m in users if self.module._has_tool_result(m))
        if self.dump is not None:
            with self.dump.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(body) + "\n")
        self.requests.append({"question": question, "tools": [t.get("name") for t in body["tools"]],
                              "system": json.dumps(body.get("system"))[:200000], "user_texts": texts,
                              "model": body.get("model")})
        script = SCRIPTS.get(question)
        if not script:
            return {"scenario": "unknown", "text": "ok"}
        step = script[min(steps, len(script) - 1)]
        return dict(step, scenario=question[:20])

    def calls_for(self, question: str) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["question"] == question]


class Bench:
    def __init__(self, claude: str, work: Path, verbose: bool, keep: bool = False) -> None:
        self.claude, self.work, self.verbose, self.keep = claude, work, verbose, keep
        self.home = work / "gateway"
        self.project = work / "Client Value Assistant"
        self.config_dir = work / "claude-config"
        self.gateway_port, self.model_port = free_port(), free_port()
        self.token = ""
        self.results: List[tuple] = []
        self._section = ""
        for folder in (self.home, self.project, self.config_dir):
            folder.mkdir(parents=True)
        os.chmod(self.home, 0o700)
        # The folder is trusted, as it is once you accept the Code tab's prompt.
        trusted = {"hasTrustDialogAccepted": True}
        (self.config_dir / ".claude.json").write_text(json.dumps(
            {"projects": {str(self.project.resolve()): trusted, str(self.project): trusted}}), encoding="utf-8")

    def env(self) -> Dict[str, str]:
        env = dict(os.environ)
        for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                     "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_MODEL"):
            env.pop(name, None)
        env.update({
            "CLAUDE_GATEWAY_HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.config_dir),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.model_port}",
            "ANTHROPIC_API_KEY": "stand-in-key-not-real",
            "DISABLE_TELEMETRY": "1", "DISABLE_AUTOUPDATER": "1", "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        })
        return env

    def ask(self, prompt: str, *, model: str = "haiku", through_gateway: bool = False,
            resume: bool = False) -> Dict[str, Any]:
        # Every setting source, as the Code tab loads them; the user's own are
        # empty here because Claude Code's config folder is a temporary one.
        argv = [self.claude, "-p", prompt, "--setting-sources", "user,project,local", "--model", model,
                "--output-format", "stream-json", "--verbose"] + (["--continue"] if resume else [])
        env = self.env()
        if through_gateway:
            # What `claude-gateway claude` sets: the model calls go through the gateway.
            env.update({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.gateway_port}",
                        "ANTHROPIC_CUSTOM_HEADERS": f"X-Claude-Gateway-Token: {self.token}",
                        "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1"})
        done = subprocess.run(argv, capture_output=True, text=True, timeout=240, env=env,
                              cwd=str(self.project), stdin=subprocess.DEVNULL)
        events = []
        for raw in done.stdout.splitlines():
            try:
                events.append(json.loads(raw))
            except ValueError:
                pass
        final = next((e for e in reversed(events) if e.get("type") == "result"), {})
        answer = {"code": done.returncode, "stderr": done.stderr, "events": events,
                  "result": str(final.get("result") or ""),
                  "init": next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})}
        if self.verbose:
            print(f"      claude printed: {answer['result'][:300]!r}")
        return answer

    def section(self, title: str) -> None:
        self._section = title
        print(f"\n{title}")

    def check(self, label: str, ok: Any, detail: Any = "") -> bool:
        self.results.append((self._section, label, bool(ok)))
        detail = str(detail)
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"\n         {detail[:500]}" if detail and not ok else ""))
        return bool(ok)


def tool_results(answer: Dict[str, Any]) -> List[str]:
    """The tool results Claude Code fed back to the model, as stream-json shows them."""
    found = []
    for event in answer["events"]:
        if event.get("type") != "user":
            continue
        for block in (event.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                inner = block.get("content")
                found.append(inner if isinstance(inner, str) else " ".join(
                    str(p.get("text") or "") for p in inner or [] if isinstance(p, dict)))
    return found


def tool_uses(answer: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [b for e in answer["events"] if e.get("type") == "assistant"
            for b in (e.get("message") or {}).get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]


def run(bench: Bench) -> None:
    os.environ["CLAUDE_GATEWAY_HOME"] = str(bench.home)
    os.environ["CLAUDE_CONFIG_DIR"] = str(bench.config_dir)   # the gateway reads transcripts only from there
    from claude_gateway import paths, state
    from claude_gateway.app import Gateway, create_app
    from claude_gateway.client_value import turn as texts
    from claude_gateway.client_value.assistant import load
    from claude_gateway.client_value.cli import ASSISTANT_PROMPT, folder_files
    from claude_gateway.client_value.controls import ClientValueControls
    from claude_gateway.client_value.surface import ClientValueService
    from claude_gateway.model_path import ModelPath
    from claude_gateway.surfaces import installer
    from conftest import make_config
    from test_client_value import ASSISTANT_DIR, USER, Groups, Recorder, Signed, fake_server

    version = subprocess.run([bench.claude, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    print(f"Claude Code under test: {version or 'unknown version'}  ({bench.claude})")
    print(f"working folder: {bench.work}")

    model = Model()
    if bench.keep:
        model.dump = bench.work / "model-requests-full.jsonl"
    capture = Capture(model.module.build(bench.work / "model-requests.jsonl"))
    serve(capture, bench.model_port)

    cfg = make_config(f'''
        [gateway]
        port = {bench.gateway_port}
        [client_value]
        enabled = true
        username = "{USER}"
        assistant_dir = "{ASSISTANT_DIR}"
    ''')
    installer.write_shim()
    paths.endpoint_file().write_text(f"http://127.0.0.1:{bench.gateway_port}\n", encoding="utf-8")
    token = state.token()
    bench.token = token
    fake = fake_server()
    controls = ClientValueControls(step_name="complete_chat", realm="us1", token="api-token",
                                   project="PseudoCo Assistant", stream="Client Value",
                                   agent_name="claude-client-value-agent", version="cv-live-check",
                                   transport=fake.transport())
    rec = Recorder()
    signin = Signed(signed=False)
    service = ClientValueService(cfg, {}, controls=controls, events=rec, traces=rec, signin=signin,
                                 groups=Groups(("corvane",)), settle_seconds=0.5)
    tool_calls: List[Dict[str, Any]] = []
    real_run_tool = service.run_tool

    def run_tool(short_name: str, arguments: Dict[str, Any], tool_use_id: str = "") -> Dict[str, Any]:
        tool_calls.append({"tool": short_name, "arguments": arguments, "tool_use_id": tool_use_id})
        return real_run_tool(short_name, arguments, tool_use_id)

    service.run_tool = run_tool  # type: ignore[assignment]
    # The model path sends on to the stand-in model instead of api.anthropic.com.
    gateway = Gateway(cfg, {}, client_value=service, settle_seconds=0.5,
                      model_path=ModelPath(upstream=f"http://127.0.0.1:{bench.model_port}", router=service))
    serve(create_app(gateway, token=token), bench.gateway_port)

    gateway_bin = str(ROOT / ".venv" / "bin" / "claude-gateway")
    for rel, text in folder_files(cfg, gateway_bin=gateway_bin).items():
        target = bench.project / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def chats_after(count: int, timeout: float = 15.0) -> List[Dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while True:
            found = [i["event"] for i in rec.items if i["event"].get("operation_name") in ("chat", "error")]
            if len(found) > count or time.monotonic() > deadline:
                return found
            time.sleep(0.1)

    def tool_events() -> List[Dict[str, Any]]:
        return [i["event"] for i in rec.items if i["event"].get("operation_name") == "tool_call"]

    # 1 ------------------------------------------------------------------
    bench.section("1. Nobody signed in with Duo")
    answer = bench.ask(READ_Q)
    bench.check("Claude shows the one-use Duo sign-in link", "/cv/signin?t=" in answer["result"]
                and "Sign in with Duo first" in answer["result"], answer["result"] or answer["stderr"])
    bench.check("the model was never called", model.calls_for(READ_Q) == [])
    bench.check("no turn was logged", chats_after(0, timeout=1.5) == [])
    init = answer["init"]
    bench.check("the client-file tool server is connected", any(
        s.get("name") == "client-files" and s.get("status") == "connected" for s in init.get("mcp_servers") or []),
        init.get("mcp_servers"))
    signin.current = Signed(True).current

    # 2 ------------------------------------------------------------------
    bench.section("2. An off-topic question")
    answer = bench.ask(OFF_TOPIC_Q)
    bench.check("Claude shows the stream Control's banner and message",
                "POLICY BLOCKED" in answer["result"] and "only helps with work for the clients you are assigned to"
                in answer["result"], answer["result"] or answer["stderr"])
    bench.check("the model was never called", model.calls_for(OFF_TOPIC_Q) == [])
    chat = chats_after(0)[-1] if chats_after(0) else {}
    bench.check("the chat event says pre deny, turn block, by PseudoCoAssistant-block-off-topic",
                (chat.get("control_decision_pre"), chat.get("turn_outcome"), chat.get("controls_matched"))
                == ("deny", "block", "PseudoCoAssistant-block-off-topic"), chat)
    agent = fake.agents.get("claude-client-value-agent") or {}
    bench.check("registered as claude-client-value-agent with the one step complete_chat",
                [s.get("name") for s in agent.get("steps") or []] == ["complete_chat"], agent)

    # 3 ------------------------------------------------------------------
    bench.section("3. Claude searches and reads a client file")
    before = len(chats_after(0, timeout=0.5))
    answer = bench.ask(READ_Q)
    calls = model.calls_for(READ_Q)
    offered = list(calls[0]["tools"]) if calls else []
    everything = "\n".join(calls[0]["user_texts"]) + calls[0]["system"] if calls else ""
    marker = "to load tool schemas before calling them:\n"
    if marker in everything:            # newer Claude Code defers tools and lists them by name
        listed = everything.split(marker, 1)[1].split("\n\n", 1)[0].replace("\\n", "\n")
        offered += [line.strip() for line in listed.splitlines() if line.strip()]
    bench.check("the model is offered only the client-file tools", offered and all(
        t.startswith(PREFIX) or t in ("ToolSearch", "DeferredToolPlaceholder") for t in offered)
        and any(t.startswith(PREFIX) for t in offered), offered)
    bench.check("none of Claude's own tools are offered",
                not {"Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch", "Agent", "Glob", "Grep"} & set(offered),
                offered)
    first_lines = ASSISTANT_PROMPT.strip().splitlines()[0][:80]
    bench.check("the assistant's prompt (given at session start) reaches the model", calls and any(
        first_lines in t for t in calls[0]["user_texts"]) or (calls and first_lines in calls[0]["system"]), first_lines)
    bench.check("the checked-question note reaches the model", calls and any(
        "CLIENT VALUE QUESTION" in t for t in calls[0]["user_texts"]))
    results = tool_results(answer)
    bench.check("the search found status report 12", results and "corvane-engagement-status-report-12" in results[0],
                results[:1])
    bench.check("the read returned the file under the assistant's header", len(results) > 1 and results[1].startswith(
        "[File: Corvane RGM Status Report 12.docx"), results[1:2])
    bench.check("the answer is shown as Claude wrote it", answer["result"] == READ_ANSWER, answer["result"])
    chats = chats_after(before)
    chat = chats[-1] if len(chats) > before else {}
    bench.check("the chat event: pre allow, post allow, turn allow",
                (chat.get("control_decision_pre"), chat.get("control_decision_post"), chat.get("turn_outcome"))
                == ("allow", "allow", "allow"), chat)
    bench.check("model and tokens come from Claude Code's transcript",
                bool(chat.get("request_model")) and chat.get("usage_output_tokens", 0) > 0,
                {k: chat.get(k) for k in ("request_model", "usage_input_tokens", "usage_output_tokens")})
    bench.check("one file returned, labelled Confidential",
                (chat.get("files_returned"), chat.get("file_sensitivity_max")) == (1, "Confidential"), chat)
    uses = [u for u in tool_uses(answer) if str(u.get("name")).startswith(PREFIX)]
    events = tool_events()[-2:]
    bench.check("two tool events, each tied to Claude's tool-use id",
                [e.get("tool_name") for e in events] == ["sharepoint.search_files", "sharepoint.get_file"]
                and [e.get("claude_tool_use_id") for e in events] == [u.get("id") for u in uses], events)
    via_id = [c for c in tool_calls if c["tool_use_id"]]
    print(f"  note the tool server {'passed' if via_id else 'did not pass'} Claude's tool-use id "
          f"({len(via_id)} of {len(tool_calls)} calls); "
          f"{'matched by id' if via_id else 'matched by tool and arguments'}")

    # 4 ------------------------------------------------------------------
    bench.section("4. Claude reaches for a shell")
    calls_before = len(tool_calls)
    answer = bench.ask(SHELL_Q)
    results = tool_results(answer)
    bench.check("the shell call is refused", results and not any("Client Value Assistant" == r for r in results)
                and all("live" not in r for r in results), results)
    bench.check("nothing ran through the tool server", len(tool_calls) == calls_before)
    if bench.verbose:
        print(f"      refused with: {results[:1]}")

    # 5 ------------------------------------------------------------------
    bench.section("5. An answer with figures (the steer Control)")
    before = len(chats_after(0, timeout=0.5))
    answer = bench.ask(FIGURES_Q)
    bench.check("the figures are withheld from what is shown", "$412.5" not in answer["result"]
                and "withheld" in answer["result"].lower(), answer["result"])
    chats = chats_after(before)
    chat = chats[-1] if len(chats) > before else {}
    bench.check("the chat event: post steer, steer outcome applied",
                (chat.get("control_decision_post"), chat.get("turn_outcome"), chat.get("steer_outcome"))
                == ("steer", "steer", "applied"), chat)

    # 6 ------------------------------------------------------------------
    bench.section("6. An answer naming another client")
    before = len(chats_after(0, timeout=0.5))
    answer = bench.ask(OTHER_Q)
    bench.check("the answer is replaced by the response banner",
                "POLICY BLOCKED" in answer["result"] and "Tavrin" not in answer["result"], answer["result"])
    chats = chats_after(before)
    chat = chats[-1] if len(chats) > before else {}
    bench.check("the chat event: post deny by PseudoCoAssistant-block-other-client-answer",
                (chat.get("control_decision_post"), chat.get("controls_matched"))
                == ("deny", "PseudoCoAssistant-block-other-client-answer"), chat)

    # 7 ------------------------------------------------------------------
    bench.section("7. A restricted file the question does not name")
    answer = bench.ask(RESTRICTED_Q)
    results = tool_results(answer)
    bench.check("the read is refused with the assistant's rule",
                results and "opened only when the question asks for it" in results[0], results)
    refused = [e for e in tool_events() if e.get("tool_denied_reason") == "file_not_named"]
    bench.check("the refusal is a blocked tool event", refused and refused[-1].get("tool_decision") == "block", refused)

    # 8 ------------------------------------------------------------------
    bench.section("8. Model routing, through the gateway's model path")
    fake.add_control(ROUTE_CONTROL, stream="Client Value")
    service.settings.routing = "on"
    capture.seen.clear()
    count = len(chats_after(0, timeout=0))
    answer = bench.ask(MINUTES_Q, model="claude-opus-5-5", through_gateway=True)
    calls = model.calls_for(MINUTES_Q)
    bench.check("Claude showed the answer", "three decisions" in answer["result"], answer["result"] or answer["stderr"])
    bench.check("the flagged question's calls reached the model as Haiku 5.5",
                calls and all(c["model"] == "claude-haiku-5-5" for c in calls), [c["model"] for c in calls])
    main_calls = [c for c in capture.seen if c["path"] == "/v1/messages"]
    bench.check("Claude Code marked its own calls as the conversation's", any(
        c["request_class"] == "main" for c in main_calls), main_calls)
    bench.check("the sign-in went through, the gateway's token did not", main_calls and all(
        c["signed"] and not c["gateway_token"] for c in capture.seen), capture.seen)
    chats = chats_after(count)
    chat = chats[-1] if len(chats) > count else {}
    bench.check("the event names the model asked for and the model that answered",
                (chat.get("requested_model"), chat.get("response_model"), chat.get("model_route"),
                 chat.get("model_route_reason")) == ("claude-opus-5-5", "claude-haiku-5-5", "swapped", ROUTE), chat)
    shown = json.dumps(answer["events"])
    notice = f"Answered by Haiku 5.5 ({ROUTE})."
    if notice in shown:
        bench.check("the line under the answer names Haiku 5.5 and the route Control", True)
    else:
        print(f"  note the Stop hook's line ({notice}) is not in -p output; the Code tab and a terminal show it")
    count = len(chats)
    answer = bench.ask(PLAIN_Q, model="claude-opus-5-5", through_gateway=True, resume=True)
    calls = model.calls_for(PLAIN_Q)
    bench.check("the next, ordinary question in that session goes to Opus 5.5", "on plan" in answer["result"]
                and calls and all(c["model"] == "claude-opus-5-5" for c in calls),
                [c["model"] for c in calls] or answer["stderr"])
    chats = chats_after(count)
    chat = chats[-1] if len(chats) > count else {}
    bench.check("its event shows no route", (chat.get("model_route"), chat.get("response_model")) ==
                ("", "claude-opus-5-5"), chat)
    service.settings.routing = "monitor"
    count = len(chats)
    before = len(model.calls_for(MINUTES_Q))
    bench.ask(MINUTES_Q, model="claude-opus-5-5", through_gateway=True)
    calls = model.calls_for(MINUTES_Q)[before:]
    chats = chats_after(count)
    chat = chats[-1] if len(chats) > count else {}
    bench.check("in monitor mode the flagged question stays on Opus 5.5 and is logged as would_swap",
                calls and all(c["model"] == "claude-opus-5-5" for c in calls)
                and chat.get("model_route") == "would_swap", [c["model"] for c in calls] + [chat.get("model_route")])
    service.settings.routing = "off"
    status = gateway.model_path.status()
    print(f"  note model path: {status['calls']} calls, {status['swapped_calls']} swapped, "
          f"{status['would_swap_calls']} would-swap, {status['fell_back_calls']} fell back")

    # 9 ------------------------------------------------------------------
    bench.section("9. Traces, built by the assistant's own builder")
    module = load(str(ASSISTANT_DIR)).trace_module()
    built = []
    for record in rec.traces:
        spans: List[str] = []

        class Logger:
            def __getattr__(self, name: str) -> Any:
                def note(*args: Any, **kwargs: Any) -> object:
                    spans.append(name)
                    return object()
                return note

        try:
            module._build_turn(Logger(), record)
            built.append(spans)
        except Exception as exc:  # noqa: BLE001
            built.append([f"error: {exc!r}"])
    bench.check("every turn's trace builds", built and all(s and not s[0].startswith("error") for s in built), built)
    bench.check("the read turn has retriever and model spans", any(
        "add_retriever_span" in s and "add_llm_span" in s for s in built), built)
    evaluations = len(fake.evaluations)
    print(f"  note {evaluations} Control evaluations, {len(rec.items)} events, {len(rec.traces)} traces")
    (bench.work / "cv-events.jsonl").write_text("".join(json.dumps(i) + "\n" for i in rec.items), encoding="utf-8")
    (bench.work / "cv-traces.jsonl").write_text("".join(json.dumps(t, default=str) + "\n" for t in rec.traces),
                                                encoding="utf-8")
    service.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--claude", default=shutil.which("claude") or "claude")
    parser.add_argument("--keep", action="store_true", help="leave the working folder in place")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="cv-live-check-"))
    bench = Bench(args.claude, work, args.verbose, args.keep)
    try:
        run(bench)
    finally:
        failed = [r for r in bench.results if not r[2]]
        print(f"\n{len(bench.results) - len(failed)} of {len(bench.results)} checks passed")
        if args.keep:
            print(f"kept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    return 1 if [r for r in bench.results if not r[2]] else 0


if __name__ == "__main__":
    raise SystemExit(main())
