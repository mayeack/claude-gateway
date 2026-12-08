"""Settings, tokens and the switch."""
from __future__ import annotations

import os
import stat

import pytest

from claude_gateway import config, paths, state
from conftest import make_config


def mode_of(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ----------------------------------------------------------------- settings
def test_the_built_in_defaults_are_what_the_readme_says():
    cfg = config.load()
    assert (cfg.host, cfg.port, cfg.mode, cfg.unreachable) == ("127.0.0.1", 8787, "enforce", "allow")
    assert (cfg.check_prompts, cfg.check_tool_calls, cfg.check_tool_results, cfg.check_answers) == (True, True, False, True)
    assert cfg.redact and cfg.hide_home and cfg.check_tools == "*" and cfg.hook_timeout_seconds == 25
    (ao,) = cfg.inspectors
    assert (ao.name, ao.type, ao.enabled, ao.fail_mode, ao.timeout_seconds) == (
        "agent_observability", "agent_observability", True, "closed", 10.0)
    assert ao.settings == {"controls": "local", "traces": "file", "realm": "us1", "project": "Claude Gateway",
                           "stream": "Claude Code", "agent_name": "claude-gateway"}
    assert cfg.source is None and cfg.base_url == "http://127.0.0.1:8787"


def test_setup_writes_the_files_once_and_never_overwrites_them():
    created = config.write_defaults()
    assert created == [paths.config_file(), paths.secrets_file()]
    assert mode_of(paths.secrets_file()) == 0o600 and mode_of(paths.home()) == 0o700
    paths.config_file().write_text(config.DEFAULT_CONFIG.replace("port = 8787", "port = 9911"))
    paths.secrets_file().write_text("SPLUNK_AO_O11Y_API_TOKEN=mine\n")
    assert config.write_defaults() == []
    assert config.load().port == 9911 and config.load().source == paths.config_file()
    assert config.load_secrets() == {"SPLUNK_AO_O11Y_API_TOKEN": "mine"}


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "", "my-laptop.local", "::"])
def test_the_gateway_refuses_to_listen_anywhere_but_this_machine(host):
    with pytest.raises(config.ConfigError, match="loopback"):
        make_config(f'''
            [gateway]
            host = "{host}"
        ''')


@pytest.mark.parametrize("toml, problem", [
    ('[gateway]\nport = 80', "between 1024 and 65535"),
    ('[gateway]\nmode = "strict"', "gateway.mode must be one of enforce, monitor"),
    ('[gateway]\nunreachable = "maybe"', "gateway.unreachable must be one of allow, block"),
    ('[gateway]\nplugin_dirs = "~/checks"', "must be a list"),
    ('[claude_code]\ncheck_tools = "("', "not a valid regular expression"),
    ('[claude_code]\nhook_timeout_seconds = 1', "between 2 and 600"),
    ('[context]\n"bad name" = "x"', "letters, digits and underscores"),
    ('[context]\nteam = ["a"]', "must be text, a number or true/false"),
    ('[[inspectors]]\nname = "x"', "needs a type"),
    ('[[inspectors]]\ntype = "local_rules"\nfail_mode = "ajar"', "fail_mode must be one of open, closed"),
    ('[[inspectors]]\ntype = "local_rules"\ntimeout_seconds = 0', "between 0.1 and 120"),
    ('[[inspectors]]\ntype = "local_rules"\nstages = "prompt"', "stages must be a list"),
    ('[[inspectors]]\ntype = "local_rules"\n[[inspectors]]\ntype = "local_rules"', "names must differ"),
])
def test_settings_that_make_no_sense_are_refused_with_the_reason(toml, problem):
    with pytest.raises(config.ConfigError, match=problem):
        make_config(toml)


def test_a_broken_settings_file_is_reported_not_ignored():
    paths.ensure_home()
    paths.config_file().write_text("[gateway\nport = ")
    with pytest.raises(config.ConfigError, match="config.toml"):
        config.load()


def test_checks_that_could_outlast_claudes_wait_are_refused():
    """Otherwise a slow check would look like "the gateway is not answering",
    and a check set to block would be let through instead."""
    slow = '''
        [[inspectors]]
        name = "one"
        type = "local_rules"
        timeout_seconds = 15
        [[inspectors]]
        name = "two"
        type = "local_rules"
        timeout_seconds = 15
    '''
    with pytest.raises(config.ConfigError, match="may take 30s together, but Claude waits only 25s"):
        make_config(slow)
    assert make_config(slow + '''
        [claude_code]
        hook_timeout_seconds = 40
    ''').hook_timeout_seconds == 40
    # A disabled check does not count.
    assert make_config(slow.replace('name = "two"', 'name = "two"\n        enabled = false'))


def test_a_check_left_without_a_fail_mode_blocks_when_it_cannot_answer():
    cfg = make_config('''
        [[inspectors]]
        type = "local_rules"
    ''')
    assert cfg.inspectors[0].fail_mode == "closed" and cfg.inspectors[0].name == "local_rules"


