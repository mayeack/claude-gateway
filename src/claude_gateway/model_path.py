"""Claude Code's model calls, through the gateway: the path model routing needs.

``claude-gateway claude`` starts Claude Code in the Client Value Assistant
folder with ``ANTHROPIC_BASE_URL`` pointing here, the gateway's token in
``ANTHROPIC_CUSTOM_HEADERS`` and ``CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`` (so
each call says which part of Claude Code made it). Every call under ``/v1/``
goes on to the model API as it came: the headers unchanged, the sign-in header
included (it is never logged or kept), less the gateway's own token; the
answer comes back as it arrives, event by event.

One change, and only while ``routing = "on"`` in ``[client_value]``: a call of
the main conversation, in a question a route Control marked, asking for a
model on the route list, goes to the smaller model instead
(``ClientValueService.route_call`` decides). The request settings that model
does not take are dropped. If the model API still refuses the swapped call, it
is sent again as it came, and the turn records that it fell back. With
``routing = "monitor"`` the decision is recorded and nothing is changed.
"""
from __future__ import annotations

import json
import logging
import os
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Protocol, Tuple

import certifi
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

logger = logging.getLogger("claude_gateway.model_path")

TOKEN_HEADER = "x-claude-gateway-token"
SESSION_HEADER = "x-claude-code-session-id"
#: Set by Claude Code when CLAUDE_CODE_GATEWAY_HINT_HEADERS=1: "main" for the
#: conversation itself, other values for subagents, compaction, summaries...
CLASS_HEADER = "x-claude-code-request-class"
AGENT_HEADER = "x-claude-code-agent-id"

_HOP = frozenset({"host", "content-length", "connection", "keep-alive", "proxy-connection", "transfer-encoding",
                  "upgrade", "te", "trailer", TOKEN_HEADER})
_RESPONSE_DROP = frozenset({"content-length", "connection", "keep-alive", "transfer-encoding", "server", "date"})
#: Request fields a swapped call leaves out: fast mode and server-side
#: fallbacks belong to the larger models, and current models refuse sampling
#: settings. Everything else is kept: if the smaller model refuses something
#: else, the call is sent again as it came (see ``handle``).
_DROP_ON_SWAP = ("speed", "fallbacks", "temperature", "top_p", "top_k")
_FALL_BACK_ON = frozenset({400, 404, 422})


@dataclass
class RouteDecision:
    session_id: str
    #: the model Claude Code asked for
    requested: str
    #: the model the call goes to
    model: str
    #: swapped | would_swap
    action: str
    #: the route Controls that marked the question
    reason: str


class Router(Protocol):
    def route_call(self, *, session_id: str, model: str, main: bool) -> Optional[RouteDecision]: ...

    def route_fell_back(self, decision: RouteDecision, problem: str) -> None: ...


