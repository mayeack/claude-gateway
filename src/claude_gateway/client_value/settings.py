"""The ``[client_value]`` block of config.toml.

Nothing secret is here. The Duo keys live in secrets.env:

    DUO_API_HOST          the Duo tenant's API hostname (shared by its applications)
    DUO_ADMIN_IKEY        read-only Admin API application (the assistant's "PseudoCo Lab: Status")
    DUO_ADMIN_SKEY
    CLAUDE_DUO_CLIENT_ID  Web SDK application "Claude Client Value: Sign-in"
    CLAUDE_DUO_CLIENT_SECRET

and the Splunk collector address and token in ``hec_file`` (a JSON file with
``hec_url`` and ``hec_token``, owner-only).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Mapping, Tuple

from ..config import ConfigError

SECRET_NAMES = ("DUO_API_HOST", "DUO_ADMIN_IKEY", "DUO_ADMIN_SKEY", "CLAUDE_DUO_CLIENT_ID",
                "CLAUDE_DUO_CLIENT_SECRET")
#: The names copied from the assistant's settings file by ``claude-gateway client-value keys``.
FROM_ASSISTANT = ("DUO_API_HOST", "DUO_ADMIN_IKEY", "DUO_ADMIN_SKEY")

_USERNAME = re.compile(r"[a-z0-9][a-z0-9._@+-]{0,127}\Z")
_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{1,63}\Z")
#: off: the model path passes every call through unchanged. monitor: it
#: records what it would have swapped and swaps nothing. on: it swaps.
ROUTING_MODES = ("off", "monitor", "on")
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+\Z")

DEFAULT_BLOCK = '''
# Claude as the Client Value Assistant (claude-gateway client-value --help).
[client_value]
enabled = false
assistant_dir = "/Applications/DemoBot"    # the PseudoCo Assistant checkout whose rules are reused
username = ""                              # your Duo username, e.g. "michael.yeack"
redirect_uri = "http://localhost:8787/cv/duo/callback"
session_hours = 12                         # how long a Duo sign-in lasts
realm = "us1"
project = "PseudoCo Assistant"
stream = "Client Value"
agent_name = "claude-client-value-agent"
traces = "splunk_ao"                       # splunk_ao | file | off
events = "hec"                             # hec | file | off
hec_file = "~/.pseudoco-lab5/clientvalue/cloud-collector.json"
hec_index = "client_value"
splunk_url = ""                            # the status page's Splunk link (empty: the Client Value app on the collector's stack)
ao_url = ""                                # the status page's Agent Observability link (empty: Observability Cloud for the realm)
controls_fail_open = true                  # as the assistant: an evaluation that cannot be made lets the turn through
# Model routing (`claude-gateway claude` runs the folder with its model calls through the gateway):
# a question that matches a Control named route_prefix... is answered by route_to.
routing = "off"                            # off | monitor (log what would be swapped) | on
route_from = ["claude-opus-5-5", "claude-fable-5-2"]
route_to = "claude-haiku-5-5"
route_prefix = "gateway-route-haiku-"
'''


@dataclass
class ClientValueSettings:
    enabled: bool = False
    assistant_dir: str = "/Applications/DemoBot"
    username: str = ""
    redirect_uri: str = "http://localhost:8787/cv/duo/callback"
    session_hours: float = 12.0
    realm: str = "us1"
    project: str = "PseudoCo Assistant"
    stream: str = "Client Value"
    agent_name: str = "claude-client-value-agent"
    #: The Controls of the stream are scoped to this llm step (the assistant's).
    step_name: str = "complete_chat"
    traces: str = "splunk_ao"
    events: str = "hec"
    hec_file: str = "~/.pseudoco-lab5/clientvalue/cloud-collector.json"
    hec_index: str = "client_value"
    #: Seconds a Duo answer about the user's groups is reused; the assistant's 10 s.
    groups_ttl_seconds: float = 10.0
    #: How long the last groups Duo gave are kept while Duo cannot be asked; the assistant's 10 minutes.
    groups_grace_seconds: float = 600.0
    #: The tool server's name in the folder's .mcp.json.
    mcp_server: str = "client-files"
    #: What a Controls evaluation that cannot be made does: the assistant's
    #: GALILEO_AGENT_CONTROL_FAIL_OPEN, true by default (let the turn through).
    controls_fail_open: bool = True
    #: The status page's links. Empty: the Client Value app's Home on the Splunk Cloud stack the
    #: collector file points at, and Splunk Observability Cloud for the realm.
    splunk_url: str = ""
    ao_url: str = ""
    #: Model routing (model_path.py). Off when built: every call passes through unchanged.
    routing: str = "off"
    #: The models a flagged question is moved from (a requested model that starts with one of these).
    route_from: Tuple[str, ...] = ("claude-opus-5-5", "claude-fable-5-2")
    route_to: str = "claude-haiku-5-5"
    #: A matched Control whose name starts with this marks the question for route_to.
    route_prefix: str = "gateway-route-haiku-"
    #: Where the model path sends Claude Code's calls.
    model_upstream: str = "https://api.anthropic.com"
    #: A CA file trusted on top of the default ones, for a network that inspects TLS
    #: (empty: NODE_EXTRA_CA_CERTS or SSL_CERT_FILE from the environment, if set).
    model_ca_file: str = ""
    problems: List[str] = field(default_factory=list)

    @property
    def pack_dir(self) -> Path:
        return Path(self.assistant_dir).expanduser() / "backend" / "data" / "client_sites"

    @property
    def hec_path(self) -> Path:
        return Path(self.hec_file).expanduser()

    def tool_prefix(self) -> str:
        return f"mcp__{self.mcp_server}__"

    def describe(self) -> Mapping[str, Any]:
        return {"enabled": self.enabled, "assistant_dir": self.assistant_dir, "username": self.username,
                "redirect_uri": self.redirect_uri, "session_hours": self.session_hours, "realm": self.realm,
                "project": self.project, "stream": self.stream, "agent_name": self.agent_name,
                "step_name": self.step_name, "traces": self.traces, "events": self.events,
                "hec_file": self.hec_file, "hec_index": self.hec_index, "mcp_server": self.mcp_server,
                "controls_fail_open": self.controls_fail_open, "routing": self.routing,
                "route_from": list(self.route_from), "route_to": self.route_to, "route_prefix": self.route_prefix,
                "model_upstream": self.model_upstream, "model_ca_file": self.model_ca_file,
                "splunk_url": self.splunk_url, "ao_url": self.ao_url}


def parse(block: Mapping[str, Any]) -> ClientValueSettings:
    s = ClientValueSettings()
    if not block:
        return s
    s.enabled = bool(block.get("enabled", s.enabled))
    s.controls_fail_open = bool(block.get("controls_fail_open", s.controls_fail_open))
    for name in ("assistant_dir", "redirect_uri", "realm", "project", "stream", "agent_name", "step_name",
                 "hec_file", "hec_index", "mcp_server"):
        if name in block:
            setattr(s, name, str(block[name]).strip())
    s.username = str(block.get("username", s.username)).strip().lower()
    if s.username and not _USERNAME.match(s.username):
        raise ConfigError(f"client_value.username {s.username!r} is not a Duo username")
    s.session_hours = float(block.get("session_hours", s.session_hours))
    if not 0.25 <= s.session_hours <= 24:
        raise ConfigError("client_value.session_hours must be between 0.25 and 24")
    s.groups_ttl_seconds = float(block.get("groups_ttl_seconds", s.groups_ttl_seconds))
    s.groups_grace_seconds = float(block.get("groups_grace_seconds", s.groups_grace_seconds))
    s.traces = str(block.get("traces", s.traces)).strip().lower()
    if s.traces not in ("splunk_ao", "file", "off"):
        raise ConfigError("client_value.traces must be splunk_ao, file or off")
    s.events = str(block.get("events", s.events)).strip().lower()
    if s.events not in ("hec", "file", "off"):
        raise ConfigError("client_value.events must be hec, file or off")
    if not s.redirect_uri.startswith(("http://localhost:", "http://127.0.0.1:", "https://")):
        raise ConfigError("client_value.redirect_uri must be this machine's address or an https address")
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", s.mcp_server):
        raise ConfigError("client_value.mcp_server: letters, digits, - and _ only")
    s.routing = str(block.get("routing", s.routing)).strip().lower()
    if s.routing not in ROUTING_MODES:
        raise ConfigError("client_value.routing must be off, monitor or on")
    if "route_from" in block:
        raw = block["route_from"]
        if not isinstance(raw, list):
            raise ConfigError("client_value.route_from must be a list of model names")
        s.route_from = tuple(str(m).strip().lower() for m in raw if str(m).strip())
    for name in ("splunk_url", "ao_url"):
        if name in block:
            value = str(block[name]).strip()
            if value and not value.startswith("https://"):
                raise ConfigError(f"client_value.{name} must be an https address")
            setattr(s, name, value)
    for name in ("route_to", "route_prefix", "model_upstream", "model_ca_file"):
        if name in block:
            setattr(s, name, str(block[name]).strip())
    s.route_to = s.route_to.lower()
    for model in (s.route_to, *s.route_from):
        if not _MODEL.match(model):
            raise ConfigError(f"client_value: {model!r} is not a model name")
    if s.route_to in s.route_from:
        raise ConfigError("client_value.route_to cannot also be in route_from")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", s.route_prefix):
        raise ConfigError("client_value.route_prefix: letters, digits, '.', '-' and '_' only")
    s.model_upstream = s.model_upstream.rstrip("/")
    if not s.model_upstream.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
        raise ConfigError("client_value.model_upstream must be an https address (or this machine, for tests)")
    return s


def valid_api_host(value: str) -> bool:
    return bool(_HOST.match(value.strip().lower()))
