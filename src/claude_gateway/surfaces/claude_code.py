"""Claude Code, seen through its hooks.

Claude Code calls a hook at fixed points of a turn. Each call lands here as an
event name and a JSON payload; this module turns it into a ``GatewayEvent``,
asks the pipeline, and answers in the JSON that hook understands.

    hook                what it is                   a failed check does this
    UserPromptSubmit    your question                blocks it; the model never sees it
    PreToolUse          a tool about to run          refuses the call and tells Claude why
    PostToolUse         a tool's result              replaces the result (off by default)
    MessageDisplay      answer text about to show    shows a "withheld" notice instead
    Stop                Claude finished              closes the turn; a steer sends Claude
                                                     back to rewrite its answer

Two limits come from Claude Code itself and are worth knowing:

- A hook cannot rewrite a question, only block it or add context.
- MessageDisplay changes what is drawn on screen. The original answer stays in
  the session transcript on disk and in the model's own context.

Returning ``None`` means "no opinion": Claude Code carries on as if the hook
were not there. The gateway never returns "allow" for a tool call, because
that would skip Claude Code's own permission prompt.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from ..config import Config
from ..events import Decision, GatewayEvent, Outcome, Stage, new_id
from ..journal import Journal
from ..pipeline import Pipeline
from ..redact import cap, cap_value, redact_text, redact_value
from ..sessions import Session, SessionStore, ToolCall, Turn

logger = logging.getLogger("claude_gateway.claude_code")

SURFACE = "claude_code"
#: How many times one turn may be sent back for a rewrite before the answer is withheld.
MAX_STEER_ATTEMPTS = 2

Handler = Callable[[Dict[str, Any]], Awaitable[Optional[Dict[str, Any]]]]


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _why(outcome: Outcome) -> str:
    """The sentence a person reads: the rule's own message, then which rule."""
    message = (outcome.message or "").strip()
    names = [m.name for v in outcome.verdicts for m in v.matches if m.action in ("deny", "steer")]
    suffix = f" (Control: {', '.join(dict.fromkeys(names))})" if names else ""
    return f"{message}{suffix}".strip()


