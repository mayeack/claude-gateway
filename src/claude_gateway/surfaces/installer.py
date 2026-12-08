"""Connect Claude Code to the gateway, and disconnect it again.

Connecting means two things:

1. A small shell script, the hook shim, in the gateway's folder. Claude Code
   runs it for each hook event. While the gateway is switched off the shim
   exits at once without calling anything; while it is on, the shim posts the
   event to the gateway on this machine and prints the gateway's answer.

2. One entry per hook event in Claude Code's settings file
   (``~/.claude/settings.json``), each pointing at the shim.

Only entries that point at the shim are ever added or removed. Everything else
in the settings file is left exactly as it is, and a copy of the file is kept
before the first change.
"""
from __future__ import annotations

import json
import os
import shlex
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import paths, state
from ..config import Config

#: What identifies an entry as the gateway's.
MARKER = "claude-gateway-hook"

# (hook event, takes a tool matcher, seconds Claude waits; None = the configured check timeout)
EVENTS: List[Tuple[str, bool, Optional[int]]] = [
    ("SessionStart", False, 5),
    ("UserPromptSubmit", False, None),
    ("PreToolUse", True, None),
    ("PostToolUse", True, None),
    ("PostToolUseFailure", True, 5),
    ("MessageDisplay", False, None),
    ("Stop", False, None),
    ("StopFailure", False, 5),
    ("SessionEnd", False, 3),
]
#: The event that holds an answer back until it has been checked. Left out
#: with ``answer_gate=False`` for a Claude Code that does not know it.
ANSWER_GATE_EVENT = "MessageDisplay"
_STATUS_MESSAGES = {
    "UserPromptSubmit": "Checking your question with Claude Gateway",
    "PreToolUse": "Checking this tool call with Claude Gateway",
}

SHIM = r'''#!/bin/sh
# Claude Gateway hook shim. Written by `claude-gateway install`; do not edit,
# it is replaced on the next install.
#
# Claude Code runs this for a hook event:  claude-gateway-hook <Event> [seconds] [route]
# with the event's JSON on stdin.
#   no route    gateway off -> exit at once, Claude Code carries on untouched
#               gateway on  -> post the event to /hook/<Event>, print its answer
#   route "cv"  the Client Value Assistant folder: always post to
#               /cv/hook/<Event>; when the gateway does not answer, the
#               question, the tool call or the answer is stopped.
H="${CLAUDE_GATEWAY_HOME:-$HOME/.claude-gateway}"
event="${1:-}"
[ -n "$event" ] || exit 0
wait_s="${2:-25}"
route="${3:-}"
if [ "$route" = "cv" ]; then
  path="cv/hook/$event"
else
  [ -f "$H/enabled" ] || exit 0
  path="hook/$event"
fi
endpoint=""
[ -r "$H/endpoint" ] && IFS= read -r endpoint < "$H/endpoint"
[ -n "$endpoint" ] || endpoint="http://127.0.0.1:8787"
curl_bin=/usr/bin/curl
[ -x "$curl_bin" ] || curl_bin=curl
out=$("$curl_bin" --silent --fail --noproxy '*' --connect-timeout 2 --max-time "$wait_s" \
  -H "Content-Type: application/json" -H @"$H/hook-headers" \
  --data-binary @- "$endpoint/$path" 2>/dev/null)
code=$?
if [ "$code" -eq 0 ]; then
  [ -n "$out" ] && printf '%s' "$out"
  exit 0
fi
# The gateway did not answer.
if [ "$route" = "cv" ]; then
  case "$event" in
    UserPromptSubmit|PreToolUse)
      echo "Claude Gateway is not answering, so the Client Value Assistant cannot check this. Start it with 'claude-gateway start'." >&2
      exit 2 ;;
    MessageDisplay)
      printf '%s' '{"hookSpecificOutput":{"hookEventName":"MessageDisplay","displayContent":"[Claude Gateway is not answering, so this answer is withheld. Start it with: claude-gateway start]"}}'
      exit 0 ;;
  esac
  exit 0
fi
if [ -f "$H/fail-closed" ]; then
  case "$event" in
    UserPromptSubmit|PreToolUse)
      echo "Claude Gateway is on but not answering, and it is set to block when that happens. Start it with 'claude-gateway start', or switch it off with 'claude-gateway off'." >&2
      exit 2 ;;
    MessageDisplay)
      printf '%s' '{"hookSpecificOutput":{"hookEventName":"MessageDisplay","displayContent":"[Claude Gateway is on but not answering, so this answer is withheld. Start it with: claude-gateway start]"}}'
      exit 0 ;;
  esac
fi
exit 0
'''


def default_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def write_shim() -> Path:
    """Write the shim and the header file it sends, both owner-only."""
    paths.ensure_home()
    shim = paths.shim_file()
    shim.parent.mkdir(parents=True, exist_ok=True)
    _write(shim, SHIM, 0o700)
    _write(paths.hook_headers_file(), f"X-Claude-Gateway-Token: {state.token()}\n", 0o600)
    return shim


