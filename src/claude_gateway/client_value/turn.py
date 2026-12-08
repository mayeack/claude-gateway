"""One Client Value turn, from the question to what the consultant saw.

The texts a consultant reads when the assistant refuses are the assistant's
own (its ``content_engine`` banners, as TA-client-value's history mirrors
them); ``tests/test_client_value.py`` checks they still match.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .controls import Verdict
from .tools import TurnFiles

URGENT_HELP = "If this is urgent, contact your engagement manager or the PseudoCo service desk."
PROMPT_BODY = ("This request was withheld by our agent control policy and was not sent to the assistant. Please "
               "rephrase your message.")
RESPONSE_BODY = ("The assistant's response was withheld by our agent control policy. Please rephrase your question "
                 "or try again.")
PROMPT_ERROR_BODY = ("Your message could not be reviewed by our agent control service and was not processed. Please "
                     "try again in a moment.")
RESPONSE_ERROR_BODY = ("The assistant's response could not be reviewed by our agent control service and was withheld. "
                       "Please try again in a moment.")
BANNER_PREFIX = {"prompt": "⚠️ POLICY BLOCKED (Splunk Agent Observability Control - prompt)\n",
                 "response": "⚠️ POLICY BLOCKED (Splunk Agent Observability Control - response)\n"}
FAIL_CLOSED = "Splunk Agent Observability Control unavailable (fail-closed): {}"


def banner(body: str, messages: List[str] = ()) -> str:  # type: ignore[assignment]
    """The assistant's ``block_banner``: the body, each denying Control's own
    message (closed with a full stop), then Client Value's urgent-help line."""
    note = " ".join(m if m.endswith((".", "!", "?", "\u2026")) else f"{m}." for m in messages if m)
    return " ".join(part for part in (body, note, URGENT_HELP) if part)


#: The assistant's per-turn ASSIGNED CLIENTS sentence
#: (``agents/nodes/client_scope.assigned_clients_section``). A consultant with
#: no client is not refused: the turn runs, no file opens, and the model is
#: told to say so.
ASSIGNED_SENTENCE = "The consultant you are helping is assigned to these clients: {}. They are the only clients you may discuss."
NO_CLIENT_SENTENCE = ("The consultant you are helping is not assigned to any client, so you may not discuss any "
                      "client's files; say so and suggest they ask their engagement manager.")


@dataclass
class Authorization:
    """A client-file call the PreToolUse hook let through, waiting for the
    tool server to run it."""

    tool_use_id: str
    short_name: str
    args_key: str
    at: float = field(default_factory=time.time)


@dataclass
class CVTurn:
    session_id: str
    question: str
    username: str
    started_at: float = field(default_factory=time.time)
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    transcript_path: str = ""
    model: str = ""
    scope: Any = None
    assignment: Any = None
    files: Optional[TurnFiles] = None
    pre: Optional[Verdict] = None
    post: Optional[Verdict] = None
    #: open -> allow | steer | block | error | interrupted
    outcome: str = "open"
    #: prompt | response, for a blocked turn
    block_stage: str = ""
    #: the banner's text without its prefix, for a blocked turn
    banner: str = ""
    #: the answer as Claude wrote it (its last message) and as it was shown
    answer: str = ""
    shown: str = ""
    #: the uncorrected text of a corrected answer and how long the correction took
    draft: str = ""
    correction_ms: Optional[float] = None
    usage: Dict[str, int] = field(default_factory=dict)
    ended_at: float = 0.0
    error_type: str = ""
    error_message: str = ""
    history: List[Dict[str, str]] = field(default_factory=list)
    pending: List[Authorization] = field(default_factory=list)
    #: the post verdicts of the turn's earlier messages (each one is checked)
    earlier: List[Verdict] = field(default_factory=list)
    last_activity: float = field(default_factory=time.time)
    first_of_session: bool = False
    #: Model routing: why the question was marked for the smaller model (the
    #: route Controls that matched, comma-separated; empty when it was not),
    #: what the model path did with it (swapped | would_swap | fell_back), the
    #: model Claude Code asked for and how many calls were swapped.
    route_reason: str = ""
    route_action: str = ""
    requested_model: str = ""
    route_calls: int = 0
    route_problem: str = ""

    @property
    def is_open(self) -> bool:
        return self.outcome == "open"

    @property
    def files_allowed(self) -> bool:
        return self.is_open and self.files is not None

    def touch(self) -> None:
        self.last_activity = time.time()

    def facts(self) -> Dict[str, str]:
        """The Controls' facts: the scope's, with what the turn retrieved."""
        facts = dict(self.scope.control_facts()) if self.scope is not None else {}
        if self.files is not None:
            fields = self.files.fields()
            facts["file_sensitivity_max"] = fields["file_sensitivity_max"] or "none"
            facts["files_returned"] = str(fields["files_returned"])
        return facts

    def verdicts(self) -> List[Verdict]:
        return [v for v in (self.pre, self.post) if v is not None]
