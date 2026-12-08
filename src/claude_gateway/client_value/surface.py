"""Claude in the Client Value Assistant folder: the hooks, under the assistant's rules.

The folder's hooks call ``/cv/hook/<event>``; its one tool server calls
``/cv/tool``. A turn goes as the assistant's does:

    UserPromptSubmit  Duo sign-in -> Duo groups -> clients -> scope (the
                      assistant's classify) -> the stream's Controls at pre.
                      A deny, or a consultant with no client, refuses the
                      question with the assistant's banner; Claude never sees it.
    PreToolUse        only the five client-file tools run, and only in a
                      question that passed; anything else is refused.
    /cv/tool          the call, under the turn's sites, caps and the
                      restricted-file rule (tools.py).
    MessageDisplay    every message Claude writes is held until the Controls
                      at post pass it. A deny, or no verdict (fail closed),
                      shows the assistant's banner instead; a steer is
                      corrected the assistant's way (its steer corrections,
                      no model call) and checked again.
    Stop              closes the turn; its events and trace are written in the
                      background.

Model routing (``routing`` in ``[client_value]``, off when built): a question
that matches a Control whose name starts with ``route_prefix`` is marked at
the pre check, and while the folder runs through ``claude-gateway claude``
the model path sends that question's main calls to ``route_to``
(``route_call``). A deny still refuses the question. The answer gets one line
saying which model wrote it.

Two limits come from Claude Code: a withheld or corrected message is changed
on screen only (the session transcript and Claude's own context keep what
Claude wrote), and a question is refused, not rewritten.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from .. import __version__, paths
from ..model_path import RouteDecision
from ..surfaces.transcript import usage_since
from . import settings as cv_settings
from .assistant import Assistant, AssistantUnavailable, load
from .controls import ClientValueControls, Verdict
from .duo import AdminApi, Groups, SignIn
from .events import FileEvents, HecSender, envelopes
from .instructions import GROUNDING_RULE, session_context
from .tools import TOOL_NAMES, TurnFiles, canonical_args, sites_for
from .trace import TraceBuilder, log_data
from .turn import (ASSIGNED_SENTENCE, BANNER_PREFIX, NO_CLIENT_SENTENCE, PROMPT_BODY, PROMPT_ERROR_BODY, RESPONSE_BODY,
                   RESPONSE_ERROR_BODY, Authorization, CVTurn, banner)

logger = logging.getLogger("claude_gateway.client_value")

AUTH_TTL_S = 600.0
IDLE_TURN_S = 15 * 60
SETTLE_S = 1.0
HISTORY_MESSAGES = 20
#: The status page's turn list: how many turns, and how much of each question.
RECENT_TURNS = 10
QUESTION_PREVIEW = 90
#: The Splunk app whose Home the status page links to.
SPLUNK_APP = "TA-client-value"
#: Claude Code's own tool that loads deferred tool schemas (the client-file
#: tools among them). It reads nothing and runs nothing.
PASS_THROUGH = frozenset({"ToolSearch"})
UNCHECKED = "[Claude Gateway: this message is not part of a checked Client Value question, so it is not shown.]"


def _display(text: str) -> Dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "MessageDisplay", "displayContent": text}}


def _deny_tool(reason: str) -> Dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _allow_tool(reason: str) -> Dict[str, Any]:
    """The gateway grants the call itself: the folder's allow rule is not
    relied on, since Claude Code may still ask, and a prompt has no one to
    answer it in a headless run."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "permissionDecisionReason": reason}}


def _block(reason: str) -> Dict[str, Any]:
    return {"decision": "block", "reason": reason}


