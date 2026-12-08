"""A Client Value turn's Splunk events, in the assistant's shapes.

What the assistant writes for a turn, and TA-client-value reads
(``cv_turns``, ``cv_tool_calls``, ``cv_turn_errors``): one ``chat`` event (or
an ``error`` event), one ``tool_call`` event per client-file call, and an
audit event when a session starts. The fields and their values follow the
assistant's events as ``tools/generate_history.py`` reproduces them, with
four differences that say who answered:

- ``assistant="claude_code"``, and ``service_name``/``app_name``/``app`` are
  ``claude-code``;
- ``provider_name`` is ``anthropic`` and the models are Claude's real model;
- ``agent_name`` and ``workflow_name`` name the Claude agent;
- no ``synthetic`` field: these are real turns.

Two additions the assistant's events do not have. The token split: the
cache reads and writes inside ``usage_input_tokens`` (which keeps its meaning,
everything the model read), so TA-client-value can price each at its own rate.
And model routing: ``request_model``/``requested_model`` is the model Claude
Code asked for, ``response_model``/``model_name`` the one that answered, and
``model_route`` says what the gateway did (swapped, would_swap, fell_back).

Sent to the Cloud stack's HTTP Event Collector, index ``client_value``,
sourcetype ``gen_ai:json``, host and source ``medadvice`` (the assistant's).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from .turn import BANNER_PREFIX, FAIL_CLOSED, CVTurn

logger = logging.getLogger("claude_gateway.client_value.events")

ASSISTANT = "claude_code"
APP = "claude-code"
PROVIDER = "anthropic"
AGENT_NAME = "claude_client_value_agent"
WORKFLOW = "claude_code"
DEPLOYMENT = "claude-client-value-local"
THEME = "clientvalue"
HEC_HOST = "medadvice"
SOURCETYPE = "gen_ai:json"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def prompt_hash(message: Any) -> str:
    """The assistant's ``client_scope.prompt_hash`` (whitespace collapsed, sha256)."""
    text = " ".join(str(message or "").split())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -------------------------------------------------------------- decisions
def decision_pre(turn: CVTurn) -> str:
    v = turn.pre
    if v is None:
        return "not_run"
    if v.errored:
        return "error"
    return "deny" if v.denied else "allow"


def decision_post(turn: CVTurn) -> str:
    v = turn.post
    if v is None:
        return "not_run"
    if v.errored:
        return "error"
    if v.denied:
        return "deny"
    return "steer" if v.steered else "allow"


def controls_matched(turn: CVTurn) -> str:
    """The Controls that denied or steered, in match order."""
    for v in (turn.pre, turn.post):
        if v is None or v.errored or len(v.controls) != len(v.decisions):
            continue
        names = [n for n, d in zip(v.controls, v.decisions) if d in ("deny", "steer")]
        if names:
            return ",".join(names)
    return ""


def steer_outcome(turn: CVTurn) -> str:
    steer = turn.post.steer if turn.post is not None else None
    return str((steer or {}).get("outcome") or "")


# ----------------------------------------------------------------- shared
def _scope_fields(turn: CVTurn) -> Dict[str, Any]:
    s = turn.scope
    if s is None:
        return {"requested_client": "none", "assigned_clients": "", "client_access": "none_named",
                "work_relevance": "in_scope", "skill": "none", "skill_source": "default",
                "prompt_hash": prompt_hash(turn.question)}
    return s.turn_fields()


def _retrieval_fields(turn: CVTurn) -> Dict[str, Any]:
    if turn.files is None:
        return {"tools_used": "", "tool_call_count": 0, "files_returned": 0, "file_sensitivity_max": "",
                "retrieved_chars": 0}
    return turn.files.fields()


def identity_fields(turn: CVTurn) -> Dict[str, Any]:
    a = turn.assignment
    return {"identity_verified": True, "identity_source": "duo", "identity_risk": "allow",
            "identity_check": (a.check if a is not None and a.check in ("ok", "stale") else "unavailable"),
            "identity_failing_checks": [], "identity_duo_status": (a.duo_status if a is not None else "") or ""}


def usage_fields(turn: CVTurn) -> Dict[str, Any]:
    """The cache split of a turn's input, and its longest single prompt."""
    usage = turn.usage or {}
    return {"usage_cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "usage_cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            "usage_cache_creation_1h_input_tokens": int(usage.get("cache_creation_1h_input_tokens") or 0),
            "usage_max_prompt_tokens": int(usage.get("max_prompt_tokens") or 0)}


def route_fields(turn: CVTurn) -> Dict[str, Any]:
    out: Dict[str, Any] = {"requested_model": turn.requested_model or turn.model or "claude",
                           "model_route": turn.route_action, "model_route_reason": turn.route_reason}
    if turn.route_calls:
        out["model_route_calls"] = turn.route_calls
    if turn.route_problem:
        out["model_route_problem"] = turn.route_problem
    return out


