"""The gateway's HTTP server. It listens on this machine only.

    POST /hook/{event}    a Claude Code hook event from the shim  -> the hook's JSON answer
    GET  /api/status      switch, mode, checks, counts, whether Claude Code is connected
    POST /api/state       {"enabled": bool} and/or {"mode": "enforce"|"monitor"}
    GET  /api/decisions   the latest decisions
    GET  /                the status page
    GET  /healthz         "is it up", nothing else

  Claude as the Client Value Assistant (client_value/):
    POST /cv/hook/{event} a hook event from the Client Value Assistant folder
    POST /cv/tool         a client-file tool call from that folder's tool server
    GET  /cv/signin       starts a Duo sign-in (a one-use link the gateway gave)
    GET  /cv/duo/callback where Duo sends the browser back
    GET  /api/cv/status   sign-in, Controls, events and traces of that folder
    POST /api/cv/signin-link  a one-use Duo sign-in link, for the status page's button
    POST /api/restart     restart the gateway (the login item starts it again, or a
                          detached ``claude-gateway restart`` does); signs out of Duo
    POST /api/cv/route-next  mark the folder's next question for the route model (a test)
    *    /v1/...          Claude Code's model calls, when it runs through ``claude-gateway
                          claude`` (model_path.py): passed on to the model API, the
                          sign-in header untouched; the model routing happens here

Who may call it. Everything except the page, /healthz and the two Duo pages
needs the shared
token (a file only this user can read) in ``X-Claude-Gateway-Token``. Requests
are also refused unless their Host header names this machine, and refused if
they carry an Origin other than the gateway's own. Together that keeps a web
page in a browser from reaching the gateway by rebinding a domain to
127.0.0.1 or by posting across sites.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets as _secrets
import signal
import subprocess
import sys
import time
from importlib import resources
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Set

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__, launchd, state
from .config import MODES, Config
from .journal import Journal
from .pipeline import Pipeline
from .sessions import SessionStore, Turn
from .surfaces import installer
from .surfaces.claude_code import ClaudeCodeSurface
from .surfaces.transcript import usage_since
from .client_value import duo as cv_duo
from .client_value.surface import ClientValueService
from .model_path import ModelPath

logger = logging.getLogger("claude_gateway.app")

TOKEN_HEADER = "x-claude-gateway-token"
_MAX_BODY_BYTES = 32 * 1024 * 1024
_IDLE_TURN_S = 15 * 60
_SWEEP_EVERY_S = 30.0
_TRANSCRIPT_SETTLE_S = 1.0
_OPEN_PATHS = {"/", "/healthz", "/cv/signin", "/cv/duo/callback"}

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# The page may run only its own inline script and style (a fresh nonce per
# load) and may talk only to the gateway.
_PAGE_CSP = ("default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; connect-src 'self'; "
             "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Gateway:
    """Everything the server holds between requests."""

    def __init__(self, cfg: Config, secrets: Mapping[str, str], *, pipeline: Optional[Pipeline] = None,
                 journal: Optional[Journal] = None, settle_seconds: float = _TRANSCRIPT_SETTLE_S,
                 client_value: Optional[ClientValueService] = None,
                 model_path: Optional[ModelPath] = None,
                 restart_action: Optional[Any] = None) -> None:
        self.cfg = cfg
        #: What POST /api/restart runs once its answer is sent (tests swap it).
        self.restart_action = restart_action or restart_process
        self.pipeline = pipeline or Pipeline.build(cfg, secrets)
        self.sessions = SessionStore()
        self.journal = journal or Journal()
        self.surface = ClaudeCodeSurface(cfg, self.pipeline, self.sessions, self.journal,
                                         get_mode=self.mode, on_turn_end=self.end_turn)
        self.cv: Optional[ClientValueService] = client_value
        if self.cv is None and cfg.client_value:
            self.cv = ClientValueService(cfg, secrets)
        self.model_path: Optional[ModelPath] = model_path
        if self.model_path is None and self.cv is not None:
            s = self.cv.settings
            self.model_path = ModelPath(upstream=s.model_upstream, ca_file=s.model_ca_file, router=self.cv)
        self.started_at = time.time()
        self.turns_recorded = 0
        self._settle_seconds = settle_seconds
        self._tasks: Set["asyncio.Task[None]"] = set()
        self._sweeper: Optional["asyncio.Task[None]"] = None

    # ---------------------------------------------------------------- state
    def enabled(self) -> bool:
        return state.load(self.cfg.mode).enabled

    def mode(self) -> str:
        return state.load(self.cfg.mode).mode

    # ------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        await self.pipeline.startup()
        self._sweeper = asyncio.create_task(self._sweep(), name="claude-gateway-sweeper")

    async def shutdown(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._sweeper
        for turn in self.sessions.open_turns():
            turn.status = "interrupted"
            turn.ended_at = turn.last_activity
            self.end_turn(turn, settle=False)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=10.0)
        if self.cv is not None:
            await self.cv.shutdown()
        if self.model_path is not None:
            await self.model_path.close()
        await self.pipeline.shutdown()

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(_SWEEP_EVERY_S)
            try:
                for turn in self.sessions.idle(_IDLE_TURN_S):
                    self.end_turn(turn)
                if self.cv is not None:
                    self.cv.sweep()
            except Exception:  # noqa: BLE001 - the sweeper must keep running
                logger.warning("sweeper error", exc_info=True)

    # ---------------------------------------------------------------- turns
    def end_turn(self, turn: Turn, *, settle: bool = True) -> None:
        """Hand a finished turn to the inspectors that keep a record. Runs in
        the background: Claude never waits for it."""
        task = asyncio.create_task(self._finish(turn, settle), name=f"claude-gateway-turn-{turn.turn_id[:8]}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _finish(self, turn: Turn, settle: bool) -> None:
        try:
            for call in turn.tools:
                if call.status == "pending":
                    call.status = "not_run"       # refused at a permission prompt, or interrupted
            if turn.transcript_path and turn.status != "blocked":
                if settle and self._settle_seconds > 0:
                    await asyncio.sleep(self._settle_seconds)   # let Claude Code finish writing the turn
                model, usage = await asyncio.to_thread(usage_since, turn.transcript_path, turn.started_at)
                if usage:
                    turn.usage = usage
                if model:
                    turn.model = model
                    turn.context.setdefault("model", model)
            await self.pipeline.record_turn(turn)
            self.turns_recorded += 1
        except Exception:  # noqa: BLE001 - recording a turn never breaks the gateway
            logger.warning("could not record turn %s", turn.turn_id[:8], exc_info=True)

    async def drain(self, timeout: float = 5.0) -> None:
        """Wait for turns being recorded (tests and shutdown)."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    # --------------------------------------------------------------- status
    def status(self) -> Dict[str, Any]:
        current = state.load(self.cfg.mode)
        return {
            "version": __version__,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "enabled": current.enabled,
            "mode": current.mode,
            "switched_at": current.updated_at or None,
            "config": self.cfg.describe(),
            "inspectors": self.pipeline.health(),
            "counts": self.journal.summary(),
            "turns_recorded": self.turns_recorded,
            "sessions": len(self.sessions),
            "claude_code": installer.status(),
            "client_value": self.cv.status() if self.cv is not None else None,
            "model_path": self.model_path.status() if self.model_path is not None else None,
            "login_item": launchd.under_launchd(),
        }


