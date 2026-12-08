"""Where the gateway keeps its files.

Everything lives in one folder, ``~/.claude-gateway`` unless
``CLAUDE_GATEWAY_HOME`` says otherwise (the tests point it at a temp folder).
"""
from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    override = os.environ.get("CLAUDE_GATEWAY_HOME")
    return Path(override).expanduser() if override else Path.home() / ".claude-gateway"


def ensure_home() -> Path:
    h = home()
    h.mkdir(parents=True, exist_ok=True)
    try:
        h.chmod(0o700)
    except OSError:
        pass
    return h


def config_file() -> Path:
    return home() / "config.toml"


def secrets_file() -> Path:
    return home() / "secrets.env"


def state_file() -> Path:
    return home() / "state.json"


def enabled_flag() -> Path:
    """Exists while the gateway is switched on. The hook shim tests for it, so
    a gateway that is switched off costs a hook nothing but a file check."""
    return home() / "enabled"


def fail_closed_flag() -> Path:
    """Exists when a gateway that is on but unreachable must block."""
    return home() / "fail-closed"


def endpoint_file() -> Path:
    return home() / "endpoint"


def token_file() -> Path:
    return home() / "token"


def hook_headers_file() -> Path:
    """The token as a ready-made HTTP header line, so the shim can hand curl a
    file instead of putting the token on a command line."""
    return home() / "hook-headers"


def pid_file() -> Path:
    return home() / "gateway.pid"


def log_file() -> Path:
    return home() / "gateway.log"


def decisions_file() -> Path:
    return home() / "decisions.jsonl"


def turns_file() -> Path:
    return home() / "turns.jsonl"


def shim_file() -> Path:
    return home() / "bin" / "claude-gateway-hook"