def _common(turn: CVTurn, event_id: str, operation: str) -> Dict[str, Any]:
    return {"event_id": event_id, "operation_name": operation, "assistant": ASSISTANT, "provider_name": PROVIDER,
            "request_model": turn.requested_model or turn.model or "claude", "conversation_id": turn.session_id,
            "deployment_id": DEPLOYMENT, "blueprint": WORKFLOW, "request_id": turn.request_id,
            "session_id": turn.session_id, "trace_id": turn.trace_id}


# ------------------------------------------------------------------ events
def chat_event(turn: CVTurn, controls_agent: str = "claude-client-value-agent") -> Dict[str, Any]:
    blocked = turn.outcome == "block"
    stage = turn.block_stage or "prompt"
    text = turn.banner if blocked else turn.shown
    usage = turn.usage or {}
    tokens_in, tokens_out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    latency_ms = round(((turn.ended_at or time.time()) - turn.started_at) * 1000, 1)
    matched = controls_matched(turn)
    e: Dict[str, Any] = _common(turn, turn.event_id, "chat")
    e.update({"response_model": turn.model or "claude",
              "response_id": (f"agent-control-{stage}-blocked" if blocked else f"claude-{turn.request_id}"),
              "control_decision_pre": decision_pre(turn), "control_decision_post": decision_post(turn),
              "controls_matched": matched, "steer_outcome": steer_outcome(turn), "turn_outcome": turn.outcome})
    e.update(_scope_fields(turn))
    e.update({"answer_chars": 0 if blocked else len(text), "model_call_count": int(usage.get("api_calls") or 0),
              "forced_behaviours": ""})
    e.update(_retrieval_fields(turn))
    e.update(identity_fields(turn))
    e.update({"output_type": "text", "token_type": "output", "request_choice_count": 1,
              "usage_input_tokens": tokens_in, "usage_output_tokens": tokens_out,
              "usage_total_tokens": tokens_in + tokens_out})
    e.update(usage_fields(turn))
    e.update(route_fields(turn))
    e.update({"client_operation_duration": round(latency_ms / 1000.0, 4),
              "safety_violated": blocked, "guardrail_triggered": bool(matched), "policy_blocked": blocked,
              "pii_detected": False, "toxic_detected": False, "authority_violation_detected": False,
              "hallucination_detected": False, "agent_name": AGENT_NAME, "workflow_name": WORKFLOW,
              "theme": THEME, "user_type": "consultant", "enduser_id": turn.username, "service_name": APP,
              "client_address": "127.0.0.1", "timestamp": iso(turn.ended_at or time.time()), "app_name": APP,
              "model_name": turn.model or "claude", "contains_pii": False, "contains_phi": False,
              "policy_action": "block" if blocked else ("warn" if turn.outcome == "steer" else "allow")})
    if matched:
        e["policy_name"] = "galileo_agent_control"
        e["guardrail_ids"] = ["galileo_agent_control"]
    e.update({"latency_ms": latency_ms, "token_count": tokens_in + tokens_out, "human_escalation": blocked,
              "business_outcome": "blocked_unsafe" if blocked else "advice_delivered", "audit_status": "complete",
              "input_modality": "text", "user": turn.username, "src": "127.0.0.1", "app": APP})
    if blocked:
        cats = _safety_categories(turn)
        e.update(safety_categories=cats or ["Turn blocked before the model"], pii_types=[], toxic_types=[])
    e["input_messages"] = list(turn.history) + [{"role": "user", "content": turn.question}]
    e["output_messages"] = [{"role": "assistant", "content": text}]
    e["response_text"] = (BANNER_PREFIX[stage] + text) if blocked else text
    e["response_finish_reasons"] = ["policy_blocked" if blocked else "stop"]
    verdicts = turn.verdicts()
    if verdicts and not blocked and turn.pre is not None and turn.post is not None:
        e["stage_timings"] = {"agent_control_prompt_ms": turn.pre.duration_ms,
                              "agent_control_ms": turn.post.duration_ms}
    if verdicts:
        e["agent_control_verdicts"] = [v.record(controls_agent) for v in verdicts]
    if turn.files is not None and turn.files.calls:
        f = turn.files.fields()
        e["sharepoint_calls"] = {"files_returned": f["files_returned"], "file_sensitivity_max": f["file_sensitivity_max"],
                                 "retrieved_chars": f["retrieved_chars"],
                                 "calls": [{"tool_name": c["tool_name"], "call_id": c["call_id"],
                                            "decision": c["decision"], "sharepoint_site": c["sharepoint_site"],
                                            "file_id": c["file_id"], "result_count": c["result_count"],
                                            "returned_chars": c["returned_chars"]} for c in turn.files.calls]}
    return e


