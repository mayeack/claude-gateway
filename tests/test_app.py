"""The gateway's HTTP server: who may call it, the switch, and a whole turn
arriving as hook events over HTTP."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from claude_gateway import paths, state
from claude_gateway.app import Gateway, create_app
from conftest import make_config

TOKEN = "test-token-not-a-real-one"


@pytest.fixture
def gateway():
    return Gateway(make_config(), {}, settle_seconds=0)


def client_for(gateway: Gateway, *, token: str = TOKEN, **kw) -> TestClient:
    headers = {"X-Claude-Gateway-Token": token} if token else {}
    return TestClient(create_app(gateway, token=TOKEN), base_url=f"http://127.0.0.1:{gateway.cfg.port}",
                      headers=headers, **kw)


def hook(http: TestClient, event: str, **payload):
    body = {"session_id": "s1", "hook_event_name": event, "cwd": "/work/acme-app"}
    body.update(payload)
    return http.post(f"/hook/{event}", json=body)


def wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting")


def turns() -> list:
    path = paths.turns_file()
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# ------------------------------------------------------- who may call it
def test_healthz_says_only_that_it_is_up(gateway):
    with client_for(gateway, token="") as http:
        answer = http.get("/healthz")
    assert answer.status_code == 200 and set(answer.json()) == {"ok", "service", "version"}


def test_everything_else_needs_the_token(gateway):
    with client_for(gateway, token="") as http:
        assert http.get("/api/status").status_code == 403
        assert http.get("/api/decisions").status_code == 403
        assert http.post("/api/state", json={"enabled": True}).status_code == 403
        assert hook(http, "UserPromptSubmit", prompt="hi").status_code == 403
        assert http.get("/api/status", headers={"X-Claude-Gateway-Token": "wrong"}).status_code == 403
    assert not state.load().enabled


def test_a_request_addressed_to_another_name_is_refused(gateway):
    """A web page that points its own domain at 127.0.0.1 still sends its own
    name in the Host header."""
    with client_for(gateway) as http:
        for name in ("evil.example", "evil.example:8787", "127.0.0.1:9999", ""):
            assert http.get("/healthz", headers={"Host": name}).status_code == 403
        assert http.get("/api/status", headers={"Host": "localhost:8787"}).status_code == 200


def test_a_request_from_another_site_is_refused(gateway):
    with client_for(gateway) as http:
        assert http.post("/api/state", json={"enabled": True},
                         headers={"Origin": "https://evil.example"}).status_code == 403
        assert http.post("/api/state", json={"mode": "enforce"},
                         headers={"Origin": "http://127.0.0.1:8787"}).status_code == 200
    assert not state.load().enabled


def test_the_page_is_served_with_a_policy_that_allows_only_its_own_script(gateway):
    with client_for(gateway, token="") as http:
        first, second = http.get("/"), http.get("/")
    assert first.status_code == 200 and "__NONCE__" not in first.text
    policy = first.headers["content-security-policy"]
    nonce = re.search(r"script-src 'nonce-([^']+)'", policy).group(1)
    assert f'nonce="{nonce}"' in first.text and "unsafe-inline" not in policy
    assert nonce not in second.headers["content-security-policy"]         # a new one per load
    assert first.headers["x-frame-options"] == "DENY" and first.headers["cache-control"] == "no-store"
    assert TOKEN not in first.text


# --------------------------------------------------------------- the switch
def test_while_the_switch_is_off_nothing_is_checked(gateway):
    with client_for(gateway) as http:
        answer = hook(http, "UserPromptSubmit", prompt="gateway test: block this prompt")
        assert answer.status_code == 204 and answer.content == b""
        assert http.get("/api/decisions").json() == {"decisions": []}


def test_switching_on_applies_to_the_next_event_and_off_again_stops_it(gateway):
    with client_for(gateway) as http:
        on = http.post("/api/state", json={"enabled": True})
        assert on.status_code == 200 and on.json()["enabled"] is True
        assert paths.enabled_flag().exists()                    # the file the hook shim reads
        blocked = hook(http, "UserPromptSubmit", prompt="gateway test: block this prompt")
        assert blocked.status_code == 200 and blocked.json()["decision"] == "block"
        assert http.post("/api/state", json={"enabled": False}).json()["enabled"] is False
        assert not paths.enabled_flag().exists()
        assert hook(http, "UserPromptSubmit", prompt="gateway test: block this prompt").status_code == 204


def test_the_mode_can_be_changed_and_bad_values_are_refused(gateway):
    with client_for(gateway) as http:
        assert http.post("/api/state", json={"mode": "monitor"}).json()["mode"] == "monitor"
        assert state.load().mode == "monitor"
        assert http.post("/api/state", json={"mode": "loose"}).status_code == 400
        assert http.post("/api/state", json={"enabled": "yes"}).status_code == 400
        assert http.post("/api/state", content=b"not json").status_code == 400
        assert http.post("/api/state", json=["enabled"]).status_code == 400
        assert state.load().mode == "monitor" and not state.load().enabled


def test_status_reports_the_switch_the_checks_and_the_counts(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="gateway test: block this prompt")
        hook(http, "UserPromptSubmit", prompt="hello")
        report = http.get("/api/status").json()
    assert report["enabled"] is True and report["mode"] == "enforce"
    assert report["inspectors"][0]["name"] == "agent_observability" and report["inspectors"][0]["ok"]
    assert report["counts"]["checks"] == 2 and report["counts"]["deny"] == 1 and report["counts"]["observe"] == 1
    assert report["claude_code"]["installed"] == [] and "UserPromptSubmit" in report["claude_code"]["missing"]
    assert TOKEN not in json.dumps(report)


def test_decisions_come_newest_first_with_a_short_subject(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="first question")
        hook(http, "PreToolUse", tool_name="Bash", tool_input={"command": "rm -rf /"}, tool_use_id="t1")
        decisions = http.get("/api/decisions?limit=1").json()["decisions"]
        everything = http.get("/api/decisions?limit=nonsense").json()["decisions"]
    assert len(decisions) == 1 and decisions[0]["stage"] == "tool_call" and decisions[0]["decision"] == "deny"
    assert decisions[0]["subject"] == 'Bash {"command": "rm -rf /"}'
    assert [d["stage"] for d in everything] == ["tool_call", "prompt"]
    on_disk = [json.loads(line) for line in paths.decisions_file().read_text().splitlines()]
    assert [d["stage"] for d in on_disk] == ["prompt", "tool_call"]
    assert (paths.decisions_file().stat().st_mode & 0o777) == 0o600


# ------------------------------------------------------------- hook events
def test_an_event_that_is_not_a_json_object_is_refused(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        assert http.post("/hook/UserPromptSubmit", content=b"{not json").status_code == 400
        assert http.post("/hook/UserPromptSubmit", json=["a", "list"]).status_code == 400
        assert http.post("/hook/UserPromptSubmit", content=b"").status_code == 204


def test_a_failure_inside_the_gateway_is_an_error_not_a_silent_pass(gateway):
    """The hook shim sees the failed request and applies the "gateway is not
    answering" policy."""
    state.set_enabled(True)

    async def broken(event, payload):
        raise RuntimeError("bug")

    gateway.surface.handle = broken
    with client_for(gateway) as http:
        answer = hook(http, "UserPromptSubmit", prompt="hi")
    assert answer.status_code == 500 and "bug" not in answer.text


