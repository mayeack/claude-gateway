"""The Client Value stream's Controls, called the way the assistant calls them.

One ``llm`` step named ``complete_chat`` (the step the stream's five Controls
are scoped to), sent at ``pre`` with the question and at ``post`` with the
question and the answer. The step context carries the assistant's own keys
(``app``, ``session_id``, ``theme``, ``model``, ``user``, ``agent_stream``)
and then the turn's facts (``Scope.control_facts()`` with the real
``file_sensitivity_max`` and ``files_returned`` at ``post``).

The agent registers as ``claude-client-value-agent`` with that one step. The
server's answer is read as the assistant reads it (``_parse_response`` in its
``services/agent_control.py``), so the verdict recorded on the turn's event
has the assistant's shape: matched controls, their actions, the evaluators'
messages, and each Control's own message by name.

Failure policy, as the assistant's ``GALILEO_AGENT_CONTROL_FAIL_OPEN`` (default
true): an evaluation that cannot be made lets the question or the answer
through; ``controls_fail_open = false`` in ``[client_value]`` withholds it
instead, with the assistant's own banner.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

import httpx

from ..inspectors.agent_observability.client import (AgentControlError, ControlsClient,
                                                     safe_error_detail)

THEME = "clientvalue"
#: The ``app`` the step context names (the assistant sends its service name).
APP = "claude-code"
_RESERVED = frozenset({"app", "session_id", "theme", "model", "user", "agent_stream"})
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_MAX_VALUE = 512


def facts_for_step(facts: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """``control_context_facts`` of the assistant: identifier names that are
    not the app's own keys, scalars as text, nothing longer than 512."""
    out: Dict[str, str] = {}
    for key, value in (facts or {}).items():
        if not isinstance(key, str) or not _KEY_RE.match(key) or key in _RESERVED or value is None:
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (int, float)):
            text = str(value)
        elif isinstance(value, str):
            text = value
        else:
            continue
        if len(text) <= _MAX_VALUE:
            out[key] = text
    return out


@dataclass
class Verdict:
    """One evaluation, in the assistant's ``ControlVerdict`` shape."""

    stage: str = "post"
    is_safe: bool = True
    confidence: float = 0.0
    reason: Optional[str] = None
    controls: List[str] = field(default_factory=list)
    decisions: List[str] = field(default_factory=list)
    messages: List[str] = field(default_factory=list)
    evaluator_errors: List[str] = field(default_factory=list)
    errored: bool = False
    error_message: Optional[str] = None
    target: Optional[str] = None
    duration_ms: Optional[float] = None
    steering: List[str] = field(default_factory=list)
    guidance_by_control: Dict[str, str] = field(default_factory=dict)
    steer: Optional[Dict[str, Any]] = None
    started_at: float = 0.0

    @property
    def denied(self) -> bool:
        return not self.errored and any(d == "deny" for d in self.decisions)

    @property
    def steered(self) -> bool:
        return not self.errored and any(d == "steer" for d in self.decisions)

    def steering_controls(self) -> List[str]:
        if len(self.controls) != len(self.decisions):
            return []
        return [n for n, d in zip(self.controls, self.decisions) if d == "steer"]

    def denying_controls(self) -> List[str]:
        if len(self.controls) != len(self.decisions):
            return []
        return [n for n, d in zip(self.controls, self.decisions) if d == "deny"]

    def deny_messages(self) -> List[str]:
        """The assistant's ``denial_messages``: each denying Control's own
        message, whitespace collapsed, cut at 600, without repeats."""
        if self.errored:
            return []
        out: List[str] = []
        for name in self.denying_controls():
            text = " ".join(str(self.guidance_by_control.get(name) or "").split())
            if len(text) > 600:
                text = text[:600].rstrip() + "\u2026"
            if text and text not in out:
                out.append(text)
        return out

    def record(self, agent_name: str) -> Dict[str, Any]:
        return {"stage": self.stage, "backend": "splunk_ao", "target": self.target, "is_safe": self.is_safe,
                "confidence": self.confidence, "reason": self.reason, "agent_name": agent_name,
                "controls": list(self.controls), "decisions": list(self.decisions),
                "messages": list(self.messages), "evaluator_errors": list(self.evaluator_errors),
                "errored": self.errored, "error_message": self.error_message, "transport": "server",
                "duration_ms": self.duration_ms, "steering": list(self.steering),
                "steer": dict(self.steer) if self.steer else None}