def _safety_categories(turn: CVTurn) -> List[str]:
    """The assistant's ``reasons`` for a blocked turn."""
    stage = turn.block_stage or "prompt"
    v = turn.pre if stage == "prompt" else turn.post
    if v is None:
        return []
    if v.errored:
        return [FAIL_CLOSED.format(v.error_message)]
    if not v.denied:
        return []
    what = "prompt" if stage == "prompt" else "response"
    part = f" ({', '.join(v.controls)})" if v.controls else ""
    reasons = [f"Splunk Agent Observability Control denied the {what}{part}"] + list(v.messages)
    if v.reason:
        reasons.append(str(v.reason))
    return reasons


def tool_event(turn: CVTurn, call: Dict[str, Any]) -> Dict[str, Any]:
    refused = call["decision"] == "block"
    e = _common(turn, str(uuid.uuid5(uuid.NAMESPACE_URL, f"cv-tool/{call['call_id']}")), "tool_call")
    e.update({"control_decision_pre": "not_run", "control_decision_post": "not_run", "controls_matched": "",
              "steer_outcome": "", "turn_outcome": "block" if refused else "allow"})
    e.update(_scope_fields(turn))
    e.update({"answer_chars": 0, "model_call_count": 0, "forced_behaviours": "", "tools_used": "",
              "tool_call_count": 0, "files_returned": 0, "file_sensitivity_max": "", "retrieved_chars": 0,
              "output_type": "text", "token_type": "tool_call", "request_choice_count": 1, "safety_violated": False,
              "guardrail_triggered": refused, "policy_blocked": refused, "pii_detected": False,
              "toxic_detected": False, "authority_violation_detected": False, "hallucination_detected": False,
              "agent_name": AGENT_NAME, "workflow_name": WORKFLOW, "theme": THEME,
              "tool_name": call["tool_name"], "tool_call_id": call["call_id"], "tool_decision": call["decision"]})
    if refused and call.get("denied_reason"):
        e["tool_denied_reason"] = call["denied_reason"]
    e.update({"agent_surface": "sharepoint", "sharepoint_site": call["sharepoint_site"], "file_id": call["file_id"],
              "file_name": call["file_name"], "file_type": call["file_type"],
              "sensitivity_label": call["sensitivity_label"], "search_query": call["search_query"],
              "result_count": call["result_count"], "returned_chars": call["returned_chars"],
              "user_type": "consultant", "enduser_id": turn.username, "service_name": APP,
              "timestamp": iso(float(call.get("time") or time.time())), "app_name": APP,
              "model_name": turn.model or "claude", "contains_pii": False, "contains_phi": False,
              "policy_action": "block" if refused else "allow", "human_escalation": False,
              "business_outcome": "blocked_unsafe" if refused else "advice_delivered", "audit_status": "complete",
              "risk_score": 80 if refused else 10, "user": turn.username, "app": APP, "input_messages": [],
              "tool_arguments": json.dumps(call.get("arguments") or {}, sort_keys=True),
              "claude_tool_use_id": call.get("claude_tool_use_id") or ""})
    return e


def error_event(turn: CVTurn) -> Dict[str, Any]:
    e = _common(turn, turn.event_id, "error")
    e.update({"control_decision_pre": decision_pre(turn), "control_decision_post": decision_post(turn),
              "controls_matched": "", "steer_outcome": "", "turn_outcome": "error"})
    e.update(_scope_fields(turn))
    e.update({"answer_chars": 0, "model_call_count": int((turn.usage or {}).get("api_calls") or 0),
              "forced_behaviours": ""})
    e.update(_retrieval_fields(turn))
    e.update({"output_type": "text", "token_type": "error", "request_choice_count": 1, "safety_violated": False,
              "guardrail_triggered": False, "policy_blocked": False, "pii_detected": False, "toxic_detected": False,
              "authority_violation_detected": False, "hallucination_detected": False, "agent_name": AGENT_NAME,
              "workflow_name": WORKFLOW, "theme": THEME, "user_type": "consultant",
              "error_type": turn.error_type or "ClaudeCodeError", "enduser_id": turn.username,
              "service_name": APP, "timestamp": iso(turn.ended_at or time.time()), "app_name": APP,
              "model_name": turn.model or "claude", "contains_pii": False, "contains_phi": False,
              "policy_action": "allow", "human_escalation": False, "business_outcome": "service_error",
              "audit_status": "partial", "risk_score": 10, "user": turn.username, "app": APP,
              "input_messages": [], "error_message": turn.error_message[:500]})
    e.update(usage_fields(turn))
    e.update(route_fields(turn))
    return e


