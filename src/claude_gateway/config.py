"""Read ``config.toml`` and ``secrets.env`` from the gateway's folder.

``config.toml`` holds settings and is safe to show anyone. ``secrets.env``
holds tokens, is created with owner-only permissions, and is never printed:
``describe()`` reports only which names are set.
"""
from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from . import paths

MODES = ("enforce", "monitor")
FAIL_MODES = ("open", "closed")

DEFAULT_CONFIG = '''\
# Claude Gateway settings. Tokens do not go here: they go in secrets.env.

[gateway]
host = "127.0.0.1"          # the gateway only ever listens on this machine
port = 8787
mode = "enforce"            # enforce: a failed check blocks.  monitor: check and log, never block
unreachable = "allow"       # allow | block : what Claude does when the gateway is on but not running
plugin_dirs = []            # folders holding your own inspector classes

[redaction]
enabled = true              # replace recognisable secrets before anything leaves this machine
hide_home = true            # write your home folder as ~ in everything a check sees
max_text_chars = 20000      # longest question or answer sent to a check
max_tool_chars = 8000       # longest tool argument or tool result sent to a check

[claude_code]
check_prompts = true        # your question, before the model sees it
check_tool_calls = true     # each tool the model wants to run, before it runs
check_tool_results = false  # each tool result, before the model reads it (adds a check per tool call)
check_answers = true        # the answer, before it is shown
check_tools = "*"           # which tools are checked: "*" for all, or a regular expression on the tool name
hook_timeout_seconds = 25   # how long Claude waits for the gateway on any one check

# Facts sent with every check as context.<name>, for rules that select on them.
[context]
# team = "field-engineering"

# Checks run in the order they are listed here. A block stops the list, so a
# later service never sees traffic an earlier one refused.
[[inspectors]]
name = "agent_observability"
type = "agent_observability"
enabled = true
fail_mode = "closed"        # closed: if this check cannot answer, block.  open: let traffic through
timeout_seconds = 10
controls = "local"          # local: the starter Controls, evaluated on this machine
                            # splunk_ao: the Controls bound to the Agent stream below
                            # off: log only
traces = "file"             # file: write each turn to turns.jsonl on this machine
                            # splunk_ao: log each turn to the Agent stream below, where its evaluators score it
                            # off: no trace
realm = "us1"
project = "Claude Gateway"
stream = "Claude Code"
agent_name = "claude-gateway"

# A second check is one more block. "type" is a built-in name or
# "python.module:ClassName" for your own class (see docs in the README).
#
# [[inspectors]]
# name = "ai_defense"
# type = "my_checks.ai_defense:AIDefenseInspector"
# enabled = true
# fail_mode = "closed"
# timeout_seconds = 5
'''

DEFAULT_SECRETS = '''\
# Tokens for the gateway. Keep this file private (it is created owner-only).
# Lines are NAME=value. Nothing here is ever printed by the gateway.
#
# Observability Cloud API token with the agent_observability_admin capability:
# used to evaluate Controls, and to read the project and Agent stream.
# SPLUNK_AO_O11Y_API_TOKEN=
#
# Observability Cloud ingest token: used to log turns to the Agent stream.
# SPLUNK_AO_O11Y_TOKEN=
'''


class ConfigError(ValueError):
    pass


@dataclass
class InspectorConfig:
    name: str
    type: str
    enabled: bool = True
    #: What happens to traffic when this check cannot answer. Blocking is the
    #: default: a check that is down must not turn into "everything passes".
    fail_mode: str = "closed"
    timeout_seconds: float = 10.0
    #: Stage names this inspector is limited to; empty means every stage it supports.
    stages: List[str] = field(default_factory=list)
    #: Everything else in the block, handed to the inspector as it is.
    settings: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8787
    mode: str = "enforce"
    unreachable: str = "allow"
    redact: bool = True
    max_text_chars: int = 20000
    max_tool_chars: int = 8000
    check_prompts: bool = True
    check_tool_calls: bool = True
    check_tool_results: bool = False
    check_answers: bool = True
    #: "*" or a regular expression matched against the whole tool name.
    check_tools: str = "*"
    hook_timeout_seconds: int = 25
    hide_home: bool = True
    #: Folders added to the import path, for inspectors that are not installed packages.
    plugin_dirs: List[str] = field(default_factory=list)
    context: Dict[str, str] = field(default_factory=dict)
    inspectors: List[InspectorConfig] = field(default_factory=list)
    #: The ``[client_value]`` block as written (client_value/settings.py reads it).
    client_value: Dict[str, Any] = field(default_factory=dict)
    source: Optional[Path] = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def describe(self) -> Dict[str, Any]:
        """A view that is safe to show: no secret values."""
        return {
            "host": self.host, "port": self.port, "mode": self.mode, "unreachable": self.unreachable,
            "redact": self.redact,
            "checks": {"prompts": self.check_prompts, "tool_calls": self.check_tool_calls,
                       "tool_results": self.check_tool_results, "answers": self.check_answers},
            "check_tools": self.check_tools,
            "inspectors": [{"name": i.name, "type": i.type, "enabled": i.enabled,
                            "fail_mode": i.fail_mode, "timeout_seconds": i.timeout_seconds}
                           for i in self.inspectors],
            "source": str(self.source) if self.source else None,
        }


