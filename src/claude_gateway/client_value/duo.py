"""Who is asking, as Cisco Duo says.

Two parts, both the assistant's:

Sign-in (Duo Universal Prompt, application "Claude Client Value: Sign-in").
A question asked while nobody is signed in is refused with a one-use link to
``/cv/signin``. That page sends the browser to Duo with a fresh ``state`` (kept
here and in a cookie, five minutes); Duo sends it back to ``/cv/duo/callback``
with a code, which is exchanged for the result. Only the configured username
can sign in: the gateway serves one person on one machine. The sign-in lasts
``session_hours`` (12) and lives in this process only: a restart asks again.

Groups (Duo Admin API, read only, the assistant's "PseudoCo Lab: Status"
keys). Before every question the user's Duo groups are read, at most every
10 seconds, and turned into clients through the client registry's Duo groups
(``Registry.keys_for_groups``), exactly as the assistant does. A disabled or
locked-out user has no clients. When Duo cannot be asked, the last answer is
used for up to 10 minutes, then the user has no clients.
"""
from __future__ import annotations

import asyncio
import base64
import email.utils
import hashlib
import hmac
import logging
import secrets as _secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx

logger = logging.getLogger("claude_gateway.client_value.duo")

USER_AGENT = "claude-gateway-client-value"
STATE_TTL_S = 300.0
START_TTL_S = 600.0
STATE_COOKIE = "cv_duo_state"


# --------------------------------------------------------------------- signing
def canon_params(params: Mapping[str, Any]) -> str:
    """Duo's canonical parameter string (the assistant's ``duo_canon_params``)."""
    args: List[str] = []
    for key, vals in sorted((urllib.parse.quote(str(k), "~"), v) for k, v in params.items()):
        values = vals if isinstance(vals, (list, tuple)) else [vals]
        for val in sorted(urllib.parse.quote(str(v), "~") for v in values):
            args.append(f"{key}={val}")
    return "&".join(args)


def canonicalize(method: str, host: str, path: str, params: Mapping[str, Any], date: str, body: str = "") -> str:
    """The signature-version-5 canonical request."""
    return "\n".join([date, method.upper(), host.lower(), path, canon_params(params),
                      hashlib.sha512(body.encode("utf-8")).hexdigest(), hashlib.sha512(b"").hexdigest()])


def sign(ikey: str, skey: str, method: str, host: str, path: str, params: Mapping[str, Any], date: str,
         body: str = "") -> str:
    canonical = canonicalize(method, host, path, params, date, body)
    signature = hmac.new(skey.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha512).hexdigest()
    return "Basic " + base64.b64encode(f"{ikey}:{signature}".encode("utf-8")).decode("ascii")


class DuoError(Exception):
    pass


class AdminApi:
    """Read-only Duo Admin API calls. The keys never appear in an error."""

    def __init__(self, host: str, ikey: str, skey: str, *, timeout: float = 6.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.host = host.strip().lower()
        self._ikey, self._skey = ikey, skey
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False,
                                       headers={"User-Agent": USER_AGENT})

    @property
    def configured(self) -> bool:
        return bool(self.host and self._ikey and self._skey)

    async def close(self) -> None:
        await self._http.aclose()

    async def get(self, path: str, params: Mapping[str, Any]) -> Any:
        if not self.configured:
            raise DuoError("the Duo Admin API keys are not set (claude-gateway client-value keys)")
        date = email.utils.formatdate(usegmt=True)
        headers = {"Date": date, "Authorization": sign(self._ikey, self._skey, "GET", self.host, path, params, date)}
        try:
            response = await self._http.get(f"https://{self.host}{path}", params=dict(params), headers=headers)
        except httpx.HTTPError as exc:
            raise DuoError(f"{type(exc).__name__}") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise DuoError(f"HTTP {response.status_code}: not JSON") from exc
        if response.status_code >= 400 or not isinstance(body, dict) or body.get("stat") != "OK":
            message = body.get("message") if isinstance(body, dict) else ""
            raise DuoError(f"HTTP {response.status_code}: {str(message or 'refused')[:120]}")
        return body.get("response")

    async def users(self, *, username: str = "", email: str = "") -> List[Dict[str, Any]]:
        params = {"username": username} if username else {"email": email}
        found = await self.get("/admin/v1/users", params)
        return [u for u in (found or []) if isinstance(u, dict)]


# ---------------------------------------------------------------------- groups
@dataclass
class Assignment:
    """What Duo says about the user right now."""

    username: str
    clients: Tuple[str, ...] = ()
    groups: Tuple[str, ...] = ()
    duo_status: str = ""
    #: ok | stale (Duo did not answer; the last answer is used) | unavailable | not_found
    check: str = "ok"
    error: str = ""
    at: float = 0.0


