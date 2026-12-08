"""The gateway's own record of what it decided.

Two files in the gateway's folder, both owner-only, both capped in size:

- ``decisions.jsonl``: one line per check (stage, decision, which rule, how long).
- ``turns.jsonl``: one line per finished turn (written by the file trace sink).

The last few hundred decisions are also kept in memory for the status page.
Text in here has already been through redaction; previews are short.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from . import paths
from .events import Outcome, Stage

logger = logging.getLogger("claude_gateway.journal")

_MAX_BYTES = 5 * 1024 * 1024
_PREVIEW_CHARS = 160


def append_jsonl(path: Path, record: Dict[str, Any], *, max_bytes: int = _MAX_BYTES) -> None:
    """Append one line, owner-only. When the file passes ``max_bytes`` it is
    moved to ``<name>.1`` (replacing the previous one) and started again."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def preview(text: str, limit: int = _PREVIEW_CHARS) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _subject(outcome: Outcome) -> str:
    event = outcome.event
    if event.stage in (Stage.TOOL_CALL, Stage.TOOL_RESULT):
        try:
            args = json.dumps(event.tool_input, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            args = str(event.tool_input)
        return preview(f"{event.tool_name} {args}")
    return preview(event.text)


class Journal:
    def __init__(self, keep: int = 500, path: Optional[Path] = None) -> None:
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()
        self._path = path
        self.counts: Dict[str, int] = {}
        self.started_at = time.time()

    @property
    def path(self) -> Path:
        return self._path or paths.decisions_file()

    def record(self, outcome: Outcome) -> Dict[str, Any]:
        entry = outcome.as_dict()
        entry["subject"] = _subject(outcome)
        # The page and the file need the summary, not every inspector's detail.
        entry["verdicts"] = [
            {"inspector": v["inspector"], "decision": v["decision"], "error": v["error"],
             "fail_closed": v["fail_closed"], "duration_ms": v["duration_ms"],
             "matches": [{"name": m["name"], "action": m["action"]} for m in v["matches"]]}
            for v in entry["verdicts"]
        ]
        with self._lock:
            self._recent.append(entry)
            key = entry["decision"] if entry["enforced"] else f"monitor_{entry['decision']}"
            self.counts[key] = self.counts.get(key, 0) + 1
            self.counts["checks"] = self.counts.get("checks", 0) + 1
        try:
            append_jsonl(self.path, entry)
        except OSError as exc:
            logger.warning("could not write %s: %s", self.path, exc)
        return entry

    def recent(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        return list(reversed(items[-limit:]))

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            return {"since": self.started_at, **self.counts}