def tls_context(ca_file: str = "") -> Tuple[ssl.SSLContext, str]:
    """The default trust, plus a CA file for a network that inspects TLS
    (Cisco Secure Access re-signs api.anthropic.com here): ``ca_file``, else
    NODE_EXTRA_CA_CERTS (what Claude Code itself is given), else SSL_CERT_FILE."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    extra = ca_file or os.environ.get("NODE_EXTRA_CA_CERTS", "") or os.environ.get("SSL_CERT_FILE", "")
    if extra and Path(extra).expanduser().is_file():
        ctx.load_verify_locations(str(Path(extra).expanduser()))
        return ctx, str(Path(extra).expanduser())
    return ctx, ""


def is_main_call(headers: Mapping[str, str], body: Mapping[str, Any]) -> bool:
    """A call of the conversation itself, not a subagent's, a title, a
    summary or a compaction. Claude Code says so in its request-class header;
    without it, a call with tools and no subagent id."""
    request_class = headers.get(CLASS_HEADER, "")
    if request_class:
        return request_class.strip().lower() == "main"
    return not headers.get(AGENT_HEADER) and bool(body.get("tools"))


def session_of(headers: Mapping[str, str], body: Mapping[str, Any]) -> str:
    sid = headers.get(SESSION_HEADER, "")
    if sid:
        return sid
    meta = body.get("metadata")
    raw = meta.get("user_id") if isinstance(meta, dict) else None
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            return str(json.loads(raw).get("session_id") or "")
        except ValueError:
            return ""
    return ""


def swap_request(body: Dict[str, Any], model: str) -> Dict[str, Any]:
    """``body`` for ``model``: the same request, less what that model refuses."""
    out = {k: v for k, v in body.items() if k not in _DROP_ON_SWAP}
    out["model"] = model
    thinking = out.get("thinking")
    if isinstance(thinking, dict) and thinking.get("display") == "updates":
        out["thinking"] = {k: v for k, v in thinking.items() if k != "display"}
    return out


async def _relay(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        if response.is_stream_consumed:         # already read (a transport that buffers, as in tests)
            yield response.content
        else:
            async for chunk in response.aiter_raw():
                yield chunk
    except httpx.HTTPError as exc:
        logger.warning("model path: the model API's answer broke off (%s)", type(exc).__name__)
    finally:
        await response.aclose()


async def _error_text(response: httpx.Response) -> str:
    try:
        raw = await response.aread()
    finally:
        await response.aclose()
    try:
        data = json.loads(raw or b"{}")
        message = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
    except ValueError:
        message = None
    return " ".join(str(message or raw[:300].decode("utf-8", errors="replace")).split())[:300]


class ModelPath:
    def __init__(self, *, upstream: str, ca_file: str = "", router: Optional[Router] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.upstream = upstream.rstrip("/")
        self.router = router
        self.ca_file = ""
        verify: Any = True
        if transport is None and self.upstream.startswith("https://"):
            verify, self.ca_file = tls_context(ca_file)
        # A model call can stream for many minutes; only the wait for each
        # piece is bounded.
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(connect=15.0, read=600.0, write=120.0, pool=30.0),
                                       verify=verify, transport=transport, follow_redirects=False)
        self.calls = 0
        self.swapped = 0
        self.would_swap = 0
        self.fell_back = 0
        self.failed = 0
        self.last_error = ""
        self.last_route: Dict[str, Any] = {}

    async def close(self) -> None:
        await self._http.aclose()

    def status(self) -> Dict[str, Any]:
        return {"upstream": self.upstream, "extra_ca_file": self.ca_file or None, "calls": self.calls,
                "swapped_calls": self.swapped, "would_swap_calls": self.would_swap,
                "fell_back_calls": self.fell_back, "failed_calls": self.failed, "last_error": self.last_error,
                "last_route": self.last_route or None}

    def _route(self, headers: Mapping[str, str], body: bytes) -> Tuple[bytes, Optional[RouteDecision]]:
        if self.router is None:
            return body, None
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return body, None
        if not isinstance(data, dict):
            return body, None
        model = str(data.get("model") or "")
        session_id = session_of(headers, data)
        if not model or not session_id:
            return body, None
        decision = self.router.route_call(session_id=session_id, model=model, main=is_main_call(headers, data))
        if decision is None:
            return body, None
        self.last_route = {"action": decision.action, "requested": decision.requested, "model": decision.model,
                           "reason": decision.reason}
        if decision.action != "swapped":
            self.would_swap += 1
            logger.info("model path: would send a %s call to %s (%s); routing is in monitor mode",
                        decision.requested, decision.model, decision.reason)
            return body, decision
        self.swapped += 1
        logger.info("model path: a %s call goes to %s (%s)", decision.requested, decision.model, decision.reason)
        swapped = swap_request(data, decision.model)
        return json.dumps(swapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), decision

    async def _send(self, method: str, url: str, headers: List[Tuple[str, str]], body: bytes) -> httpx.Response:
        request = self._http.build_request(method, url, headers=headers, content=body)
        return await self._http.send(request, stream=True)

    async def handle(self, request: Request) -> Response:
        path = request.url.path
        url = self.upstream + path + (f"?{request.url.query}" if request.url.query else "")
        body = await request.body()
        headers = [(k, v) for k, v in request.headers.items() if k.lower() not in _HOP]
        sent, decision = body, None
        if request.method == "POST" and path == "/v1/messages":
            sent, decision = self._route(request.headers, body)
        self.calls += 1
        try:
            upstream = await self._send(request.method, url, headers, sent)
            if decision is not None and decision.action == "swapped" and upstream.status_code in _FALL_BACK_ON:
                problem = f"HTTP {upstream.status_code}: {await _error_text(upstream)}"
                self.fell_back += 1
                logger.warning("model path: %s refused a swapped call (%s); it goes to %s as asked",
                               decision.model, problem, decision.requested)
                if self.router is not None:
                    self.router.route_fell_back(decision, problem)
                upstream = await self._send(request.method, url, headers, body)
        except httpx.HTTPError as exc:
            self.failed += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("model path: could not reach %s (%s)", self.upstream, type(exc).__name__)
            return JSONResponse({"type": "error", "error": {
                "type": "api_error",
                "message": f"Claude Gateway could not reach the model API ({type(exc).__name__})."}},
                status_code=502)
        out = {k: v for k, v in upstream.headers.items() if k.lower() not in _RESPONSE_DROP}
        return StreamingResponse(_relay(upstream), status_code=upstream.status_code, headers=out)
