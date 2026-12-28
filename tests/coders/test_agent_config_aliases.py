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


def test_agent_config_argument_is_not_mutated():
    """_get_agent_config must not mutate the caller's agent_config dict."""
    metadata = {
        "agent_config": {
            "tools_includelist": ["grep"],
            "tools_excludelist": ["shell"],
            "include_context_blocks": ["todo_list"],
        }
    }

    config = _config(metadata)

    assert "yield" in config["tools_includelist"]
    assert metadata["agent_config"]["tools_includelist"] == ["grep"]
    assert metadata["agent_config"]["tools_excludelist"] == ["shell"]
    assert metadata["agent_config"]["include_context_blocks"] == ["todo_list"]
    assert "large_file_token_threshold" not in metadata["agent_config"]
    assert "allow_scripting" not in metadata["agent_config"]


def test_repeated_config_resolution_does_not_accumulate_defaults():
    """Repeated resolution of the same shared dict yields identical results."""
    metadata = {"agent_config": {"tools_includelist": ["grep"]}}

    first = _config(metadata)
    second = _config(metadata)

    assert first["tools_includelist"] == second["tools_includelist"]
    assert first["tools_excludelist"] == second["tools_excludelist"]
    assert metadata["agent_config"]["tools_includelist"] == ["grep"]
