from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from claude_gateway import config  # noqa: E402


@pytest.fixture(autouse=True)
def gateway_home(tmp_path, monkeypatch) -> Path:
    """Every test gets its own home folder and gateway folder, so none reads
    or writes the real ``~/.claude`` or ``~/.claude-gateway``."""
    user_home = tmp_path / "home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    home = user_home / ".claude-gateway"
    monkeypatch.setenv("CLAUDE_GATEWAY_HOME", str(home))
    for name in ("SPLUNK_AO_O11Y_API_TOKEN", "SPLUNK_AO_O11Y_TOKEN", "SPLUNK_AO_CONTROL_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return home


def make_config(overrides: str = "", **inspector: Any) -> config.Config:
    """The default configuration, with ``overrides`` (TOML) merged over it and
    keyword arguments applied to the agent_observability block."""
    data: Dict[str, Any] = tomllib.loads(config.DEFAULT_CONFIG)
    extra = tomllib.loads(overrides) if overrides else {}
    for section, values in extra.items():
        if section == "inspectors":
            data["inspectors"] = values
        else:
            data.setdefault(section, {}).update(values)
    if inspector:
        data["inspectors"][0].update(inspector)
    return config.parse(data)


@pytest.fixture
def cfg() -> config.Config:
    return make_config()
