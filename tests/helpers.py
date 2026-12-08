"""Shared pieces for the tests: a recording inspector, and a driver that plays
Claude Code's hook events against the gateway's Claude Code surface."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional

from claude_gateway.config import Config, InspectorConfig
from claude_gateway.events import ControlMatch, Decision, GatewayEvent, Verdict
from claude_gateway.inspectors.base import Inspector
from claude_gateway.journal import Journal
from claude_gateway.pipeline import Pipeline
from claude_gateway.sessions import SessionStore, Turn
from claude_gateway.surfaces.claude_code import ClaudeCodeSurface


class Scripted(Inspector):
    """Answers with whatever ``rule(event)`` returns: a Decision, a Verdict,
    an exception to raise, or a number of seconds to sleep before allowing."""

    def __init__(self, name: str = "scripted", rule: Optional[Callable[[GatewayEvent], Any]] = None) -> None:
        super().__init__(name, {}, {})
        self.rule = rule or (lambda event: Decision.ALLOW)
        self.seen: List[GatewayEvent] = []
        self.turns: List[Turn] = []

    async def inspect(self, event: GatewayEvent) -> Verdict:
        self.seen.append(event)
        answer = self.rule(event)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, (int, float)) and not isinstance(answer, bool):
            await asyncio.sleep(answer)
            return Verdict()
        if isinstance(answer, Verdict):
            return answer
        if answer in (Decision.DENY, Decision.STEER, Decision.OBSERVE):
            return Verdict(decision=answer, message=f"{self.name} says {answer.value}",
                           matches=[ControlMatch(name=f"{self.name}-rule", action=answer.value)])
        return Verdict()

    async def record_turn(self, turn: Turn) -> None:
        self.turns.append(turn)


def pipeline_of(*inspectors: Inspector, fail_mode: str = "closed", timeout: float = 5.0,
                stages: Optional[List[str]] = None) -> Pipeline:
    return Pipeline([(InspectorConfig(name=i.name, type="test", fail_mode=fail_mode, timeout_seconds=timeout,
                                      stages=list(stages or [])), i) for i in inspectors])


class Claude:
    """Plays the hook events of one Claude Code session."""

    def __init__(self, cfg: Config, pipeline: Pipeline, *, mode: str = "enforce", session_id: str = "s1",
                 journal_path: Any = None) -> None:
        self.cfg = cfg
        self.mode = mode
        self.session_id = session_id
        self.sessions = SessionStore()
        self.journal = Journal(path=journal_path)
        self.ended: List[Turn] = []
        self.surface = ClaudeCodeSurface(cfg, pipeline, self.sessions, self.journal,
                                         get_mode=lambda: self.mode, on_turn_end=self.ended.append)
        self._tool = 0
        self._message = 0

    def send(self, event: str, **payload: Any) -> Optional[Dict[str, Any]]:
        body = {"session_id": self.session_id, "hook_event_name": event, "cwd": "/work/acme-app",
                "permission_mode": "default", "transcript_path": ""}
        body.update(payload)
        return asyncio.run(self.surface.handle(event, body))

    def ask(self, prompt: str) -> Optional[Dict[str, Any]]:
        return self.send("UserPromptSubmit", prompt=prompt)

    def tool(self, name: str, **tool_input: Any) -> Optional[Dict[str, Any]]:
        self._tool += 1
        self.last_tool_id = f"toolu_{self._tool}"
        return self.send("PreToolUse", tool_name=name, tool_input=tool_input, tool_use_id=self.last_tool_id)

    def tool_done(self, name: str, response: Any, **tool_input: Any) -> Optional[Dict[str, Any]]:
        return self.send("PostToolUse", tool_name=name, tool_input=tool_input, tool_response=response,
                         tool_use_id=self.last_tool_id, duration_ms=12)

    def show(self, text: str) -> Optional[Dict[str, Any]]:
        """One whole answer in one call, as the desktop app and ``claude -p`` send it."""
        self._message += 1
        return self.send("MessageDisplay", message_id=f"msg_{self._message}", index=0, final=True, delta=text)

    def stream(self, *pieces: str) -> List[Optional[Dict[str, Any]]]:
        """An answer in pieces, as the terminal sends it."""
        self._message += 1
        return [self.send("MessageDisplay", message_id=f"msg_{self._message}", index=i,
                          final=i == len(pieces) - 1, delta=piece) for i, piece in enumerate(pieces)]

    def stop(self, last_message: str, **extra: Any) -> Optional[Dict[str, Any]]:
        return self.send("Stop", last_assistant_message=last_message, stop_hook_active=False, **extra)


def finished_turn(*, blocked: bool = False) -> dict:
    """One finished turn, exactly as a trace sink receives it: a question, a
    tool call that ran, one a Control refused, and an answer that was withheld.
    With ``blocked``, a question the gateway stopped instead."""
    from conftest import make_config

    cfg = make_config()
    c = Claude(cfg, Pipeline.build(cfg, {}))
    c.send("SessionStart", model="claude-fable-5-2")
    if blocked:
        c.ask("gateway test: block this prompt")
    else:
        c.ask("list the files")
        c.tool("Bash", command="ls")
        c.tool_done("Bash", {"stdout": "a.py", "stderr": "", "interrupted": False}, command="ls")
        c.tool("Bash", command="rm -rf ~")
        c.show("gateway test: withhold this answer")
        c.stop("gateway test: withhold this answer")
    record = c.ended[0].as_dict()
    record["agent_name"] = "claude-gateway"
    record["usage"] = {"input_tokens": 615, "output_tokens": 60, "cache_read_input_tokens": 500, "api_calls": 2}
    return json.loads(json.dumps(record))


def shown(answer: Optional[Dict[str, Any]]) -> Optional[str]:
    """The replacement text of a MessageDisplay answer, or None for "show the original"."""
    if answer is None:
        return None
    return answer["hookSpecificOutput"]["displayContent"]


# ------------------------------------------------- a real server, for the shim
def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class serving:
    """Run an ASGI app on a real port of this machine for the length of a
    ``with`` block."""

    def __init__(self, app: Any, port: int) -> None:
        import threading

        import uvicorn

        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                    access_log=False, loop="asyncio", http="h11"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "serving":
        import time

        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("the test server did not start")
            time.sleep(0.01)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.should_exit = True
        self.thread.join(10)
