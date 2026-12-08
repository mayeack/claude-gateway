"""The Splunk Agent Observability check.

Two jobs, each switchable in config.toml:

``controls``  decide about one event, now.
    local      the starter Controls, evaluated on this machine
    splunk_ao  the Controls bound to the Agent stream, evaluated by the server
    off        no decision

``traces``    record the finished turn, so the stream's evaluators can score it.
    file       turns.jsonl on this machine
    splunk_ao  the Agent stream
    off        no record
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ... import __version__, paths
from ...events import ControlMatch, Decision, GatewayEvent, Stage, Verdict
from ..base import Inspector
from . import engine
from .client import ControlsClient
from .definitions import LLM_STEP, POLICY_CONTROLS, SENTINEL, STARTER_CONTROLS
from .traces import FileSink, NullSink, SplunkAOSink

_CONTEXT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_MAX_CONTEXT_VALUE = 512

CONTROL_MODES = ("local", "splunk_ao", "off")
TRACE_MODES = ("file", "splunk_ao", "off")


def context_facts(context: Mapping[str, Any]) -> Dict[str, str]:
    """Facts as the Controls server accepts them: identifier names, short text."""
    facts: Dict[str, str] = {}
    for key, value in context.items():
        if not isinstance(key, str) or not _CONTEXT_KEY.match(key) or value is None:
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            text = str(value)
        else:
            continue
        facts[key] = text[:_MAX_CONTEXT_VALUE]
    return facts


def step_for(event: GatewayEvent) -> Tuple[str, Dict[str, Any]]:
    """``(stage, step)`` for one gateway event, in the Controls server's terms."""
    facts = context_facts(event.context)
    if event.stage is Stage.PROMPT:
        return "pre", engine.step("llm", LLM_STEP, input=event.text, context=facts)
    if event.stage is Stage.RESPONSE:
        return "post", engine.step("llm", LLM_STEP, input=event.prompt, output=event.text,
                                   context=facts, with_output=True)
    if event.stage is Stage.TOOL_CALL:
        return "pre", engine.step("tool", event.tool_name, input=event.tool_input, context=facts)
    return "post", engine.step("tool", event.tool_name, input=event.tool_input,
                               output=event.tool_output, context=facts, with_output=True)


def verdict_from(matches: List[ControlMatch], *, is_safe: bool = True, reason: str = "",
                 evaluator_errors: Optional[List[str]] = None) -> Verdict:
    """Fold matched Controls into one verdict: a deny wins, then a steer."""
    verdict = Verdict(matches=list(matches))
    actions = [m.action for m in matches]
    if "deny" in actions:
        verdict.decision = Decision.DENY
        # The denying Control's own message, as its author wrote it; the
        # evaluator's reason only when the Control has none.
        verdict.message = (next((m.message for m in matches if m.action == "deny" and m.message), "")
                           or reason or "An Agent Observability Control refused this.")
    elif not is_safe:
        verdict.decision = Decision.DENY
        verdict.message = reason or "An Agent Observability Control refused this."
    elif evaluator_errors:
        # Nothing denied, but a Control could not be evaluated: let fail_mode decide.
        verdict.error = "could not evaluate: " + ", ".join(evaluator_errors)
    elif "steer" in actions:
        verdict.decision = Decision.STEER
        verdict.message = (next((m.message for m in matches if m.action == "steer" and m.message), "")
                           or "Adjust this to the policy and try again.")
    elif matches:
        verdict.decision = Decision.OBSERVE
    if evaluator_errors:
        verdict.detail["evaluator_errors"] = list(evaluator_errors)
    return verdict


def _choice(settings: Mapping[str, Any], key: str, allowed: Tuple[str, ...], default: str) -> str:
    value = str(settings.get(key, default)).strip().lower()
    if value not in allowed:
        raise ValueError(f"{key} must be one of {', '.join(allowed)} (got {settings.get(key)!r})")
    return value