def parse_response(data: Any) -> Verdict:
    """The server's answer, read as the assistant reads it."""
    if not isinstance(data, dict) or "is_safe" not in data:
        return Verdict(errored=True, error_message="Malformed response: missing is_safe")
    v = Verdict()
    for match in data.get("matches") or []:
        if not isinstance(match, dict):
            continue
        name, action = match.get("control_name"), match.get("action")
        if name:
            v.controls.append(str(name))
        if action:
            v.decisions.append(str(action).lower())
        result = match.get("result")
        if isinstance(result, dict) and result.get("message"):
            v.messages.append(str(result["message"]))
        ctx = match.get("steering_context")
        guidance = str(ctx.get("message") or "").strip() if isinstance(ctx, dict) else ""
        if guidance and str(action or "").lower() == "steer":
            v.steering.append(guidance)
        if guidance and name:
            v.guidance_by_control[str(name)] = guidance
    errors = [e for e in (data.get("errors") or []) if isinstance(e, dict)]
    v.evaluator_errors = [str(e.get("control_name") or "unknown") for e in errors]
    v.is_safe = bool(data.get("is_safe", True))
    v.confidence = float(data.get("confidence") or 0.0)
    v.reason = data.get("reason")
    if not v.is_safe and "deny" not in v.decisions and errors:
        denied = [str(e.get("control_name") or "unknown") for e in errors
                  if str(e.get("action") or "").lower() == "deny"] or v.evaluator_errors
        return Verdict(is_safe=False, confidence=v.confidence, reason=v.reason,
                       evaluator_errors=v.evaluator_errors, errored=True,
                       error_message="deny control evaluator errored: " + ", ".join(denied))
    return v


class ClientValueControls(ControlsClient):
    """The gateway's Controls client, registered as the Client Value agent
    with the one ``complete_chat`` step, and read the assistant's way."""

    def __init__(self, *, step_name: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.step_name = step_name
        self._tools = set()

    def _step_list(self) -> List[Dict[str, str]]:
        return [{"type": "llm", "name": self.step_name,
                 "description": "A consultant's question (pre) and Claude's answer (post)"}]

    async def ensure_registered(self, target: Mapping[str, str], tool_name: str = "") -> None:  # noqa: ARG002
        await super().ensure_registered(target, "")

    async def check(self, stage: str, question: str, answer: str = "", *, facts: Mapping[str, Any],
                    session_id: str, user: str, model: str = "") -> Verdict:
        """One evaluation. Never raises: a verdict that could not be had is
        ``errored`` with the reason."""
        stage = "pre" if stage == "pre" else "post"
        started_wall, started = time.time(), time.perf_counter()
        verdict = await self._check(stage, question, answer, facts, session_id, user, model)
        verdict.stage = stage
        verdict.started_at = started_wall
        verdict.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        if verdict.target is None:
            verdict.target = self.stream
        self.evaluations += 1
        if verdict.errored:
            self.last_error = verdict.error_message or "error"
        else:
            self.last_ok_at, self.last_error = time.time(), ""
        return verdict

    async def _check(self, stage: str, question: str, answer: str, facts: Mapping[str, Any],
                     session_id: str, user: str, model: str) -> Verdict:
        if not self.configured:
            return Verdict(errored=True, error_message="not configured: SPLUNK_AO_O11Y_API_TOKEN and realm")
        try:
            target = await self.target()
        except AgentControlError as exc:
            return Verdict(errored=True, error_message=f"target: {exc}")
        await self.ensure_registered(target)
        context: Dict[str, Any] = {"app": APP, "session_id": session_id, "theme": THEME}
        if model:
            context["model"] = model
        if user:
            context["user"] = user
        context["agent_stream"] = target.get("stream")
        context.update(facts_for_step(facts))
        step: Dict[str, Any] = {"type": "llm", "name": self.step_name, "input": question, "context": context}
        if stage == "post":
            step["output"] = answer
        payload = {"agent_name": self.agent_name, "stage": stage, "step": step,
                   "target_type": target["target_type"], "target_id": target["target_id"]}
        headers = {**self._headers(), "Content-Type": "application/json"}
        runtime = await self._runtime_token(target)
        if runtime:
            headers["X-Agent-Control-Runtime-Token"] = runtime
        try:
            response = await self._http.post(f"{self.control_url}/api/v1/evaluation", json=payload,
                                             headers=headers)
        except httpx.HTTPError as exc:
            return Verdict(errored=True, error_message=f"{type(exc).__name__}: {exc}"[:200],
                           target=target.get("stream"))
        if response.status_code >= 400:
            if response.status_code in (401, 403):
                self._forget_tokens()
            if response.status_code == 404:
                self._registered = None
            return Verdict(errored=True, target=target.get("stream"),
                           error_message=f"HTTP {response.status_code}: {safe_error_detail(response)}")
        try:
            verdict = parse_response(response.json())
        except ValueError:
            verdict = Verdict(errored=True, error_message="Malformed response: not JSON")
        verdict.target = target.get("stream")
        return verdict
