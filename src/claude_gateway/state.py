"""The switch: whether the gateway is on, and in which mode.

The switch is a file, not a variable in the running server, for two reasons.
The hook shim reads it without calling the gateway, so "off" costs a hook one
file check. And ``claude-gateway on`` / ``off`` work whether or not the server
is running. The server reads the same file on every hook call, so a change
applies to every Claude session at once.
"""
from __future__ import annotations

import json
import os
import secrets as _secrets
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from . import paths
from .config import MODES, Config


@dataclass
class State:
    enabled: bool = False
    mode: str = "enforce"
    updated_at: float = 0.0


def _write_atomic(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def load(default_mode: str = "enforce") -> State:
    """The saved state. The ``enabled`` flag file is the truth for on/off (it
    is what the shim reads); ``state.json`` remembers the mode."""
    state = State(mode=default_mode)
    try:
        data = json.loads(paths.state_file().read_text(encoding="utf-8"))
        if data.get("mode") in MODES:
            state.mode = data["mode"]
        state.updated_at = float(data.get("updated_at") or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    state.enabled = paths.enabled_flag().exists()
    return state


def save(state: State) -> State:
    paths.ensure_home()
    state.updated_at = time.time()
    _write_atomic(paths.state_file(), json.dumps(asdict(state), indent=2) + "\n")
    flag = paths.enabled_flag()
    if state.enabled:
        _write_atomic(flag, "on\n")
    else:
        try:
            flag.unlink()
        except FileNotFoundError:
            pass
    return state


def set_enabled(enabled: bool, default_mode: str = "enforce") -> State:
    state = load(default_mode)
    state.enabled = enabled
    return save(state)


def set_mode(mode: str, default_mode: str = "enforce") -> State:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    state = load(default_mode)
    state.mode = mode
    return save(state)


def sync_runtime_files(cfg: Config) -> None:
    """Write what the shim reads: where the gateway listens, and whether a
    gateway that is on but unreachable blocks."""
    paths.ensure_home()
    _write_atomic(paths.endpoint_file(), cfg.base_url + "\n")
    flag = paths.fail_closed_flag()
    if cfg.unreachable == "block":
        _write_atomic(flag, "block\n")
    else:
        try:
            flag.unlink()
        except FileNotFoundError:
            pass


def token() -> str:
    """The shared secret between the shim, the CLI, the page and the server.
    Created on first use, owner-only."""
    path = paths.token_file()
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    paths.ensure_home()
    value = _secrets.token_urlsafe(32)
    _write_atomic(path, value + "\n")
    return value


def read_token() -> Optional[str]:
    """The token if one exists; never creates it."""
    try:
        return paths.token_file().read_text(encoding="utf-8").strip() or None
    except OSError:
        return None
