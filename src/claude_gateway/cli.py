"""The ``claude-gateway`` command.

    setup                 create the gateway's folder, settings file and token
    start | stop | restart   run the gateway on this machine
    autostart on|off      start the gateway at login, and again if it stops (a macOS login item)
    app install|remove    the Claude Gateway app: opens the status page, starting the gateway if needed
    on | off              the switch: send Claude traffic through the checks, or do not
    mode enforce|monitor  enforce: a failed check blocks.  monitor: check and log only
    status                what is on, what is connected, what has been decided
    install | uninstall   connect Claude Code to the gateway, or disconnect it
    ui                    open the status page
    doctor                check the setup, step by step
    simulate              run a made-up question, tool call or answer through the checks
    decisions             the latest decisions
    ao ...                Splunk Agent Observability: check the connection, create the
                          starter Controls (each one reports first and changes nothing
                          until it is told to)
    client-value ...      Claude as the Client Value Assistant: Duo keys, the folder,
                          its tool server, its status
    claude                Claude Code in the Client Value Assistant folder, its model
                          calls through the gateway (needed for model routing)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from . import __version__, config, launchd, macapp, paths, state
from .events import Decision, GatewayEvent, Stage
from .surfaces import installer


# ------------------------------------------------------------------ helpers
def _say(text: str = "") -> None:
    print(text)


def _fail(text: str) -> int:
    print(f"claude-gateway: {text}", file=sys.stderr)
    return 1


def _cfg() -> config.Config:
    try:
        return config.load()
    except config.ConfigError as exc:
        raise SystemExit(f"claude-gateway: configuration problem: {exc}") from exc


def _client(cfg: config.Config, *, timeout: float = 5.0) -> httpx.Client:
    token = state.read_token() or ""
    # trust_env=False: never send this machine's own traffic through a proxy.
    return httpx.Client(base_url=cfg.base_url, timeout=timeout, trust_env=False,
                        headers={"X-Claude-Gateway-Token": token})


def _running(cfg: config.Config) -> bool:
    try:
        with _client(cfg, timeout=1.5) as http:
            answer = http.get("/healthz")
            return answer.status_code == 200 and answer.json().get("service") == "claude-gateway"
    except (httpx.HTTPError, ValueError):
        return False


def _pid() -> Optional[int]:
    try:
        return int(paths.pid_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _is_gateway_process(pid: int) -> bool:
    """True only for a process that is this gateway's server, so ``stop``
    can never signal something else that reused the number."""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return "claude_gateway.server" in out.stdout


def _when(epoch: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(epoch)))
    except (TypeError, ValueError):
        return "never"


def _short_home(path: Any) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text.startswith(home) else text


# -------------------------------------------------------------------- setup
def cmd_setup(args: argparse.Namespace) -> int:  # noqa: ARG001
    created = config.write_defaults()
    cfg = _cfg()
    state.token()
    installer.write_shim()
    state.sync_runtime_files(cfg)
    for path in created:
        _say(f"created  {_short_home(path)}")
    _say(f"ready    {_short_home(paths.home())}")
    _say("Next: 'claude-gateway start', then 'claude-gateway install' to connect Claude Code.")
    return 0


# ------------------------------------------------------------ start / stop
def cmd_start(args: argparse.Namespace) -> int:
    config.write_defaults()
    cfg = _cfg()
    problem = config.secrets_file_problem()
    if problem:
        return _fail(problem)
    if _running(cfg):
        _say(f"already running at {cfg.base_url}")
        return 0
    if args.foreground:
        from . import server
        return server.main()
    if launchd.installed():
        try:
            if launchd.loaded():
                launchd.kick()
            else:
                launchd.load()
        except launchd.LaunchdError as exc:
            return _fail(str(exc))
        if _wait_running(cfg):
            current = state.load(cfg.mode)
            _say(f"started at {cfg.base_url} by the login item "
                 f"(switch: {'on' if current.enabled else 'off'}, mode: {current.mode})")
            return 0
        _say(_tail(paths.log_file(), 12))
        return _fail(f"the gateway did not start; see {_short_home(paths.log_file())}")
    log_path = paths.log_file()
    with open(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
        subprocess.Popen([sys.executable, "-m", "claude_gateway.server"], stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True, close_fds=True)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _running(cfg):
            current = state.load(cfg.mode)
            _say(f"started at {cfg.base_url} (switch: {'on' if current.enabled else 'off'}, mode: {current.mode})")
            return 0
        time.sleep(0.2)
    _say(_tail(log_path, 12))
    return _fail(f"the gateway did not start; see {_short_home(log_path)}")


def _wait_running(cfg: config.Config, seconds: float = 15.0, *, not_pid: Optional[int] = None) -> bool:
    """Wait for the gateway to answer; with not_pid, for one that is not that process."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _running(cfg) and (not_pid is None or _pid() not in (None, not_pid)):
            return True
        time.sleep(0.2)
    return False