class Groups:
    def __init__(self, api: AdminApi, registry: Any, *, ttl: float = 10.0, grace: float = 600.0) -> None:
        self.api = api
        self._registry = registry
        self.ttl, self.grace = ttl, grace
        self._last: Dict[str, Assignment] = {}
        self._lock = asyncio.Lock()

    def last(self, username: str) -> Optional[Assignment]:
        """The last answer Duo gave about the user, without asking again."""
        return self._last.get(username)

    async def assignment(self, username: str) -> Assignment:
        now = time.time()
        last = self._last.get(username)
        if last is not None and last.check in ("ok", "not_found") and now - last.at < self.ttl:
            return last
        async with self._lock:
            try:
                found = await self.api.users(username=username)
            except DuoError as exc:
                if last is not None and last.check in ("ok", "stale") and now - last.at < self.grace:
                    return Assignment(username, last.clients, last.groups, last.duo_status, "stale", str(exc),
                                      last.at)
                return Assignment(username, check="unavailable", error=str(exc), at=now)
            user = next((u for u in found if str(u.get("username") or "").lower() == username), None)
            if user is None:
                result = Assignment(username, check="not_found", at=now)
            else:
                status = str(user.get("status") or "")
                groups = tuple(sorted(str(g.get("name") or "") for g in user.get("groups") or []
                                      if isinstance(g, dict) and g.get("name")))
                active = status not in ("disabled", "locked out", "locked_out")
                clients = tuple(self._registry().keys_for_groups(groups)) if active else ()
                result = Assignment(username, clients, groups, status, "ok", "", now)
            self._last[username] = result
            return result


# --------------------------------------------------------------------- sign-in
@dataclass
class SignedIn:
    username: str
    at: float
    until: float
    auth: Dict[str, Any] = field(default_factory=dict)


class SignIn:
    """The Universal Prompt flow for the one configured user."""

    def __init__(self, *, client_id: str, client_secret: str, api_host: str, redirect_uri: str, username: str,
                 session_hours: float, client_factory: Any = None) -> None:
        self.username = username
        self.redirect_uri = redirect_uri
        self.session_seconds = session_hours * 3600.0
        self._args = (client_id, client_secret, api_host, redirect_uri)
        self._factory = client_factory
        self._client: Any = None
        self._starts: Dict[str, float] = {}
        self._states: Dict[str, Tuple[str, float]] = {}
        self.current: Optional[SignedIn] = None
        self.last_error = ""

    @property
    def configured(self) -> bool:
        return bool(all(self._args) and self.username)

    def _duo(self) -> Any:
        if self._client is None:
            if self._factory is not None:
                self._client = self._factory(*self._args)
            else:
                import duo_universal
                self._client = duo_universal.Client(*self._args)
        return self._client

    # ---- state
    def signed_in(self) -> Optional[SignedIn]:
        if self.current is not None and time.time() < self.current.until:
            return self.current
        return None

    def sign_out(self) -> None:
        self.current = None

    def start_link(self, base: str) -> str:
        """A one-use link that starts a sign-in (valid ten minutes)."""
        now = time.time()
        self._starts = {t: exp for t, exp in self._starts.items() if exp > now}
        token = _secrets.token_urlsafe(18)
        self._starts[token] = now + START_TTL_S
        return f"{base}/cv/signin?t={token}"

    # ---- the two pages
    async def begin(self, start_token: str) -> Tuple[str, str]:
        """``(auth_url, state)`` for a valid start token; raises DuoError."""
        expires = self._starts.pop(start_token, 0.0)
        if expires < time.time():
            raise DuoError("this sign-in link was used or has expired; ask your question again, or use Sign in with Duo on the gateway page, for a new one")
        if not self.configured:
            raise DuoError("Duo sign-in is not configured (claude-gateway client-value keys)")
        duo = self._duo()
        try:
            await asyncio.to_thread(duo.health_check)
        except Exception as exc:  # noqa: BLE001 - any failure means Duo is not reachable
            self.last_error = f"Duo health check failed: {type(exc).__name__}"
            raise DuoError(self.last_error) from exc
        state = duo.generate_state()
        nonce = _secrets.token_urlsafe(24)
        self._states = {s: v for s, v in self._states.items() if v[1] > time.time()}
        self._states[state] = (nonce, time.time() + STATE_TTL_S)
        return duo.create_auth_url(self.username, state, nonce), state

    async def finish(self, state: str, cookie_state: str, duo_code: str) -> SignedIn:
        if not state or not _secrets.compare_digest(state, cookie_state or ""):
            raise DuoError("the sign-in did not start in this browser; ask your question again, or use Sign in with Duo on the gateway page, for a new link")
        nonce, expires = self._states.pop(state, ("", 0.0))
        if expires < time.time():
            raise DuoError("the sign-in took too long; ask your question again, or use Sign in with Duo on the gateway page, for a new link")
        if not duo_code:
            raise DuoError("Duo returned no code")
        try:
            result = await asyncio.to_thread(self._duo().exchange_authorization_code_for_2fa_result,
                                             duo_code, self.username, nonce)
        except Exception as exc:  # noqa: BLE001 - the library raises its own error type
            self.last_error = f"Duo did not confirm the sign-in: {type(exc).__name__}"
            raise DuoError(self.last_error) from exc
        auth = (result or {}).get("auth_result") or {}
        if str(auth.get("result") or "").lower() != "allow":
            raise DuoError(f"Duo did not allow the sign-in ({auth.get('status_msg') or 'denied'})")
        who = str((result or {}).get("preferred_username") or (result or {}).get("sub") or "").lower()
        if who and who != self.username:
            raise DuoError("Duo signed in a different user")
        now = time.time()
        context = (result or {}).get("auth_context") or {}
        self.current = SignedIn(self.username, now, now + self.session_seconds, {
            "factor": str(context.get("factor") or ""), "result": "allow",
            "reason": str(context.get("reason") or "")})
        self.last_error = ""
        return self.current

    def status(self) -> Dict[str, Any]:
        current = self.signed_in()
        return {"configured": self.configured, "username": self.username,
                "signed_in": bool(current), "until": current.until if current else None,
                "last_error": self.last_error}