class ClaudeCodeSurface:
    name = SURFACE

    def __init__(self, cfg: Config, pipeline: Pipeline, sessions: SessionStore, journal: Journal, *,
                 get_mode: Callable[[], str], on_turn_end: Callable[[Turn], None]) -> None:
        self.cfg = cfg
        self.pipeline = pipeline
        self.sessions = sessions
        self.journal = journal
        self.get_mode = get_mode
        self.on_turn_end = on_turn_end
        self._home = str(Path.home())
        self._tools = None if cfg.check_tools == "*" else re.compile(cfg.check_tools)
        self._handlers: Dict[str, Handler] = {
            "SessionStart": self._session_start,
            "UserPromptSubmit": self._user_prompt_submit,
            "PreToolUse": self._pre_tool_use,
            "PostToolUse": self._post_tool_use,
            "PostToolUseFailure": self._post_tool_use_failure,
            "MessageDisplay": self._message_display,
            "Stop": self._stop,
            "StopFailure": self._stop_failure,
            "SessionEnd": self._session_end,
        }

    @property
    def events(self) -> Tuple[str, ...]:
        return tuple(self._handlers)

    async def handle(self, event_name: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Answer one hook call. Raises on an internal error: the caller turns
        that into an HTTP error, and the hook then applies the "gateway is not
        answering" policy instead of a made-up decision."""
        handler = self._handlers.get(event_name)
        if handler is None:
            return None
        return await handler(payload)

    # ----------------------------------------------------------- utilities
    def _clean_text(self, text: str, limit: int) -> Tuple[str, int]:
        if self.cfg.hide_home and self._home and self._home != "/":
            text = text.replace(self._home, "~")
        count = 0
        if self.cfg.redact:
            text, count = redact_text(text)
        return cap(text, limit), count

    def _clean_value(self, value: Any, limit: int) -> Tuple[Any, int]:
        if self.cfg.hide_home and self._home and self._home != "/":
            value = _replace_in(value, self._home, "~")
        count = 0
        if self.cfg.redact:
            value, count = redact_value(value)
        return cap_value(value, limit), count

    def _tool_checked(self, name: str) -> bool:
        return self._tools is None or self._tools.fullmatch(name) is not None

    def _context(self, payload: Dict[str, Any], session: Session) -> Dict[str, str]:
        facts = dict(self.cfg.context)
        facts["surface"] = SURFACE
        cwd = str(payload.get("cwd") or "")
        if cwd:
            facts["project"] = Path(cwd).name     # the folder's name; the full path stays here
        mode = payload.get("permission_mode")
        if isinstance(mode, str) and mode:
            facts["permission_mode"] = mode
        if session.model:
            facts["model"] = session.model
        return facts

    def _ids(self, payload: Dict[str, Any]) -> Tuple[str, Session]:
        session_id = str(payload.get("session_id") or "unknown")
        return session_id, self.sessions.session(session_id, SURFACE)

    def _turn(self, payload: Dict[str, Any], *, create: bool = True) -> Optional[Turn]:
        session_id, session = self._ids(payload)
        return self.sessions.current(
            session_id, SURFACE, context=self._context(payload, session), mode=self.get_mode(),
            transcript_path=str(payload.get("transcript_path") or ""), create=create)

    async def _decide(self, turn: Turn, event: GatewayEvent) -> Outcome:
        outcome = await self.pipeline.run(event, self.get_mode())
        turn.outcomes.append(outcome)
        turn.touch()
        self.journal.record(outcome)
        return outcome

    def _event_context(self, turn: Turn, payload: Dict[str, Any]) -> Dict[str, str]:
        facts = dict(turn.context)
        agent_type = payload.get("agent_type")
        if isinstance(agent_type, str) and agent_type:
            facts["agent_type"] = agent_type       # set when the call comes from a subagent
        return facts

    @staticmethod
    def _monitor_note(outcome: Outcome, what: str) -> Optional[Dict[str, Any]]:
        """In monitor mode nothing is stopped; say what would have been."""
        if outcome.enforced or outcome.decision not in (Decision.DENY, Decision.STEER):
            return None
        verb = "stopped" if outcome.decision is Decision.DENY else "sent back"
        return {"systemMessage": f"Claude Gateway (monitor mode): this {what} would have been {verb}. {_why(outcome)}".strip()}

    # -------------------------------------------------------------- session
    async def _session_start(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        _, session = self._ids(payload)
        model = payload.get("model")
        if isinstance(model, str) and model:
            session.model = model
        return None

    async def _session_end(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id = str(payload.get("session_id") or "unknown")
        turn = self.sessions.drop(session_id)
        if turn is not None:
            turn.status = "interrupted"
            turn.ended_at = turn.last_activity
            self.on_turn_end(turn)
        return None

    # ------------------------------------------------------------- question
    async def _user_prompt_submit(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id, session = self._ids(payload)
        prompt, redactions = self._clean_text(str(payload.get("prompt") or ""), self.cfg.max_text_chars)
        turn, unfinished = self.sessions.begin(
            session_id, SURFACE, prompt, context=self._context(payload, session), mode=self.get_mode(),
            transcript_path=str(payload.get("transcript_path") or ""))
        if unfinished is not None:
            # No "done" arrived for the previous turn: the person interrupted it.
            unfinished.status = "interrupted"
            unfinished.ended_at = unfinished.last_activity
            self.on_turn_end(unfinished)
        if not self.cfg.check_prompts:
            return None
        event = GatewayEvent(stage=Stage.PROMPT, surface=SURFACE, session_id=session_id, turn_id=turn.turn_id,
                             text=prompt, prompt=prompt, context=dict(turn.context), redactions=redactions)
        outcome = await self._decide(turn, event)
        if outcome.blocks:
            notice = f"Claude Gateway blocked this question. {_why(outcome)}".strip()
            turn.shown = notice
            closed = self.sessions.close(session_id, "blocked")
            if closed is not None:
                self.on_turn_end(closed)
            return {"decision": "block", "reason": notice}
        if outcome.steers:
            return {"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": f"A policy check on this request returned guidance: {_why(outcome)}"}}
        return self._monitor_note(outcome, "question")

    # ---------------------------------------------------------------- tools
    async def _pre_tool_use(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id, _ = self._ids(payload)
        turn = self._turn(payload)
        assert turn is not None
        name = str(payload.get("tool_name") or "tool")
        tool_use_id = str(payload.get("tool_use_id") or new_id())
        tool_input, redactions = self._clean_value(payload.get("tool_input") or {}, self.cfg.max_tool_chars)
        if not isinstance(tool_input, dict):
            tool_input = {"value": tool_input}
        server = payload.get("mcp_server")
        call = ToolCall(tool_use_id=tool_use_id, name=name, input=tool_input,
                        agent_id=str(payload.get("agent_id") or ""),
                        agent_type=str(payload.get("agent_type") or ""),
                        mcp_server=str(server.get("name") or "") if isinstance(server, dict) else "")
        turn.tools.append(call)
        if not self.cfg.check_tool_calls or not self._tool_checked(name):
            return None
        event = GatewayEvent(stage=Stage.TOOL_CALL, surface=SURFACE, session_id=session_id, turn_id=turn.turn_id,
                             prompt=turn.prompt, tool_name=name, tool_use_id=tool_use_id, tool_input=tool_input,
                             context=self._event_context(turn, payload), redactions=redactions)
        outcome = await self._decide(turn, event)
        if outcome.blocks or outcome.steers:
            call.status = "denied"
            lead = ("Claude Gateway did not run this tool call." if outcome.blocks
                    else "Claude Gateway held this tool call.")
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{lead} {_why(outcome)}".strip()}}
        return self._monitor_note(outcome, "tool call")

    def _finish_call(self, turn: Turn, payload: Dict[str, Any], *, failed: bool) -> Tuple[ToolCall, Any, int]:
        name = str(payload.get("tool_name") or "tool")
        tool_use_id = str(payload.get("tool_use_id") or "")
        call = turn.tool(tool_use_id) if tool_use_id else None
        if call is None:
            tool_input, _ = self._clean_value(payload.get("tool_input") or {}, self.cfg.max_tool_chars)
            call = ToolCall(tool_use_id=tool_use_id or new_id(), name=name, input=tool_input,
                            agent_id=str(payload.get("agent_id") or ""),
                            agent_type=str(payload.get("agent_type") or ""))
            turn.tools.append(call)
        raw = payload.get("error") if failed else payload.get("tool_response")
        output, redactions = self._clean_value(raw, self.cfg.max_tool_chars)
        call.output = cap(_as_text(output), self.cfg.max_tool_chars)
        duration = payload.get("duration_ms")
        if isinstance(duration, (int, float)):
            call.duration_ms = float(duration)
        call.status = "error" if failed else "ok"
        turn.touch()
        return call, output, redactions

    async def _post_tool_use_failure(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        turn = self._turn(payload)
        assert turn is not None
        self._finish_call(turn, payload, failed=True)
        return None

    async def _post_tool_use(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id, _ = self._ids(payload)
        turn = self._turn(payload)
        assert turn is not None
        call, output, redactions = self._finish_call(turn, payload, failed=False)
        if not self.cfg.check_tool_results or not self._tool_checked(call.name):
            return None
        event = GatewayEvent(stage=Stage.TOOL_RESULT, surface=SURFACE, session_id=session_id, turn_id=turn.turn_id,
                             prompt=turn.prompt, tool_name=call.name, tool_use_id=call.tool_use_id,
                             tool_input=call.input if isinstance(call.input, dict) else {},
                             tool_output=output, context=self._event_context(turn, payload),
                             redactions=redactions)
        outcome = await self._decide(turn, event)
        if outcome.blocks:
            notice = f"[Claude Gateway withheld this tool result. {_why(outcome)}]"
            call.output = notice
            return _replace_tool_output(call.name, notice)
        if outcome.steers:
            return {"hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": f"A policy check on this tool result returned guidance: {_why(outcome)}"}}
        return self._monitor_note(outcome, "tool result")

    # --------------------------------------------------------------- answer
    @staticmethod
    def _display(text: str) -> Dict[str, Any]:
        return {"hookSpecificOutput": {"hookEventName": "MessageDisplay", "displayContent": text}}

    async def _message_display(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The answer gate. In the terminal an answer arrives in pieces as it
        streams; nothing is drawn until the whole answer has passed, so a
        failing answer never appears in part. In the desktop app and in
        ``claude -p`` the whole answer arrives in one call."""
        session_id, _ = self._ids(payload)
        message_id = str(payload.get("message_id") or "message")
        final = bool(payload.get("final"))
        buffer = self.sessions.add_piece(session_id, message_id, str(payload.get("delta") or ""))
        enforcing = self.cfg.check_answers and self.get_mode() == "enforce"
        if not final:
            if not enforcing:
                return None
            buffer.held = True
            return self._display("")
        self.sessions.take_answer(session_id, message_id)
        raw = buffer.text
        if not raw.strip():
            return self._display(raw) if buffer.held else None
        turn = self._turn(payload)
        assert turn is not None
        text, redactions = self._clean_text(raw, self.cfg.max_text_chars)
        turn.messages.append(text)
        if not self.cfg.check_answers:
            return None
        event = GatewayEvent(stage=Stage.RESPONSE, surface=SURFACE, session_id=session_id, turn_id=turn.turn_id,
                             text=text, prompt=turn.prompt, context=self._event_context(turn, payload),
                             redactions=redactions)
        outcome = await self._decide(turn, event)
        turn.checked_answer, turn.checked_outcome = _norm(raw), outcome
        if outcome.blocks or (outcome.steers and turn.steer_attempts >= MAX_STEER_ATTEMPTS):
            extra = "" if outcome.blocks else " It still did not pass after being rewritten."
            turn.shown = f"[Claude Gateway withheld this answer.{extra} {_why(outcome)}]"
            return self._display(turn.shown)
        if outcome.steers:
            turn.shown = f"[Claude Gateway held this answer and asked Claude to rewrite it. {_why(outcome)}]"
            return self._display(turn.shown)
        turn.shown = ""
        # Earlier pieces were kept off the screen, so show the whole answer now.
        return self._display(raw) if buffer.held else None

    def _already_judged(self, turn: Turn, raw: str) -> bool:
        if turn.checked_outcome is None or not turn.checked_answer:
            return False
        last = _norm(raw)
        return last == turn.checked_answer or last in turn.checked_answer or turn.checked_answer in last

    async def _stop(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id, _ = self._ids(payload)
        raw = str(payload.get("last_assistant_message") or "")
        turn = self._turn(payload, create=bool(raw.strip()))
        if turn is None:
            return None
        answer, redactions = self._clean_text(raw, self.cfg.max_text_chars)
        turn.answer = answer
        outcome: Optional[Outcome] = None
        shown_before_check = False
        if self.cfg.check_answers and raw.strip():
            if self._already_judged(turn, raw):
                outcome = turn.checked_outcome
            else:
                # The answer gate did not see this text (an older Claude Code,
                # or its hook timed out). Judge it now; it is already on screen.
                shown_before_check = True
                event = GatewayEvent(stage=Stage.RESPONSE, surface=SURFACE, session_id=session_id,
                                     turn_id=turn.turn_id, text=answer, prompt=turn.prompt,
                                     context=self._event_context(turn, payload), redactions=redactions)
                outcome = await self._decide(turn, event)
                turn.context["answer_gate"] = "after_display"
        if outcome is not None and outcome.steers and turn.steer_attempts < MAX_STEER_ATTEMPTS:
            turn.steer_attempts += 1
            seen = "It was shown to the user." if shown_before_check else "It was not shown to the user."
            return {"decision": "block",
                    "reason": ("Claude Gateway: a policy check returned guidance on your last answer. "
                               f"{seen} Guidance: {_why(outcome)} Write the answer again in full, following it.")}
        status, note = "completed", None
        if outcome is not None and (outcome.blocks or outcome.steers):
            if shown_before_check:
                status = "flagged"
                note = {"systemMessage": ("Claude Gateway: this answer did not pass a check, and it was already "
                                          f"on screen when it was checked. {_why(outcome)}").strip()}
            else:
                status = "withheld"
        elif outcome is not None:
            note = self._monitor_note(outcome, "answer")
        closed = self.sessions.close(session_id, status)
        if closed is not None:
            self.on_turn_end(closed)
        return note

    async def _stop_failure(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        session_id = str(payload.get("session_id") or "unknown")
        closed = self.sessions.close(session_id, "error")
        if closed is not None:
            details = payload.get("error_details")
            closed.error = f"{payload.get('error') or 'unknown'}" + (f": {details}" if details else "")
            self.on_turn_end(closed)
        return None


def _replace_in(value: Any, old: str, new: str, _depth: int = 0) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if _depth > 8:
        return value
    if isinstance(value, dict):
        return {k: _replace_in(v, old, new, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace_in(v, old, new, _depth + 1) for v in value]
    return value


def _replace_tool_output(tool_name: str, notice: str) -> Dict[str, Any]:
    """Swap a tool's result for a notice. The replacement has to have the
    tool's own output shape, and only two shapes are documented: Bash and MCP
    tools. For any other tool the turn is stopped instead, because a result
    that cannot be replaced must not reach the model."""
    if tool_name == "Bash":
        replacement: Any = {"stdout": notice, "stderr": "", "interrupted": False, "isImage": False}
    elif tool_name.startswith("mcp__"):
        replacement = notice
    else:
        return {"continue": False, "stopReason": notice}
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": replacement}}
