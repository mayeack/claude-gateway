"""``claude-gateway client-value ...``: set up and run Claude as the Client Value Assistant.

    keys            copy the Duo keys into secrets.env (you run it; nothing is shown)
    find-duo-user   read-only: look a user up in Duo by username or email
    setup-folder    write the Client Value Assistant folder (hooks, tools, instructions)
    mcp             the folder's client-files tool server (Claude Code starts it)
    status          sign-in, Controls, events and traces of the running gateway
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import shlex
import string
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import config, paths
from ..surfaces import installer
from . import settings as cv_settings

DEFAULT_FOLDER = Path.home() / "Client Value Assistant"
_ENV_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*\Z")

#: Claude Code's own tools, switched off in the folder (a name Claude Code
#: does not know only draws a warning). ToolSearch stays: it loads the
#: client-file tools when Claude Code defers them.
BUILT_IN_TOOLS = (
    "Agent", "AskUserQuestion", "Bash", "BashOutput", "CronCreate", "CronDelete", "CronList", "Edit",
    "EnterPlanMode", "EnterWorktree", "ExitPlanMode", "ExitWorktree", "Glob", "Grep", "KillShell",
    "ListAgents", "ListMcpResourcesTool", "LS", "Monitor", "MultiEdit", "NotebookEdit", "NotebookRead",
    "PushNotification", "Read", "ReadMcpResourceTool", "RemoteTrigger", "ReportFindings", "ScheduleWakeup",
    "SendMessage", "SendUserFile", "Skill", "SlashCommand", "Task", "TaskCreate", "TaskGet", "TaskList",
    "TaskOutput", "TaskStop", "TaskUpdate", "TodoWrite", "WebFetch", "WebSearch", "Workflow", "Write",
    # Tools the desktop app's sessions add: artifacts (about 28,000 tokens of
    # definitions on every model call), plugins, skills and the inbox.
    "Artifact", "ArtifactCheck", "ArtifactComments", "ArtifactData", "DesignSync", "FetchInboxMessage", "ListPlugins", "ListSkills", "McpTaskCheck", "ReadNotifications",
    "SearchPlugins", "SearchSkills", "SendToProject", "SendToProjectContext", "SuggestPluginInstall",
    "SuggestSkills",
)

#: Characters an MCP server name may use (letters, digits, hyphens, underscores).
_SERVER_CHARS = string.ascii_letters + string.digits + "-_"


def other_mcp_denies(server: str, depth: int = 3) -> List[str]:
    """Deny rules that take every other MCP server's tools out of Claude's context.

    In the Code tab a folder session still gets the desktop app's own tools
    (browser pane, artifacts, task list, connectors...): about 40,000 tokens of
    definitions on every model call, 83,000 tokens a call in all (first real run,
    2026-12-07). ``allowedMcpServers`` does not reach the app's in-process
    servers, and a deny rule beats the folder's allow rule, so ``mcp__*`` would
    take the client-file tools too. Deny globs only support ``*``, so these cover
    every tool-name prefix that leaves ``mcp__<server>`` within ``depth``
    characters: ``mcp__a*``, ``mcp__ca*``, ``mcp__cla*``... A server whose name
    starts with the same ``depth`` characters keeps its tools in context; the
    PreToolUse hook still refuses every call to them, so this only saves tokens.
    """
    rules: List[str] = []
    for i in range(min(depth, len(server))):
        rules += [f"mcp__{server[:i]}{ch}*" for ch in _SERVER_CHARS if ch != server[i]]
    return rules
#: Tools the folder's PreToolUse hook lets through unasked: loading a tool's
#: schema is not a tool call. The hook refuses everything else that is not a
#: client-file tool, so a tool missing from the list above is still refused.

from .instructions import ASSISTANT_PROMPT, FOLDER_README, OLD_CLAUDE_MD_HEAD  # noqa: E402,F401


# ------------------------------------------------------------- secrets file
def _read_env(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if match:
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out[match.group(1)] = value
    return out


def set_secrets(values: Dict[str, str], path: Optional[Path] = None) -> List[str]:
    """Write ``NAME=value`` lines into secrets.env, replacing a name's old line
    and keeping every other line. Owner-only. Returns the names written."""
    path = path or paths.secrets_file()
    paths.ensure_home()
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done = set()
    out: List[str] = []
    for line in lines:
        match = _ENV_LINE.match(line) if not line.lstrip().startswith("#") else None
        name = match.group(1) if match else ""
        if name in values:
            if name not in done:
                out.append(f"{name}={values[name]}")
                done.add(name)
            continue
        out.append(line)
    missing = [n for n in values if n not in done]
    if missing:
        out.append("")
        out.append("# Claude as the Client Value Assistant (claude-gateway client-value keys)")
        out.extend(f"{n}={values[n]}" for n in missing)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out).rstrip("\n") + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return list(values)


def cmd_keys(args: argparse.Namespace) -> int:
    cfg = config.load()
    s = cv_settings.parse(cfg.client_value)
    env_file = Path(args.assistant_env or (Path(s.assistant_dir).expanduser() / ".env"))
    found = _read_env(env_file)
    values: Dict[str, str] = {}
    for name in cv_settings.FROM_ASSISTANT:
        if found.get(name):
            values[name] = found[name].strip()
    missing = [n for n in cv_settings.FROM_ASSISTANT if n not in values]
    if missing:
        print(f"{env_file} has no {', '.join(missing)}; they are needed for the Duo group lookup.", file=sys.stderr)
        return 1
    if not cv_settings.valid_api_host(values["DUO_API_HOST"]):
        print("DUO_API_HOST in the assistant's settings is not a host name.", file=sys.stderr)
        return 1
    print(f"Copied from {env_file}: {', '.join(cv_settings.FROM_ASSISTANT)} (not shown).")
    print('From the Duo Admin Panel: Applications > "Claude Client Value: Sign-in". Paste each value; '
          "nothing is shown as you type.")
    for name, label, size in (("CLAUDE_DUO_CLIENT_ID", "Client ID", 20), ("CLAUDE_DUO_CLIENT_SECRET", "Client secret", 40)):
        value = os.environ.get(name, "") if args.from_environment else getpass.getpass(f"  {label}: ")
        value = value.strip()
        if not value:
            print(f"No {label} given; nothing was written.", file=sys.stderr)
            return 1
        if len(value) != size or not value.isalnum():
            print(f"  (a Duo {label} is usually {size} letters and digits; this one is {len(value)} characters)")
        values[name] = value
    written = set_secrets(values)
    print(f"Wrote {', '.join(written)} to {paths.secrets_file()} (owner-only).")
    print("Restart the gateway to use them: claude-gateway restart")
    return 0


# ------------------------------------------------------------ Duo lookup
def cmd_find_duo_user(args: argparse.Namespace) -> int:
    from .assistant import AssistantUnavailable, load
    from .duo import AdminApi, DuoError

    cfg = config.load()
    secrets = config.load_secrets()
    s = cv_settings.parse(cfg.client_value)
    api = AdminApi(secrets.get("DUO_API_HOST", ""), secrets.get("DUO_ADMIN_IKEY", ""),
                   secrets.get("DUO_ADMIN_SKEY", ""))
    if not api.configured:
        print("The Duo Admin API keys are not in secrets.env yet: run claude-gateway client-value keys",
              file=sys.stderr)
        return 1

    async def run() -> List[Dict[str, Any]]:
        try:
            return await api.users(username=args.username.lower() if args.username else "", email=args.email or "")
        finally:
            await api.close()

    try:
        users = asyncio.run(run())
    except DuoError as exc:
        print(f"Duo did not answer: {exc}", file=sys.stderr)
        return 1
    try:
        registry = load(s.assistant_dir).registry()
    except AssistantUnavailable:
        registry = None
    if not users:
        print("No Duo user found.")
        return 0
    for u in users:
        groups = [str(g.get("name")) for g in u.get("groups") or [] if isinstance(g, dict)]
        clients = registry.keys_for_groups(groups) if registry is not None else []
        phones = len(u.get("phones") or [])
        print(f"username: {u.get('username')}   status: {u.get('status')}   phones enrolled: {phones}")
        print(f"  groups:  {', '.join(groups) or '(none)'}")
        print(f"  clients: {', '.join(clients) or '(none)'}")
    return 0


# --------------------------------------------------------------- folder
def folder_files(cfg: config.Config, *, gateway_bin: str) -> Dict[str, str]:
    """The folder's files, by path inside it."""
    s = cv_settings.parse(cfg.client_value)
    shim = paths.shim_file()
    hooks: Dict[str, Any] = {}
    for event, entry in installer.hook_entries(cfg, shim, route="cv").items():
        hooks[event] = [entry]
    for event in ("UserPromptSubmit", "PreToolUse", "MessageDisplay"):
        for group in hooks.get(event, []):
            for handler in group["hooks"]:
                handler.setdefault("statusMessage", "Checking with Claude Gateway")
    prefix = f"mcp__{s.mcp_server}"
    settings_json = {
        "permissions": {"allow": [prefix], "deny": list(BUILT_IN_TOOLS) + other_mcp_denies(s.mcp_server),
                        "defaultMode": "default"},
        "enabledMcpjsonServers": [s.mcp_server],
        "enableAllProjectMcpServers": False,
        "disableClaudeAiConnectors": True,
        # Your own MCP servers and plugin servers do not load here at all.
        "allowedMcpServers": [{"serverName": s.mcp_server}],
        # The five client-file tools load up front: no ToolSearch call first.
        "env": {"ENABLE_TOOL_SEARCH": "false"},
        "hooks": hooks,
    }
    mcp_json = {"mcpServers": {s.mcp_server: {"type": "stdio", "command": gateway_bin,
                                                "args": ["client-value", "mcp"]}}}
    return {
        ".claude/settings.json": json.dumps(settings_json, indent=2) + "\n",
        ".mcp.json": json.dumps(mcp_json, indent=2) + "\n",
        "README.md": FOLDER_README,
    }