def restart_process() -> None:
    """Restart this gateway. Under the login item, leaving is enough: launchd starts it
    again. Otherwise a detached ``claude-gateway restart`` stops this process and starts
    a new one."""
    if launchd.under_launchd():
        os.kill(os.getpid(), signal.SIGTERM)
        return
    subprocess.Popen([sys.executable, "-m", "claude_gateway.cli", "restart"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


class _Guard:
    """Refuse anything that is not this machine talking to this gateway."""

    def __init__(self, app: Any, *, token: str, allowed_hosts: List[str]) -> None:
        self.app = app
        self._token = token
        self._hosts = {h.lower() for h in allowed_hosts}
        self._origins = {f"http://{h}" for h in self._hosts}

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers") or []}
        problem = ""
        if headers.get("host", "").lower() not in self._hosts:
            problem = "this gateway only answers requests addressed to this machine"
        elif "origin" in headers and headers["origin"].lower() not in self._origins:
            problem = "cross-site requests are refused"
        elif scope.get("path") not in _OPEN_PATHS and not _secrets.compare_digest(
                headers.get(TOKEN_HEADER, "").encode(), self._token.encode()):
            problem = "missing or wrong gateway token"
        if problem:
            await JSONResponse({"error": problem}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ------------------------------------------------------------------- routes
async def _healthz(request: Request) -> Response:  # noqa: ARG001
    return JSONResponse({"ok": True, "service": "claude-gateway", "version": __version__})


async def _page(request: Request) -> Response:  # noqa: ARG001
    nonce = _secrets.token_urlsafe(16)
    html = resources.files("claude_gateway").joinpath("ui/index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__NONCE__", nonce),
                        headers={**_PAGE_HEADERS, "Content-Security-Policy": _PAGE_CSP.format(nonce=nonce)})


async def _hook(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    body = await request.body()
    if len(body) > _MAX_BODY_BYTES:
        return JSONResponse({"error": "event too large"}, status_code=413)
    try:
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except ValueError:
        return JSONResponse({"error": "the event is not a JSON object"}, status_code=400)
    if not gateway.enabled():
        return Response(status_code=204)
    try:
        answer = await gateway.surface.handle(request.path_params["event"], payload)
    except Exception:  # noqa: BLE001 - the shim then applies the "not answering" policy
        logger.exception("hook %s failed", request.path_params["event"])
        return JSONResponse({"error": "the gateway failed on this event"}, status_code=500)
    if answer is None:
        return Response(status_code=204)
    return JSONResponse(answer)


async def _status(request: Request) -> Response:
    return JSONResponse(request.app.state.gateway.status())


async def _set_state(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "send a JSON object"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "send a JSON object"}, status_code=400)
    if "mode" in body:
        if body["mode"] not in MODES:
            return JSONResponse({"error": f"mode must be one of {', '.join(MODES)}"}, status_code=400)
        state.set_mode(body["mode"], gateway.cfg.mode)
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            return JSONResponse({"error": "enabled must be true or false"}, status_code=400)
        state.sync_runtime_files(gateway.cfg)
        state.set_enabled(body["enabled"], gateway.cfg.mode)
    return JSONResponse(gateway.status())


async def _decisions(request: Request) -> Response:
    try:
        limit = max(1, min(500, int(request.query_params.get("limit", "100"))))
    except ValueError:
        limit = 100
    return JSONResponse({"decisions": request.app.state.gateway.journal.recent(limit)})


# ------------------------------------------------------------ client value
_CV_OFF = "The Client Value Assistant is not set up in Claude Gateway (no [client_value] block in config.toml)."
_SIGNIN_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


async def _json_body(request: Request) -> Optional[Dict[str, Any]]:
    body = await request.body()
    if len(body) > _MAX_BODY_BYTES:
        return None
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def _cv_hook(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    payload = await _json_body(request)
    if payload is None:
        return JSONResponse({"error": "the event is not a JSON object"}, status_code=400)
    event = request.path_params["event"]
    if gateway.cv is None:
        if event == "UserPromptSubmit":
            return JSONResponse({"decision": "block", "reason": _CV_OFF})
        if event == "PreToolUse":
            return JSONResponse({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                        "permissionDecisionReason": _CV_OFF}})
        return Response(status_code=204)
    try:
        answer = await gateway.cv.handle(event, payload)
    except Exception:  # noqa: BLE001 - the shim then fails closed for this folder
        logger.exception("client value hook %s failed", event)
        return JSONResponse({"error": "the gateway failed on this event"}, status_code=500)
    return Response(status_code=204) if answer is None else JSONResponse(answer)


async def _cv_tool(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    payload = await _json_body(request)
    if payload is None:
        return JSONResponse({"error": "send a JSON object"}, status_code=400)
    if gateway.cv is None or not gateway.cv.settings.enabled:
        return JSONResponse({"text": _CV_OFF, "is_error": True})
    arguments = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
    try:
        answer = await asyncio.to_thread(gateway.cv.run_tool, str(payload.get("tool") or ""), arguments,
                                         str(payload.get("tool_use_id") or ""))
    except Exception:  # noqa: BLE001 - a failed call is an error result, never a crash
        logger.exception("client value tool call failed")
        answer = {"text": "The client-file tool failed in Claude Gateway.", "is_error": True}
    return JSONResponse(answer)


def _signin_page(title: str, text: str, status_code: int = 200) -> HTMLResponse:
    from html import escape
    html = (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>{escape(title)}</title>"
            "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1rem;"
            "color:#1d1d1f}h1{font-size:1.3rem}</style></head>"
            f"<body><h1>{escape(title)}</h1><p>{escape(text)}</p></body></html>")
    return HTMLResponse(html, status_code=status_code,
                        headers={**_PAGE_HEADERS, "Content-Security-Policy": _SIGNIN_CSP})


async def _cv_signin(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    if gateway.cv is None:
        return _signin_page("Not set up", _CV_OFF, 404)
    try:
        url, duo_state = await gateway.cv.signin.begin(request.query_params.get("t", ""))
    except cv_duo.DuoError as exc:
        return _signin_page("Sign-in could not start", str(exc), 400)
    response = RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store",
                                                               "Referrer-Policy": "no-referrer"})
    response.set_cookie(cv_duo.STATE_COOKIE, duo_state, max_age=int(cv_duo.STATE_TTL_S), path="/cv",
                        httponly=True, samesite="lax")
    return response


async def _cv_callback(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    if gateway.cv is None:
        return _signin_page("Not set up", _CV_OFF, 404)
    q = request.query_params
    try:
        signed = await gateway.cv.signin.finish(q.get("state", ""), request.cookies.get(cv_duo.STATE_COOKIE, ""),
                                                q.get("duo_code", "") or q.get("code", ""))
    except cv_duo.DuoError as exc:
        page = _signin_page("Not signed in", str(exc), 400)
        page.delete_cookie(cv_duo.STATE_COOKIE, path="/cv")
        return page
    hours = round((signed.until - signed.at) / 3600)
    page = _signin_page("Signed in with Duo",
                        f"You are signed in as {signed.username} for {hours} hours. You can close this tab and go "
                        "back to Claude.")
    page.delete_cookie(cv_duo.STATE_COOKIE, path="/cv")
    return page


async def _cv_status(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    return JSONResponse(gateway.cv.status() if gateway.cv is not None else {"configured": False})


async def _cv_signin_link(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    if gateway.cv is None:
        return JSONResponse({"error": _CV_OFF}, status_code=404)
    if not gateway.cv.signin.configured:
        return JSONResponse({"error": "Duo sign-in is not set up yet (claude-gateway client-value keys)"},
                            status_code=409)
    return JSONResponse({"url": gateway.cv.signin.start_link(gateway.cv.base)}, headers={"Cache-Control": "no-store"})


async def _restart(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway

    async def later() -> None:
        await asyncio.sleep(0.3)           # let the answer reach the page first
        gateway.restart_action()

    by = "the login item" if launchd.under_launchd() else "claude-gateway restart"
    return JSONResponse({"restarting": True, "by": by}, background=BackgroundTask(later))


async def _cv_route_next(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    if gateway.cv is None:
        return JSONResponse({"armed": False, "error": _CV_OFF}, status_code=404)
    answer = gateway.cv.arm_route_test()
    return JSONResponse(answer, status_code=200 if answer.get("armed") else 409)


async def _model(request: Request) -> Response:
    gateway: Gateway = request.app.state.gateway
    if gateway.model_path is None:
        return JSONResponse({"type": "error", "error": {"type": "not_found_error", "message": _CV_OFF}},
                            status_code=404)
    return await gateway.model_path.handle(request)


def create_app(gateway: Gateway, *, token: str, extra_hosts: Optional[List[str]] = None) -> Any:
    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:  # noqa: ARG001
        await gateway.startup()
        try:
            yield
        finally:
            await gateway.shutdown()

    app = Starlette(lifespan=lifespan, routes=[
        Route("/", _page, methods=["GET"]),
        Route("/healthz", _healthz, methods=["GET"]),
        Route("/hook/{event}", _hook, methods=["POST"]),
        Route("/api/status", _status, methods=["GET"]),
        Route("/api/state", _set_state, methods=["POST"]),
        Route("/api/decisions", _decisions, methods=["GET"]),
        Route("/cv/hook/{event}", _cv_hook, methods=["POST"]),
        Route("/cv/tool", _cv_tool, methods=["POST"]),
        Route("/cv/signin", _cv_signin, methods=["GET"]),
        Route("/cv/duo/callback", _cv_callback, methods=["GET"]),
        Route("/api/cv/status", _cv_status, methods=["GET"]),
        Route("/api/cv/route-next", _cv_route_next, methods=["POST"]),
        Route("/api/cv/signin-link", _cv_signin_link, methods=["POST"]),
        Route("/api/restart", _restart, methods=["POST"]),
        Route("/v1/{path:path}", _model, methods=["GET", "POST"]),
    ])
    app.state.gateway = gateway
    port = gateway.cfg.port
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"] + list(extra_hosts or [])
    return _Guard(app, token=token, allowed_hosts=hosts)
