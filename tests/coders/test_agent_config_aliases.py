"""Tests for agent configuration key aliases."""

from types import SimpleNamespace

from cecli.coders.agent_coder import AgentCoder


def _config(metadata):
    coder = SimpleNamespace(args=None, start_up_errors=[])

    return AgentCoder._get_agent_config(coder, config=metadata)


def test_allow_scripting_defaults_to_true():
    assert _config({})["allow_scripting"] is True


def test_allow_scripting_is_canonical():
    config = _config({"allow_scripting": False})

    assert config["allow_scripting"] is False
    assert "script" in config["tools_excludelist"]


def test_allow_orchestration_is_alias():
    config = _config({"allow_orchestration": False})

    assert config["allow_scripting"] is False
    assert "script" in config["tools_excludelist"]


def test_allow_scripting_wins_over_alias():
    config = _config({"allow_scripting": True, "allow_orchestration": False})

    assert config["allow_scripting"] is True
    assert "script" not in config["tools_excludelist"]

    config = _config({"allow_scripting": False, "allow_orchestration": True})

    assert config["allow_scripting"] is False
    assert "script" in config["tools_excludelist"]


def test_allow_scripting_none_falls_back_to_alias():
    config = _config({"allow_scripting": None, "allow_orchestration": False})

    assert config["allow_scripting"] is False


def test_script_excludelist_not_duplicated():
    config = _config({"allow_scripting": False, "tools_excludelist": ["script"]})

    assert config["tools_excludelist"].count("script") == 1