def cmd_setup_folder(args: argparse.Namespace) -> int:
    cfg = config.load()
    folder = Path(args.path).expanduser() if args.path else DEFAULT_FOLDER
    gateway_bin = args.gateway_bin or str(Path(sys.executable).with_name("claude-gateway"))
    files = folder_files(cfg, gateway_bin=gateway_bin)
    if not args.dry_run:
        installer.write_shim()
    for rel, text in files.items():
        target = folder / rel
        if args.dry_run:
            print(f"would write {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_text(encoding="utf-8") != text:
            backup = target.with_name(target.name + ".before-claude-gateway")
            backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"kept the old {rel} as {backup.name}")
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target}")
    old_instructions = folder / "CLAUDE.md"
    if old_instructions.exists() and old_instructions.read_text(encoding="utf-8").startswith(OLD_CLAUDE_MD_HEAD):
        # Written by an earlier setup-folder. Claude Code 2.1.335 and later do not load it while Read is
        # denied; the gateway now gives Claude the same text at session start.
        if args.dry_run:
            print(f"would remove {old_instructions}")
        else:
            old_instructions.unlink()
            print(f"removed {old_instructions} (the gateway now gives Claude these instructions at session start)")
    if not args.dry_run:
        print(f"Open {folder} in the Code tab and trust it when asked. Claude's own tools are off there; its only "
              "tools are the client-file tools, and every turn goes through Claude Gateway.")
    return 0