def _wait_stopped(cfg: config.Config, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _running(cfg):
            return True
        time.sleep(0.2)
    return False


def _switch_note(cfg: config.Config) -> None:
    if state.load(cfg.mode).enabled:
        policy = "blocked" if cfg.unreachable == "block" else "let through unchecked"
        _say(f"note: the switch is still on, so Claude traffic is now {policy} "
             "until the gateway starts again or you run 'claude-gateway off'")


def _stop_process(cfg: config.Config) -> int:
    """Stop a gateway that was started by hand (not by the login item)."""
    pid = _pid()
    if pid is None or not _is_gateway_process(pid):
        if _running(cfg):
            return _fail(f"something answers at {cfg.base_url} but its process id is unknown; stop it by hand")
        _say("not running")
        return 0
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        if not _is_gateway_process(pid):
            _say("stopped")
            return 0
        time.sleep(0.2)
    return _fail(f"process {pid} did not stop")


def cmd_stop(args: argparse.Namespace) -> int:  # noqa: ARG001
    cfg = _cfg()
    if launchd.installed() and launchd.loaded():
        try:
            launchd.unload()
        except launchd.LaunchdError as exc:
            return _fail(str(exc))
        if not _wait_stopped(cfg):
            return _fail("the gateway did not stop")
        _say("stopped; the login item starts it again at your next login, or run 'claude-gateway start'")
        _switch_note(cfg)
        return 0
    code = _stop_process(cfg)
    if code == 0 and not _running(cfg):
        _switch_note(cfg)
    return code


def cmd_restart(args: argparse.Namespace) -> int:
    cfg = _cfg()
    if launchd.installed():
        old = _pid()
        try:
            if launchd.loaded():
                launchd.kick(restart=True)
            else:
                if _running(cfg):
                    code = _stop_process(cfg)
                    if code:
                        return code
                launchd.load()
        except launchd.LaunchdError as exc:
            return _fail(str(exc))
        if _wait_running(cfg, not_pid=old):
            _say(f"restarted at {cfg.base_url} by the login item")
            return 0
        _say(_tail(paths.log_file(), 12))
        return _fail(f"the gateway did not start again; see {_short_home(paths.log_file())}")
    code = cmd_stop(args)
    if code:
        return code
    args.foreground = False
    return cmd_start(args)


# --------------------------------------------------------------- autostart
def cmd_autostart(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        return _fail("the login item is for macOS")
    config.write_defaults()
    cfg = _cfg()
    target = _short_home(launchd.plist_path())
    if args.action == "status":
        if not launchd.installed():
            _say("no login item: the gateway starts only when you start it ('claude-gateway autostart on')")
            return 0
        pid = launchd.job_pid()
        state_text = f"running (pid {pid})" if pid else ("loaded, not running" if launchd.loaded() else "not loaded")
        _say(f"login item {launchd.LABEL}: {state_text}")
        _say(f"  {target}")
        return 0
    if args.action == "off":
        if not launchd.installed():
            _say("no login item to remove")
            return 0
        try:
            launchd.remove()
        except launchd.LaunchdError as exc:
            return _fail(str(exc))
        _wait_stopped(cfg)
        _say(f"login item removed ({target})")
        args.foreground = False
        code = cmd_start(args)
        if code == 0:
            _say("the gateway keeps running until the Mac restarts; then start it with 'claude-gateway start'")
        return code
    problem = config.secrets_file_problem()
    if problem:
        return _fail(problem)
    try:
        changed = launchd.write()
        if launchd.loaded():
            if changed:
                launchd.unload()
                _wait_stopped(cfg)
        elif _running(cfg):
            code = _stop_process(cfg)          # a gateway started by hand gives way to the login item
            if code:
                return code
        launchd.load()
    except launchd.LaunchdError as exc:
        return _fail(str(exc))
    if not _wait_running(cfg):
        _say(_tail(paths.log_file(), 12))
        return _fail(f"the login item is in place but the gateway did not start; see {_short_home(paths.log_file())}")
    _say(f"login item on: macOS starts the gateway at login and again if it stops ({target})")
    _say(f"running at {cfg.base_url} (pid {launchd.job_pid() or _pid()})")
    if cfg.client_value:
        _say("note: a restart signs you out of Duo; the next question, or Sign in with Duo on the status page, "
             "signs you in again")
    return 0


# --------------------------------------------------------------------- app
def cmd_app(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        return _fail("the Claude Gateway app is for macOS")
    path = Path(args.path).expanduser() if args.path else macapp.default_path()
    try:
        if args.action == "remove":
            if macapp.remove(path):
                _say(f"removed {_short_home(path)}")
            else:
                _say(f"no Claude Gateway app at {_short_home(path)}")
            return 0
        macapp.build(path, macapp.cli_path())
    except macapp.AppError as exc:
        return _fail(str(exc))
    _say(f"built {_short_home(path)}")
    _say("Open it from Spotlight or Launchpad, or drag it to the Dock. It starts the gateway if it is not "
         "running, then opens the status page.")
    return 0


def _tail(path: Path, lines: int) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


# ------------------------------------------------------------------ switch
def cmd_on(args: argparse.Namespace) -> int:
    config.write_defaults()
    cfg = _cfg()
    state.token()
    state.sync_runtime_files(cfg)
    if not _running(cfg):
        args.foreground = False
        code = cmd_start(args)
        if code:
            return code
    current = state.set_enabled(True, cfg.mode)
    _say(f"ON ({current.mode} mode): Claude traffic now goes through the gateway's checks")
    hooks = installer.status()
    if hooks["missing"]:
        if hooks["installed"]:
            _say(f"note: Claude Code is only partly connected (missing: {', '.join(hooks['missing'])}); "
                 "run 'claude-gateway install'")
        else:
            _say("note: Claude Code is not connected yet, so nothing reaches the gateway; "
                 "run 'claude-gateway install'")
    return 0


def cmd_off(args: argparse.Namespace) -> int:  # noqa: ARG001
    cfg = _cfg()
    state.set_enabled(False, cfg.mode)
    _say("OFF: Claude traffic goes straight to Claude, unchecked")
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    cfg = _cfg()
    current = state.set_mode(args.mode, cfg.mode)
    meaning = "a failed check blocks" if current.mode == "enforce" else "checks run and are logged, nothing is blocked"
    _say(f"mode: {current.mode} ({meaning})")
    return 0


# ------------------------------------------------------------------ status
def _turns(count: Any) -> str:
    return f"{count} turn" if count == 1 else f"{count} turns"


def _inspector_line(index: int, item: Dict[str, Any]) -> str:
    parts = [f"  {index}. {item['name']:<22}", "ok   " if item.get("ok", True) else "ISSUE"]
    controls, traces = item.get("controls"), item.get("traces")
    if isinstance(controls, dict):
        where = controls.get("transport")
        if where == "splunk_ao":
            where = f"Agent Observability ({controls.get('project')} / {controls.get('stream')})"
        elif where == "local":
            where = f"this machine ({controls.get('controls')} starter Controls)"
        parts.append(f"Controls: {where}")
    if isinstance(traces, dict):
        sink = traces.get("sink")
        if sink == "splunk_ao":
            sink = f"Agent Observability ({_turns(traces.get('turns_logged', 0))} logged"
            sink += f", {traces['dropped']} not delivered)" if traces.get("dropped") else ")"
        elif sink == "file":
            sink = f"turns.jsonl ({_turns(traces.get('turns_logged', 0))})"
        parts.append(f"Traces: {sink}")
    parts.append(f"if it cannot answer: {'block' if item.get('fail_mode') == 'closed' else 'let through'}")
    line = "   ".join(parts)
    problems = [item.get("error")]
    if isinstance(controls, dict):
        problems.append(controls.get("last_error"))
    if isinstance(traces, dict):
        problems.append(traces.get("last_error"))
    for problem in [p for p in problems if p]:
        line += f"\n       ! {problem}"
    return line


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _cfg()
    current = state.load(cfg.mode)
    live: Optional[Dict[str, Any]] = None
    if _running(cfg):
        try:
            with _client(cfg) as http:
                answer = http.get("/api/status")
                live = answer.json() if answer.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            live = None
    hooks = (live or {}).get("claude_code") or installer.status()
    if args.json:
        _say(json.dumps(live or {"running": False, "enabled": current.enabled, "mode": current.mode,
                                 "claude_code": hooks}, indent=2))
        return 0
    _say(f"Claude Gateway {__version__}")
    _say(f"  Switch       {'ON' if current.enabled else 'OFF'}, {current.mode} mode")
    if live:
        _say(f"  Server       running at {cfg.base_url} (pid {live.get('pid')}, since {_when(live.get('started_at'))})")
    else:
        _say("  Server       not running ('claude-gateway start')")
    if launchd.installed():
        _say(f"  Starts       at login, and again if it stops (login item {launchd.LABEL})")
    elif sys.platform == "darwin":
        _say("  Starts       by hand ('claude-gateway autostart on' starts it at login)")
    total = len(hooks["installed"]) + len(hooks["missing"])
    if not hooks["installed"]:
        _say("  Claude Code  not connected ('claude-gateway install')")
    else:
        extra = f", missing: {', '.join(hooks['missing'])}" if hooks["missing"] else ""
        _say(f"  Claude Code  connected, {len(hooks['installed'])} of {total} hook events in "
             f"{_short_home(hooks['settings'])}{extra}")
    if hooks.get("hooks_disabled"):
        _say("               ! disableAllHooks is set in Claude Code's settings, so no hook runs")
    if live:
        _say("  Checks, in order")
        for i, item in enumerate(live.get("inspectors") or [], 1):
            _say(_inspector_line(i, item))
        counts = live.get("counts") or {}
        _say(f"  Since start  {counts.get('checks', 0)} checks: {counts.get('deny', 0)} blocked, "
             f"{counts.get('steer', 0)} sent back, {counts.get('error', 0)} could not be checked; "
             f"{live.get('turns_recorded', 0)} turns recorded")
        if current.mode == "monitor":
            _say(f"               in monitor mode: {counts.get('monitor_deny', 0)} would have been blocked")
    if current.enabled and not live:
        policy = "BLOCKED" if cfg.unreachable == "block" else "let through unchecked"
        _say(f"  ! The switch is on but the gateway is not running: Claude traffic is {policy}.")
    return 0


# -------------------------------------------------------- install/uninstall
def cmd_install(args: argparse.Namespace) -> int:
    config.write_defaults()
    cfg = _cfg()
    settings_path = Path(args.settings).expanduser() if args.settings else None
    try:
        report = installer.install(cfg, settings_path, dry_run=args.dry_run, answer_gate=not args.no_answer_gate)
    except (OSError, ValueError) as exc:
        return _fail(f"could not update Claude Code's settings: {exc}")
    target = _short_home(report["settings"])
    if args.dry_run:
        _say(f"would add {len(report['events'])} hook entries to {target}:")
        for event in report["events"]:
            _say(f"  {event}")
        _say("nothing was changed (dry run)")
        return 0
    if report["changed"]:
        _say(f"connected: {len(report['events'])} hook entries in {target}")
        if report["backup"]:
            _say(f"a copy of the file as it was: {_short_home(report['backup'])}")
    else:
        _say(f"already connected: {target} is unchanged")
    if args.no_answer_gate:
        _say("note: installed without the answer gate (MessageDisplay); answers are checked after they are shown")
    current = state.load(cfg.mode)
    _say(f"the switch is {'ON' if current.enabled else 'OFF'}"
         + ("" if current.enabled else ": Claude is untouched until you run 'claude-gateway on'"))
    _say("Claude Code picks up the change by itself; a session that is already open may need a restart.")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    settings_path = Path(args.settings).expanduser() if args.settings else None
    try:
        report = installer.uninstall(settings_path, dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        return _fail(f"could not update Claude Code's settings: {exc}")
    target = _short_home(report["settings"])
    if args.dry_run:
        _say(f"would remove {report['removed']} hook entries from {target}; nothing was changed (dry run)")
    elif report["removed"]:
        _say(f"disconnected: removed {report['removed']} hook entries from {target}")
        if report["backup"]:
            _say(f"a copy of the file as it was: {_short_home(report['backup'])}")
    else:
        _say(f"nothing to remove in {target}")
    return 0


# ---------------------------------------------------------------------- ui
def cmd_ui(args: argparse.Namespace) -> int:
    cfg = _cfg()
    if not _running(cfg):
        if not getattr(args, "start", False):
            return _fail("the gateway is not running ('claude-gateway start')")
        args.foreground = False
        code = cmd_start(args)
        if code:
            return code
    # The token rides in the URL fragment, which a browser never sends to a
    # server; the page moves it into the tab's memory and clears the address.
    url = f"{cfg.base_url}/#t={state.token()}"
    if args.print:
        _say(url)
        return 0
    webbrowser.open(url)
    _say(f"opened {cfg.base_url} in your browser")
    return 0


# ------------------------------------------------------------------ doctor
def cmd_doctor(args: argparse.Namespace) -> int:  # noqa: ARG001
    problems = 0

    def line(ok: Optional[bool], text: str, fix: str = "") -> None:
        nonlocal problems
        mark = {True: "ok  ", False: "FIX ", None: "note"}[ok]
        if ok is False:
            problems += 1
        _say(f"  {mark} {text}" + (f"\n         -> {fix}" if fix and ok is not True else ""))

    _say(f"Claude Gateway {__version__} on Python {sys.version.split()[0]}")
    home = paths.home()
    line(home.exists(), f"folder {_short_home(home)}", "run 'claude-gateway setup'")
    try:
        cfg = config.load()
        line(True, f"settings {_short_home(cfg.source) if cfg.source else '(built-in defaults)'}")
    except config.ConfigError as exc:
        line(False, f"settings: {exc}", "fix config.toml")
        return 1
    secret_problem = config.secrets_file_problem()
    line(not secret_problem, secret_problem or "secrets.env is private to you")
    line(state.read_token() is not None, "gateway token", "run 'claude-gateway setup'")
    line(shutil.which("curl") is not None or Path("/usr/bin/curl").exists(), "curl (the hook shim uses it)")
    hooks = installer.status()
    line(hooks["shim_present"], f"hook shim {_short_home(hooks['shim'])}", "run 'claude-gateway install'")
    if hooks.get("error"):
        line(False, f"Claude Code settings: {hooks['error']}")
    elif not hooks["installed"]:
        line(None, "Claude Code is not connected", "run 'claude-gateway install' when you want it connected")
    else:
        line(not hooks["missing"], f"Claude Code hooks: {len(hooks['installed'])} connected"
             + (f", missing {', '.join(hooks['missing'])}" if hooks["missing"] else ""),
             "run 'claude-gateway install'")
    if hooks.get("hooks_disabled"):
        line(False, "disableAllHooks is set in Claude Code's settings", "remove it, or no hook runs")
    running = _running(cfg)
    current = state.load(cfg.mode)
    line(running or not current.enabled, f"server {'running at ' + cfg.base_url if running else 'not running'}",
         "run 'claude-gateway start'")
    if sys.platform == "darwin":
        if launchd.installed():
            line(True, f"login item {launchd.LABEL}: starts the gateway at login, and again if it stops")
        else:
            line(None, "no login item: the gateway starts only when started",
                 "run 'claude-gateway autostart on' to start it at login")
    line(None, f"switch is {'ON' if current.enabled else 'OFF'}, {current.mode} mode; "
               f"if the gateway is on but not running, Claude traffic is "
               f"{'blocked' if cfg.unreachable == 'block' else 'let through'}")
    secrets = config.load_secrets()
    for item in cfg.inspectors:
        if not item.enabled:
            line(None, f"check {item.name}: disabled")
            continue
        if item.type != "agent_observability":
            line(None, f"check {item.name}: type {item.type}")
            continue
        controls = str(item.settings.get("controls", "local"))
        traces = str(item.settings.get("traces", "file"))
        line(None, f"check {item.name}: Controls from {controls}, traces to {traces}")
        if "splunk_ao" in (controls, traces):
            line(bool(item.settings.get("realm")), "  realm is set", "set realm in config.toml")
        if controls == "splunk_ao":
            line(bool(secrets.get("SPLUNK_AO_CONTROL_TOKEN") or secrets.get("SPLUNK_AO_O11Y_API_TOKEN")),
                 "  API token for Controls is set", "add SPLUNK_AO_O11Y_API_TOKEN to secrets.env")
        if traces == "splunk_ao":
            line(bool(secrets.get("SPLUNK_AO_O11Y_TOKEN")), "  ingest token for traces is set",
                 "add SPLUNK_AO_O11Y_TOKEN to secrets.env")
            try:
                import splunk_ao  # noqa: F401
                line(True, "  splunk-ao package is installed")
            except Exception:  # noqa: BLE001
                line(False, "  splunk-ao package is missing", "install the 'ao' extra (see the README)")
        if controls == "splunk_ao":
            line(None, "  run 'claude-gateway ao check' to test the connection (read-only)")
    for name in ("claude",):
        found = shutil.which(name)
        if found:
            try:
                version = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                version = "version unknown"
            line(None, f"Claude Code on your PATH: {version}")
    _say("no problems found" if not problems else f"{problems} thing(s) to fix")
    return 1 if problems else 0


# ---------------------------------------------------------------- simulate
def cmd_simulate(args: argparse.Namespace) -> int:
    from .pipeline import Pipeline
    from .redact import redact_text, redact_value

    cfg = _cfg()
    mode = args.mode or state.load(cfg.mode).mode
    context = dict(cfg.context, surface="simulate")
    if args.kind == "prompt":
        text, count = redact_text(args.text) if cfg.redact else (args.text, 0)
        event = GatewayEvent(stage=Stage.PROMPT, surface="simulate", session_id="simulate", turn_id="simulate",
                             text=text, prompt=text, context=context, redactions=count)
    elif args.kind == "answer":
        text, count = redact_text(args.text) if cfg.redact else (args.text, 0)
        event = GatewayEvent(stage=Stage.RESPONSE, surface="simulate", session_id="simulate", turn_id="simulate",
                             text=text, prompt=args.prompt or "", context=context, redactions=count)
    else:
        try:
            tool_input = json.loads(args.text)
            if not isinstance(tool_input, dict):
                raise ValueError
        except ValueError:
            tool_input = {"command": args.text} if args.tool == "Bash" else {"value": args.text}
        tool_input, count = redact_value(tool_input) if cfg.redact else (tool_input, 0)
        event = GatewayEvent(stage=Stage.TOOL_CALL, surface="simulate", session_id="simulate", turn_id="simulate",
                             tool_name=args.tool, tool_input=tool_input, context=context, redactions=count)

    async def run() -> Any:
        pipeline = Pipeline.build(cfg, config.load_secrets())
        await pipeline.startup()
        try:
            return await pipeline.run(event, mode)
        finally:
            await pipeline.shutdown()

    outcome = asyncio.run(run())
    if args.json:
        _say(json.dumps(outcome.as_dict(), indent=2))
        return 0
    words = {Decision.ALLOW: "PASS", Decision.OBSERVE: "PASS (recorded)", Decision.ERROR: "PASS (a check could not answer)",
             Decision.STEER: "SENT BACK", Decision.DENY: "BLOCKED"}
    result = words[outcome.decision]
    if not outcome.enforced and outcome.decision in (Decision.DENY, Decision.STEER):
        result += " in enforce mode; let through in monitor mode"
    _say(f"{result}   ({outcome.duration_ms:.0f} ms, {mode} mode)")
    if outcome.message:
        _say(f"  {outcome.message}")
    if event.redactions:
        _say(f"  {event.redactions} secret(s) were replaced before any check saw this")
    for verdict in outcome.verdicts:
        names = ", ".join(f"{m.name} [{m.action}]" for m in verdict.matches) or "no Control matched"
        where = verdict.detail.get("transport", "")
        _say(f"  {verdict.inspector}: {verdict.decision.value} ({names}){' via ' + where if where else ''}"
             + (f"  ! {verdict.error}" if verdict.error else ""))
    return 0


# --------------------------------------------------------------- decisions
def cmd_decisions(args: argparse.Namespace) -> int:
    path = paths.decisions_file()
    if not path.exists():
        _say("no decisions yet")
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-args.n:]
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        decision = entry.get("decision", "")
        if not entry.get("enforced", True) and decision in ("deny", "steer"):
            decision += "*"
        matched = ",".join(entry.get("matched") or []) or "-"
        _say(f"{_when(entry.get('at'))}  {entry.get('stage', ''):<11} {decision:<8} "
             f"{entry.get('duration_ms', 0):>6.0f} ms  {matched}  |  {entry.get('subject', '')}")
    if any('"enforced": false' in raw for raw in lines):
        _say("* monitor mode: decided and logged, not applied")
    return 0


# ---------------------------------------------------------------------- ao
def _ao_client(cfg: config.Config) -> Any:
    from .inspectors.agent_observability import AgentObservabilityInspector

    block = next((i for i in cfg.inspectors if i.type == "agent_observability"), None)
    if block is None:
        raise SystemExit("claude-gateway: config.toml has no agent_observability inspector")
    return AgentObservabilityInspector(block.name, block.settings, config.load_secrets()).build_client()


def _say_check(report: Dict[str, Any]) -> int:
    """Print what ``ao check`` found: the stream, the Controls bound to it and
    the Claude traffic each can act on, then the probe when one was sent."""
    _say(f"realm {report['realm']}, project {report['project']!r}, Agent stream {report['stream']!r}")
    ids = [f"{label} id {report[key]}" for label, key in (("project", "project_id"), ("stream", "stream_id"))
           if report.get(key)]
    if ids:
        _say(", ".join(ids))                 # the same ids as in the stream's address in the browser
    bound = report.get("bound")
    if bound is None:
        return _fail(report.get("error", "the check failed"))
    _say("connected: the API token reads the project, the stream and its Controls")
    switched_on = sum(1 for row in bound if row["on"])
    _say(f"Controls bound to this stream: {len(bound)}" + (f", {switched_on} switched on" if bound else ""))
    width = max((len(row["name"]) for row in bound), default=0)
    for row in bound:
        reach = ", ".join(row["reach"]) if row["reach"] else "none"
        _say(f"  {row['name']:<{width}}  {row['decision']:<7}  {'on ' if row['on'] else 'off'}  "
             f"{row['scope']:<36}  Claude traffic: {reach}")
    acting = [row for row in bound if row["on"] and row["reach"]]
    if bound and not acting:
        _say("None of them can act on Claude traffic. The gateway sends a question and its answer as the llm "
             "step 'chat' and each tool as a tool step named after the tool; these Controls are scoped to "
             "other steps or are switched off.")
    if not report.get("starter_controls_bound"):
        _say("The gateway's starter Controls are not bound to this stream "
             "('claude-gateway ao controls' shows what binding them would do).")
    if not report.get("probed"):
        _say("nothing was changed and nothing was sent to the stream")
        _say(f"add --probe to also ask the Controls server one test question; that registers the gateway on "
             f"the stream as the agent {report.get('agent_name')!r}")
        return 0
    if not report["ok"]:
        return _fail(f"the test question was not answered: {report.get('error', 'no reason given')}")
    answering = report.get("controls_answering") or []
    _say(f"the Controls server answered a test question in {report.get('probe_ms', 0)} ms; the gateway is "
         f"now registered on the stream as the agent {report.get('agent_name')!r}")
    _say(f"Controls that matched the test question: {', '.join(answering) if answering else 'none'}")
    return 0


def cmd_ao(args: argparse.Namespace) -> int:
    from .inspectors.agent_observability import setup as ao_setup
    from .inspectors.agent_observability.client import AgentControlError

    cfg = _cfg()

    async def run() -> int:
        client = _ao_client(cfg)
        try:
            if not client.configured:
                return _fail("set realm in config.toml and SPLUNK_AO_O11Y_API_TOKEN in secrets.env first")
            if args.ao_command == "check":
                return _say_check(await ao_setup.check(client, probe=args.probe))
            if args.ao_command == "stream":
                step = await ao_setup.ensure_stream(client, apply=args.apply)
                _say(f"{step['action']}: {step['detail']}")
            elif args.ao_command == "controls":
                steps = await ao_setup.push_controls(client, apply=args.apply, enable=args.enable)
                for step in steps:
                    _say(f"  {step['control']:<40} definition: {step['definition']:<13} binding: {step.get('binding', '')}")
            elif args.ao_command == "remove":
                steps = await ao_setup.remove_controls(client, apply=args.apply)
                for step in steps:
                    _say(f"  {step['control']:<40} binding: {step['binding']:<13} definition: {step['definition']}")
                if not steps:
                    _say("no Controls created by the gateway were found")
            if not args.apply:
                _say("nothing was changed; add --apply to do it")
            return 0
        except AgentControlError as exc:
            return _fail(str(exc))
        finally:
            await client.close()

    return asyncio.run(run())


# ------------------------------------------------------------------ claude
#: Claude Code sends its request-class and prompt-id headers from 2.1.283.
_MIN_CLAUDE = (2, 1, 283)


def _version_of(text: str) -> Optional[tuple]:
    parts = text.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def find_claude() -> List[tuple]:
    """Claude Code programs on this Mac, newest first: the installed versions,
    the copy the desktop app keeps for its Code tab, and ``claude`` on PATH."""
    found: Dict[str, tuple] = {}
    home = Path.home()
    versions = home / ".local" / "share" / "claude" / "versions"
    for item in (versions.iterdir() if versions.is_dir() else []):
        version = _version_of(item.name)
        if version and item.is_file() and os.access(item, os.X_OK):
            found[str(item)] = version
    desktop = home / "Library" / "Application Support" / "Claude" / "claude-code"
    for item in (desktop.iterdir() if desktop.is_dir() else []):
        version = _version_of(item.name)
        for program in sorted(item.glob("*/claude.app/Contents/MacOS/claude")) if version else []:
            if os.access(program, os.X_OK):
                found[str(program)] = version
    on_path = shutil.which("claude")
    if on_path:
        real = Path(on_path).resolve()
        version = _version_of(real.name)
        if version and str(real) not in found:
            found[str(real)] = version
    return sorted(((v, p) for p, v in found.items()), reverse=True)


def cmd_claude(args: argparse.Namespace) -> int:
    from .client_value.cli import DEFAULT_FOLDER
    cfg = config.load()
    folder = Path(args.folder).expanduser() if args.folder else DEFAULT_FOLDER
    if not folder.is_dir():
        return _fail(f"{folder} does not exist. Write it with: claude-gateway client-value setup-folder")
    if args.claude:
        program = str(Path(args.claude).expanduser())
        version = _version_of(Path(program).resolve().name)
    else:
        candidates = find_claude()
        if not candidates:
            return _fail("No Claude Code found. Install it, or name one with --claude PATH.")
        version, program = candidates[0]
    if version is not None and version < _MIN_CLAUDE:
        print(f"Note: Claude Code {'.'.join(map(str, version))} is older than 2.1.283 and does not say which calls "
              "are the conversation's; the gateway then routes calls that have tools and no subagent.",
              file=sys.stderr)
    env = dict(os.environ)
    token = state.read_token()
    up = False
    try:
        answer = httpx.get(f"{cfg.base_url}/api/status", timeout=5.0, trust_env=False,
                           headers={"X-Claude-Gateway-Token": token or ""})
        up = answer.status_code == 200 and bool(answer.json().get("model_path"))
    except (httpx.HTTPError, ValueError):
        up = False
    label = f"Claude Code {'.'.join(map(str, version))}" if version else "Claude Code"
    if up and token:
        env["ANTHROPIC_BASE_URL"] = cfg.base_url
        header = f"X-Claude-Gateway-Token: {token}"
        env["ANTHROPIC_CUSTOM_HEADERS"] = (f"{env['ANTHROPIC_CUSTOM_HEADERS']}\n{header}"
                                           if env.get("ANTHROPIC_CUSTOM_HEADERS") else header)
        env["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] = "1"
        print(f"{label} in {folder}, its model calls through Claude Gateway ({cfg.base_url}).", file=sys.stderr)
    else:
        print(f"{label} in {folder}. Claude Gateway is not answering (or has no [client_value] block), so the "
              "model calls go straight to Anthropic, and the folder refuses questions until the gateway runs: "
              "claude-gateway start", file=sys.stderr)
    rest = list(args.claude_args or [])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    os.chdir(folder)
    os.execve(program, [program, *rest], env)
    return 0  # not reached


# -------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claude-gateway", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"claude-gateway {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    sub.add_parser("setup", help="create the gateway's folder, settings file and token").set_defaults(func=cmd_setup)
    start = sub.add_parser("start", help="run the gateway on this machine")
    start.add_argument("-f", "--foreground", action="store_true", help="stay in this terminal")
    start.set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop the gateway").set_defaults(func=cmd_stop)
    sub.add_parser("restart", help="stop, then start").set_defaults(func=cmd_restart)
    autostart = sub.add_parser("autostart", help="start the gateway at login, and again if it stops (macOS)")
    autostart.add_argument("action", choices=("on", "off", "status"))
    autostart.set_defaults(func=cmd_autostart)
    app = sub.add_parser("app", help="the Claude Gateway app, which opens the status page (macOS)")
    app.add_argument("action", choices=("install", "remove"))
    app.add_argument("--path", help="default: ~/Applications/Claude Gateway.app")
    app.set_defaults(func=cmd_app)
    sub.add_parser("on", help="send Claude traffic through the checks").set_defaults(func=cmd_on)
    sub.add_parser("off", help="let Claude traffic through unchecked").set_defaults(func=cmd_off)
    mode = sub.add_parser("mode", help="enforce (block) or monitor (log only)")
    mode.add_argument("mode", choices=config.MODES)
    mode.set_defaults(func=cmd_mode)
    status = sub.add_parser("status", help="what is on, connected and decided")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    install = sub.add_parser("install", help="connect Claude Code to the gateway")
    install.add_argument("--settings", help="Claude Code settings file (default: ~/.claude/settings.json)")
    install.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    install.add_argument("--no-answer-gate", action="store_true",
                         help="leave out the MessageDisplay hook (for a Claude Code that does not know it)")
    install.set_defaults(func=cmd_install)
    uninstall = sub.add_parser("uninstall", help="disconnect Claude Code from the gateway")
    uninstall.add_argument("--settings", help="Claude Code settings file (default: ~/.claude/settings.json)")
    uninstall.add_argument("--dry-run", action="store_true")
    uninstall.set_defaults(func=cmd_uninstall)

    ui = sub.add_parser("ui", help="open the status page")
    ui.add_argument("--print", action="store_true", help="print the address (it contains the token) instead of opening it")
    ui.add_argument("--start", action="store_true", help="start the gateway first if it is not running")
    ui.set_defaults(func=cmd_ui)
    sub.add_parser("doctor", help="check the setup, step by step").set_defaults(func=cmd_doctor)

    simulate = sub.add_parser("simulate", help="run made-up traffic through the checks")
    simulate.add_argument("kind", choices=("prompt", "tool", "answer"))
    simulate.add_argument("text", help="the question, the answer, or the tool's arguments (JSON, or a shell command)")
    simulate.add_argument("--tool", default="Bash", help="tool name for 'tool' (default: Bash)")
    simulate.add_argument("--prompt", default="", help="the question an 'answer' replies to")
    simulate.add_argument("--mode", choices=config.MODES)
    simulate.add_argument("--json", action="store_true")
    simulate.set_defaults(func=cmd_simulate)

    decisions = sub.add_parser("decisions", help="the latest decisions")
    decisions.add_argument("-n", type=int, default=20)
    decisions.set_defaults(func=cmd_decisions)

    ao = sub.add_parser("ao", help="Splunk Agent Observability setup")
    ao_sub = ao.add_subparsers(dest="ao_command", metavar="ao-command", required=True)
    check = ao_sub.add_parser("check", help="read-only: test the connection and list the Controls bound to the "
                                            "stream, with the Claude traffic each can act on")
    check.add_argument("--probe", action="store_true",
                       help="also ask the Controls server one test question; this registers the gateway on "
                            "the stream under its agent name")
    for name, text in (("stream", "create the Agent stream if it is missing"),
                       ("controls", "create or update the starter Controls and bind them to the stream"),
                       ("remove", "unbind and delete the Controls the gateway created")):
        item = ao_sub.add_parser(name, help=text)
        item.add_argument("--apply", action="store_true", help="make the change (without it, only report)")
        if name == "controls":
            item.add_argument("--enable", action="store_true",
                              help="switch the bindings on (without it, new bindings are created switched off)")
    ao.set_defaults(func=cmd_ao, apply=False, enable=False, probe=False)

    from .client_value import cli as cv_cli
    cv_cli.add_parser(sub)

    claude = sub.add_parser("claude", help="Claude Code in the Client Value Assistant folder, its model calls "
                                           "through the gateway (for model routing)")
    claude.add_argument("--folder", help="default: ~/Client Value Assistant")
    claude.add_argument("--claude", help="the Claude Code program (default: the newest on this Mac)")
    claude.add_argument("claude_args", nargs=argparse.REMAINDER, help="passed to Claude Code (after --)")
    claude.set_defaults(func=cmd_claude)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
