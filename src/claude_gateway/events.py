"""The gateway's own vocabulary.

A surface (Claude Code today) turns what it sees into a ``GatewayEvent``.
Every inspector (Agent Observability today; Cisco AI Defense, Cisco Duo or
anything else later) answers with a ``Verdict``. The pipeline folds the
verdicts into one ``Outcome`` and the surface turns that back into whatever its
client understands. Nothing in this file knows about Claude Code or about
Agent Observability, which is what keeps both sides replaceable.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class Stage(str, Enum):
    """Where in a turn the traffic is."""

    PROMPT = "prompt"            # the question, before the model sees it
    TOOL_CALL = "tool_call"      # a tool the model wants to run, before it runs
    TOOL_RESULT = "tool_result"  # what the tool returned, before the model reads it
    RESPONSE = "response"        # the answer, before the person sees it


class Decision(str, Enum):
    ALLOW = "allow"      # nothing matched
    OBSERVE = "observe"  # something matched that only records
    ERROR = "error"      # the check could not run and its policy lets traffic through
    STEER = "steer"      # let the model continue, with guidance
    DENY = "deny"        # stop this traffic


#: Strongest last. ``combine`` picks the strongest decision present.
_STRENGTH = {
    Decision.ALLOW: 0,
    Decision.OBSERVE: 1,
    Decision.ERROR: 2,
    Decision.STEER: 3,
    Decision.DENY: 4,
}


def strongest(decisions: List[Decision]) -> Decision:
    return max(decisions, key=_STRENGTH.__getitem__) if decisions else Decision.ALLOW


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class GatewayEvent:
    """One piece of traffic to check. Text here is already redacted and capped."""

    stage: Stage
    surface: str
    session_id: str
    turn_id: str
    event_id: str = field(default_factory=new_id)
    #: The question (PROMPT) or the answer (RESPONSE).
    text: str = ""
    #: The question of the turn this event belongs to, on every stage.
    prompt: str = ""
    tool_name: str = ""
    tool_use_id: str = ""
    tool_input: Dict[str, Any] = field(default_factory=dict)
    tool_output: Any = None
    #: Flat facts about the traffic (who, where, which model). Scalars as text,
    #: so a rule in any inspector can select ``context.<name>``.
    context: Dict[str, str] = field(default_factory=dict)
    #: How many secrets the local redaction replaced in this event.
    redactions: int = 0
    created_at: float = field(default_factory=time.time)


@dataclass
class ControlMatch:
    """One rule that matched, whatever the inspector calls its rules."""

    name: str
    action: str                 # deny | steer | observe
    message: str = ""           # what the rule's author wrote for the person
    confidence: Optional[float] = None

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "action": self.action, "message": self.message,
                "confidence": self.confidence}


@dataclass
class Verdict:
    """One inspector's answer about one event."""

    inspector: str = ""
    decision: Decision = Decision.ALLOW
    message: str = ""
    matches: List[ControlMatch] = field(default_factory=list)
    #: Set when the inspector could not answer (network, auth, timeout, a bug).
    error: str = ""
    #: True when ``decision`` is a deny only because the inspector could not
    #: answer and its policy is to block in that case.
    fail_closed: bool = False
    duration_ms: float = 0.0
    #: Inspector-specific facts for the logs (transport, target, ...).
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def errored(self) -> bool:
        return bool(self.error)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "inspector": self.inspector,
            "decision": self.decision.value,
            "message": self.message,
            "matches": [m.as_dict() for m in self.matches],
            "error": self.error,
            "fail_closed": self.fail_closed,
            "duration_ms": self.duration_ms,
            "detail": dict(self.detail),
        }


@dataclass
class Outcome:
    """What the gateway decided about one event, across every inspector."""

    event: GatewayEvent
    decision: Decision = Decision.ALLOW
    message: str = ""
    verdicts: List[Verdict] = field(default_factory=list)
    mode: str = "enforce"
    #: False in monitor mode: the decision was reached and logged, not applied.
    enforced: bool = True
    duration_ms: float = 0.0

    @property
    def blocks(self) -> bool:
        return self.enforced and self.decision is Decision.DENY

    @property
    def steers(self) -> bool:
        return self.enforced and self.decision is Decision.STEER

    @property
    def matched(self) -> List[str]:
        return [m.name for v in self.verdicts for m in v.matches]

    @property
    def errors(self) -> List[str]:
        return [f"{v.inspector}: {v.error}" for v in self.verdicts if v.error]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event.event_id,
            "stage": self.event.stage.value,
            "surface": self.event.surface,
            "session_id": self.event.session_id,
            "turn_id": self.event.turn_id,
            "tool_name": self.event.tool_name,
            "tool_use_id": self.event.tool_use_id,
            "decision": self.decision.value,
            "message": self.message,
            "mode": self.mode,
            "enforced": self.enforced,
            "matched": self.matched,
            "errors": self.errors,
            "redactions": self.event.redactions,
            "duration_ms": self.duration_ms,
            "verdicts": [v.as_dict() for v in self.verdicts],
            "at": self.event.created_at,
        }
