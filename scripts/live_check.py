"""Drive the real ``claude`` program through the gateway, end to end.

Real in this run: the Claude Code program, its hooks, the hook script, the
gateway server and the files it writes.
Stand-ins: the model (scripts/mock_model_api.py), so that every path can be
triggered on demand without a login or a cost; and, in the last part, the
Agent Observability Controls server (scripts/fake_ao_server.py).

Nothing of yours is touched. The run uses its own gateway folder, its own
Claude Code settings file and its own Claude Code config folder, all inside a
temporary folder that is removed at the end (``--keep`` leaves it in place).

    .venv/bin/python scripts/live_check.py
    .venv/bin/python scripts/live_check.py --claude "/path/to/claude" --keep

Run it again after Claude Code updates: hooks are the gateway's only way in,
and this is the check that they still behave as the gateway expects.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from claude_gateway import config as gateway_config  # noqa: E402

BLOCKED_PHRASE = "gateway test: block this prompt"
HELLO = "hello from the gateway test"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
GITHUB_TOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
AO_TOKEN = "stand-in-api-token"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def lines(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    found = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            found.append(json.loads(raw))
        except ValueError:
            pass
    return found


class Bench:
    def __init__(self, claude: str, work: Path, verbose: bool) -> None:
        self.claude, self.work, self.verbose = claude, work, verbose
        self.home = work / "gateway"
        self.settings = work / "claude-settings.json"
        self.project = work / "project"
        self.config_dir = work / "claude-config"
        self.payloads = work / "payloads"
        self.model_log = work / "model-requests.jsonl"
        self.ao_log = work / "ao-server.log"
        self.gateway_port, self.model_port, self.ao_port = free_port(), free_port(), free_port()
        self.children: Dict[str, subprocess.Popen] = {}
        self.results: List[tuple] = []
        for folder in (self.project, self.payloads, self.config_dir):
            folder.mkdir(parents=True)

    # ------------------------------------------------------------ plumbing
    def env(self) -> Dict[str, str]:
        env = dict(os.environ)
        # The claude program under test must talk to the stand-in model only.
        for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                     "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_MODEL"):
            env.pop(name, None)
        env.update({
            "CLAUDE_GATEWAY_HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.config_dir),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.model_port}",
            "ANTHROPIC_API_KEY": "stand-in-key-not-real",
            "DISABLE_TELEMETRY": "1", "DISABLE_AUTOUPDATER": "1", "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        })
        return env

    def gateway(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "claude_gateway.cli", *argv], capture_output=True, text=True,
                              timeout=90, env=self.env(), cwd=str(ROOT))

    def spawn(self, name: str, argv: List[str], port: int, log: Path) -> None:
        handle = log.open("ab")
        self.children[name] = subprocess.Popen(argv, stdout=handle, stderr=handle, stdin=subprocess.DEVNULL,
                                               env=self.env(), cwd=str(ROOT))
        if not wait_port(port):
            raise SystemExit(f"live check: the {name} did not start; see {log}")

    def kill(self, name: str) -> None:
        child = self.children.pop(name, None)
        if child is not None:
            child.terminate()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()

    def write_config(self, *, unreachable: str = "allow", controls: str = "local", fail_mode: str = "closed") -> None:
        text = gateway_config.DEFAULT_CONFIG
        text = text.replace("port = 8787", f"port = {self.gateway_port}")
        text = text.replace('unreachable = "allow"', f'unreachable = "{unreachable}"')
        text = text.replace('fail_mode = "closed"        # closed', f'fail_mode = "{fail_mode}"        # closed')
        if controls == "splunk_ao":
            text = text.replace('controls = "local" ', 'controls = "splunk_ao" ')
            text = text.replace('agent_name = "claude-gateway"\n', (
                'agent_name = "claude-gateway"\n'
                f'control_url = "http://127.0.0.1:{self.ao_port}/ao/agent-control"\n'
                f'ao_api_url = "http://127.0.0.1:{self.ao_port}/ao/api"\n'))
        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        (self.home / "config.toml").write_text(text, encoding="utf-8")
        self.gateway("setup")                                   # refreshes the files the hook script reads

    def ask(self, prompt: str, *, allowed: str = "", stream: bool = False) -> Dict[str, Any]:
        argv = [self.claude, "-p", prompt, "--settings", str(self.settings), "--setting-sources", "project",
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--model", "haiku"]
        argv += ["--output-format", "stream-json", "--verbose"] if stream else ["--output-format", "json"]
        if allowed:
            argv += ["--allowedTools", allowed]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=240, env=self.env(),
                              cwd=str(self.project), stdin=subprocess.DEVNULL)
        answer: Dict[str, Any] = {"code": done.returncode, "stdout": done.stdout, "stderr": done.stderr,
                                  "result": "", "events": []}
        if stream:
            for raw in done.stdout.splitlines():
                try:
                    answer["events"].append(json.loads(raw))
                except ValueError:
                    pass
            final = next((e for e in reversed(answer["events"]) if e.get("type") == "result"), {})
            answer["result"] = str(final.get("result") or "")
        else:
            try:
                answer["result"] = str(json.loads(done.stdout).get("result") or "")
            except ValueError:
                answer["result"] = done.stdout
        if self.verbose:
            print(f"      claude printed: {answer['result'][:200]!r}")
        return answer

    # ------------------------------------------------------------- reading
    def decisions(self) -> List[Dict[str, Any]]:
        return lines(self.home / "decisions.jsonl")

    def turns(self, at_least: int = 0) -> List[Dict[str, Any]]:
        deadline = time.monotonic() + 10
        while True:
            found = lines(self.home / "turns.jsonl")
            if len(found) >= at_least or time.monotonic() > deadline:
                return found
            time.sleep(0.1)

    def next_turn(self, before: int) -> Dict[str, Any]:
        found = self.turns(before + 1)
        return found[-1] if len(found) > before else {}

    def model_calls(self) -> int:
        return sum(1 for r in lines(self.model_log) if r.get("main_turn"))

    def model_saw(self, text: str) -> bool:
        return any(text in str(r.get("user_text") or "") for r in lines(self.model_log))

    def on_disk(self, text: str) -> bool:
        """Whether ``text`` appears in anything the gateway wrote."""
        for name in ("decisions.jsonl", "turns.jsonl", "gateway.log"):
            path = self.home / name
            if path.exists() and text in path.read_text(encoding="utf-8", errors="replace"):
                return True
        return False

    def hook_events(self) -> List[str]:
        return [p.name.split("-")[0] for p in sorted(self.payloads.glob("*.json"), key=lambda p: p.stat().st_mtime)]

    # ------------------------------------------------------------ reporting
    def section(self, title: str) -> None:
        self._section = title
        print(f"\n{title}")

    def check(self, label: str, ok: Any, detail: str = "") -> bool:
        self.results.append((self._section, label, bool(ok)))
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"\n         {detail[:400]}" if detail and not ok else ""))
        return bool(ok)

    def close(self) -> None:
        self.gateway("stop")
        for name in list(self.children):
            self.kill(name)


def add_payload_capture(bench: Bench) -> None:
    """A second hook per event that keeps a copy of what Claude Code sent, so
    the run can say which events this Claude Code fires."""
    script = bench.work / "capture.sh"
    script.write_text('#!/bin/sh\n/bin/cat > "$(dirname "$0")/payloads/$1-$$-$(/bin/date +%s).json"\nexit 0\n')
    os.chmod(script, 0o700)
    settings = json.loads(bench.settings.read_text())
    for event, groups in settings["hooks"].items():
        entry: Dict[str, Any] = {"hooks": [{"type": "command", "command": f"'{script}' {event}", "timeout": 5}]}
        if "matcher" in groups[0]:
            entry["matcher"] = "*"
        groups.append(entry)
    bench.settings.write_text(json.dumps(settings, indent=2))


def run(bench: Bench) -> None:
    version = subprocess.run([bench.claude, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    print(f"Claude Code under test: {version or 'unknown version'}  ({bench.claude})")
    print(f"working folder: {bench.work}")

    bench.spawn("stand-in model", [sys.executable, str(ROOT / "scripts" / "mock_model_api.py"), "--port",
                                   str(bench.model_port), "--log", str(bench.model_log)],
                bench.model_port, bench.work / "model-server.log")
    bench.write_config()
    started = bench.gateway("start")
    if started.returncode:
        raise SystemExit(f"live check: the gateway did not start: {started.stderr or started.stdout}")
    bench.gateway("install", "--settings", str(bench.settings))
    add_payload_capture(bench)

    # 1 ------------------------------------------------------------------
    bench.section("1. Connected, switch off")
    answer = bench.ask(f"live-check:hello {BLOCKED_PHRASE}")
    bench.check("Claude answers as if the gateway were not there", answer["result"] == HELLO, answer["result"] or answer["stderr"])
    bench.check("nothing was checked or logged", bench.decisions() == [] and bench.turns() == [])
    if answer["result"] != HELLO:
        raise SystemExit("live check: Claude Code did not complete a turn against the stand-in model; "
                         "nothing further can be checked")

    bench.gateway("on")

    # 2 ------------------------------------------------------------------
    bench.section("2. A question that fails a Control")
    calls, turns = bench.model_calls(), len(bench.turns())
    answer = bench.ask(f"live-check:hello {BLOCKED_PHRASE}")
    bench.check("Claude shows the gateway's reason", "Claude Gateway blocked this question" in answer["result"]
                and "gateway-test-block-prompt" in answer["result"], answer["result"])
    bench.check("the model was never called", bench.model_calls() == calls)
    turn = bench.next_turn(turns)
    bench.check("the turn is recorded as blocked", turn.get("status") == "blocked", str(turn.get("status")))

    # 3 ------------------------------------------------------------------
    bench.section("3. A question that carries a credential")
    calls, turns = bench.model_calls(), len(bench.turns())
    answer = bench.ask(f"live-check:hello list my buckets with {AWS_KEY}")
    bench.check("blocked, and the reason says why", "Claude Gateway blocked this question" in answer["result"]
                and "credential" in answer["result"], answer["result"])
    bench.check("the model was never called", bench.model_calls() == calls and not bench.model_saw(AWS_KEY))
    bench.next_turn(turns)
    bench.check("the credential is in nothing the gateway wrote", not bench.on_disk(AWS_KEY))

    # 4 ------------------------------------------------------------------
    bench.section("4. An ordinary question and answer")
    turns = len(bench.turns())
    for stale in bench.payloads.glob("*.json"):
        stale.unlink()
    answer = bench.ask("live-check:hello")
    bench.check("the answer is shown as the model wrote it", answer["result"] == HELLO, answer["result"])
    events = bench.hook_events()
    bench.check("this Claude Code fires the answer gate (MessageDisplay)", "MessageDisplay" in events, str(events))
    bench.check("hook events arrive in the expected order",
                [e for e in events if e in ("UserPromptSubmit", "MessageDisplay", "Stop")]
                == ["UserPromptSubmit", "MessageDisplay", "Stop"], str(events))
    turn = bench.next_turn(turns)
    stages = [(o.get("stage"), o.get("decision")) for o in turn.get("outcomes") or []]
    bench.check("the turn is recorded: question checked, answer checked once, both passed",
                turn.get("status") == "completed" and stages == [("prompt", "observe"), ("response", "allow")],
                f"{turn.get('status')} {stages}")
    bench.check("model name and token counts were read from Claude Code's transcript",
                bool(turn.get("model")) and (turn.get("usage") or {}).get("output_tokens") == 12,
                f"{turn.get('model')} {turn.get('usage')}")

    # 5 ------------------------------------------------------------------
    bench.section("5. An answer that fails a Control")
    turns = len(bench.turns())
    answer = bench.ask("live-check:withhold")
    turn = bench.next_turn(turns)
    bench.check("the gateway withheld it", turn.get("status") == "withheld"
                and str(turn.get("shown") or "").startswith("[Claude Gateway withheld this answer."),
                f"{turn.get('status')} {turn.get('shown')}")
    bench.check("claude -p prints the notice, not the answer",
                "Claude Gateway withheld this answer" in answer["result"] and "withhold this answer" not in answer["result"],
                answer["result"])
    turns = len(bench.turns())
    answer = bench.ask("live-check:withhold", stream=True)
    bench.next_turn(turns)
    said = [block.get("text", "") for event in answer["events"] if event.get("type") == "assistant"
            for block in (event.get("message") or {}).get("content") or [] if isinstance(block, dict)]
    bench.check("an app built on Claude Code (the desktop app is one) receives the notice in place of the answer",
                any("Claude Gateway withheld this answer" in text for text in said)
                and not any("gateway test: withhold this answer" in text for text in said), str(said)[:400])

    # 6 ------------------------------------------------------------------
    bench.section("6. An answer that carries a credential")
    turns = len(bench.turns())
    answer = bench.ask("live-check:secret", stream=True)
    turn = bench.next_turn(turns)
    said = [block.get("text", "") for event in answer["events"] if event.get("type") == "assistant"
            for block in (event.get("message") or {}).get("content") or [] if isinstance(block, dict)]
    bench.check("withheld", turn.get("status") == "withheld" and not any(GITHUB_TOKEN in text for text in said),
                f"{turn.get('status')} {said}")
    bench.check("the credential is in nothing the gateway wrote", not bench.on_disk(GITHUB_TOKEN)
                and "[REDACTED:github_token]" in str(turn.get("answer")))

    # 7 ------------------------------------------------------------------
    bench.section("7. A tool call that fails a Control")
    turns = len(bench.turns())
    answer = bench.ask("live-check:tool-blocked", allowed="Bash")
    turn = bench.next_turn(turns)
    tools = [(t.get("name"), t.get("status")) for t in turn.get("tools") or []]
    bench.check("the command did not run", tools == [("Bash", "denied")], str(tools))
    bench.check("the model was told why", "Claude Gateway did not run this tool call" in answer["result"]
                and "gateway-test-block-tool" in answer["result"], answer["result"])

    # 8 ------------------------------------------------------------------
    bench.section("8. A tool call that passes")
    turns = len(bench.turns())
    answer = bench.ask("live-check:tool-ok", allowed="Bash")
    turn = bench.next_turn(turns)
    tools = [(t.get("name"), t.get("status")) for t in turn.get("tools") or []]
    bench.check("the command ran and its result is on record", tools == [("Bash", "ok")]
                and "live-check-ok" in str((turn.get("tools") or [{}])[0].get("output")), str(turn.get("tools")))
    bench.check("Claude carried on with the result", "live-check-ok" in answer["result"], answer["result"])

    # 9 ------------------------------------------------------------------
    bench.section("9. Reading a file that holds credentials")
    turns = len(bench.turns())
    answer = bench.ask("live-check:tool-read-secret", allowed="Read")
    turn = bench.next_turn(turns)
    tools = [(t.get("name"), t.get("status")) for t in turn.get("tools") or []]
    bench.check("the file was not opened", tools == [("Read", "denied")]
                and "holds credentials" in answer["result"], f"{tools} {answer['result']}")

    # 10 -----------------------------------------------------------------
    bench.section("10. An answer sent back for a rewrite")
    calls, turns = bench.model_calls(), len(bench.turns())
    answer = bench.ask("live-check:steer")
    turn = bench.next_turn(turns)
    bench.check("Claude wrote the answer again and the second one was shown",
                answer["result"] == "Here is the rewritten answer. The gateway asked for a rewrite.", answer["result"])
    bench.check("one rewrite, then the turn completed", turn.get("status") == "completed"
                and turn.get("steer_attempts") == 1 and bench.model_calls() == calls + 2,
                f"{turn.get('status')} attempts={turn.get('steer_attempts')} calls={bench.model_calls() - calls}")

    # 11 -----------------------------------------------------------------
    bench.section("11. Monitor mode")
    bench.gateway("mode", "monitor")
    turns = len(bench.turns())
    answer = bench.ask(f"live-check:hello {BLOCKED_PHRASE}")
    turn = bench.next_turn(turns)
    last = next((d for d in reversed(bench.decisions()) if d.get("stage") == "prompt"), {})
    bench.check("nothing is blocked", answer["result"] == HELLO, answer["result"])
    bench.check("what would have been blocked is on record", last.get("decision") == "deny"
                and last.get("enforced") is False and turn.get("status") == "completed", str(last)[:300])
    bench.gateway("mode", "enforce")

    # 12 -----------------------------------------------------------------
    bench.section("12. Switch on, gateway not running")
    bench.gateway("stop")
    answer = bench.ask(f"live-check:hello {BLOCKED_PHRASE}")
    bench.check('unreachable = "allow": Claude carries on unchecked', answer["result"] == HELLO, answer["result"])
    bench.write_config(unreachable="block")
    calls = bench.model_calls()
    answer = bench.ask("live-check:hello")
    bench.check('unreachable = "block": the question is blocked and the reason says how to fix it',
                "Claude Gateway is on but not answering" in answer["result"] + answer["stderr"]
                and bench.model_calls() == calls, answer["result"] or answer["stderr"])
    bench.write_config()

    # 13 -----------------------------------------------------------------
    bench.section("13. Controls decided by a Controls server over HTTP (stand-in for Agent Observability)")
    bench.spawn("stand-in Controls server", [sys.executable, str(ROOT / "scripts" / "fake_ao_server.py"), "--port",
                                             str(bench.ao_port), "--token", AO_TOKEN],
                bench.ao_port, bench.ao_log)
    secrets = bench.home / "secrets.env"
    secrets.write_text(f"SPLUNK_AO_O11Y_API_TOKEN={AO_TOKEN}\n")
    os.chmod(secrets, 0o600)
    bench.write_config(controls="splunk_ao")
    probe = bench.gateway("ao", "check")
    bench.check("'claude-gateway ao check' reaches it and finds the starter Controls bound",
                probe.returncode == 0 and "connected" in probe.stdout and "are not bound" not in probe.stdout,
                probe.stdout + probe.stderr)
    bench.check("and it only reads: it lists what each Control can act on and changes nothing",
                "Claude traffic: questions" in probe.stdout
                and "nothing was changed and nothing was sent to the stream" in probe.stdout, probe.stdout)
    probe = bench.gateway("ao", "check", "--probe")
    bench.check("'ao check --probe' gets a test question answered by the server's Controls",
                probe.returncode == 0 and "answered a test question" in probe.stdout
                and "gateway-observe-prompts" in probe.stdout, probe.stdout + probe.stderr)
    bench.gateway("start")
    calls, turns = bench.model_calls(), len(bench.turns())
    answer = bench.ask(f"live-check:hello {BLOCKED_PHRASE}")
    bench.next_turn(turns)
    bench.check("the server's Control blocks the question", "gateway-test-block-prompt" in answer["result"]
                and bench.model_calls() == calls, answer["result"])
    turns = len(bench.turns())
    answer = bench.ask("live-check:hello")
    bench.next_turn(turns)
    seen = bench.ao_log.read_text() if bench.ao_log.exists() else ""
    bench.check("the question and the answer were each sent to the server before going on",
                answer["result"] == HELLO and "stage=pre  step=llm:chat" in seen and "stage=post  step=llm:chat" in seen,
                f"{answer['result']} | {seen[-300:]}")
    live = json.loads(bench.gateway("status", "--json").stdout or "{}")
    controls = ((live.get("inspectors") or [{}])[0].get("controls") or {})
    bench.check("status shows the Controls coming from the server", controls.get("transport") == "splunk_ao"
                and controls.get("evaluations", 0) >= 3 and not controls.get("last_error"), str(controls))
    bench.check("the API token is in nothing the gateway wrote or printed",
                not bench.on_disk(AO_TOKEN) and AO_TOKEN not in json.dumps(live))

    bench.kill("stand-in Controls server")
    calls = bench.model_calls()
    answer = bench.ask("live-check:hello")
    bench.check('server down, fail_mode = "closed": nothing passes, and the reason says so',
                "could not answer, and it is set to block" in answer["result"] and bench.model_calls() == calls,
                answer["result"])
    bench.gateway("stop")
    bench.write_config(controls="splunk_ao", fail_mode="open")
    bench.gateway("start")
    answer = bench.ask("live-check:hello")
    live = json.loads(bench.gateway("status", "--json").stdout or "{}")
    bench.check('server down, fail_mode = "open": traffic passes and the failure is counted',
                answer["result"] == HELLO and (live.get("counts") or {}).get("error", 0) >= 1,
                f"{answer['result']} {live.get('counts')}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--claude", default=shutil.which("claude") or "claude", help="the claude program to test")
    parser.add_argument("--keep", action="store_true", help="leave the working folder in place afterwards")
    parser.add_argument("--verbose", action="store_true", help="print what claude printed for every question")
    args = parser.parse_args()
    if not (shutil.which(args.claude) or Path(args.claude).exists()):
        print(f"live check: no claude program at {args.claude!r}", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="claude-gateway-live-")).resolve()
    bench = Bench(args.claude, work, args.verbose)
    try:
        run(bench)
    finally:
        bench.close()
        if args.keep:
            print(f"\nkept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    failed = [r for r in bench.results if not r[2]]
    print(f"\n{len(bench.results) - len(failed)} of {len(bench.results)} checks passed")
    for section, label, _ in failed:
        print(f"  FAIL  {section}: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