_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
#: Seconds of Claude's wait that are not available to the checks.
_HOOK_OVERHEAD_S = 3
_KNOWN_INSPECTOR_KEYS = {"name", "type", "enabled", "fail_mode", "timeout_seconds", "stages"}
_CONTEXT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def _one_of(value: Any, allowed, what: str) -> str:
    text = str(value).strip().lower()
    if text not in allowed:
        raise ConfigError(f"{what} must be one of {', '.join(allowed)} (got {value!r})")
    return text


def parse(data: Mapping[str, Any], source: Optional[Path] = None) -> Config:
    gw = dict(data.get("gateway") or {})
    red = dict(data.get("redaction") or {})
    cc = dict(data.get("claude_code") or {})
    cfg = Config(source=source)

    cfg.host = str(gw.get("host", cfg.host)).strip()
    if cfg.host not in _LOOPBACK:
        # The gateway sees every prompt and can switch checks off. It is a
        # local tool; refusing a routable address here is the guard.
        raise ConfigError(
            f"gateway.host must be a loopback address (127.0.0.1, localhost or ::1), not {cfg.host!r}")
    cfg.port = int(gw.get("port", cfg.port))
    if not 1024 <= cfg.port <= 65535:
        raise ConfigError(f"gateway.port must be between 1024 and 65535 (got {cfg.port})")
    cfg.mode = _one_of(gw.get("mode", cfg.mode), MODES, "gateway.mode")
    cfg.unreachable = _one_of(gw.get("unreachable", cfg.unreachable), ("allow", "block"), "gateway.unreachable")

    plugin_dirs = gw.get("plugin_dirs", [])
    if not isinstance(plugin_dirs, list):
        raise ConfigError("gateway.plugin_dirs must be a list of folders")
    cfg.plugin_dirs = [str(p) for p in plugin_dirs]

    cfg.redact = bool(red.get("enabled", cfg.redact))
    cfg.hide_home = bool(red.get("hide_home", cfg.hide_home))
    cfg.max_text_chars = int(red.get("max_text_chars", cfg.max_text_chars))
    cfg.max_tool_chars = int(red.get("max_tool_chars", cfg.max_tool_chars))

    cfg.check_prompts = bool(cc.get("check_prompts", cfg.check_prompts))
    cfg.check_tool_calls = bool(cc.get("check_tool_calls", cfg.check_tool_calls))
    cfg.check_tool_results = bool(cc.get("check_tool_results", cfg.check_tool_results))
    cfg.check_answers = bool(cc.get("check_answers", cfg.check_answers))
    cfg.check_tools = str(cc.get("check_tools", cfg.check_tools)).strip() or "*"
    if cfg.check_tools != "*":
        try:
            re.compile(cfg.check_tools)
        except re.error as exc:
            raise ConfigError(f"claude_code.check_tools is not a valid regular expression: {exc}") from exc
    cfg.hook_timeout_seconds = int(cc.get("hook_timeout_seconds", cfg.hook_timeout_seconds))
    if not 2 <= cfg.hook_timeout_seconds <= 600:
        raise ConfigError("claude_code.hook_timeout_seconds must be between 2 and 600")

    for key, value in dict(data.get("context") or {}).items():
        if not _CONTEXT_KEY.match(str(key)):
            raise ConfigError(f"context.{key}: names are letters, digits and underscores")
        if isinstance(value, bool):
            cfg.context[str(key)] = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            cfg.context[str(key)] = str(value)
        else:
            raise ConfigError(f"context.{key}: the value must be text, a number or true/false")

    seen = set()
    for i, block in enumerate(data.get("inspectors") or []):
        if not isinstance(block, Mapping):
            raise ConfigError(f"inspectors[{i}] must be a table")
        kind = str(block.get("type") or "").strip()
        if not kind:
            raise ConfigError(f"inspectors[{i}] needs a type")
        name = str(block.get("name") or kind).strip()
        if name in seen:
            raise ConfigError(f"two inspectors are named {name!r}; names must differ")
        seen.add(name)
        timeout = float(block.get("timeout_seconds", 10.0))
        if not 0.1 <= timeout <= 120:
            raise ConfigError(f"inspector {name!r}: timeout_seconds must be between 0.1 and 120")
        stages = block.get("stages") or []
        if not isinstance(stages, list):
            raise ConfigError(f"inspector {name!r}: stages must be a list")
        cfg.inspectors.append(InspectorConfig(
            name=name, type=kind,
            enabled=bool(block.get("enabled", True)),
            fail_mode=_one_of(block.get("fail_mode", "closed"), FAIL_MODES, f"inspector {name!r} fail_mode"),
            timeout_seconds=timeout,
            stages=[str(s).strip().lower() for s in stages],
            settings={k: v for k, v in block.items() if k not in _KNOWN_INSPECTOR_KEYS},
        ))

    block = data.get("client_value") or {}
    if not isinstance(block, Mapping):
        raise ConfigError("client_value must be a table")
    cfg.client_value = dict(block)
    from .client_value import settings as cv_settings   # validates the block now, not on first use
    cv_settings.parse(cfg.client_value)

    # Claude waits ``hook_timeout_seconds`` for one check. If the checks could
    # together take longer, a slow one would look like "the gateway is not
    # answering" and ``unreachable`` would decide instead of its ``fail_mode``.
    needed = sum(i.timeout_seconds for i in cfg.inspectors if i.enabled)
    budget = cfg.hook_timeout_seconds - _HOOK_OVERHEAD_S
    if needed > budget:
        raise ConfigError(
            f"the enabled checks may take {needed:g}s together, but Claude waits only "
            f"{cfg.hook_timeout_seconds}s ({_HOOK_OVERHEAD_S}s of that is kept for the gateway itself): "
            "raise claude_code.hook_timeout_seconds or lower the checks' timeout_seconds")
    return cfg


