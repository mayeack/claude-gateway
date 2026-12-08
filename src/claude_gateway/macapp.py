"""The Claude Gateway app: a small macOS app that opens the status page.

``claude-gateway app install`` builds ``~/Applications/Claude Gateway.app`` on this Mac with
``osacompile`` (nothing is downloaded). Opening the app runs ``claude-gateway ui --start``:
it starts the gateway if it is not running (through the login item when there is one),
then opens the status page with the token, the way ``claude-gateway ui`` does. If that
fails, the app shows the reason in a dialog.

The app holds no secret: it reads the token at the moment it runs, from the same
owner-only file the command line uses.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from importlib import resources
from pathlib import Path
from typing import List, Sequence

BUNDLE_ID = "com.yeack.claude-gateway.app"
APP_NAME = "Claude Gateway"
OSACOMPILE = "/usr/bin/osacompile"
PLUTIL = "/usr/bin/plutil"
CODESIGN = "/usr/bin/codesign"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/"
              "Support/lsregister")

_SCRIPT = """on run
\ttry
\t\tdo shell script {command}
\ton error errText
\t\tdisplay dialog errText with title "Claude Gateway" buttons {{"OK"}} default button "OK" with icon caution
\tend try
end run
"""


class AppError(RuntimeError):
    pass


def default_path() -> Path:
    return Path.home() / "Applications" / f"{APP_NAME}.app"


def cli_path() -> List[str]:
    """How the app runs the gateway's command line: this Python, ``-m claude_gateway.cli``."""
    return [sys.executable, "-m", "claude_gateway.cli"]


def _as_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def applescript(command: Sequence[str]) -> str:
    """The app's AppleScript: each argument passed through ``quoted form of``."""
    parts = " & \" \" & ".join(f"quoted form of {_as_string(arg)}" for arg in [*command, "ui", "--start"])
    return _SCRIPT.format(command=parts)


def _run(args: Sequence[str]) -> str:
    try:
        done = subprocess.run(list(args), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AppError(f"{Path(args[0]).name}: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise AppError(f"{Path(args[0]).name} failed" + (f": {detail[-1]}" if detail else ""))
    return done.stdout


def bundle_id(path: Path) -> str:
    try:
        return _run([PLUTIL, "-extract", "CFBundleIdentifier", "raw", str(path / "Contents" / "Info.plist")]).strip()
    except AppError:
        return ""


def build(path: Path, command: Sequence[str], *, register: bool = True) -> Path:
    for tool in (OSACOMPILE, PLUTIL, CODESIGN):
        if not Path(tool).exists():
            raise AppError(f"{tool} is missing; the app is built with macOS's own tools")
    if path.exists() and bundle_id(path) != BUNDLE_ID:
        raise AppError(f"{path} exists and is not the Claude Gateway app; it was left alone")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "main.applescript"
        source.write_text(applescript(command), encoding="utf-8")
        built = Path(tmp) / f"{APP_NAME}.app"
        _run([OSACOMPILE, "-o", str(built), str(source)])
        icon = resources.files("claude_gateway").joinpath("ui/app-icon.icns")
        with resources.as_file(icon) as icon_file:
            shutil.copyfile(icon_file, built / "Contents" / "Resources" / "applet.icns")
        info = str(built / "Contents" / "Info.plist")
        _run([PLUTIL, "-replace", "CFBundleIdentifier", "-string", BUNDLE_ID, info])
        _run([PLUTIL, "-replace", "CFBundleName", "-string", APP_NAME, info])
        _run([CODESIGN, "--force", "--deep", "--sign", "-", str(built)])
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.rmtree(path)
        shutil.move(str(built), str(path))
    path.touch()
    if register and Path(LSREGISTER).exists():
        try:
            _run([LSREGISTER, "-f", str(path)])
        except AppError:
            pass                    # only refreshes Spotlight's and the Dock's picture of the app
    return path


def remove(path: Path) -> bool:
    if not path.exists():
        return False
    if bundle_id(path) != BUNDLE_ID:
        raise AppError(f"{path} is not the Claude Gateway app; it was left alone")
    shutil.rmtree(path)
    return True