# ---------------------------------------------------------------- the rest
def cmd_mcp(args: argparse.Namespace) -> int:  # noqa: ARG001
    from .mcp_server import serve
    return serve()


def cmd_status(args: argparse.Namespace) -> int:  # noqa: ARG001
    import httpx

    from .. import state
    cfg = config.load()
    try:
        with httpx.Client(base_url=cfg.base_url, timeout=5.0, trust_env=False,
                          headers={"X-Claude-Gateway-Token": state.read_token() or ""}) as http:
            body = http.get("/api/cv/status").json()
    except (httpx.HTTPError, ValueError) as exc:
        print(f"The gateway did not answer ({type(exc).__name__}). Start it with: claude-gateway start",
              file=sys.stderr)
        return 1
    print(json.dumps(body, indent=2))
    return 0


def cmd_route_next(args: argparse.Namespace) -> int:  # noqa: ARG001
    """Mark the folder's next question for the route model, as a route Control would."""
    import httpx

    from .. import state
    cfg = config.load()
    try:
        with httpx.Client(base_url=cfg.base_url, timeout=5.0, trust_env=False,
                          headers={"X-Claude-Gateway-Token": state.read_token() or ""}) as http:
            body = http.post("/api/cv/route-next").json()
    except (httpx.HTTPError, ValueError) as exc:
        print(f"The gateway did not answer ({type(exc).__name__}). Start it with: claude-gateway start",
              file=sys.stderr)
        return 1
    if not body.get("armed"):
        print(body.get("error") or "not marked", file=sys.stderr)
        return 1
    what = "answered by" if body.get("routing") == "on" else "recorded as would-be routed to"
    print(f"The next question in the folder (run with claude-gateway claude) is {what} {body.get('route_to')}.")
    return 0


def add_parser(sub: Any) -> None:
    cv = sub.add_parser("client-value", help="Claude as the Client Value Assistant",
                        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cv_sub = cv.add_subparsers(dest="cv_command", metavar="command")
    keys = cv_sub.add_parser("keys", help="copy the Duo keys into secrets.env (nothing is shown)")
    keys.add_argument("--assistant-env", help="the assistant's settings file (default: <assistant_dir>/.env)")
    keys.add_argument("--from-environment", action="store_true",
                      help="read CLAUDE_DUO_CLIENT_ID and CLAUDE_DUO_CLIENT_SECRET from the environment")
    keys.set_defaults(func=cmd_keys)
    find = cv_sub.add_parser("find-duo-user", help="read-only: look a user up in Duo")
    who = find.add_mutually_exclusive_group(required=True)
    who.add_argument("--username")
    who.add_argument("--email")
    find.set_defaults(func=cmd_find_duo_user)
    folder = cv_sub.add_parser("setup-folder", help="write the Client Value Assistant folder")
    folder.add_argument("--path", help=f"default: {DEFAULT_FOLDER}")
    folder.add_argument("--gateway-bin", help="the claude-gateway command the tool server runs")
    folder.add_argument("--dry-run", action="store_true")
    folder.set_defaults(func=cmd_setup_folder)
    cv_sub.add_parser("mcp", help="the client-files tool server (Claude Code starts it)").set_defaults(func=cmd_mcp)
    cv_sub.add_parser("status", help="the Client Value side of the running gateway").set_defaults(func=cmd_status)
    cv_sub.add_parser("route-next", help="test model routing: mark the next question for the route model"
                      ).set_defaults(func=cmd_route_next)