class AgentObservabilityInspector(Inspector):
    def __init__(self, name: str, settings: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        super().__init__(name, settings, secrets)
        self.controls_mode = _choice(settings, "controls", CONTROL_MODES, "local")
        self.traces_mode = _choice(settings, "traces", TRACE_MODES, "file")
        self.realm = str(settings.get("realm") or "").strip()
        self.project = str(settings.get("project") or "Claude Gateway").strip()
        self.stream = str(settings.get("stream") or "Claude Code").strip()
        self.agent_name = str(settings.get("agent_name") or "claude-gateway").strip()
        self.definitions = (STARTER_CONTROLS if settings.get("test_controls", True) else POLICY_CONTROLS)
        self._client: Optional[ControlsClient] = None
        self._sink: Any = NullSink()
        self._local_evaluations = 0
        self._sentinel_seen_at = 0.0

    # ----------------------------------------------------------- lifecycle
    def _api_token(self) -> str:
        return self.secrets.get("SPLUNK_AO_CONTROL_TOKEN") or self.secrets.get("SPLUNK_AO_O11Y_API_TOKEN") or ""

    def build_client(self, transport: Any = None) -> ControlsClient:
        return ControlsClient(
            realm=self.realm, token=self._api_token(), project=self.project, stream=self.stream,
            agent_name=self.agent_name, version=__version__,
            control_url=str(self.settings.get("control_url") or ""),
            ao_api_url=str(self.settings.get("ao_api_url") or ""),
            target_type=str(self.settings.get("target_type") or "log_stream"),
            timeout=float(self.settings.get("request_timeout_seconds") or 8.0),
            runtime_token=bool(self.settings.get("runtime_token", True)),
            steps_file=paths.home() / "ao-steps.json",
            transport=transport,
        )

    async def startup(self) -> None:
        if self.controls_mode == "splunk_ao":
            self._client = self.build_client()
        if self.traces_mode == "file":
            self._sink = FileSink()
        elif self.traces_mode == "splunk_ao":
            self._sink = SplunkAOSink(
                realm=self.realm, project=self.project, stream=self.stream, agent_name=self.agent_name,
                ingest_token=self.secrets.get("SPLUNK_AO_O11Y_TOKEN", ""),
                api_token=self.secrets.get("SPLUNK_AO_O11Y_API_TOKEN", ""), version=__version__)

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.close()
        self._sink.shutdown()

    # ------------------------------------------------------------- deciding
    async def inspect(self, event: GatewayEvent) -> Verdict:
        if self.controls_mode == "off":
            return Verdict(detail={"transport": "off"})
        stage, step = step_for(event)
        if self.controls_mode == "local":
            self._local_evaluations += 1
            matches, errors = engine.evaluate(self.definitions, step, stage)
            verdict = verdict_from(matches, evaluator_errors=errors)
            verdict.detail.update({"transport": "local", "target": "starter Controls"})
            return verdict
        if self._client is None:
            return Verdict(error="the Controls client is not started", detail={"transport": "splunk_ao"})
        evaluation = await self._client.evaluate(step, stage)
        if evaluation.error:
            return Verdict(error=evaluation.error, matches=list(evaluation.matches),
                           detail={"transport": "splunk_ao", "target": evaluation.target})
        if any(m.name == SENTINEL for m in evaluation.matches):
            self._sentinel_seen_at = time.time()
        verdict = verdict_from(evaluation.matches, is_safe=evaluation.is_safe, reason=evaluation.reason,
                               evaluator_errors=evaluation.evaluator_errors)
        verdict.detail.update({"transport": "splunk_ao", "target": evaluation.target})
        return verdict

    # ------------------------------------------------------------ recording
    async def record_turn(self, turn: Any) -> None:
        if self.traces_mode == "off":
            return
        record = turn.as_dict()
        record["agent_name"] = self.agent_name
        self._sink.submit(record)

    # --------------------------------------------------------------- status
    def health(self) -> Dict[str, Any]:
        if self.controls_mode == "splunk_ao" and self._client is not None:
            controls = self._client.status()
            controls["starter_controls_seen_at"] = self._sentinel_seen_at or None
            controls_ok = controls["configured"] and not controls["last_error"]
        elif self.controls_mode == "local":
            controls = {"transport": "local", "controls": len(self.definitions),
                        "evaluations": self._local_evaluations}
            controls_ok = True
        else:
            controls, controls_ok = {"transport": self.controls_mode}, True
        traces = self._sink.status()
        traces_ok = not traces.get("last_error") and traces.get("configured", True)
        return {"ok": bool(controls_ok and traces_ok), "controls": controls, "traces": traces}