def test_only_get_and_post_where_they_belong(gateway):
    with client_for(gateway) as http:
        assert http.get("/hook/UserPromptSubmit").status_code == 405
        assert http.get("/api/state").status_code == 405
        assert http.get("/nowhere").status_code == 404


# ------------------------------------------------------------ a whole turn
def test_a_whole_turn_over_http_is_recorded_once_it_ends(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        assert hook(http, "SessionStart", model="claude-fable-5-2").status_code == 204
        assert hook(http, "UserPromptSubmit", prompt="list the files").status_code == 204
        assert hook(http, "PreToolUse", tool_name="Bash", tool_input={"command": "ls"},
                    tool_use_id="t1").status_code == 204
        assert hook(http, "PostToolUse", tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="t1",
                    tool_response={"stdout": "a.py", "stderr": "", "interrupted": False}).status_code == 204
        refused = hook(http, "PreToolUse", tool_name="Bash", tool_input={"command": "rm -rf ~"}, tool_use_id="t2")
        assert refused.json()["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert hook(http, "MessageDisplay", message_id="m1", index=0, final=True,
                    delta="One file: a.py.").status_code == 204
        assert hook(http, "Stop", last_assistant_message="One file: a.py.").status_code == 204
        wait_for(lambda: gateway.turns_recorded == 1)
        assert http.get("/api/status").json()["turns_recorded"] == 1
    (record,) = turns()
    assert record["status"] == "completed" and record["prompt"] == "list the files"
    assert record["answer"] == "One file: a.py." and record["agent_name"] == "claude-gateway"
    assert [(t["name"], t["status"]) for t in record["tools"]] == [("Bash", "ok"), ("Bash", "denied")]
    assert (record["decision_prompt"], record["decision_tools"], record["decision_answer"]) == ("observe", "deny", "allow")
    assert (paths.turns_file().stat().st_mode & 0o777) == 0o600


def test_a_blocked_question_is_recorded_as_a_turn_of_its_own(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="gateway test: block this prompt")
        wait_for(lambda: gateway.turns_recorded == 1)
    (record,) = turns()
    assert record["status"] == "blocked" and record["answer"] == ""
    assert record["shown"].startswith("Claude Gateway blocked this question.")
    assert record["matched"] == ["gateway-observe-prompts", "gateway-test-block-prompt"]


def test_a_tool_call_claude_never_ran_is_recorded_as_not_run(gateway):
    """Claude asked for a tool, the person said no at the permission prompt."""
    state.set_enabled(True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="go")
        hook(http, "PreToolUse", tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="t1")
        hook(http, "Stop", last_assistant_message="I did not run it.")
        wait_for(lambda: gateway.turns_recorded == 1)
    assert turns()[0]["tools"][0]["status"] == "not_run"


def test_turns_still_open_when_the_gateway_stops_are_recorded_as_interrupted(gateway):
    state.set_enabled(True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="a long job")
        hook(http, "PreToolUse", tool_name="Bash", tool_input={"command": "sleep 600"}, tool_use_id="t1")
    # Leaving the block shut the server down.
    (record,) = turns()
    assert record["status"] == "interrupted" and record["prompt"] == "a long job"


def test_token_counts_come_from_claude_codes_own_transcript(gateway):
    state.set_enabled(True)
    transcript = Path.home() / ".claude" / "projects" / "acme" / "session.jsonl"
    transcript.parent.mkdir(parents=True)

    def line(message_id: str, **usage) -> str:
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return json.dumps({"type": "assistant", "timestamp": stamp,
                           "message": {"id": message_id, "model": "claude-fable-5-2", "usage": usage}})

    old = json.dumps({"type": "assistant", "timestamp": "2020-01-01T00:00:00Z",
                      "message": {"id": "old", "model": "claude-old", "usage": {"input_tokens": 999}}})
    transcript.write_text(old + "\n")
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="hi", transcript_path=str(transcript))
        with transcript.open("a") as handle:
            # One API message is written more than once as it streams; the last line is the full count.
            handle.write(line("m1", input_tokens=10, output_tokens=1) + "\n")
            handle.write(line("m1", input_tokens=10, output_tokens=40, cache_read_input_tokens=500) + "\n")
            handle.write(line("m2", input_tokens=5, output_tokens=20, cache_creation_input_tokens=100,
                              cache_creation={"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0})
                         + "\n")
            handle.write('{"type": "user", "message": {"content": "an \\"assistant\\" in quotes"}}\n')
            handle.write("not json at all\n")
        hook(http, "Stop", last_assistant_message="hello", transcript_path=str(transcript))
        wait_for(lambda: gateway.turns_recorded == 1)
    (record,) = turns()
    assert record["model"] == "claude-fable-5-2"
    assert record["usage"] == {"input_tokens": 615, "output_tokens": 60, "cache_read_input_tokens": 500,
                               "cache_creation_input_tokens": 100, "cache_creation_1h_input_tokens": 100,
                               "max_prompt_tokens": 510, "api_calls": 2}


def test_a_transcript_in_the_folder_claude_code_was_told_to_use_is_read(gateway, tmp_path, monkeypatch):
    state.set_enabled(True)
    config_dir = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    transcript = config_dir / "projects" / "acme" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="hi", transcript_path=str(transcript))
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        transcript.write_text(json.dumps({"type": "assistant", "timestamp": stamp, "message": {
            "id": "m1", "model": "claude-fable-5-2", "usage": {"input_tokens": 7, "output_tokens": 3}}}) + "\n")
        hook(http, "Stop", last_assistant_message="hello", transcript_path=str(transcript))
        wait_for(lambda: gateway.turns_recorded == 1)
    assert turns()[0]["usage"]["input_tokens"] == 7 and turns()[0]["model"] == "claude-fable-5-2"


def test_a_transcript_path_outside_claudes_folder_is_never_opened(gateway, tmp_path):
    state.set_enabled(True)
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text(json.dumps({"type": "assistant", "timestamp": "2999-01-01T00:00:00Z",
                                     "message": {"id": "x", "model": "m", "usage": {"input_tokens": 5}}}) + "\n")
    with client_for(gateway) as http:
        hook(http, "UserPromptSubmit", prompt="hi", transcript_path=str(elsewhere))
        hook(http, "Stop", last_assistant_message="hello", transcript_path=str(elsewhere))
        wait_for(lambda: gateway.turns_recorded == 1)
    assert turns()[0]["usage"] == {}
