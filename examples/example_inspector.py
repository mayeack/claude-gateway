"""A template for adding another service to the gateway.

Copy this file, rename the class, and replace ``_ask_service`` with the call to
your service (Cisco AI Defense, Cisco Duo, anything with an API). Then list it
in ``~/.claude-gateway/config.toml``:

    [gateway]
    plugin_dirs = ["~/claude-gateway/examples"]     # the folder this file is in

    [[inspectors]]
    name = "example"
    type = "example_inspector:ExampleInspector"    # file name : class name
    enabled = true
    fail_mode = "closed"            # block when the service cannot answer
    timeout_seconds = 5
    stages = ["prompt", "response"] # leave out to get every stage
    blocked_words = ["project nightfall"]

Checks run in the order they appear in config.toml. Put this block before the
agent_observability block to run first, or after it to run second.

What the gateway does for you, so this class does not have to:
the order, the deadline (``timeout_seconds``), what happens when the service is
down (``fail_mode``), monitor mode, redaction of secrets before ``inspect`` is
called, the wording Claude Code needs, and the log of every decision.

As written, this example needs no service: it blocks text that contains one of
``blocked_words``. It is here to be read and copied.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from claude_gateway.events import ControlMatch, Decision, GatewayEvent, Stage, Verdict
from claude_gateway.inspectors.base import Inspector


class ExampleInspector(Inspector):
    # The stages this service can judge. Leave a stage out and the gateway
    # never calls inspect() for it.
    supports = frozenset({Stage.PROMPT, Stage.RESPONSE, Stage.TOOL_CALL})

    def __init__(self, name: str, settings: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        super().__init__(name, settings, secrets)
        # Every key of the config block that the gateway does not use itself
        # arrives in ``settings``. Tokens belong in secrets.env and arrive in
        # ``secrets``; never log them.
        self.blocked: List[str] = [str(w).lower() for w in settings.get("blocked_words") or []]
        self.calls = 0

    async def startup(self) -> None:
        """Open an ``httpx.AsyncClient`` here if the service is remote."""

    async def shutdown(self) -> None:
        """Close it here."""

    async def inspect(self, event: GatewayEvent) -> Verdict:
        self.calls += 1
        if event.stage is Stage.TOOL_CALL:
            subject = f"{event.tool_name} {event.tool_input}"
        else:
            subject = event.text                     # the question, or the answer
        found = await self._ask_service(subject)
        if not found:
            return Verdict()                         # ALLOW
        return Verdict(
            decision=Decision.DENY,                  # or Decision.STEER to send it back with guidance
            message=f"This mentions {found!r}, which is not allowed in Claude.",   # the person reads this
            matches=[ControlMatch(name="blocked-word", action="deny")],
        )
        # If the service cannot be reached: raise, or ``return Verdict(error="why")``.
        # The gateway then applies this block's fail_mode.

    async def _ask_service(self, text: str) -> str:
        """Replace with the real call. Use ``httpx.AsyncClient`` (or
        ``asyncio.to_thread``) so the gateway is never blocked while waiting."""
        lowered = text.lower()
        return next((word for word in self.blocked if word in lowered), "")

    def health(self) -> Dict[str, Any]:
        """Shown by ``claude-gateway status`` and on the status page. No secrets."""
        return {"ok": True, "blocked_words": len(self.blocked), "calls": self.calls}