def load(path: Optional[Path] = None) -> Config:
    """The config file, or the built-in defaults when there is none yet."""
    path = path or paths.config_file()
    if not path.exists():
        return parse(tomllib.loads(DEFAULT_CONFIG), source=None)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return parse(data, source=path)


def write_defaults() -> List[Path]:
    """Create the folder, ``config.toml`` and ``secrets.env`` if they are missing.
    Never overwrites. Returns what it created."""
    paths.ensure_home()
    created: List[Path] = []
    cfg = paths.config_file()
    if not cfg.exists():
        cfg.write_text(DEFAULT_CONFIG, encoding="utf-8")
        created.append(cfg)
    sec = paths.secrets_file()
    if not sec.exists():
        fd = os.open(sec, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(DEFAULT_SECRETS)
        created.append(sec)
    return created


_ENV_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*\Z")


def load_secrets(path: Optional[Path] = None) -> Dict[str, str]:
    """``NAME=value`` lines from ``secrets.env``, then the process environment
    for the same names (the environment wins). Values are never logged."""
    path = path or paths.secrets_file()
    secrets: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = _ENV_LINE.match(line)
            if not match:
                continue
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value:
                secrets[match.group(1)] = value
    for name in list(secrets) + ["SPLUNK_AO_O11Y_API_TOKEN", "SPLUNK_AO_O11Y_TOKEN", "SPLUNK_AO_CONTROL_TOKEN"]:
        if os.environ.get(name):
            secrets[name] = os.environ[name]
    return secrets


def secrets_file_problem(path: Optional[Path] = None) -> str:
    """Why the secrets file is unsafe to use, or an empty string."""
    path = path or paths.secrets_file()
    if not path.exists():
        return ""
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return f"{path} is readable by other users (mode {mode:o}); run: chmod 600 {path}"
    return ""
