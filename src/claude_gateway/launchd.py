"""The gateway as a macOS login item (a launchd user agent).

``claude-gateway autostart on`` writes ``~/Library/LaunchAgents/com.yeack.claude-gateway.plist``
and loads it: macOS then starts the gateway when you log in and starts it again if
it stops for any reason other than ``claude-gateway stop``. While the login item is
there, ``start``, ``stop`` and ``restart`` go through launchd, so the two never fight
over the port:

    start    load the login item (or kick it if it is loaded but not running)
    stop     unload it: the gateway stays stopped until ``start`` or the next login
    restart  ``launchctl kickstart -k``: launchd stops it and starts it again

``autostart off`` unloads it and deletes the file. The server's own output goes to
``gateway.log``, as with ``claude-gateway start``.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import paths

LABEL = "com.yeack.claude-gateway"
#: Set in the login item's environment, so the server knows launchd will start it again.
ENV_FLAG = "CLAUDE_GATEWAY_LAUNCHD"
LAUNCHCTL = "/bin/launchctl"


class LaunchdError(RuntimeError):
    pass


def plist_path() -> Path:
    override = os.environ.get("CLAUDE_GATEWAY_LAUNCH_AGENTS")      # tests
    folder = Path(override).expanduser() if override else Path.home() / "Library" / "LaunchAgents"
    return folder / f"{LABEL}.plist"


def domain() -> str:
    return f"gui/{os.getuid()}"


def target() -> str:
    return f"{domain()}/{LABEL}"


def under_launchd() -> bool:
    """True inside a gateway server that the login item started."""
    return os.environ.get(ENV_FLAG) == "1"


def installed() -> bool:
    return plist_path().exists()


def definition(python: Optional[str] = None) -> Dict[str, Any]:
    """What the plist says: run ``python -m claude_gateway.server`` at login, keep it running."""
    env = {ENV_FLAG: "1", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "PYTHONDONTWRITEBYTECODE": "1"}
    if os.environ.get("CLAUDE_GATEWAY_HOME"):
        env["CLAUDE_GATEWAY_HOME"] = str(paths.home())
    log = str(paths.log_file())
    return {
        "Label": LABEL,
        "ProgramArguments": [python or sys.executable, "-m", "claude_gateway.server"],
        "RunAtLoad": True,
        # Started again whenever it stops; `stop` unloads the job, so it stays stopped.
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "WorkingDirectory": str(Path.home()),
        "EnvironmentVariables": env,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def render(python: Optional[str] = None) -> bytes:
    return plistlib.dumps(definition(python), sort_keys=False)


# ------------------------------------------------------------- launchctl
def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run([LAUNCHCTL, *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LaunchdError(f"launchctl {' '.join(args[:1])}: {exc}") from exc
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise LaunchdError(f"launchctl {args[0]} failed ({done.returncode})" + (f": {detail[-1]}" if detail else ""))
    return done


def loaded() -> bool:
    return _launchctl("print", target(), check=False).returncode == 0


def job_pid() -> Optional[int]:
    """The pid launchd has for the job, if it is loaded and running."""
    done = _launchctl("print", target(), check=False)
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        key, _, value = line.strip().partition(" = ")
        if key == "pid":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def write(python: Optional[str] = None) -> bool:
    """Write the plist; True when it changed."""
    path = plist_path()
    content = render(python)
    try:
        if path.read_bytes() == content:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    # The log is created owner-only before launchd opens it for appending.
    log = paths.log_file()
    paths.ensure_home()
    os.close(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    tmp = path.with_suffix(".plist.tmp")
    tmp.write_bytes(content)
    tmp.chmod(0o644)
    tmp.replace(path)
    return True


def load() -> None:
    if not loaded():
        _launchctl("bootstrap", domain(), str(plist_path()))


def unload() -> None:
    if loaded():
        _launchctl("bootout", target())


def kick(restart: bool = False) -> None:
    args: List[str] = ["kickstart"] + (["-k"] if restart else []) + [target()]
    _launchctl(*args)


def remove() -> bool:
    """Unload and delete the plist; True when there was one."""
    unload()
    path = plist_path()
    if path.exists():
        path.unlink()
        return True
    return False
