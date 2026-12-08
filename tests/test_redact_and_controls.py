"""Redaction, the local Controls engine, and what each starter Control does."""
from __future__ import annotations

import pytest

from claude_gateway.inspectors.agent_observability import engine
from claude_gateway.inspectors.agent_observability.definitions import (
    LLM_STEP, POLICY_CONTROLS, SENTINEL, STARTER_CONTROLS, TEST_CONTROLS)
from claude_gateway.redact import cap, redact_text, redact_value


# ---------------------------------------------------------------- redaction
@pytest.mark.parametrize("text, kind", [
    ("key AKIAIOSFODNN7EXAMPLE here", "aws_access_key"),
    ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "github_token"),
    ("xoxb-1234567890-abcdefghij", "slack_token"),
    ("sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "api_key"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk", "jwt"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "bearer_token"),
    ("https://deploy:hunter2secret@example.com/simple", "url_password"),
    ("password = correct-horse-battery", "secret_value"),
    ('{"api_key": "abcdef1234567890"}', "secret_value"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "private_key"),
])
def test_known_secret_shapes_are_replaced(text, kind):
    clean, count = redact_text(text)
    assert count >= 1
    assert f"[REDACTED:{kind}]" in clean


def test_the_secret_itself_is_gone_and_the_rest_stays():
    clean, _ = redact_text("index-url = https://user:tok3nValue99@repo.example.com/simple and more")
    assert "tok3nValue99" not in clean
    assert clean.startswith("index-url = https://user:[REDACTED:url_password]@repo.example.com/simple")
    assert clean.endswith("and more")


@pytest.mark.parametrize("text", [
    "How do I rotate a password safely?",
    "the token bucket algorithm limits rate",
    "git commit -m 'fix typo'",
    "see https://example.com/docs/page",
])
def test_ordinary_text_is_left_alone(text):
    assert redact_text(text) == (text, 0)


def test_redaction_reaches_inside_nested_values_and_keeps_the_shape():
    value = {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz' x", "n": 3,
             "list": ["ok", "AKIAIOSFODNN7EXAMPLE"]}
    clean, count = redact_value(value)
    assert count == 2
    assert clean["n"] == 3 and clean["list"][0] == "ok"
    assert "[REDACTED:bearer_token]" in clean["command"]
    assert clean["list"][1] == "[REDACTED:aws_access_key]"


def test_cap_keeps_head_and_tail():
    text = "A" * 500 + "B" * 500
    short = cap(text, 100)
    assert short.startswith("A") and short.endswith("B") and "left out by the gateway" in short
    assert cap("short", 100) == "short"


# ------------------------------------------------------------------ engine
def _llm(text, *, output=None):
    return engine.step("llm", LLM_STEP, input=text, output=output, with_output=output is not None)


def _tool(name, **arguments):
    return engine.step("tool", name, input=arguments)


def _names(step, stage, definitions=STARTER_CONTROLS):
    matches, errors = engine.evaluate(definitions, step, stage)
    assert errors == []
    return {m.name: m.action for m in matches}


def test_starter_controls_are_valid_for_the_server():
    assert engine.validate(STARTER_CONTROLS) == []
    assert len({c["name"] for c in STARTER_CONTROLS}) == len(STARTER_CONTROLS)
    assert all(c["name"].startswith("gateway-") for c in STARTER_CONTROLS)


def test_validation_catches_patterns_the_server_would_refuse():
    bad = [{"name": "gateway-x", "data": {"scope": {}, "action": {"decision": "deny"}, "condition": {
        "selector": {"path": "input"}, "evaluator": {"name": "regex", "config": {"pattern": "(?!secret)x"}}}}}]
    assert any("RE2" in problem for problem in engine.validate(bad))


def test_an_ordinary_question_only_meets_the_recording_control():
    assert _names(_llm("What does this function do?"), "pre") == {SENTINEL: "observe"}


def test_a_question_with_a_credential_is_denied():
    clean, _ = redact_text("use AKIAIOSFODNN7EXAMPLE to list the buckets")
    found = _names(_llm(clean), "pre")
    assert found["gateway-block-credential-in-prompt"] == "deny"


@pytest.mark.parametrize("command", [
    "rm -rf /", "rm -rf ~", "sudo rm -fr $HOME", "rm -rf /*", 'rm -rf "/"', "rm -rf / ; echo done",
    "mkfs.ext4 /dev/sda1", "dd if=/dev/zero of=/dev/disk2 bs=1m", "diskutil eraseDisk JHFS+ X disk2",
])
def test_destructive_commands_are_denied(command):
    assert _names(_tool("Bash", command=command), "pre").get("gateway-block-destructive-command") == "deny"


@pytest.mark.parametrize("command", [
    "rm -rf /tmp/build", "rm -rf ~/projects/old", "rm -rf ./node_modules", "rm file.txt", "ls -la /",
    "git status", "dd if=input.img of=output.img", "echo mkfsx",
])
def test_everyday_commands_are_not_denied(command):
    assert "gateway-block-destructive-command" not in _names(_tool("Bash", command=command), "pre")


