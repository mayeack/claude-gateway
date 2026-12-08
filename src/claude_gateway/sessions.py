"""Put the separate things Claude reports back together into turns.

A surface reports a question, then tool calls one by one, then pieces of the
answer, then "done". A turn is all of that between one question and its
answer. Inspectors that keep a record (Agent Observability logs a trace) get
the whole turn once, when it ends.

Everything here runs on the server's event loop, so there are no locks.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .events import Decision, Outcome, Stage, new_id

_MAX_SESSIONS = 200
_MAX_BUFFERS = 400
_BUFFER_TTL_S = 900.0


@dataclass
class ToolCall:
    tool_use_id: str
    name: str
    input: Any = None
    output: str = ""
    #: pending | ok | error | denied
    status: str = "pending"
    started_at: float = field(default_factory=time.time)
    duration_ms: Optional[float] = None
    agent_id: str = ""
    agent_type: str = ""
    mcp_server: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"tool_use_id": self.tool_use_id, "name": self.name, "input": self.input,
                "output": self.output, "status": self.status, "started_at": self.started_at,
                "duration_ms": self.duration_ms, "agent_id": self.agent_id,
                "agent_type": self.agent_type, "mcp_server": self.mcp_server}


@dataclass
class Turn:
    session_id: str
    surface: str
    turn_id: str = field(default_factory=new_id)
    prompt: str = ""
    #: What the model wrote last.
    answer: str = ""
    #: What the person was shown, when that differs from ``answer`` (a withheld notice).
    shown: str = ""
    #: open | completed | blocked | withheld | interrupted | error
    status: str = "open"
    started_at: float = field(default_factory=time.time)
    ended_at: Optional[float] = None
    #: Every piece of answer text the model produced along the way.
    messages: List[str] = field(default_factory=list)
    tools: List[ToolCall] = field(default_factory=list)
    outcomes: List[Outcome] = field(default_factory=list)
    context: Dict[str, str] = field(default_factory=dict)
    model: str = ""
    usage: Dict[str, int] = field(default_factory=dict)
    #: True when the gateway never saw this turn's question (it was switched on
    #: or restarted mid-turn).
    implicit: bool = False
    error: str = ""
    transcript_path: str = ""
    mode: str = "enforce"
    #: The answer text the response check last judged, and what it decided.
    checked_answer: str = ""
    checked_outcome: Optional[Outcome] = None
    #: How many times the gateway sent the model back to rewrite its answer.
    steer_attempts: int = 0
    last_activity: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.last_activity = time.time()

    def tool(self, tool_use_id: str) -> Optional[ToolCall]:
        for call in reversed(self.tools):
            if call.tool_use_id == tool_use_id:
                return call
        return None

    def stage_decision(self, stage: Stage) -> str:
        """The strongest decision of one stage in this turn, or ``not_run``."""
        seen = [o.decision for o in self.outcomes if o.event.stage is stage]
        if not seen:
            return "not_run"
        for decision in (Decision.DENY, Decision.STEER, Decision.ERROR, Decision.OBSERVE):
            if decision in seen:
                return decision.value
        return Decision.ALLOW.value

    @property
    def matched(self) -> List[str]:
        names: List[str] = []
        for outcome in self.outcomes:
            for name in outcome.matched:
                if name not in names:
                    names.append(name)
        return names

    @property
    def duration_ms(self) -> float:
        end = self.ended_at or time.time()
        return max(0.0, round((end - self.started_at) * 1000, 1))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "turn_id": self.turn_id, "session_id": self.session_id, "surface": self.surface,
            "status": self.status, "mode": self.mode, "implicit": self.implicit,
            "started_at": self.started_at, "ended_at": self.ended_at, "duration_ms": self.duration_ms,
            "prompt": self.prompt, "answer": self.answer, "shown": self.shown,
            "messages": list(self.messages), "model": self.model, "usage": dict(self.usage),
            "context": dict(self.context), "error": self.error,
            "decision_prompt": self.stage_decision(Stage.PROMPT),
            "decision_tools": self.stage_decision(Stage.TOOL_CALL),
            "decision_answer": self.stage_decision(Stage.RESPONSE),
            "matched": self.matched, "steer_attempts": self.steer_attempts,
            "tools": [t.as_dict() for t in self.tools],
            # The text a response check judged rides along, so its control
            # span can show what was judged even when that answer was replaced.
            "outcomes": [dict(o.as_dict(), text=o.event.text) if o.event.stage is Stage.RESPONSE
                         else o.as_dict() for o in self.outcomes],
        }


@dataclass
class AnswerBuffer:
    """One streaming answer, piece by piece."""

    first_seen: float = field(default_factory=time.time)
    pieces: List[str] = field(default_factory=list)
    #: True once any piece was kept off the screen, so the whole answer has to
    #: be shown (or replaced) when the last piece arrives.
    held: bool = False

    @property
    def text(self) -> str:
        return "".join(self.pieces)


@dataclass
class Session:
    session_id: str
    surface: str
    model: str = ""
    started_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    current: Optional[Turn] = None
    #: The question of the most recent turn, for work that continues after its turn closed.
    last_prompt: str = ""
    turns: int = 0


class SessionStore:
    def __init__(self) -> None:
        self._sessions: "OrderedDict[str, Session]" = OrderedDict()
        self._buffers: "OrderedDict[Tuple[str, str], AnswerBuffer]" = OrderedDict()

    # ------------------------------------------------------------ sessions
    def session(self, session_id: str, surface: str) -> Session:
        found = self._sessions.get(session_id)
        if found is None:
            found = Session(session_id=session_id, surface=surface)
            self._sessions[session_id] = found
            while len(self._sessions) > _MAX_SESSIONS:
                self._sessions.popitem(last=False)
        else:
            self._sessions.move_to_end(session_id)
        found.last_seen = time.time()
        return found

    def drop(self, session_id: str) -> Optional[Turn]:
        """Forget a session. Returns its open turn, if any, for the caller to close."""
        found = self._sessions.pop(session_id, None)
        for key in [k for k in self._buffers if k[0] == session_id]:
            self._buffers.pop(key, None)
        if found and found.current:
            turn, found.current = found.current, None
            return turn
        return None

    def __len__(self) -> int:
        return len(self._sessions)

    # --------------------------------------------------------------- turns
    def begin(self, session_id: str, surface: str, prompt: str, *, context: Dict[str, str],
              mode: str, transcript_path: str = "") -> Tuple[Turn, Optional[Turn]]:
        """Open a turn for a new question. Returns ``(new turn, the turn that
        was still open)``; the caller closes the second as interrupted."""
        session = self.session(session_id, surface)
        unfinished, session.current = session.current, None
        turn = Turn(session_id=session_id, surface=surface, prompt=prompt, context=dict(context),
                    model=session.model, mode=mode, transcript_path=transcript_path)
        session.current = turn
        session.last_prompt = prompt
        session.turns += 1
        return turn, unfinished

    def current(self, session_id: str, surface: str, *, context: Optional[Dict[str, str]] = None,
                mode: str = "enforce", transcript_path: str = "", create: bool = True) -> Optional[Turn]:
        """The open turn. When there is none and ``create`` is set, open one
        marked ``implicit``: the gateway is seeing the middle of a turn."""
        session = self.session(session_id, surface)
        if session.current is None and create:
            session.current = Turn(session_id=session_id, surface=surface, prompt=session.last_prompt,
                                   context=dict(context or {}), model=session.model, mode=mode,
                                   implicit=True, transcript_path=transcript_path)
            session.turns += 1
        if session.current is not None:
            session.current.touch()
        return session.current

    def close(self, session_id: str, status: str) -> Optional[Turn]:
        session = self._sessions.get(session_id)
        if session is None or session.current is None:
            return None
        turn, session.current = session.current, None
        turn.status = status
        turn.ended_at = time.time()
        return turn

    def idle(self, older_than_s: float) -> List[Turn]:
        """Close and return turns with no activity for ``older_than_s``: the
        person interrupted, or the session went away without saying so."""
        now = time.time()
        closed: List[Turn] = []
        for session in self._sessions.values():
            turn = session.current
            if turn is not None and now - turn.last_activity > older_than_s:
                session.current = None
                turn.status = "interrupted"
                turn.ended_at = turn.last_activity
                closed.append(turn)
        return closed

    def open_turns(self) -> List[Turn]:
        turns = []
        for session in self._sessions.values():
            if session.current is not None:
                turns.append(session.current)
                session.current = None
        return turns

    # ----------------------------------------------- answer text in pieces
    def add_piece(self, session_id: str, message_id: str, piece: str) -> AnswerBuffer:
        """Remember one piece of a streaming answer; returns the answer so far."""
        now = time.time()
        key = (session_id, message_id)
        buffer = self._buffers.get(key)
        if buffer is None:
            buffer = AnswerBuffer(first_seen=now)
            self._buffers[key] = buffer
            for stale in [k for k, b in self._buffers.items() if now - b.first_seen > _BUFFER_TTL_S]:
                self._buffers.pop(stale, None)
            while len(self._buffers) > _MAX_BUFFERS:
                self._buffers.popitem(last=False)
        buffer.pieces.append(piece)
        return buffer

    def take_answer(self, session_id: str, message_id: str) -> Optional[AnswerBuffer]:
        return self._buffers.pop((session_id, message_id), None)