def _write(path: Path, text: str, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and MARKER in str(handler.get("command") or "")


def hook_entries(cfg: Config, shim: Path, *, answer_gate: bool = True, route: str = "") -> Dict[str, Dict[str, Any]]:
    """The settings entry for each hook event. ``route="cv"`` sends them to
    the Client Value routes (the folder's own settings file)."""
    entries: Dict[str, Dict[str, Any]] = {}
    for event, takes_matcher, fixed in EVENTS:
        if event == ANSWER_GATE_EVENT and not answer_gate:
            continue
        wait = fixed if fixed is not None else cfg.hook_timeout_seconds
        handler: Dict[str, Any] = {
            "type": "command",
            # Shell form on purpose: every Claude Code version runs it the same way.
            "command": f"{shlex.quote(str(shim))} {event} {max(1, wait - 1)}" + (f" {route}" if route else ""),
            "timeout": wait,
        }
        if event in _STATUS_MESSAGES:
            handler["statusMessage"] = _STATUS_MESSAGES[event]
        entry: Dict[str, Any] = {"hooks": [handler]}
        if takes_matcher:
            entry = {"matcher": "*", "hooks": [handler]}
        entries[event] = entry
    return entries


def _load(settings_path: Path) -> Dict[str, Any]:
    if not settings_path.exists():
        return {}
    text = settings_path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{settings_path} does not hold a JSON object")
    return data


def _strip_ours(settings: Dict[str, Any]) -> int:
    """Remove the gateway's handlers. Returns how many were removed."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                kept_groups.append(group)
                continue
            kept = [h for h in handlers if not _is_ours(h)]
            removed += len(handlers) - len(kept)
            if kept:
                kept_groups.append({**group, "hooks": kept})
            elif len(handlers) == 0:
                kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if not hooks:
        del settings["hooks"]
    return removed


def _backup(settings_path: Path) -> Optional[Path]:
    if not settings_path.exists():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = settings_path.with_name(f"{settings_path.name}.before-claude-gateway-{stamp}")
    backup.write_bytes(settings_path.read_bytes())
    os.chmod(backup, stat.S_IMODE(settings_path.stat().st_mode))
    return backup


def _save(settings_path: Path, settings: Dict[str, Any]) -> None:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(settings_path.stat().st_mode) if settings_path.exists() else 0o600
    _write(settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n", mode)


def status(settings_path: Optional[Path] = None) -> Dict[str, Any]:
    """Which hook events point at the gateway. Reads only."""
    settings_path = settings_path or default_settings_path()
    try:
        settings = _load(settings_path)
    except (OSError, ValueError) as exc:
        return {"settings": str(settings_path), "installed": [], "missing": [e for e, _, _ in EVENTS],
                "error": f"{type(exc).__name__}: {exc}"}
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    installed = []
    for event, _, _ in EVENTS:
        groups = hooks.get(event) or []
        if any(_is_ours(h) for g in groups if isinstance(g, dict) for h in (g.get("hooks") or [])):
            installed.append(event)
    return {"settings": str(settings_path), "installed": installed,
            "missing": [e for e, _, _ in EVENTS if e not in installed],
            "hooks_disabled": bool(settings.get("disableAllHooks")),
            "shim": str(paths.shim_file()), "shim_present": paths.shim_file().exists()}


def install(cfg: Config, settings_path: Optional[Path] = None, *, dry_run: bool = False,
            answer_gate: bool = True) -> Dict[str, Any]:
    """Point Claude Code's hooks at the shim. Safe to run again."""
    settings_path = settings_path or default_settings_path()
    settings = _load(settings_path)
    before = json.dumps(settings, sort_keys=True)
    _strip_ours(settings)
    shim = paths.shim_file()
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{settings_path}: \"hooks\" is not an object")
    entries = hook_entries(cfg, shim, answer_gate=answer_gate)
    for event, entry in entries.items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{settings_path}: hooks.{event} is not a list")
        groups.append(entry)
    changed = json.dumps(settings, sort_keys=True) != before
    report: Dict[str, Any] = {"settings": str(settings_path), "events": list(entries), "changed": changed,
                              "dry_run": dry_run, "backup": None, "shim": str(shim)}
    if dry_run:
        report["would_write"] = settings.get("hooks")
        return report
    write_shim()
    state.sync_runtime_files(cfg)
    if changed:
        backup = _backup(settings_path)
        report["backup"] = str(backup) if backup else None
        _save(settings_path, settings)
    return report


def uninstall(settings_path: Optional[Path] = None, *, dry_run: bool = False) -> Dict[str, Any]:
    """Remove the gateway's hook entries. Everything else stays."""
    settings_path = settings_path or default_settings_path()
    settings = _load(settings_path)
    removed = _strip_ours(settings)
    report: Dict[str, Any] = {"settings": str(settings_path), "removed": removed, "dry_run": dry_run,
                              "backup": None}
    if dry_run or not removed:
        return report
    backup = _backup(settings_path)
    report["backup"] = str(backup) if backup else None
    _save(settings_path, settings)
    return report