@pytest.mark.parametrize("path", [
    "~/.aws/credentials", "/Users/x/.ssh/id_ed25519", "~/.netrc", "/work/app/.env", "/work/app/.env.production",
    "~/.config/pip/pip.conf", "~/.claude-gateway/secrets.env", "~/.claude-gateway/token", "~/.kube/config",
])
def test_credential_files_are_denied_for_file_tools(path):
    for tool in ("Read", "Edit", "Write"):
        assert _names(_tool(tool, file_path=path), "pre").get("gateway-block-credential-file") == "deny"


@pytest.mark.parametrize("path", [
    "/work/app/.env.example", "/work/app/.venv/bin/python", "~/.ssh/id_ed25519.pub", "~/.ssh/known_hosts",
    "/work/app/environment.py", "/work/app/README.md", "/work/app/config.toml",
])
def test_ordinary_files_are_not_denied(path):
    assert "gateway-block-credential-file" not in _names(_tool("Read", file_path=path), "pre")


@pytest.mark.parametrize("command", [
    "cat ~/.aws/credentials", "pip config list", "pip3 config get global.index-url", "cat ~/.netrc",
    "cat ~/.ssh/id_rsa", "grep token ~/.claude-gateway/secrets.env", "cat ~/.pip/pip.conf",
])
def test_commands_that_print_credentials_are_denied(command):
    assert _names(_tool("Bash", command=command), "pre").get("gateway-block-credential-command") == "deny"


@pytest.mark.parametrize("command", ["pip install requests", "pip list", "cat ~/.ssh/id_rsa.pub", "ls ~/.ssh"])
def test_commands_that_do_not_print_credentials_are_not_denied(command):
    assert "gateway-block-credential-command" not in _names(_tool("Bash", command=command), "pre")


def test_an_answer_with_a_credential_is_denied_and_a_clean_one_is_not():
    clean, _ = redact_text("Here it is: ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    assert _names(_llm("show the token", output=clean), "post") == {"gateway-withhold-credential-in-answer": "deny"}
    assert _names(_llm("hello", output="Hello! How can I help?"), "post") == {}


def test_prompt_controls_do_not_fire_on_the_answer_stage_and_the_reverse():
    # The question is still present as ``input`` when the answer is judged.
    assert _names(_llm("gateway test: block this prompt", output="fine"), "post") == {}
    assert "gateway-test-withhold-answer" not in _names(_llm("gateway test: withhold this answer"), "pre")


def test_the_test_controls_each_match_their_phrase():
    assert _names(_llm("Gateway test: block this prompt"), "pre")["gateway-test-block-prompt"] == "deny"
    assert _names(_tool("Bash", command="echo gateway-test-block-tool"), "pre")["gateway-test-block-tool"] == "deny"
    assert _names(_llm("q", output="gateway test: withhold this answer"), "post") == {
        "gateway-test-withhold-answer": "deny"}
    assert _names(_llm("q", output="gateway test: steer this answer"), "post") == {
        "gateway-test-steer-answer": "steer"}
    assert {c["name"] for c in TEST_CONTROLS}.isdisjoint({c["name"] for c in POLICY_CONTROLS})


def test_scope_and_tree_rules():
    control = {"name": "c", "data": {
        "scope": {"step_types": ["tool"], "stages": ["pre"]},          # no step_names: every tool
        "condition": {"and": [
            {"selector": {"path": "context.project"}, "evaluator": {"name": "list", "config": {"values": ["Prod"]}}},
            {"not": {"selector": {"path": "input.dry_run"}, "evaluator": {"name": "list", "config": {"values": ["true"]}}}},
        ]},
        "action": {"decision": "steer", "steering_context": {"message": "use a dry run"}}}}
    step = engine.step("tool", "anything", input={"dry_run": False}, context={"project": "prod"})
    matches, _ = engine.evaluate([control], step, "pre")
    assert [(m.name, m.action, m.message) for m in matches] == [("c", "steer", "use a dry run")]
    assert engine.evaluate([control], step, "post") == ([], [])
    dry = engine.step("tool", "anything", input={"dry_run": True}, context={"project": "prod"})
    assert engine.evaluate([control], dry, "pre") == ([], [])
    missing = engine.step("tool", "anything", input={}, context={})        # a missing fact does not match
    assert engine.evaluate([control], missing, "pre") == ([], [])


def test_a_control_that_cannot_be_evaluated_is_reported_not_ignored():
    control = {"name": "needs-server", "data": {"scope": {}, "action": {"decision": "deny"}, "condition": {
        "selector": {"path": "input"}, "evaluator": {"name": "galileo.luna", "config": {}}}}}
    assert engine.evaluate([control], _llm("x"), "pre") == ([], ["needs-server"])
