"""The login item (launchd.py) and the Claude Gateway app (macapp.py).

launchctl is never run for real here: a fake stands in for it, so no test loads a
job into this Mac's launchd. The app test builds a real app with macOS's own tools,
in a temporary folder, without registering it."""
from __future__ import annotations

import argparse
import plistlib
import stat
import sys
from pathlib import Path
from typing import List

import pytest

from claude_gateway import cli, launchd, macapp, paths


class FakeLaunchctl:
    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.is_loaded = False

    def __call__(self, *args: str, check: bool = True):
        self.calls.append(list(args))
        verb = args[0]
        code = 0
        if verb == "print":
            code = 0 if self.is_loaded else 113
        elif verb == "bootstrap":
            self.is_loaded = True
        elif verb == "bootout":
            self.is_loaded = False
        out = "\tpid = 4242\n" if verb == "print" and self.is_loaded else ""
        return type("Done", (), {"returncode": code, "stdout": out, "stderr": ""})()

    def verbs(self) -> List[str]:
        return [" ".join(c[:2] if c[0] == "kickstart" else c[:1]) for c in self.calls if c[0] != "print"]


@pytest.fixture
def fake(monkeypatch):
    f = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_launchctl", f)
    monkeypatch.setattr(cli, "_running", lambda cfg: f.is_loaded)
    monkeypatch.setattr(cli, "_wait_running", lambda cfg, seconds=15.0, not_pid=None: f.is_loaded)
    monkeypatch.setattr(cli, "_wait_stopped", lambda cfg, seconds=15.0: not f.is_loaded)
    monkeypatch.setattr(sys, "platform", "darwin")
    return f


def test_the_login_item_runs_the_server_keeps_it_up_and_logs_to_the_gateway_log():
    d = launchd.definition("/venv/bin/python")
    assert d["Label"] == "com.yeack.claude-gateway"
    assert d["ProgramArguments"] == ["/venv/bin/python", "-m", "claude_gateway.server"]
    assert d["RunAtLoad"] is True and d["KeepAlive"] is True
    assert d["StandardOutPath"] == d["StandardErrorPath"] == str(paths.log_file())
    env = d["EnvironmentVariables"]
    assert env[launchd.ENV_FLAG] == "1" and env["CLAUDE_GATEWAY_HOME"] == str(paths.home())
    assert not any("TOKEN" in k or "SECRET" in k for k in env)


def test_writing_the_plist_is_private_where_it_matters_and_idempotent():
    assert launchd.write("/venv/bin/python") is True
    path = launchd.plist_path()
    assert path.parent == Path.home() / "Library" / "LaunchAgents"
    assert plistlib.loads(path.read_bytes())["Label"] == launchd.LABEL
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE(paths.log_file().stat().st_mode) == 0o600
    assert launchd.write("/venv/bin/python") is False


def test_autostart_on_loads_the_login_item_and_start_stop_restart_go_through_it(fake, capsys):
    args = argparse.Namespace(action="on", foreground=False)
    assert cli.cmd_autostart(args) == 0
    assert launchd.installed() and fake.is_loaded
    assert "login item on" in capsys.readouterr().out
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert not fake.is_loaded and "next login" in capsys.readouterr().out
    assert cli.cmd_start(argparse.Namespace(foreground=False)) == 0
    assert fake.is_loaded and "by the login item" in capsys.readouterr().out
    assert cli.cmd_restart(argparse.Namespace(foreground=False)) == 0
    assert fake.verbs() == ["bootstrap", "bootout", "bootstrap", "kickstart -k"]


def test_autostart_off_removes_the_login_item_and_keeps_the_gateway_running(fake, monkeypatch, capsys):
    started: List[bool] = []
    assert cli.cmd_autostart(argparse.Namespace(action="on", foreground=False)) == 0
    monkeypatch.setattr(cli, "cmd_start", lambda args: started.append(True) or 0)
    assert cli.cmd_autostart(argparse.Namespace(action="off", foreground=False)) == 0
    assert not launchd.installed() and not fake.is_loaded and started == [True]
    assert "login item removed" in capsys.readouterr().out


def test_the_apps_script_quotes_every_argument():
    script = macapp.applescript(['/Users/a b/py"thon', "-m", "claude_gateway.cli"])
    assert 'quoted form of "/Users/a b/py\\"thon"' in script
    assert 'quoted form of "ui" & " " & quoted form of "--start"' in script
    assert "display dialog errText" in script


@pytest.mark.skipif(sys.platform != "darwin" or not Path(macapp.OSACOMPILE).exists(), reason="macOS only")
def test_the_app_builds_with_its_icon_and_bundle_id_and_removes_only_itself(tmp_path):
    app = tmp_path / "Applications" / "Claude Gateway.app"
    macapp.build(app, ["/usr/bin/true"], register=False)
    assert macapp.bundle_id(app) == macapp.BUNDLE_ID
    assert (app / "Contents" / "Resources" / "applet.icns").stat().st_size > 10_000
    macapp.build(app, ["/usr/bin/true"], register=False)          # building again replaces it
    other = tmp_path / "Applications" / "Other.app"
    (other / "Contents").mkdir(parents=True)
    with pytest.raises(macapp.AppError):
        macapp.remove(other)
    assert macapp.remove(app) is True and not app.exists()