def test_context_values_become_text():
    cfg = make_config('''
        [context]
        team = "field"
        tier = 2
        internal = true
    ''')
    assert cfg.context == {"team": "field", "tier": "2", "internal": "true"}


def test_everything_else_in_a_check_block_is_handed_to_the_check():
    cfg = make_config('''
        [[inspectors]]
        name = "ai_defense"
        type = "my_checks:AIDefense"
        fail_mode = "open"
        timeout_seconds = 4
        stages = ["Prompt", "response"]
        region = "us"
        rules = ["pii", "prompt-injection"]
    ''')
    (item,) = cfg.inspectors
    assert item.settings == {"region": "us", "rules": ["pii", "prompt-injection"]}
    assert item.stages == ["prompt", "response"] and item.fail_mode == "open" and item.timeout_seconds == 4


def test_the_safe_description_holds_no_check_settings():
    cfg = make_config(realm="us1", project="Secret Project Name")
    described = cfg.describe()
    assert "Secret Project Name" not in str(described)
    assert described["inspectors"] == [{"name": "agent_observability", "type": "agent_observability",
                                        "enabled": True, "fail_mode": "closed", "timeout_seconds": 10.0}]


# ------------------------------------------------------------------ secrets
def test_secrets_are_read_from_the_file_with_the_usual_env_file_shapes():
    paths.ensure_home()
    paths.secrets_file().write_text(
        "# a comment\n"
        "\n"
        "SPLUNK_AO_O11Y_API_TOKEN=plain-value\n"
        'export SPLUNK_AO_O11Y_TOKEN = "quoted value"\n'
        "OTHER_SERVICE_KEY='single'\n"
        "EMPTY=\n"
        "not a line\n")
    assert config.load_secrets() == {"SPLUNK_AO_O11Y_API_TOKEN": "plain-value",
                                     "SPLUNK_AO_O11Y_TOKEN": "quoted value", "OTHER_SERVICE_KEY": "single"}


def test_the_environment_wins_over_the_file(monkeypatch):
    paths.ensure_home()
    paths.secrets_file().write_text("SPLUNK_AO_O11Y_API_TOKEN=from-file\nOTHER=from-file\n")
    monkeypatch.setenv("SPLUNK_AO_O11Y_API_TOKEN", "from-env")
    monkeypatch.setenv("OTHER", "from-env")
    monkeypatch.setenv("SPLUNK_AO_CONTROL_TOKEN", "control")
    monkeypatch.setenv("UNRELATED_SECRET", "never read")
    assert config.load_secrets() == {"SPLUNK_AO_O11Y_API_TOKEN": "from-env", "OTHER": "from-env",
                                     "SPLUNK_AO_CONTROL_TOKEN": "control"}


def test_no_secrets_file_is_fine():
    assert config.load_secrets() == {} and config.secrets_file_problem() == ""


def test_a_secrets_file_others_can_read_is_a_problem():
    config.write_defaults()
    assert config.secrets_file_problem() == ""
    os.chmod(paths.secrets_file(), 0o644)
    assert "readable by other users (mode 644)" in config.secrets_file_problem()
    assert "chmod 600" in config.secrets_file_problem()


# ---------------------------------------------------------------- the switch
def test_the_switch_starts_off_in_the_configured_mode():
    assert state.load() == state.State(enabled=False, mode="enforce", updated_at=0.0)
    assert state.load("monitor").mode == "monitor"


def test_on_and_off_are_a_file_the_hook_can_see():
    on = state.set_enabled(True)
    assert on.enabled and paths.enabled_flag().exists() and mode_of(paths.enabled_flag()) == 0o600
    assert state.load().enabled and state.load().updated_at > 0
    state.set_enabled(False)
    assert not paths.enabled_flag().exists() and not state.load().enabled
    state.set_enabled(False)                                    # off twice is still off


def test_the_flag_file_is_the_truth_even_if_the_saved_state_disagrees():
    state.set_enabled(True)
    paths.enabled_flag().unlink()                               # someone removed it by hand
    assert state.load().enabled is False


def test_the_mode_is_remembered_across_on_and_off():
    state.set_mode("monitor")
    state.set_enabled(True)
    state.set_enabled(False)
    assert state.load().mode == "monitor"
    with pytest.raises(ValueError):
        state.set_mode("loose")
    paths.state_file().write_text("{broken")
    assert state.load("enforce").mode == "enforce"              # unreadable: back to the configured mode


def test_the_token_is_made_once_and_only_you_can_read_it():
    assert state.read_token() is None
    token = state.token()
    assert len(token) >= 40 and state.token() == token == state.read_token()
    assert mode_of(paths.token_file()) == 0o600


def test_the_files_the_hook_reads_follow_the_settings():
    state.sync_runtime_files(make_config('''
        [gateway]
        port = 9911
        unreachable = "block"
    '''))
    assert paths.endpoint_file().read_text() == "http://127.0.0.1:9911\n"
    assert paths.fail_closed_flag().exists()
    state.sync_runtime_files(make_config())
    assert paths.endpoint_file().read_text() == "http://127.0.0.1:8787\n" and not paths.fail_closed_flag().exists()
