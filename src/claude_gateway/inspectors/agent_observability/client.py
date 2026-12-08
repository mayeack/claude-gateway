"""Talk to the Splunk Agent Observability Controls server.

The wire contract is the one the PseudoCo Assistant app runs against the
tenant every day:

    Evaluate   POST {controls}/api/v1/evaluation
               {"agent_name", "stage": "pre"|"post",
                "step": {"type": "llm"|"tool", "name", "input", "output"?, "context"},
                "target_type": "log_stream", "target_id": <Agent stream id>}
            -> {"is_safe", "reason",
                "matches": [{"control_name", "action", "result": {...},
                             "steering_context": {"message"}}],
                "errors":  [{"control_name", "action"}]}
    Register   POST {controls}/api/v1/agents/initAgent   (once per step list)
    Find the stream id
               GET {api}/projects?project_name=<name>&type=gen_ai
               GET {api}/projects/{id}/log_streams/paginated?limit=100&starting_token=N

    {controls} = https://app.<realm>.observability.splunkcloud.com/ao/agent-control
    {api}      = https://app.<realm>.observability.splunkcloud.com/ao/api

Every call carries the Observability Cloud API token in ``X-SF-Token``. The
token needs the ``agent_observability_admin`` capability; without it the
server answers 403. The token is never logged and never put in an error.

``evaluate`` does not raise for network or server problems: it returns an
``Evaluation`` whose ``error`` says what went wrong, and the gateway's
``fail_mode`` decides what that means for the traffic.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

import httpx

from ...events import ControlMatch
from .definitions import KNOWN_TOOLS, LLM_STEP

logger = logging.getLogger("claude_gateway.agent_observability")

_SF_TOKEN_HEADER = "X-SF-Token"
_RUNTIME_TOKEN_HEADER = "X-Agent-Control-Runtime-Token"
_TARGET_TTL_S = 600.0
_TARGET_ERROR_TTL_S = 30.0
_REGISTER_RETRY_S = 120.0
_RUNTIME_RETRY_S = 300.0
_RUNTIME_ASSUMED_TTL_S = 1800.0
_STREAM_PAGE_SIZE = 100
_STREAM_MAX_PAGES = 50
_MAX_STEPS = 400


class AgentControlError(Exception):
    pass


@dataclass
class Evaluation:
    is_safe: bool = True
    reason: str = ""
    matches: List[ControlMatch] = field(default_factory=list)
    #: Controls whose own evaluator failed on the server.
    evaluator_errors: List[str] = field(default_factory=list)
    #: Set when no real verdict could be obtained.
    error: str = ""
    target: str = ""


def controls_url(realm: str, override: str = "") -> str:
    override = (override or "").strip().rstrip("/")
    if override:
        return override if "://" in override else f"https://{override}"
    realm = (realm or "").strip()
    return f"https://app.{realm}.observability.splunkcloud.com/ao/agent-control" if realm else ""


def api_url(realm: str, control_base: str, override: str = "") -> str:
    override = (override or "").strip().rstrip("/")
    if override:
        return override if "://" in override else f"https://{override}"
    marker = "/ao/agent-control"
    if control_base.endswith(marker):
        return control_base[: -len(marker)] + "/ao/api"
    realm = (realm or "").strip()
    return f"https://app.{realm}.observability.splunkcloud.com/ao/api" if realm else ""


def safe_error_detail(response: httpx.Response) -> str:
    """A short reason from an error response. The server returns RFC 9457
    problem documents; lead with the machine code when there is one."""
    try:
        body = response.json()
        if isinstance(body, dict):
            code = body.get("error_code")
            for key in ("detail", "title", "message"):
                if body.get(key):
                    text = str(body[key])[:200]
                    return f"{code}: {text}" if code else text
            if code:
                return str(code)
    except ValueError:
        pass
    return (response.text or "")[:200]


def parse_evaluation(data: Any) -> Evaluation:
    """Turn the server's answer into an ``Evaluation``.

    One case needs care: a deny Control whose evaluator failed is listed under
    ``errors``, not ``matches``, and the server still answers ``is_safe:
    false``. Reading only ``matches`` would take that for a clean pass, so it
    is reported as an error and the ``fail_mode`` decides."""
    if not isinstance(data, dict) or "is_safe" not in data:
        return Evaluation(error="malformed answer: no is_safe")
    found: List[ControlMatch] = []
    for match in data.get("matches") or []:
        if not isinstance(match, dict):
            continue
        result = match.get("result") if isinstance(match.get("result"), dict) else {}
        steering = match.get("steering_context") if isinstance(match.get("steering_context"), dict) else {}
        confidence = result.get("confidence")
        try:
            confidence = float(confidence) if confidence is not None else None
        except (TypeError, ValueError):
            confidence = None
        found.append(ControlMatch(
            name=str(match.get("control_name") or "unnamed"),
            action=str(match.get("action") or "observe").lower(),
            message=str(steering.get("message") or "").strip(),
            confidence=confidence,
        ))
    errors = [e for e in (data.get("errors") or []) if isinstance(e, dict)]
    evaluator_errors = [str(e.get("control_name") or "unknown") for e in errors]
    is_safe = bool(data.get("is_safe", True))
    reason = str(data.get("reason") or "")
    if not is_safe and not any(m.action == "deny" for m in found) and errors:
        denied = [str(e.get("control_name") or "unknown") for e in errors
                  if str(e.get("action") or "").lower() == "deny"] or evaluator_errors
        return Evaluation(is_safe=False, reason=reason, matches=found, evaluator_errors=evaluator_errors,
                          error="a deny Control could not be evaluated: " + ", ".join(denied))
    return Evaluation(is_safe=is_safe, reason=reason, matches=found, evaluator_errors=evaluator_errors)


def _jwt_expiry(token: str) -> Optional[float]:
    import base64
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp"))
    except Exception:  # noqa: BLE001 - not a JWT, or no exp
        return None


class ControlsClient:
    def __init__(self, *, realm: str, token: str, project: str, stream: str, agent_name: str,
                 version: str = "0", control_url: str = "", ao_api_url: str = "",
                 target_type: str = "log_stream", timeout: float = 8.0, runtime_token: bool = True,
                 steps_file: Optional[Path] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.realm = realm
        self._token = token
        self.project = project
        self.stream = stream
        self.agent_name = agent_name
        self.version = version
        self.control_url = controls_url(realm, control_url)
        self.ao_api_url = api_url(realm, self.control_url, ao_api_url)
        self.target_type = target_type or "log_stream"
        self._use_runtime_token = runtime_token
        self._steps_file = steps_file
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
                                       transport=transport)
        self._lock = asyncio.Lock()
        self._project_id = ""
        self._target: Optional[Dict[str, str]] = None
        self._target_until = 0.0
        self._target_error = ""
        self._target_error_until = 0.0
        self._tools: Set[str] = set(KNOWN_TOOLS) | self._load_steps()
        self._registered: Optional[frozenset] = None
        self._register_retry_at = 0.0
        self._register_warned = False
        self._runtime: Optional[str] = None
        self._runtime_until = 0.0
        self._runtime_retry_at = 0.0
        self.evaluations = 0
        self.last_ok_at = 0.0
        self.last_error = ""

    # --------------------------------------------------------------- basics
    @property
    def configured(self) -> bool:
        return bool(self._token and self.control_url and self.ao_api_url)

    def _headers(self) -> Dict[str, str]:
        return {_SF_TOKEN_HEADER: self._token, "accept": "application/json"}

    async def close(self) -> None:
        await self._http.aclose()

    def _load_steps(self) -> Set[str]:
        if not self._steps_file:
            return set()
        try:
            data = json.loads(self._steps_file.read_text(encoding="utf-8"))
            return {str(n) for n in data if isinstance(n, str)} if isinstance(data, list) else set()
        except (OSError, ValueError):
            return set()

    def _save_steps(self) -> None:
        if not self._steps_file:
            return
        try:
            self._steps_file.write_text(json.dumps(sorted(self._tools)), encoding="utf-8")
        except OSError:
            pass

    async def _get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        response = await self._http.get(url, params=params, headers=self._headers())
        if response.status_code >= 400:
            raise AgentControlError(f"HTTP {response.status_code}: {safe_error_detail(response)}")
        return response.json()

    # --------------------------------------------------------------- target
    async def _resolve_project_id(self) -> str:
        if self._project_id:
            return self._project_id
        body = await self._get(f"{self.ao_api_url}/projects",
                               {"project_name": self.project, "type": "gen_ai"})
        entries = body if isinstance(body, list) else (body or {}).get("projects") or []
        # The name filter is the server's; a project is only taken when its
        # name is exactly the one asked for, so a similarly named project in a
        # shared organisation is never used by mistake.
        for entry in entries:
            if isinstance(entry, dict) and entry.get("id") and entry.get("name") == self.project:
                self._project_id = str(entry["id"])
                return self._project_id
        raise AgentControlError(
            f"project {self.project!r} was not found in Agent Observability "
            "(it appears after the first turn is logged, or create it in the UI)")

    async def _resolve_stream_id(self) -> str:
        project_id = await self._resolve_project_id()
        token: Any = 0
        for _ in range(_STREAM_MAX_PAGES):
            page = await self._get(f"{self.ao_api_url}/projects/{project_id}/log_streams/paginated",
                                   {"limit": _STREAM_PAGE_SIZE, "starting_token": token}) or {}
            for entry in page.get("log_streams") or []:
                if isinstance(entry, dict) and entry.get("id") and entry.get("name") == self.stream:
                    return str(entry["id"])
            next_token = page.get("next_starting_token")
            if next_token is None or not page.get("paginated", False) or next_token == token:
                break
            token = next_token
        raise AgentControlError(
            f"Agent stream {self.stream!r} was not found in project {self.project!r} "
            "(it appears after the first turn is logged, or create it in the UI)")

    async def target(self) -> Dict[str, str]:
        """What every evaluation is bound to: the Agent stream. Cached, and a
        failure is cached briefly so an outage is not hammered."""
        now = time.monotonic()
        if self._target and now < self._target_until:
            return self._target
        if self._target_error and now < self._target_error_until:
            raise AgentControlError(self._target_error)
        async with self._lock:
            now = time.monotonic()
            if self._target and now < self._target_until:
                return self._target
            try:
                stream_id = await self._resolve_stream_id()
            except (httpx.HTTPError, ValueError, AgentControlError) as exc:
                self._target_error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, AgentControlError) else str(exc)
                self._target_error_until = now + _TARGET_ERROR_TTL_S
                raise AgentControlError(self._target_error) from exc
            self._target = {"target_type": self.target_type, "target_id": stream_id, "stream": self.stream}
            self._target_until = now + _TARGET_TTL_S
            self._target_error = ""
            return self._target

    # --------------------------------------------------------- registration
    def _step_list(self) -> List[Dict[str, str]]:
        steps = [{"type": "llm", "name": LLM_STEP,
                  "description": "A question to Claude (pre) and Claude's answer (post)"}]
        steps += [{"type": "tool", "name": name, "description": f"Claude Code tool {name}"}
                  for name in sorted(self._tools)[:_MAX_STEPS]]
        return steps

    async def ensure_registered(self, target: Mapping[str, str], tool_name: str = "") -> None:
        """Register the agent and its steps with the server, the way the
        official SDK's ``init()`` does. Registration replaces the step list, so
        it is sent again when Claude uses a tool that is not on it yet. A
        failure is logged once and the evaluation goes ahead."""
        if tool_name and tool_name not in self._tools:
            self._tools.add(tool_name)
            self._save_steps()
        wanted = frozenset(self._tools)
        if self._registered == wanted or time.monotonic() < self._register_retry_at:
            return
        async with self._lock:
            wanted = frozenset(self._tools)
            if self._registered == wanted:
                return
            payload = {
                "agent": {
                    "agent_name": self.agent_name,
                    "agent_description": "Claude traffic checked by Claude Gateway",
                    "agent_version": self.version,
                    "agent_metadata": {"app": "claude-gateway"},
                },
                "steps": self._step_list(),
                "conflict_mode": "overwrite",
                "target_type": target["target_type"],
                "target_id": target["target_id"],
            }
            try:
                response = await self._http.post(f"{self.control_url}/api/v1/agents/initAgent",
                                                 json=payload, headers=self._headers())
                if response.status_code >= 400:
                    raise AgentControlError(f"HTTP {response.status_code}: {safe_error_detail(response)}")
                self._registered = wanted
                self._register_warned = False
            except (httpx.HTTPError, ValueError, AgentControlError) as exc:
                self._register_retry_at = time.monotonic() + _REGISTER_RETRY_S
                if not self._register_warned:
                    self._register_warned = True
                    logger.warning("Agent Observability: registering the agent failed (%s); evaluating anyway", exc)

    # -------------------------------------------------------- runtime token
    async def _runtime_token(self, target: Mapping[str, str]) -> Optional[str]:
        """A short-lived token bound to the stream. Optional hardening: when
        the exchange is unavailable, evaluate with the API token alone."""
        if not self._use_runtime_token:
            return None
        now = time.time()
        if self._runtime and now < self._runtime_until:
            return self._runtime
        if now < self._runtime_retry_at:
            return None
        try:
            response = await self._http.post(
                f"{self.control_url}/api/v1/auth/runtime-token-exchange",
                json={"target_type": target["target_type"], "target_id": target["target_id"]},
                headers=self._headers())
            if response.status_code >= 400:
                raise AgentControlError(f"HTTP {response.status_code}")
            token = (response.json() or {}).get("token")
            if not token:
                raise AgentControlError("no token in the answer")
        except (httpx.HTTPError, ValueError, AgentControlError) as exc:
            self._runtime_retry_at = now + _RUNTIME_RETRY_S
            logger.info("Agent Observability: runtime-token exchange unavailable (%s); "
                        "evaluating with the API token alone", exc)
            return None
        expiry = _jwt_expiry(token) or (now + _RUNTIME_ASSUMED_TTL_S)
        self._runtime, self._runtime_until = token, expiry - 60.0
        return token

    def _forget_tokens(self) -> None:
        self._runtime, self._runtime_until = None, 0.0

    # ----------------------------------------------------------- evaluation
    async def evaluate(self, step: Mapping[str, Any], stage: str) -> Evaluation:
        self.evaluations += 1
        if not self.configured:
            return self._failed("not configured: set realm in config.toml and SPLUNK_AO_O11Y_API_TOKEN in secrets.env")
        try:
            target = await self.target()
        except AgentControlError as exc:
            return self._failed(f"target: {exc}")
        await self.ensure_registered(target, str(step.get("name")) if step.get("type") == "tool" else "")
        payload = {"agent_name": self.agent_name, "stage": stage, "step": dict(step),
                   "target_type": target["target_type"], "target_id": target["target_id"]}
        headers = {**self._headers(), "Content-Type": "application/json"}
        runtime = await self._runtime_token(target)
        if runtime:
            headers[_RUNTIME_TOKEN_HEADER] = runtime
        try:
            response = await self._http.post(f"{self.control_url}/api/v1/evaluation",
                                             json=payload, headers=headers)
        except httpx.HTTPError as exc:
            return self._failed(f"{type(exc).__name__}: {exc}"[:200], target)
        if response.status_code >= 400:
            if response.status_code in (401, 403):
                self._forget_tokens()
            hint = ""
            if response.status_code == 404:
                self._registered = None  # the server does not know the agent: register again next time
            if (response.status_code == 502 and self.target_type != "log_stream"
                    and "AUTH_UPSTREAM_REJECTED" in (response.text or "")):
                hint = " (this server only accepts target_type log_stream)"
            if response.status_code == 403:
                hint = " (the API token needs the agent_observability_admin capability)"
            return self._failed(f"HTTP {response.status_code}: {safe_error_detail(response)}{hint}", target)
        try:
            evaluation = parse_evaluation(response.json())
        except ValueError:
            return self._failed("the server's answer was not JSON", target)
        evaluation.target = target.get("stream", "")
        if evaluation.error:
            self.last_error = evaluation.error
        else:
            self.last_ok_at, self.last_error = time.time(), ""
        return evaluation

    def _failed(self, why: str, target: Optional[Mapping[str, str]] = None) -> Evaluation:
        self.last_error = why
        return Evaluation(error=why, target=(target or {}).get("stream", ""))

    def status(self) -> Dict[str, Any]:
        return {"transport": "splunk_ao", "realm": self.realm, "project": self.project,
                "stream": self.stream, "agent_name": self.agent_name, "configured": self.configured,
                "evaluations": self.evaluations, "last_ok_at": self.last_ok_at or None,
                "last_error": self.last_error, "bound": bool(self._target)}

    # ------------------------------------------- management (setup command)
    async def management(self, method: str, path: str, *, json_body: Any = None,
                         params: Optional[Dict[str, Any]] = None, base: str = "controls") -> Any:
        """One call to the Controls or Agent Observability management API.
        Raises ``AgentControlError`` with a safe reason on any failure."""
        root = f"{self.control_url}/api/v1" if base == "controls" else self.ao_api_url
        try:
            response = await self._http.request(method, f"{root}{path}", json=json_body, params=params,
                                                headers=self._headers())
        except httpx.HTTPError as exc:
            raise AgentControlError(f"{type(exc).__name__}: {exc}"[:200]) from exc
        if response.status_code >= 400:
            raise AgentControlError(f"HTTP {response.status_code}: {safe_error_detail(response)}")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    async def project_id(self) -> str:
        return await self._resolve_project_id()

    def known_tools(self) -> Iterable[str]:
        return sorted(self._tools)