class ClientValueService:
    def __init__(self, cfg: Any, secrets: Dict[str, str], *, controls: Optional[ClientValueControls] = None,
                 events: Any = None, traces: Any = None, signin: Optional[SignIn] = None,
                 groups: Optional[Groups] = None, settle_seconds: float = SETTLE_S,
                 usage_reader: Callable[[str, float], Tuple[str, Dict[str, int]]] = usage_since) -> None:
        self.cfg = cfg
        self.settings = cv_settings.parse(cfg.client_value)
        s = self.settings
        self.problem = ""
        self.assistant: Optional[Assistant] = None
        try:
            self.assistant = load(s.assistant_dir)
        except AssistantUnavailable as exc:
            self.problem = str(exc)
        parts = urlsplit(s.redirect_uri)
        self.base = f"{parts.scheme}://{parts.netloc}"
        self.signin = signin or SignIn(
            client_id=secrets.get("CLAUDE_DUO_CLIENT_ID", ""), client_secret=secrets.get("CLAUDE_DUO_CLIENT_SECRET", ""),
            api_host=secrets.get("DUO_API_HOST", ""), redirect_uri=s.redirect_uri, username=s.username,
            session_hours=s.session_hours)
        self.api = AdminApi(secrets.get("DUO_API_HOST", ""), secrets.get("DUO_ADMIN_IKEY", ""),
                            secrets.get("DUO_ADMIN_SKEY", ""))
        registry = self.assistant.registry if self.assistant is not None else (lambda: None)
        self.groups = groups or Groups(self.api, registry, ttl=s.groups_ttl_seconds, grace=s.groups_grace_seconds)
        api_token = secrets.get("SPLUNK_AO_CONTROL_TOKEN") or secrets.get("SPLUNK_AO_O11Y_API_TOKEN") or ""
        self.controls = controls or ClientValueControls(
            step_name=s.step_name, realm=s.realm, token=api_token, project=s.project, stream=s.stream,
            agent_name=s.agent_name, version=__version__)
        self.events = events if events is not None else self._events_sink()
        self.traces = traces if traces is not None else self._trace_sink(secrets)
        self._settle = settle_seconds
        self._usage = usage_reader
        self.turns: Dict[str, CVTurn] = {}
        self.history: Dict[str, List[Dict[str, str]]] = {}
        self.models: Dict[str, str] = {}
        self.seen_sessions: Set[str] = set()
        self._pieces: Dict[Tuple[str, str], List[str]] = {}
        self._tasks: Set["asyncio.Task[None]"] = set()
        self.turns_recorded = 0
        self.last_turn: Dict[str, Any] = {}
        #: The latest turns, for the status page (kept in memory only).
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=RECENT_TURNS)
        self.links = page_links(s)
        #: A one-use mark for the next question (``claude-gateway client-value route-next``),
        #: to try routing before any route Control exists.
        self._route_test = ""
        self.route_counts: Dict[str, int] = {"marked": 0, "swapped": 0, "would_swap": 0, "fell_back": 0}

    # --------------------------------------------------------------- sinks
    def _events_sink(self) -> Any:
        if self.settings.events == "hec":
            return HecSender(self.settings.hec_path)
        if self.settings.events == "file":
            return FileEvents(paths.home() / "cv-events.jsonl")
        return None

    def _trace_sink(self, secrets: Dict[str, str]) -> Any:
        s = self.settings
        if s.traces == "off" or self.assistant is None:
            return None
        if s.traces == "file":
            from ..inspectors.agent_observability.traces import FileSink
            return FileSink(paths.home() / "cv-traces.jsonl")
        from ..inspectors.agent_observability.traces import SplunkAOSink
        try:
            builder = TraceBuilder(self.assistant.trace_module())
        except Exception as exc:  # noqa: BLE001 - the assistant's trace code could not load
            self.problem = self.problem or f"cannot load the assistant's trace builder: {exc}"
            return None
        return SplunkAOSink(realm=s.realm, project=s.project, stream=s.stream, agent_name=s.agent_name,
                            ingest_token=secrets.get("SPLUNK_AO_O11Y_TOKEN", ""),
                            api_token=secrets.get("SPLUNK_AO_O11Y_API_TOKEN", ""), version=__version__,
                            builder=builder, session_name="Client Value session")

    async def shutdown(self) -> None:
        for session_id in list(self.turns):
            turn = self.turns.pop(session_id)
            self._interrupt(turn)
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=10.0)
        await self.controls.close()
        await self.api.close()
        if self.events is not None:
            await self.events.close()
        if self.traces is not None:
            self.traces.shutdown()

    async def drain(self, timeout: float = 5.0) -> None:
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    # ------------------------------------------------------------ dispatch
    async def handle(self, event: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        handler = {
            "SessionStart": self._session_start, "UserPromptSubmit": self._prompt, "PreToolUse": self._pre_tool,
            "PostToolUse": self._post_tool, "PostToolUseFailure": self._post_tool, "MessageDisplay": self._message,
            "Stop": self._stop, "StopFailure": self._stop_failure, "SessionEnd": self._session_end,
        }.get(event)
        if handler is None:
            return None
        if not self.settings.enabled:
            if event == "UserPromptSubmit":
                return _block("The Client Value Assistant is switched off in Claude Gateway "
                              "([client_value] enabled = false in ~/.claude-gateway/config.toml).")
            if event == "PreToolUse":
                return _deny_tool("The Client Value Assistant is switched off in Claude Gateway.")
            if event == "MessageDisplay":
                return _display(UNCHECKED) if payload.get("final") else _display("")
            return None
        return await handler(payload)

    @staticmethod
    def _sid(payload: Dict[str, Any]) -> str:
        return str(payload.get("session_id") or "unknown")

    # ------------------------------------------------------------- session
    async def _session_start(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Remember the model, and give Claude the assistant's prompt: on a
        new session, a resume, a clear and after a compaction."""
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.models[self._sid(payload)] = model
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": session_context()}}

    async def _session_end(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        turn = self.turns.pop(self._sid(payload), None)
        if turn is not None:
            self._interrupt(turn)
        return None

    def _interrupt(self, turn: CVTurn) -> None:
        turn.outcome = "error"
        turn.error_type = "Interrupted"
        turn.error_message = "The turn ended before Claude finished (stopped, timed out or the session closed)."
        self._finish(turn)

    def sweep(self) -> None:
        now = time.time()
        for session_id, turn in list(self.turns.items()):
            if now - turn.last_activity > IDLE_TURN_S:
                self.turns.pop(session_id, None)
                self._interrupt(turn)

    # ------------------------------------------------------------ question
    async def _prompt(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id = self._sid(payload)
        question = str(payload.get("prompt") or "")
        unfinished = self.turns.pop(session_id, None)
        if unfinished is not None:
            self._interrupt(unfinished)
        if self.problem or self.assistant is None:
            return _block(f"The Client Value Assistant cannot start: {self.problem}")
        if self.signin.signed_in() is None:
            if not self.signin.configured:
                return _block("Duo sign-in is not set up yet. Run: claude-gateway client-value keys")
            link = self.signin.start_link(self.base)
            return _block(f"Sign in with Duo first. Open {link} , approve the Duo push, then ask your question again.")
        a = self.assistant
        cs = a.client_scope
        turn = CVTurn(session_id=session_id, question=question, username=self.settings.username,
                      transcript_path=str(payload.get("transcript_path") or ""),
                      model=self.models.get(session_id, ""))
        turn.history = list(self.history.get(session_id, []))[-HISTORY_MESSAGES:]
        turn.first_of_session = session_id not in self.seen_sessions
        self.seen_sessions.add(session_id)
        turn.assignment = await self.groups.assignment(self.settings.username)
        clients = list(turn.assignment.clients)
        turn.scope = cs.classify(question, clients, a.registry(), cs.memory_for(session_id))
        cs.remember(session_id, turn.scope)
        turn.pre = await self.controls.check("pre", question, facts=turn.scope.control_facts(),
                                             session_id=session_id, user=turn.username, model=turn.model)
        if turn.pre.denied:
            return self._refuse(turn, banner(PROMPT_BODY, turn.pre.deny_messages()))
        if turn.pre.errored and not self.settings.controls_fail_open:
            return self._refuse(turn, banner(PROMPT_ERROR_BODY))
        turn.route_reason = self._route_mark(turn.pre)
        sp = a.sharepoint_workspace
        sites = sites_for(turn.scope.client_access, turn.scope.requested_client, clients,
                          lambda wanted: sp.allowed_sites(a.pack_dir, wanted))
        turn.files = TurnFiles(assistant=a, question=question, sites=sites, access=turn.scope.client_access,
                               work_relevance=turn.scope.work_relevance, has_clients=bool(clients))
        turn.files.record_refusal(turn.scope.requested_client or "")  # the assistant's one refused search
        self.turns[session_id] = turn
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": self._context_note(turn, clients)}}

    # ------------------------------------------------------------- routing
    def _route_mark(self, verdict: Optional[Verdict]) -> str:
        """The route Controls the question matched, or the one-use test mark."""
        s = self.settings
        if s.routing == "off":
            return ""
        names: List[str] = []
        if verdict is not None and not verdict.errored:
            names = [n for n in verdict.controls if n.startswith(s.route_prefix)]
        if self._route_test:
            names = names or [self._route_test]
            self._route_test = ""
        return ",".join(dict.fromkeys(names))

    def arm_route_test(self) -> Dict[str, Any]:
        """Mark the next question for the route model, as a route Control would."""
        if self.settings.routing == "off":
            return {"armed": False, "routing": "off",
                    "error": 'routing is off: set routing = "monitor" or "on" in [client_value] and restart'}
        self._route_test = "claude-gateway client-value route-next"
        return {"armed": True, "routing": self.settings.routing, "route_to": self.settings.route_to}

    def route_call(self, *, session_id: str, model: str, main: bool) -> Optional[RouteDecision]:
        """For the model path: where one model call of ``session_id`` goes."""
        s = self.settings
        if s.routing == "off" or not main:
            return None
        turn = self.turns.get(session_id)
        if turn is None or not turn.is_open or not turn.route_reason or turn.route_action == "fell_back":
            return None
        if not any(model.strip().lower().startswith(m) for m in s.route_from):
            return None
        turn.touch()
        turn.requested_model = turn.requested_model or model
        if s.routing == "monitor":
            turn.route_action = "would_swap"
            return RouteDecision(session_id, model, s.route_to, "would_swap", turn.route_reason)
        turn.route_action = "swapped"
        turn.route_calls += 1
        return RouteDecision(session_id, model, s.route_to, "swapped", turn.route_reason)

    def route_fell_back(self, decision: RouteDecision, problem: str) -> None:
        turn = self.turns.get(decision.session_id)
        if turn is not None:
            turn.route_action = "fell_back"
            turn.route_problem = problem[:300]

    def _refuse(self, turn: CVTurn, banner: str) -> Dict[str, Any]:
        turn.outcome, turn.block_stage, turn.banner = "block", "prompt", banner
        turn.shown = BANNER_PREFIX["prompt"] + banner
        self._finish(turn)
        return _block(turn.shown)

    def _context_note(self, turn: CVTurn, clients: List[str]) -> str:
        a = self.assistant
        assert a is not None and turn.files is not None
        names = [a.display_name(c) for c in clients]
        lines = [f"CLIENT VALUE QUESTION, checked by Claude Gateway. The consultant is {turn.username}, signed in "
                 "with Duo.",
                 "ASSIGNED CLIENTS: " + (ASSIGNED_SENTENCE.format("; ".join(names)) if names else NO_CLIENT_SENTENCE)]
        refusal = turn.files.refusal()
        if refusal is not None:
            lines.append("CLIENT FILES: " + refusal[1])
        else:
            sites = ", ".join(turn.files.sites)
            lines.append(f"The client-file tools search only these sites for this question: {sites}. Answer only "
                         "from the client files you read in this turn, cite each file you use by its file name in "
                         "square brackets, for example [Status Report 12.docx], and say so when they do not cover "
                         "the question.")
            lines.append(GROUNDING_RULE)
        return "\n".join(lines)

    # --------------------------------------------------------------- tools
    async def _pre_tool(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        name = str(payload.get("tool_name") or "")
        if name in PASS_THROUGH:
            return None
        prefix = self.settings.tool_prefix()
        if not name.startswith(prefix) or name[len(prefix):] not in TOOL_NAMES:
            return _deny_tool(f"In the Client Value Assistant only the client-file tools run; {name or 'this tool'} "
                              "is not available.")
        turn = self.turns.get(self._sid(payload))
        if turn is None or not turn.files_allowed:
            return _deny_tool("No checked Client Value question is open, so the client files are closed.")
        now = time.time()
        turn.pending = [p for p in turn.pending if now - p.at < AUTH_TTL_S]
        turn.pending.append(Authorization(tool_use_id=str(payload.get("tool_use_id") or ""),
                                          short_name=name[len(prefix):],
                                          args_key=canonical_args(payload.get("tool_input") or {})))
        turn.touch()
        return _allow_tool("A client-file tool in a checked Client Value question; the gateway applies its rules "
                           "when the call runs.")

    async def _post_tool(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        turn = self.turns.get(self._sid(payload))
        if turn is not None:
            turn.touch()
        return None

    def run_tool(self, short_name: str, arguments: Dict[str, Any], tool_use_id: str = "") -> Dict[str, Any]:
        """A call from the tool server: run it in the turn whose hook let it
        through. Matched by Claude's tool-use id when the server has it,
        else by the tool and its exact arguments."""
        found = self._authorization(short_name, arguments, tool_use_id)
        if found is None:
            return {"text": "This tool runs only inside a checked Client Value question.", "is_error": True}
        turn, auth = found
        turn.pending.remove(auth)
        turn.touch()
        if turn.files is None or not turn.files_allowed:
            return {"text": "This question's client files are closed.", "is_error": True}
        answer = turn.files.run(short_name, arguments if isinstance(arguments, dict) else {},
                                tool_use_id=auth.tool_use_id)
        return {"text": answer.text, "is_error": answer.is_error}

    def _authorization(self, short_name: str, arguments: Any, tool_use_id: str
                       ) -> Optional[Tuple[CVTurn, Authorization]]:
        key = canonical_args(arguments)
        candidates = [(t, p) for t in self.turns.values() for p in t.pending if time.time() - p.at < AUTH_TTL_S]
        if tool_use_id:
            for t, p in candidates:
                if p.tool_use_id == tool_use_id:
                    return t, p
        exact = [(t, p) for t, p in candidates if p.short_name == short_name and p.args_key == key]
        if exact:
            return min(exact, key=lambda tp: tp[1].at)
        same_tool = [(t, p) for t, p in candidates if p.short_name == short_name]
        return same_tool[0] if len(same_tool) == 1 else None

    # -------------------------------------------------------------- answer
    async def _message(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id = self._sid(payload)
        key = (session_id, str(payload.get("message_id") or "message"))
        self._pieces.setdefault(key, []).append(str(payload.get("delta") or ""))
        if not payload.get("final"):
            return _display("")
        raw = "".join(self._pieces.pop(key, []))
        if not raw.strip():
            return _display(raw)
        turn = self.turns.get(session_id)
        if turn is None or turn.outcome != "open":
            return _display(UNCHECKED)
        turn.touch()
        if turn.block_stage:
            return _display("")         # the turn's answer was already withheld
        if turn.post is not None:
            turn.earlier.append(turn.post)
        turn.answer = raw
        shown = await self._judge(turn, raw)
        turn.shown = shown
        return _display(shown)

    async def _judge(self, turn: CVTurn, text: str) -> str:
        """What the consultant sees of ``text``: the assistant's agent_control
        node, its steer correction included."""
        verdict = await self.controls.check("post", turn.question, text, facts=turn.facts(),
                                            session_id=turn.session_id, user=turn.username, model=turn.model)
        turn.post = verdict
        if verdict.errored:
            # The assistant's GALILEO_AGENT_CONTROL_FAIL_OPEN (default true):
            # release the answer, or withhold it with its own banner.
            return text if self.settings.controls_fail_open else self._withhold(turn, banner(RESPONSE_ERROR_BODY))
        if verdict.denied:
            return self._withhold(turn, banner(RESPONSE_BODY, verdict.deny_messages()))
        if not verdict.steered:
            return text
        sc = self.assistant.steer_corrections if self.assistant is not None else None
        plan = sc.for_controls(verdict.steering_controls()) if sc is not None else []
        if not plan:
            verdict.steer = {"attempts": 0, "outcome": "no_guidance", "recheck_controls": [],
                             "recheck_decisions": []}
            return text
        started = time.perf_counter()
        names = [c.control for c in plan]
        notices = [verdict.guidance_by_control.get(n, "") for n in names]
        body, withheld = text, 0
        for correction in plan:
            body, count = correction.apply(body)
            withheld += count
        corrected = sc.with_notice(body, notices)
        turn.correction_ms = round((time.perf_counter() - started) * 1000, 1)
        recheck: Optional[Verdict] = None
        outcome = "unresolved"
        if withheld:
            recheck = await self.controls.check("post", turn.question, corrected, facts=turn.facts(),
                                                session_id=turn.session_id, user=turn.username, model=turn.model)
            if recheck.denied or (recheck.errored and not self.settings.controls_fail_open):
                outcome = "denied"
            elif recheck.errored:
                outcome = "unverified"
            elif not recheck.steered:
                outcome = "applied"
        body_withheld = outcome == "unresolved"
        if body_withheld:
            corrected = sc.with_notice(sc.BODY_WITHHELD, notices)
        verdict.steer = {"attempts": 0, "outcome": outcome,
                         "recheck_controls": list(recheck.controls) if recheck else [],
                         "recheck_decisions": list(recheck.decisions) if recheck else [],
                         "corrections": names, "withheld": withheld, "body_withheld": body_withheld}
        turn.draft = text
        if outcome == "denied" and recheck is not None:
            recheck.steer = dict(verdict.steer)
            turn.post = recheck
            if recheck.errored:
                return self._withhold(turn, banner(RESPONSE_ERROR_BODY))
            return self._withhold(turn, banner(RESPONSE_BODY, recheck.deny_messages()))
        return corrected

    def _withhold(self, turn: CVTurn, banner: str) -> str:
        turn.block_stage, turn.banner = "response", banner
        return BANNER_PREFIX["response"] + banner

    async def _stop(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        turn = self.turns.pop(self._sid(payload), None)
        if turn is None:
            return None
        last = str(payload.get("last_assistant_message") or "")
        note = None
        if turn.post is None and last.strip() and not turn.block_stage:
            # The message gate did not see the answer (its hook timed out): judge
            # it now; it is already on screen.
            turn.answer = last
            turn.shown = await self._judge(turn, last)
            if turn.block_stage or turn.draft:
                note = {"systemMessage": "Claude Gateway: this answer was on screen before it was checked. "
                                         + turn.shown}
        if turn.route_action == "swapped" and not turn.block_stage:
            line = f"Answered by {model_label(self.settings.route_to)} ({turn.route_reason})."
            note = {"systemMessage": f"{note['systemMessage']}\n{line}" if note else line}
        if turn.block_stage:
            turn.outcome = "block"
        elif turn.post is not None and turn.post.steered:
            turn.outcome = "steer"
        else:
            turn.outcome = "allow"
        self._finish(turn)
        return note

    async def _stop_failure(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        turn = self.turns.pop(self._sid(payload), None)
        if turn is not None:
            details = payload.get("error_details")
            turn.outcome = "error"
            turn.error_type = str(payload.get("error") or "ClaudeCodeError")
            turn.error_message = f"{payload.get('error') or 'unknown'}" + (f": {details}" if details else "")
            self._finish(turn)
        return None

    # ------------------------------------------------------------- record
    def _finish(self, turn: CVTurn) -> None:
        turn.ended_at = turn.ended_at or time.time()
        history = self.history.setdefault(turn.session_id, [])
        history.append({"role": "user", "content": turn.question})
        history.append({"role": "assistant", "content": turn.banner if turn.outcome == "block" else turn.shown})
        del history[:-HISTORY_MESSAGES]
        try:
            task = asyncio.get_running_loop().create_task(self._record(turn))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _record(self, turn: CVTurn) -> None:
        try:
            if turn.transcript_path and not (turn.outcome == "block" and turn.block_stage == "prompt"):
                if self._settle > 0:
                    await asyncio.sleep(self._settle)
                model, usage = await asyncio.to_thread(self._usage, turn.transcript_path, turn.started_at)
                if usage:
                    turn.usage = usage
                if model:
                    turn.model = model
                    # A swapped turn does not change the session's own model.
                    self.models[turn.session_id] = turn.requested_model or model
            if turn.route_reason:
                self.route_counts["marked"] += 1
            if turn.route_action in self.route_counts:
                self.route_counts[turn.route_action] += 1
            if self.events is not None:
                await self.events.send(envelopes(turn, self.settings.hec_index, self.settings.agent_name))
            if self.traces is not None:
                self.traces.submit(log_data(turn, self.settings.agent_name))
            self.turns_recorded += 1
            self.last_turn = {"at": turn.ended_at, "outcome": turn.outcome, "block_stage": turn.block_stage,
                              "control_pre": turn.pre.decisions if turn.pre else None,
                              "control_post": turn.post.decisions if turn.post else None,
                              "tool_calls": len(turn.files.calls) if turn.files else 0,
                              "model": turn.model, "requested_model": turn.requested_model or None,
                              "route": turn.route_action or None, "route_reason": turn.route_reason or None}
            self.recent.append(self._summary(turn))
        except Exception:  # noqa: BLE001 - recording never breaks the gateway
            logger.warning("Client Value: could not record a turn", exc_info=True)

    def _summary(self, turn: CVTurn) -> Dict[str, Any]:
        """One row of the status page's turn list."""
        question = " ".join(turn.question.replace("`", " ").split())
        client = getattr(turn.scope, "requested_client", None) if turn.scope is not None else None
        if client and self.assistant is not None:
            client = self.assistant.display_name(client)
        usage = turn.usage or {}
        tokens_in = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                          "cache_creation_input_tokens"))

        def verdict(v: Optional[Verdict]) -> Optional[Dict[str, Any]]:
            if v is None:
                return None
            return {"decisions": list(v.decisions), "controls": list(v.controls), "errored": v.errored}

        return {"at": turn.ended_at, "question": question[:QUESTION_PREVIEW]
                + ("…" if len(question) > QUESTION_PREVIEW else ""),
                "client": client or "", "outcome": turn.outcome, "block_stage": turn.block_stage,
                "pre": verdict(turn.pre), "post": verdict(turn.post), "model": turn.model,
                "tool_calls": len(turn.files.calls) if turn.files else 0,
                "input_tokens": tokens_in, "output_tokens": int(usage.get("output_tokens") or 0)}

    def clients_status(self) -> Dict[str, Any]:
        """What Duo last said about the user's groups (read at each question, never by the page)."""
        last = self.groups.last(self.settings.username)
        if last is None:
            return {"read": False}
        names = [self.assistant.display_name(c) if self.assistant is not None else c for c in last.clients]
        return {"read": True, "clients": names, "groups": list(last.groups), "check": last.check,
                "duo_status": last.duo_status, "error": last.error, "at": last.at}

    # ------------------------------------------------------------- status
    def status(self) -> Dict[str, Any]:
        return {"enabled": self.settings.enabled, "problem": self.problem, "settings": self.settings.describe(),
                "duo_sign_in": self.signin.status(), "duo_admin_api": self.api.configured,
                "controls": self.controls.status(),
                "events": self.events.status() if self.events is not None else None,
                "traces": self.traces.status() if self.traces is not None else None,
                "open_turns": len(self.turns), "turns_recorded": self.turns_recorded, "last_turn": self.last_turn,
                "recent": list(reversed(self.recent)), "clients": self.clients_status(), "links": dict(self.links),
                "routing": {"mode": self.settings.routing, "route_from": list(self.settings.route_from),
                            "route_to": self.settings.route_to, "route_prefix": self.settings.route_prefix,
                            "next_question_marked": bool(self._route_test), "turns": dict(self.route_counts)}}


def page_links(s: cv_settings.ClientValueSettings) -> Dict[str, str]:
    """The status page's links: the settings', or the Client Value app on the collector's
    Splunk Cloud stack and Splunk Observability Cloud for the realm."""
    splunk = s.splunk_url
    if not splunk:
        try:
            url = str(json.loads(s.hec_path.read_text(encoding="utf-8")).get("hec_url") or "")
        except (OSError, ValueError, AttributeError):
            url = ""
        host = urlsplit(url).hostname or ""
        if host.startswith("http-inputs-") and host.endswith(".splunkcloud.com"):
            splunk = f"https://{host[len('http-inputs-'):]}/en-US/app/{SPLUNK_APP}/{SPLUNK_APP}_home"
    ao = s.ao_url or (f"https://app.{s.realm}.signalfx.com" if re.fullmatch(r"[a-z0-9]{2,8}", s.realm) else "")
    return {"splunk": splunk, "ao": ao}


def model_label(model: str) -> str:
    """claude-haiku-5-5 -> Haiku 5.5"""
    parts = model.removeprefix("claude-").split("-")
    return f"{parts[0].capitalize()} {'.'.join(parts[1:])}".strip() if parts and parts[0] else model
