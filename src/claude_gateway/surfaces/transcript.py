"""Read token counts for a turn from Claude Code's session transcript.

Hooks do not report how many tokens a turn used, and Agent Observability wants
that on the model span. The session transcript does carry it: every assistant
line has the model name and the API's usage numbers. This reads the lines
written since the turn began and adds them up.

Best effort by design. Claude Code does not promise the transcript is complete
the moment a turn ends, so the gateway waits a moment first and treats a
missing file, a missing line or an odd shape as "no numbers".
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

_TAIL_BYTES = 8 * 1024 * 1024
_SLACK_S = 2.0


def _roots() -> List[Path]:
    """Where Claude Code keeps session transcripts: ``~/.claude``, or the
    folder ``CLAUDE_CONFIG_DIR`` names when Claude Code is told to use another."""
    roots = [Path.home() / ".claude"]
    elsewhere = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if elsewhere:
        roots.append(Path(elsewhere).expanduser())
    return roots


def _allowed(path: Path) -> bool:
    """Only session transcripts inside Claude Code's own folder are ever
    opened, whatever a hook payload says."""
    try:
        resolved = path.expanduser().resolve()
        roots = [root.resolve() for root in _roots()]
    except OSError:
        return False
    return resolved.suffix == ".jsonl" and any(root in resolved.parents for root in roots)


def _epoch(stamp: Any) -> float:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def usage_since(transcript_path: str, since_epoch: float) -> Tuple[str, Dict[str, int]]:
    """``(model, usage)`` for assistant messages written at or after
    ``since_epoch``. ``usage`` is empty when nothing could be read."""
    if not transcript_path:
        return "", {}
    path = Path(transcript_path)
    if not _allowed(path):
        return "", {}
    try:
        with path.expanduser().open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            if size > _TAIL_BYTES:
                handle.readline()                  # drop the line the seek landed inside
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "", {}
    per_message: Dict[str, Dict[str, Any]] = {}
    model = ""
    for line in lines:
        if '"assistant"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant" or _epoch(entry.get("timestamp")) < since_epoch - _SLACK_S:
            continue
        message = entry.get("message") or {}
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        # One API message is written as several lines; the last one is complete.
        per_message[str(message.get("id") or len(per_message))] = usage
        if isinstance(message.get("model"), str) and message["model"] and not message["model"].startswith("<"):
            model = message["model"]
    if not per_message:
        return model, {}

    def total(key: str) -> int:
        return sum(int(u.get(key) or 0) for u in per_message.values())

    def one_hour(u: Dict[str, Any]) -> int:
        split = u.get("cache_creation")
        return int(split.get("ephemeral_1h_input_tokens") or 0) if isinstance(split, dict) else 0

    def prompt(u: Dict[str, Any]) -> int:
        return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                 "cache_creation_input_tokens"))

    cache_read, cache_new = total("cache_read_input_tokens"), total("cache_creation_input_tokens")
    return model, {
        # Everything the model read: fresh input plus what came from or went to the cache.
        "input_tokens": total("input_tokens") + cache_read + cache_new,
        "output_tokens": total("output_tokens"),
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_new,
        # The part of the cache writes at the one-hour rate (Claude Code's), the rest at the five-minute one.
        "cache_creation_1h_input_tokens": sum(one_hour(u) for u in per_message.values()),
        # The longest prompt of any one call: some models charge more above a prompt length.
        "max_prompt_tokens": max(prompt(u) for u in per_message.values()),
        "api_calls": len(per_message),
    }
