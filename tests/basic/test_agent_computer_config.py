"""Tests for computer-use agent config defaults and context gating."""

from __future__ import annotations

from types import SimpleNamespace

import cecli.helpers.app_harness as app_harness
from cecli.coders.agent_coder import AgentCoder


def _config(metadata):
    coder = SimpleNamespace(args=None, start_up_errors=[])
    return AgentCoder._get_agent_config(coder, config=metadata)


def _context(monkeypatch, agent_config=None):
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: True)
    monkeypatch.setattr("cecli.coders.agent_coder.platform.system", lambda: "Linux")
    monkeypatch.setattr("cecli.helpers.app_harness.interop.is_wsl", lambda: False)
    coder = (
        SimpleNamespace() if agent_config is None else SimpleNamespace(agent_config=agent_config)
    )
    return AgentCoder.get_app_automation_context(coder)


def test_agent_config_computer_flags_default_to_false():
    config = _config({})

    assert config["computer_use"] is False
    assert config["voice_auto_submit"] is False


def test_agent_config_computer_flags_enabled():
    config = _config({"computer_use": True, "voice_auto_submit": True})

    assert config["computer_use"] is True
    assert config["voice_auto_submit"] is True


def test_subagent_config_inherits_enabled_computer_use():
    config = _config({"agent_config": {"computer_use": True}})

    assert config["computer_use"] is True
    assert config["voice_auto_submit"] is False


def test_computer_use_context_only_when_enabled(monkeypatch):
    disabled = _context(monkeypatch, {"computer_use": False})
    default = _context(monkeypatch)
    enabled = _context(monkeypatch, {"computer_use": True})

    assert "## Computer Use" not in disabled
    assert "## Computer Use" not in default
    assert "## App Automation" in disabled
    assert "## App Automation" in default
    assert "app-harness --window" in disabled
    assert "## Computer Use" in enabled
    assert "`Computer` tool" in enabled
    assert "action='status'" in enabled
    assert "`ComputerCheck`" not in enabled
    assert "desktop goal asynchronously" in enabled
    assert "screen.observe()" not in enabled
    assert "## App Automation" not in enabled
    assert "app-harness --window" not in enabled


def test_computer_use_context_follows_inherited_subagent_config(monkeypatch):
    subagent_config = _config({"agent_config": {"computer_use": True}})

    context = _context(monkeypatch, subagent_config)

    assert "## Computer Use" in context


def test_computer_use_context_still_requires_app_harness(monkeypatch):
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: False)
    coder = SimpleNamespace(agent_config={"computer_use": True})

    assert AgentCoder.get_app_automation_context(coder) is None
