"""A Client Value turn's Agent Observability trace, built by the assistant's code.

The assistant builds a turn's spans from the turn's event (``_build_turn`` in
its ``backend/agent_observability.py``): a ``chat_turn`` workflow span, one span
per SharePoint call (a read is a retriever span holding its excerpt), the agent
and LLM spans (the LLM step's input is the client files block, then the
question), and one control span per Control verdict. Claude's turn is handed
to that same function, so its trace has the assistant's shape and metadata:

- the one model step is Claude's answer, with Claude's real model and tokens;
- a corrected answer adds the assistant's ``correction`` step (no model, the
  answer as delivered), and the draft stays on the model step;
- a question the input Control refused, or a consultant with no client, has
  the assistant's ``input_control_refusal`` step, which names no model.

The trace goes to project "PseudoCo Assistant", Agent stream "Client Value".
"""
from __future__ import annotations

from typing import Any, Dict, List

from .events import AGENT_NAME, chat_event, error_event
from .turn import CVTurn

CORRECTION_NAME = "clientvalue_agent_control_correction"


def log_data(turn: CVTurn, controls_agent: str) -> Dict[str, Any]:
    """What the assistant's ``_build_turn`` reads for this turn."""
    data = error_event(turn) if turn.outcome == "error" else chat_event(turn, controls_agent)
    if turn.outcome == "error":
        data.setdefault("input_messages", list(turn.history) + [{"role": "user", "content": turn.question}])
        data.setdefault("output_messages", [{"role": "assistant", "content": turn.error_message}])
        data.setdefault("client_operation_duration", round((turn.ended_at - turn.started_at), 4))
        verdicts = turn.verdicts()
        if verdicts:
            data["agent_control_verdicts"] = [v.record(controls_agent) for v in verdicts]
    if turn.files is not None and turn.files.calls:
        fields = turn.files.fields()
        data["sharepoint_calls"] = {"files_returned": fields["files_returned"],
                                    "file_sensitivity_max": fields["file_sensitivity_max"],
                                    "retrieved_chars": fields["retrieved_chars"],
                                    "calls": [dict(c) for c in turn.files.calls]}
    data["agent_trace"] = agent_trace(turn)
    return data


def agent_trace(turn: CVTurn) -> List[Dict[str, Any]]:
    """The model steps: none when the question never reached Claude."""
    if turn.outcome == "block" and turn.block_stage == "prompt":
        return []
    usage = turn.usage or {}
    duration_ms = round(max(0.0, (turn.ended_at or turn.started_at) - turn.started_at) * 1000, 1)
    written = turn.draft or turn.answer
    steps: List[Dict[str, Any]] = [{
        "name": AGENT_NAME, "role": "synthesizer", "model": turn.model or None,
        "input_tokens": int(usage.get("input_tokens") or 0), "output_tokens": int(usage.get("output_tokens") or 0),
        "output_tokens_cached": 0, "output_tokens_uncached": int(usage.get("output_tokens") or 0),
        "output_text": written or turn.error_message or "", "status": "error" if turn.outcome == "error" else "ok",
        "duration_ms": duration_ms}]
    if turn.draft:
        steps.append({"name": CORRECTION_NAME, "role": "correction", "model": None, "input_tokens": 0,
                      "output_tokens": 0, "output_tokens_cached": 0, "output_tokens_uncached": 0,
                      "output_text": turn.shown, "status": "ok", "duration_ms": turn.correction_ms})
    return steps


class TraceBuilder:
    """``builder(lg, rec)`` for ``SplunkAOSink``: ``rec`` is ``log_data``."""

    def __init__(self, module: Any) -> None:
        self._build = module._build_turn
        self._error = getattr(module, "TurnEmitError", RuntimeError)

    def __call__(self, lg: Any, rec: Dict[str, Any]) -> None:
        self._build(lg, rec)
