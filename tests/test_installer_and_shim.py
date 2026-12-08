"""Connecting Claude Code: the settings file, and the shell script Claude Code
runs for each hook event (run here for real, against a real local server)."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import time
from pathlib import Path

import pytest

from claude_gateway import paths, state
from claude_gateway.app import Gateway, create_app
from claude_gateway.surfaces import installer
from conftest import make_config
from helpers import free_port, serving

ALL_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
              "MessageDisplay", "Stop", "StopFailure", "SessionEnd"]

EXISTING = {
    "model": "fable",
    "permissions": {"allow": ["Bash(git status)"], "deny": ["Read(./.env)"]},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "~/bin/my-own-check.sh"}]}],
        "Notification": [{"hooks": [{"type": "command", "command": "afplay /System/Library/Sounds/Ping.aiff"}]}],
    },
}


@pytest.fixture
def settings(tmp_path) -> Path:
    return tmp_path / "claude" / "settings.json"


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ------------------------------------------------------- the settings file
def test_install_adds_one_entry_per_hook_event(cfg, settings):
    report = installer.install(cfg, settings)
    assert report["changed"] and report["events"] == ALL_EVENTS and report["backup"] is None
    hooks = json.loads(settings.read_text())["hooks"]
    assert list(hooks) == ALL_EVENTS
    shim = str(paths.shim_file())
    for event, groups in hooks.items():
        (group,) = groups
        (handler,) = group["hooks"]
        assert handler["type"] == "command" and handler["command"].startswith(f"{shim} {event} ")
        assert ("matcher" in group) == (event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"))
        assert set(handler) <= {"type", "command", "timeout", "statusMessage"}      # nothing an older Claude Code rejects
    assert hooks["UserPromptSubmit"][0]["hooks"][0] == {
        "type": "command", "command": f"{shim} UserPromptSubmit 24", "timeout": 25,
        "statusMessage": "Checking your question with Claude Gateway"}
    assert hooks["PreToolUse"][0]["matcher"] == "*"
    assert hooks["SessionEnd"][0]["hooks"][0]["timeout"] == 3
    assert mode_of(settings) == 0o600


def test_the_hook_waits_as_long_as_the_configured_check_timeout(settings):
    cfg = make_config('''
        [claude_code]
        hook_timeout_seconds = 40
    ''')
    installer.install(cfg, settings)
    handler = json.loads(settings.read_text())["hooks"]["MessageDisplay"][0]["hooks"][0]
    assert handler["timeout"] == 40 and handler["command"].endswith("MessageDisplay 39")


def test_install_leaves_everything_else_in_the_file_exactly_as_it_was(cfg, settings):
    settings.parent.mkdir(parents=True)
    original = json.dumps(EXISTING, indent=4)
    settings.write_text(original)
    os.chmod(settings, 0o644)

    report = installer.install(cfg, settings)
    after = json.loads(settings.read_text())
    assert after["model"] == "fable" and after["permissions"] == EXISTING["permissions"]
    assert after["hooks"]["Notification"] == EXISTING["hooks"]["Notification"]
    assert after["hooks"]["PreToolUse"][0] == EXISTING["hooks"]["PreToolUse"][0]      # his own hook, still first
    assert installer.MARKER in after["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
    assert mode_of(settings) == 0o644
    # A copy of the file as it was.
    backup = Path(report["backup"])
    assert backup.read_text() == original and backup.parent == settings.parent
    assert ".before-claude-gateway-" in backup.name

    # Removing the gateway gives the same settings back.
    removed = installer.uninstall(settings)
    assert removed["removed"] == len(ALL_EVENTS)
    assert json.loads(settings.read_text()) == EXISTING


def test_install_twice_changes_nothing_the_second_time(cfg, settings):
    installer.install(cfg, settings)
    first = settings.read_text()
    report = installer.install(cfg, settings)
    assert report["changed"] is False and report["backup"] is None and settings.read_text() == first
    assert len(list(settings.parent.glob("settings.json.before-*"))) == 0


def test_a_dry_run_writes_nothing(cfg, settings):
    report = installer.install(cfg, settings, dry_run=True)
    assert report["dry_run"] and list(report["would_write"]) == ALL_EVENTS
    assert not settings.exists() and not paths.shim_file().exists()
    installer.install(cfg, settings)
    before = settings.read_text()
    assert installer.uninstall(settings, dry_run=True)["removed"] == len(ALL_EVENTS)
    assert settings.read_text() == before


def test_the_answer_gate_can_be_left_out_and_added_later(cfg, settings):
    installer.install(cfg, settings, answer_gate=False)
    assert "MessageDisplay" not in json.loads(settings.read_text())["hooks"]
    assert installer.status(settings)["missing"] == ["MessageDisplay"]
    installer.install(cfg, settings)
    assert installer.status(settings)["missing"] == []
    assert all(len(groups) == 1 for groups in json.loads(settings.read_text())["hooks"].values())


def test_uninstall_with_nothing_to_remove_touches_nothing(settings):
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(EXISTING))
    report = installer.uninstall(settings)
    assert report["removed"] == 0 and report["backup"] is None
    assert json.loads(settings.read_text()) == EXISTING
    assert installer.uninstall(settings.with_name("missing.json"))["removed"] == 0


def test_uninstall_removes_the_hooks_key_when_only_the_gateway_was_in_it(cfg, settings):
    installer.install(cfg, settings)
    installer.uninstall(settings)
    assert json.loads(settings.read_text()) == {}


@pytest.mark.parametrize("content", ["{not json", '["a", "list"]', '{"hooks": []}', '{"hooks": {"Stop": {}}}'])
def test_a_settings_file_the_installer_cannot_read_safely_is_not_touched(cfg, settings, content):
    settings.parent.mkdir(parents=True)
    settings.write_text(content)
    with pytest.raises(ValueError):
        installer.install(cfg, settings)
    assert settings.read_text() == content


def test_status_says_what_is_connected(cfg, settings):
    assert installer.status(settings)["installed"] == [] and installer.status(settings)["shim_present"] is False
    installer.install(cfg, settings)
    report = installer.status(settings)
    assert report["installed"] == ALL_EVENTS and report["missing"] == [] and report["shim_present"]
    assert report["hooks_disabled"] is False
    data = json.loads(settings.read_text())
    data["disableAllHooks"] = True
    settings.write_text(json.dumps(data))
    assert installer.status(settings)["hooks_disabled"] is True
    settings.write_text("{broken")
    assert "error" in installer.status(settings)


def test_the_default_target_is_the_users_claude_code_settings(cfg):
    installer.install(cfg)
    assert (Path.home() / ".claude" / "settings.json").exists()
    assert installer.status()["installed"] == ALL_EVENTS


def test_nothing_secret_is_written_into_the_settings_file_or_the_script(cfg, settings):
    installer.install(cfg, settings)
    token = state.read_token()
    assert token and token not in settings.read_text() and token not in paths.shim_file().read_text()
    assert paths.hook_headers_file().read_text() == f"X-Claude-Gateway-Token: {token}\n"
    assert mode_of(paths.hook_headers_file()) == 0o600 and mode_of(paths.token_file()) == 0o600
    assert mode_of(paths.shim_file()) == 0o700 and mode_of(paths.home()) == 0o700


# ------------------------------------------------------------ the hook shim
def run_hook(event: str, payload: dict, *, wait: str = "5", command: str = "") -> subprocess.CompletedProcess:
    """Run the hook the way Claude Code does: through ``sh -c``, JSON on stdin."""
    command = command or f"'{paths.shim_file()}' {event} {wait}"
    return subprocess.run(["sh", "-c", command], input=json.dumps(payload), capture_output=True, text=True,
                          timeout=30, env=dict(os.environ))


@pytest.fixture
def live(settings):
    """A gateway on a real port, with Claude Code "connected" to it."""
    port = free_port()
    cfg = make_config(f'''
        [gateway]
        port = {port}
    ''')
    installer.install(cfg, settings)
    gateway = Gateway(cfg, {}, settle_seconds=0)
    with serving(create_app(gateway, token=state.token()), port):
        yield gateway


PROMPT = {"session_id": "s1", "hook_event_name": "UserPromptSubmit", "cwd": "/work/acme-app",
          "prompt": "gateway test: block this prompt"}


def test_while_the_switch_is_off_the_hook_exits_at_once_and_calls_nothing(cfg, settings):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.3)
    port = listener.getsockname()[1]
    installer.install(make_config(f'''
        [gateway]
        port = {port}
    '''), settings)
    started = time.monotonic()
    result = run_hook("UserPromptSubmit", PROMPT)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert time.monotonic() - started < 2
    with pytest.raises(socket.timeout):
        listener.accept()                       # nobody connected
    listener.close()


def test_with_the_switch_on_the_hook_prints_the_gateways_decision(live):
    state.set_enabled(True)
    result = run_hook("UserPromptSubmit", PROMPT)
    assert result.returncode == 0 and result.stderr == ""
    answer = json.loads(result.stdout)
    assert answer["decision"] == "block" and "gateway-test-block-prompt" in answer["reason"]

    clean = run_hook("UserPromptSubmit", dict(PROMPT, prompt="hello"))
    assert (clean.returncode, clean.stdout) == (0, "")           # no opinion: Claude Code carries on

    tool = run_hook("PreToolUse", {"session_id": "s1", "tool_name": "Bash", "tool_use_id": "t1",
                                   "tool_input": {"command": "rm -rf ~"}})
    assert json.loads(tool.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    shown = run_hook("MessageDisplay", {"session_id": "s1", "message_id": "m1", "index": 0, "final": True,
                                        "delta": "gateway test: withhold this answer"})
    assert json.loads(shown.stdout)["hookSpecificOutput"]["displayContent"].startswith(
        "[Claude Gateway withheld this answer.")
    assert live.journal.summary()["checks"] == 4


def test_the_command_in_the_settings_file_runs_as_written(live, settings):
    state.set_enabled(True)
    command = json.loads(settings.read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    result = run_hook("UserPromptSubmit", PROMPT, command=command)
    assert json.loads(result.stdout)["decision"] == "block"


def test_a_gateway_folder_with_a_space_in_its_path_still_works(tmp_path, monkeypatch, settings):
    home = tmp_path / "my gateway"
    monkeypatch.setenv("CLAUDE_GATEWAY_HOME", str(home))
    port = free_port()
    cfg = make_config(f'''
        [gateway]
        port = {port}
    ''')
    installer.install(cfg, settings)
    state.set_enabled(True)
    command = json.loads(settings.read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert command.startswith("'") and "my gateway" in command
    gateway = Gateway(cfg, {}, settle_seconds=0)
    with serving(create_app(gateway, token=state.token()), port):
        result = run_hook("UserPromptSubmit", PROMPT, command=command)
    assert json.loads(result.stdout)["decision"] == "block"


def test_text_that_is_awkward_in_a_shell_arrives_unchanged(live):
    state.set_enabled(True)
    awkward = "it's \"quoted\" $HOME `id` \\n é 日本 \n second line; rm -rf /"
    run_hook("UserPromptSubmit", dict(PROMPT, prompt=awkward))
    turn = live.sessions.session("s1", "claude_code").current
    assert turn.prompt == awkward


ON_BUT_DOWN = '''
    [gateway]
    port = {port}
    unreachable = "{policy}"
'''


def connect_to_nothing(settings: Path, policy: str) -> None:
    installer.install(make_config(ON_BUT_DOWN.format(port=free_port(), policy=policy)), settings)
    state.set_enabled(True)


def test_on_but_not_running_lets_claude_through_by_default(settings):
    connect_to_nothing(settings, "allow")
    for event in ALL_EVENTS:
        result = run_hook(event, PROMPT)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", ""), event


def test_on_but_not_running_blocks_when_set_to(settings):
    connect_to_nothing(settings, "block")
    assert paths.fail_closed_flag().exists()
    for event in ("UserPromptSubmit", "PreToolUse"):
        result = run_hook(event, PROMPT)
        assert result.returncode == 2 and result.stdout == ""          # exit 2: Claude Code blocks
        assert "Claude Gateway is on but not answering" in result.stderr and "claude-gateway off" in result.stderr
    answer = run_hook("MessageDisplay", {"session_id": "s1", "message_id": "m", "final": True, "delta": "x"})
    assert answer.returncode == 0
    assert "this answer is withheld" in json.loads(answer.stdout)["hookSpecificOutput"]["displayContent"]
    # Events that cannot block anything never fail a session.
    for event in ("SessionStart", "PostToolUse", "PostToolUseFailure", "Stop", "StopFailure", "SessionEnd"):
        result = run_hook(event, PROMPT)
        assert (result.returncode, result.stdout) == (0, ""), event


def test_changing_the_policy_back_removes_the_block(settings):
    connect_to_nothing(settings, "block")
    connect_to_nothing(settings, "allow")
    assert not paths.fail_closed_flag().exists()
    assert run_hook("UserPromptSubmit", PROMPT).returncode == 0


def test_a_failure_inside_the_gateway_counts_as_not_answering(live, settings):
    state.set_enabled(True)

    async def broken(event, payload):
        raise RuntimeError("bug")

    live.surface.handle = broken
    assert run_hook("UserPromptSubmit", PROMPT).returncode == 0             # default: let through
    paths.fail_closed_flag().write_text("block\n")
    assert run_hook("UserPromptSubmit", PROMPT).returncode == 2


def test_a_hook_with_the_wrong_token_is_not_answered(live):
    state.set_enabled(True)
    paths.hook_headers_file().write_text("X-Claude-Gateway-Token: wrong\n")
    result = run_hook("UserPromptSubmit", PROMPT)
    assert (result.returncode, result.stdout) == (0, "")
    assert live.journal.summary().get("checks", 0) == 0


def test_a_gateway_that_answers_too_slowly_counts_as_not_answering(live):
    import asyncio

    state.set_enabled(True)

    async def slow(event, payload):
        await asyncio.sleep(5)

    live.surface.handle = slow
    paths.fail_closed_flag().write_text("block\n")
    started = time.monotonic()
    result = run_hook("UserPromptSubmit", PROMPT, wait="1")
    assert result.returncode == 2 and time.monotonic() - started < 4


def test_the_hook_without_an_event_name_does_nothing(cfg, settings):
    installer.install(cfg, settings)
    state.set_enabled(True)
    result = subprocess.run([str(paths.shim_file())], input="{}", capture_output=True, text=True, timeout=10)
    assert (result.returncode, result.stdout) == (0, "")
