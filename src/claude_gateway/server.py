"""Run the gateway server in this process: ``python -m claude_gateway.server``.

``claude-gateway start`` launches this in the background and points its output
at ``gateway.log``. Nothing here logs a question, an answer or a token.
"""
from __future__ import annotations

import logging
import os
import signal
import sys

import uvicorn

from . import config, paths, state
from .app import Gateway, create_app
from .surfaces import installer


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # These libraries log a line per request at INFO; keep the log to what matters.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    log = logging.getLogger("claude_gateway.server")
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        log.error("configuration problem: %s", exc)
        return 2
    problem = config.secrets_file_problem()
    if problem:
        log.error("%s", problem)
        return 2
    paths.ensure_home()
    token = state.token()
    installer.write_shim()                 # keeps the shim and its header file current
    state.sync_runtime_files(cfg)
    gateway = Gateway(cfg, config.load_secrets())
    app = create_app(gateway, token=token)
    pid_file = paths.pid_file()
    pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    current = state.load(cfg.mode)
    log.info("claude-gateway listening on %s (switch: %s, mode: %s, checks: %s)", cfg.base_url,
             "on" if current.enabled else "off", current.mode,
             ", ".join(i.name for i in cfg.inspectors if i.enabled) or "none")
    # Once it has shut down cleanly, uvicorn hands a termination signal back to
    # the process. Take SIGTERM here, so the lines after run() still execute.
    signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        # loop and http are named so the server runs the same way whether or
        # not optional packages (the Agent Observability SDK brings uvloop) are installed.
        server = uvicorn.Server(uvicorn.Config(
            app, host=cfg.host, port=cfg.port, log_level="warning", access_log=False,
            timeout_graceful_shutdown=8, server_header=False, loop="asyncio", http="h11"))
        server.run()
    except KeyboardInterrupt:              # Ctrl-C in `claude-gateway start --foreground`
        pass
    finally:
        try:
            if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
        log.info("claude-gateway stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