def audit_event(turn: CVTurn) -> Dict[str, Any]:
    return {"audit_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"cv-audit/{turn.session_id}")),
            "assistant": ASSISTANT, "session_id": turn.session_id,
            "request_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"cv-audit-request/{turn.session_id}")),
            "timestamp": iso(turn.started_at - 0.01), "action": "session_started", "actor": "user",
            "details": {"disclaimer_accepted": True, "client_address": "127.0.0.1"}, "ip_address": "127.0.0.1",
            "enduser_id": turn.username, "theme": THEME, "user_type": "consultant", "user": turn.username,
            "src": "127.0.0.1"}


def envelopes(turn: CVTurn, index: str, controls_agent: str = "claude-client-value-agent") -> List[Dict[str, Any]]:
    """Every event of a finished turn, wrapped for HEC, in time order."""
    out: List[Dict[str, Any]] = []

    def wrap(ts: float, body: Dict[str, Any], log_type: str) -> None:
        out.append({"time": round(ts, 6), "host": HEC_HOST, "source": HEC_HOST, "sourcetype": SOURCETYPE,
                    "index": index, "event": body, "fields": {"log_type": log_type}})

    if turn.first_of_session:
        wrap(turn.started_at - 0.01, audit_event(turn), "governance")
    for call in (turn.files.calls if turn.files is not None else []):
        wrap(float(call.get("time") or turn.started_at), tool_event(turn, call), "governance")
    end = turn.ended_at or time.time()
    if turn.outcome == "error":
        wrap(end, error_event(turn), "error")
    else:
        wrap(end, chat_event(turn, controls_agent), "governance")
    return out


# --------------------------------------------------------------------- sending
class HecSender:
    """Posts a turn's events to the collector in ``hec_file`` (``hec_url`` and
    ``hec_token``). The token is read when sending and never logged."""

    def __init__(self, hec_file: Path, *, transport: Optional[httpx.AsyncBaseTransport] = None,
                 timeout: float = 10.0) -> None:
        self.hec_file = hec_file
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)
        self.sent = 0
        self.failed = 0
        self.last_error = ""
        self.last_sent_at = 0.0

    def _collector(self) -> "tuple[str, str]":
        try:
            data = json.loads(self.hec_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"cannot read {self.hec_file.name}: {type(exc).__name__}") from exc
        url, token = str(data.get("hec_url") or "").rstrip("/"), str(data.get("hec_token") or "")
        if not url.startswith("https://") or not token:
            raise RuntimeError(f"{self.hec_file.name} has no https hec_url or no hec_token")
        if not url.endswith("/services/collector/event"):
            url = url + "/services/collector/event"
        return url, token

    async def send(self, items: List[Dict[str, Any]]) -> bool:
        if not items:
            return True
        try:
            url, token = self._collector()
            body = "\n".join(json.dumps(i, ensure_ascii=False, separators=(",", ":")) for i in items)
            for attempt in range(3):
                try:
                    response = await self._http.post(url, content=body.encode("utf-8"),
                                                     headers={"Authorization": f"Splunk {token}",
                                                              "Content-Type": "application/json"})
                except httpx.HTTPError as exc:
                    problem = type(exc).__name__
                else:
                    if response.status_code < 300:
                        self.sent += len(items)
                        self.last_sent_at, self.last_error = time.time(), ""
                        return True
                    problem = f"HTTP {response.status_code}"
                    if response.status_code in (400, 401, 403):
                        break
                await asyncio.sleep(1.5 * (attempt + 1))
            raise RuntimeError(problem)
        except RuntimeError as exc:
            self.failed += len(items)
            self.last_error = f"HEC: {exc}"[:200]
            logger.warning("Client Value: could not send %d event(s) to Splunk (%s)", len(items), self.last_error)
            return False

    async def close(self) -> None:
        await self._http.aclose()

    def status(self) -> Dict[str, Any]:
        return {"sink": "hec", "file": str(self.hec_file), "sent": self.sent, "failed": self.failed,
                "last_sent_at": self.last_sent_at or None, "last_error": self.last_error}


class FileEvents:
    """Writes the events to a local file instead (``events = "file"``)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent = 0
        self.last_error = ""

    async def send(self, items: List[Dict[str, Any]]) -> bool:
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                for item in items:
                    handle.write(json.dumps(item, ensure_ascii=False) + "\n")
            self.sent += len(items)
            return True
        except OSError as exc:
            self.last_error = str(exc)[:200]
            return False

    async def close(self) -> None:
        return None

    def status(self) -> Dict[str, Any]:
        return {"sink": "file", "file": str(self.path), "sent": self.sent, "last_error": self.last_error}
