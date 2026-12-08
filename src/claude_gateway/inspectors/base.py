"""What a check has to implement to sit in the gateway.

An inspector is one service the gateway asks about traffic: Splunk Agent
Observability today; Cisco AI Defense, Cisco Duo or anything else by adding one
class. The gateway owns the order, the timeout, what happens when a check
cannot answer, and how a decision reaches Claude. The inspector owns only the
question "is this traffic acceptable, and why not?".

To add one:

1. Subclass ``Inspector`` and implement ``inspect``.
2. Return a ``Verdict``: ``Decision.ALLOW``, ``DENY`` (with the message the
   person should read), ``STEER`` (with guidance for the model) or ``OBSERVE``.
   If the service cannot be reached, raise, or return ``Verdict(error=...)``:
   the gateway applies the block's ``fail_mode``.
3. List it in ``config.toml`` with ``type = "your.module:YourClass"``.

``inspect`` must not block the event loop: use ``httpx.AsyncClient`` or
``asyncio.to_thread`` for network calls.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Dict, FrozenSet, Mapping

from ..events import GatewayEvent, Stage, Verdict

if TYPE_CHECKING:  # pragma: no cover
    from ..sessions import Turn


class Inspector:
    #: The stages this inspector can judge. The gateway never calls ``inspect``
    #: with any other stage.
    supports: ClassVar[FrozenSet[Stage]] = frozenset(Stage)

    def __init__(self, name: str, settings: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        #: The ``name`` of this block in config.toml.
        self.name = name
        #: Every key of the block the gateway does not use itself.
        self.settings: Dict[str, Any] = dict(settings)
        #: ``secrets.env`` and the matching environment variables. Never log these.
        self.secrets: Mapping[str, str] = secrets

    async def startup(self) -> None:
        """Open clients. Called once before the first ``inspect``."""

    async def shutdown(self) -> None:
        """Close clients and flush anything buffered."""

    async def inspect(self, event: GatewayEvent) -> Verdict:
        """Judge one event. Raise or return ``Verdict(error=...)`` when the
        service cannot answer."""
        raise NotImplementedError

    async def record_turn(self, turn: "Turn") -> None:
        """Called once when a turn ends, with the question, the answer, every
        tool call and every decision. Optional: for services that keep a
        record (Agent Observability logs the turn as a trace here)."""

    def health(self) -> Dict[str, Any]:
        """Shown on the status page. No secrets."""
        return {"ok": True}
