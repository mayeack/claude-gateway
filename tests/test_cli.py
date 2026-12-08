"""The ``claude-gateway`` command. Starting and stopping a background server
is exercised for real in test_start_stop below; everything else runs in-process."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claude_gateway import cli, config, paths, state
from claude_gateway.surfaces import installer
from helpers import free_port


def mode_of(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def port() -> int:
    """A gateway folder whose settings use a port nothing else is on, so no
    test ever talks to a gateway that is really running on this machine."""
    number = free_port()
    config.write_defaults()
    paths.config_file().write_text(config.DEFAULT_CONFIG.replace("port = 8787", f"port = {number}"))
    return number


def run(capsys, *argv: str):
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# -------------------------------------------------------------------- setup
def test_setup_creates_everything_private_to_you(capsys):
    code, out, _ = run(capsys, "setup")
    assert code == 0 and "created  ~/.claude-gateway/config.toml" in out and "created  ~/.claude-gateway/secrets.env" in out
    for path, mode in ((paths.home(), 0o700), (paths.secrets_file(), 0o600), (paths.token_file(), 0o600),
                       (paths.shim_file(), 0o700), (paths.hook_headers_file(), 0o600)):
        assert mode_of(path) == mode, path
    assert paths.endpoint_file().read_text() == "http://127.0.0.1:8787\n"
    assert not paths.enabled_flag().exists()                    # setting up switches nothing on
    assert not (Path.home() / ".claude" / "settings.json").exists()   # and connects nothing
    token = state.read_token()
    assert token not in out
    code, out, _ = run(capsys, "setup")
    assert code == 0 and "created" not in out and state.read_token() == token


def test_no_command_prints_help(capsys):
    code, out, _ = run(capsys)
    assert code == 0 and "claude-gateway" in out and "install | uninstall" in out


# --------------------------------------------------------------- the switch
def test_off_and_mode_work_without_a_running_server(capsys, port):
    state.set_enabled(True)
    code, out, _ = run(capsys, "off")
    assert code == 0 and out.startswith("OFF") and not state.load().enabled
    code, out, _ = run(capsys, "mode", "monitor")
    assert code == 0 and "mode: monitor (checks run and are logged, nothing is blocked)" in out
    assert state.load().mode == "monitor"
    code, out, _ = run(capsys, "mode", "enforce")
    assert "mode: enforce (a failed check blocks)" in out
    with pytest.raises(SystemExit):
        cli.main(["mode", "loose"])


def test_status_when_nothing_is_running(capsys, port):
    code, out, _ = run(capsys, "status")
    assert code == 0
    assert "Switch       OFF, enforce mode" in out
    assert "Server       not running ('claude-gateway start')" in out
    assert "Claude Code  not connected ('claude-gateway install')" in out
    code, out, _ = run(capsys, "status", "--json")
    report = json.loads(out)
    assert report["running"] is False and report["enabled"] is False and report["claude_code"]["installed"] == []


def test_status_warns_when_the_switch_is_on_but_nothing_is_running(capsys, port):
    state.set_enabled(True)
    _, out, _ = run(capsys, "status")
    assert "The switch is on but the gateway is not running: Claude traffic is let through unchecked." in out
    paths.config_file().write_text(paths.config_file().read_text().replace('unreachable = "allow"', 'unreachable = "block"'))
    _, out, _ = run(capsys, "status")
    assert "Claude traffic is BLOCKED." in out


def test_stop_when_nothing_is_running(capsys, port):
    code, out, _ = run(capsys, "stop")
    assert code == 0 and out.strip() == "not running"


def test_stop_never_signals_a_process_that_is_not_the_gateway(capsys, port):
    paths.pid_file().write_text(f"{os.getpid()}\n")            # this test process, not a gateway
    code, out, _ = run(capsys, "stop")
    assert code == 0 and out.strip() == "not running"


def test_ui_needs_a_running_gateway(capsys, port):
    code, _, err = run(capsys, "ui", "--print")
    assert code == 1 and "not running" in err


def test_a_broken_settings_file_stops_a_command_with_the_reason(capsys):
    paths.ensure_home()
    paths.config_file().write_text('[gateway]\nhost = "0.0.0.0"\n')
    with pytest.raises(SystemExit, match="configuration problem: gateway.host must be a loopback address"):
        cli.main(["status"])


# ------------------------------------------------------ connect / disconnect
def test_install_and_uninstall_against_a_named_settings_file(capsys, tmp_path, port):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"model": "fable"}))
    code, out, _ = run(capsys, "install", "--settings", str(target), "--dry-run")
    assert code == 0 and "would add 9 hook entries" in out and "nothing was changed (dry run)" in out
    assert json.loads(target.read_text()) == {"model": "fable"}

    code, out, _ = run(capsys, "install", "--settings", str(target))
    assert code == 0 and "connected: 9 hook entries" in out and "a copy of the file as it was" in out
    assert "the switch is OFF: Claude is untouched until you run 'claude-gateway on'" in out
    assert len(json.loads(target.read_text())["hooks"]) == 9

    code, out, _ = run(capsys, "install", "--settings", str(target))
    assert "already connected" in out

    code, out, _ = run(capsys, "uninstall", "--settings", str(target), "--dry-run")
    assert "would remove 9 hook entries" in out
    code, out, _ = run(capsys, "uninstall", "--settings", str(target))
    assert "disconnected: removed 9 hook entries" in out and json.loads(target.read_text()) == {"model": "fable"}
    code, out, _ = run(capsys, "uninstall", "--settings", str(target))
    assert "nothing to remove" in out


def test_install_without_the_answer_gate_says_what_that_means(capsys, tmp_path, port):
    target = tmp_path / "settings.json"
    code, out, _ = run(capsys, "install", "--settings", str(target), "--no-answer-gate")
    assert code == 0 and "connected: 8 hook entries" in out and "answers are checked after they are shown" in out


def test_install_refuses_a_settings_file_it_cannot_read(capsys, tmp_path, port):
    target = tmp_path / "settings.json"
    target.write_text("{broken")
    code, _, err = run(capsys, "install", "--settings", str(target))
    assert code == 1 and "could not update Claude Code's settings" in err and target.read_text() == "{broken"


# ----------------------------------------------------------------- simulate
def test_simulate_shows_what_the_checks_would_decide(capsys):
    code, out, _ = run(capsys, "simulate", "prompt", "What does this function do?")
    assert code == 0 and out.startswith("PASS (recorded)") and "gateway-observe-prompts [observe]" in out

    _, out, _ = run(capsys, "simulate", "prompt", "gateway test: block this prompt")
    assert out.startswith("BLOCKED") and "Test Control: the gateway blocked this question on purpose." in out
    assert "agent_observability: deny" in out and "via local" in out

    _, out, _ = run(capsys, "simulate", "tool", "rm -rf ~")
    assert out.startswith("BLOCKED") and "gateway-block-destructive-command [deny]" in out

    _, out, _ = run(capsys, "simulate", "tool", '{"file_path": "~/.aws/credentials"}', "--tool", "Read")
    assert out.startswith("BLOCKED") and "gateway-block-credential-file [deny]" in out

    _, out, _ = run(capsys, "simulate", "tool", "ls -la")
    assert out.startswith("PASS") and "no Control matched" in out

    _, out, _ = run(capsys, "simulate", "answer", "gateway test: steer this answer", "--prompt", "say it")
    assert out.startswith("SENT BACK")

    _, out, _ = run(capsys, "simulate", "prompt", "my key is AKIAIOSFODNN7EXAMPLE")
    assert out.startswith("BLOCKED") and "1 secret(s) were replaced before any check saw this" in out
    assert "AKIAIOSFODNN7EXAMPLE" not in out


def test_simulate_in_monitor_mode_and_as_json(capsys):
    _, out, _ = run(capsys, "simulate", "prompt", "gateway test: block this prompt", "--mode", "monitor")
    assert out.startswith("BLOCKED in enforce mode; let through in monitor mode")
    _, out, _ = run(capsys, "simulate", "prompt", "gateway test: block this prompt", "--json")
    report = json.loads(out)
    assert report["decision"] == "deny" and report["enforced"] is True
    assert report["matched"] == ["gateway-observe-prompts", "gateway-test-block-prompt"]


def test_simulate_writes_nothing_and_needs_no_server(capsys):
    run(capsys, "simulate", "prompt", "gateway test: block this prompt")
    assert not paths.decisions_file().exists() and not paths.turns_file().exists()


# ---------------------------------------------------------------- decisions
def test_decisions_lists_the_latest_from_the_file(capsys):
    code, out, _ = run(capsys, "decisions")
    assert code == 0 and out.strip() == "no decisions yet"
    import asyncio

    from claude_gateway.events import GatewayEvent, Stage
    from claude_gateway.journal import Journal
    from claude_gateway.pipeline import Pipeline

    pipeline, journal = Pipeline.build(config.load(), {}), Journal()
    for text, mode in (("hello", "enforce"), ("gateway test: block this prompt", "enforce"),
                       ("gateway test: block this prompt", "monitor")):
        event = GatewayEvent(stage=Stage.PROMPT, surface="t", session_id="s", turn_id="t", text=text)
        journal.record(asyncio.run(pipeline.run(event, mode)))
    code, out, _ = run(capsys, "decisions", "-n", "2")
    lines = out.strip().splitlines()
    assert len(lines) == 3 and " deny " in lines[0] and " deny* " in lines[1]
    assert "gateway-test-block-prompt" in lines[0] and lines[0].endswith("|  gateway test: block this prompt")
    assert lines[2] == "* monitor mode: decided and logged, not applied"


# ------------------------------------------------------------------- doctor
def test_doctor_before_and_after_setup(capsys, port):
    code, out, _ = run(capsys, "doctor")
    assert code == 1 and "FIX  gateway token" in out and "FIX  hook shim" in out and "thing(s) to fix" in out
    run(capsys, "setup")
    code, out, _ = run(capsys, "doctor")
    assert code == 0 and "no problems found" in out
    assert "note Claude Code is not connected" in out
    assert "check agent_observability: Controls from local, traces to file" in out
    assert state.read_token() not in out


def test_doctor_names_what_agent_observability_still_needs(capsys, port):
    run(capsys, "setup")
    text = paths.config_file().read_text().replace('controls = "local"', 'controls = "splunk_ao"').replace(
        'traces = "file"', 'traces = "splunk_ao"')
    paths.config_file().write_text(text)
    code, out, _ = run(capsys, "doctor")
    assert code == 1
    assert "FIX    API token for Controls is set" in out and "add SPLUNK_AO_O11Y_API_TOKEN to secrets.env" in out
    assert "FIX    ingest token for traces is set" in out
    paths.secrets_file().write_text("SPLUNK_AO_O11Y_API_TOKEN=a-token-value\nSPLUNK_AO_O11Y_TOKEN=another-value\n")
    os.chmod(paths.secrets_file(), 0o600)
    _, out, _ = run(capsys, "doctor")
    assert "ok     API token for Controls is set" in out and "a-token-value" not in out and "another-value" not in out


def test_doctor_flags_a_secrets_file_others_can_read(capsys, port):
    run(capsys, "setup")
    os.chmod(paths.secrets_file(), 0o644)
    code, out, _ = run(capsys, "doctor")
    assert code == 1 and "readable by other users" in out


# ----------------------------------------------------------------------- ao
def test_ao_commands_say_what_is_missing_before_calling_anything(capsys, port):
    for command in (["ao", "check"], ["ao", "controls"], ["ao", "stream"], ["ao", "remove"]):
        code, _, err = run(capsys, *command)
        assert code == 1 and "set realm in config.toml and SPLUNK_AO_O11Y_API_TOKEN in secrets.env first" in err


def test_ao_changes_need_an_explicit_apply():
    parser = cli.build_parser()
    assert parser.parse_args(["ao", "check"]).apply is False
    assert parser.parse_args(["ao", "check"]).probe is False          # asking the server a question is opt-in
    assert parser.parse_args(["ao", "check", "--probe"]).probe is True
    assert parser.parse_args(["ao", "controls"]).apply is False and parser.parse_args(["ao", "controls"]).enable is False
    args = parser.parse_args(["ao", "controls", "--apply", "--enable"])
    assert args.apply and args.enable
    assert parser.parse_args(["ao", "remove", "--apply"]).apply is True
    with pytest.raises(SystemExit):
        parser.parse_args(["ao", "check", "--apply"])        # check never changes anything
    with pytest.raises(SystemExit):
        parser.parse_args(["ao"])


def _row(name, decision, on, scope, reach):
    return {"name": name, "control_id": 1, "on": on, "decision": decision, "scope": scope, "reach": reach,
            "ours": name.startswith("gateway-")}


def test_ao_check_says_what_it_read_and_that_it_changed_nothing(capsys):
    report = {"realm": "us1", "project": "PseudoCo Assistant", "stream": "Client Value", "agent_name": "claude-gateway",
              "ok": True, "probed": False, "project_id": "p-1", "stream_id": "s-1", "starter_controls_bound": False,
              "bound": [_row("PseudoCoAssistant-block-off-topic", "deny", True, "llm step complete_chat, pre", []),
                        _row("PseudoCoAssistant-steer-financial-figures", "steer", True,
                             "llm step complete_chat, post", [])]}
    assert cli._say_check(report) == 0
    out = capsys.readouterr().out
    assert "realm us1, project 'PseudoCo Assistant', Agent stream 'Client Value'" in out
    assert "project id p-1, stream id s-1" in out
    assert "Controls bound to this stream: 2, 2 switched on" in out
    assert "PseudoCoAssistant-block-off-topic          deny     on   llm step complete_chat, pre" in out
    assert out.count("Claude traffic: none") == 2
    assert "None of them can act on Claude traffic." in out
    assert "starter Controls are not bound to this stream" in out
    assert "nothing was changed and nothing was sent to the stream" in out
    assert "add --probe" in out and "registers the gateway on the stream as the agent 'claude-gateway'" in out


def test_ao_check_reports_a_probe_and_the_registration_it_made(capsys):
    bound = [_row("gateway-observe-prompts", "observe", True, "llm step chat, pre", ["questions"]),
             _row("gateway-test-block-tool", "deny", False, "tool step Bash, pre", ["tool calls"])]
    report = {"realm": "us1", "project": "P", "stream": "S", "agent_name": "claude-gateway", "ok": True,
              "probed": True, "probe_ms": 412, "starter_controls_bound": True, "bound": bound,
              "controls_answering": ["gateway-observe-prompts"]}
    assert cli._say_check(report) == 0
    out = capsys.readouterr().out
    assert "Controls bound to this stream: 2, 1 switched on" in out
    assert "Claude traffic: questions" in out and "off  tool step Bash, pre" in out
    assert "None of them can act" not in out and "are not bound" not in out
    assert "answered a test question in 412 ms" in out and "now registered on the stream" in out
    assert "Controls that matched the test question: gateway-observe-prompts" in out
    assert "nothing was changed" not in out

    failed = dict(report, ok=False, error="HTTP 403: forbidden")
    assert cli._say_check(failed) == 1
    captured = capsys.readouterr()
    assert "the test question was not answered: HTTP 403: forbidden" in captured.err

    unreadable = {"realm": "us1", "project": "P", "stream": "S", "agent_name": "claude-gateway", "ok": False,
                  "probed": False, "error": "Agent stream 'S' was not found in project 'P'"}
    assert cli._say_check(unreadable) == 1
    captured = capsys.readouterr()
    assert "was not found" in captured.err and "connected" not in captured.out


# ------------------------------------------------------ start / on / stop
def gateway_cmd(*argv: str) -> subprocess.CompletedProcess:
    """The command as a person runs it: its own process."""
    return subprocess.run([sys.executable, "-m", "claude_gateway.cli", *argv], capture_output=True, text=True,
                          timeout=60, env=dict(os.environ))


def test_start_stop(port):
    """The background server for real: start, status, the switch, a hook
    through the shim, stop."""
    try:
        started = gateway_cmd("start")
        assert started.returncode == 0, started.stderr
        assert f"started at http://127.0.0.1:{port} (switch: off, mode: enforce)" in started.stdout
        assert gateway_cmd("start").stdout.strip() == f"already running at http://127.0.0.1:{port}"
        assert mode_of(paths.log_file()) == 0o600

        on = gateway_cmd("on")
        assert on.returncode == 0 and "ON (enforce mode)" in on.stdout
        assert "Claude Code is not connected yet" in on.stdout
        assert paths.enabled_flag().exists()

        hook = subprocess.run([str(paths.shim_file()), "UserPromptSubmit", "5"], capture_output=True, text=True,
                              input=json.dumps({"session_id": "s", "prompt": "gateway test: block this prompt"}),
                              timeout=30, env=dict(os.environ))
        assert json.loads(hook.stdout)["decision"] == "block"

        status = gateway_cmd("status")
        assert "Switch       ON, enforce mode" in status.stdout and "Server       running at" in status.stdout
        assert "1. agent_observability" in status.stdout and "this machine (10 starter Controls)" in status.stdout
        assert "1 checks: 1 blocked" in status.stdout
        live = json.loads(gateway_cmd("status", "--json").stdout)
        assert live["enabled"] is True and live["counts"]["deny"] == 1

        url = gateway_cmd("ui", "--print").stdout.strip()
        assert url == f"http://127.0.0.1:{port}/#t={state.read_token()}"

        listed = gateway_cmd("decisions")
        assert "gateway-test-block-prompt" in listed.stdout

        stopped = gateway_cmd("stop")
        assert stopped.returncode == 0 and stopped.stdout.startswith("stopped")
        assert "the switch is still on" in stopped.stdout and "let through unchecked" in stopped.stdout
        assert not paths.pid_file().exists()
        assert gateway_cmd("off").stdout.startswith("OFF")
        log = paths.log_file().read_text()
        assert "claude-gateway listening on" in log and "block this prompt" not in log
        assert state.read_token() not in log
    finally:
        gateway_cmd("stop")


def test_on_starts_the_server_when_it_is_not_running(port):
    try:
        on = gateway_cmd("on")
        assert on.returncode == 0 and "started at" in on.stdout and "ON (enforce mode)" in on.stdout
        installer.install(config.load())
        assert "Claude Code is not connected" not in gateway_cmd("on").stdout
    finally:
        gateway_cmd("stop")
        gateway_cmd("off")


def test_start_refuses_a_secrets_file_others_can_read(port):
    os.chmod(paths.secrets_file(), 0o644)
    result = gateway_cmd("start")
    assert result.returncode == 1 and "readable by other users" in result.stderr
