"""Tests for the app-harness context block injected into the agent prompt."""

from __future__ import annotations

from types import SimpleNamespace

import cecli.helpers.app_harness as app_harness
from cecli.coders.agent_coder import AgentCoder


def test_app_automation_context_uses_bash_heredoc_on_posix(monkeypatch):
    coder = SimpleNamespace()
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: True)
    monkeypatch.setattr("cecli.coders.agent_coder.platform.system", lambda: "Linux")
    monkeypatch.setattr("cecli.helpers.app_harness.interop.is_wsl", lambda: False)

    context = AgentCoder.get_app_automation_context(coder)

    assert context.startswith('<harness type="app_automation"')
    assert "app-harness --window" in context
    assert "<<'PY'" in context


def test_app_automation_context_uses_here_string_under_powershell(monkeypatch):
    coder = SimpleNamespace()
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: True)
    monkeypatch.setattr("cecli.coders.agent_coder.platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "cecli.coders.agent_coder.get_windows_parent_process_name",
        lambda: "pwsh.exe",
    )

    context = AgentCoder.get_app_automation_context(coder)

    assert "'@ | app-harness" in context
    assert "```powershell" in context
    assert "<<" not in context


def test_app_automation_context_uses_pipeline_under_cmd(monkeypatch):
    coder = SimpleNamespace()
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: True)
    monkeypatch.setattr("cecli.coders.agent_coder.platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "cecli.coders.agent_coder.get_windows_parent_process_name",
        lambda: "cmd.exe",
    )

    context = AgentCoder.get_app_automation_context(coder)

    assert "echo print(windows()) | app-harness" in context
    assert "```bat" in context
    assert "<<" not in context


def test_app_automation_context_requires_bridge(monkeypatch):
    coder = SimpleNamespace()
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: False)

    assert AgentCoder.get_app_automation_context(coder) is None


def test_static_context_blocks_include_app_automation(monkeypatch):
    from cecli.helpers.conversation import ConversationService
    from cecli.helpers.conversation.integration import ConversationChunks

    added = []

    class Manager:
        def add_message(self, message_dict=None, **kwargs):
            added.append((message_dict, kwargs))

    class Coder:
        def __init__(self):
            self.uuid = "app-automation-test"
            self.allowed_context_blocks = {"app_automation", "browser_automation"}

        def get_cached_context_block(self, block_name):
            return f'<harness type="{block_name}"></harness>'

    manager = Manager()
    monkeypatch.setattr(ConversationService, "get_manager", lambda _coder: manager)

    coder = Coder()
    chunks = ConversationChunks(coder)
    chunks.add_static_context_blocks()

    hash_keys = [kwargs["hash_key"] for _, kwargs in added]
    assert ("static", "app_automation") in hash_keys
    assert ("static", "browser_automation") in hash_keys


def test_app_automation_context_uses_host_windows_under_wsl(monkeypatch):
    coder = SimpleNamespace()
    monkeypatch.setattr(app_harness, "is_app_harness_available", lambda: True)
    monkeypatch.setattr("cecli.coders.agent_coder.platform.system", lambda: "Linux")
    monkeypatch.setattr("cecli.helpers.app_harness.interop.is_wsl", lambda: True)

    context = AgentCoder.get_app_automation_context(coder)

    assert context.startswith('<harness type="app_automation"')
    assert "app-harness --host windows --window \"<title>\" - <<'PY'" in context


def test_is_app_harness_available_when_cli_installed_without_bridge(monkeypatch):
    monkeypatch.setattr(
        app_harness.shutil,
        "which",
        lambda cmd: "/usr/bin/app-harness" if cmd == "app-harness" else None,
    )
    monkeypatch.setattr(app_harness, "_find_binary", lambda: None)
    monkeypatch.setattr(app_harness, "discover_bridge_file", lambda: None)

    assert app_harness.is_app_harness_available() is True


def test_wsl_discovery_finds_windows_bridge_and_binary(monkeypatch, tmp_path):
    from cecli.helpers.app_harness import client, interop

    win_user = tmp_path / "Users" / "alice"
    bridge_dir = win_user / "AppData" / "Local" / "cecli"
    bridge_dir.mkdir(parents=True)
    bridge_file = bridge_dir / "bridge.json"
    bridge_file.write_text("{}", encoding="utf-8")
    exe_file = bridge_dir / "ce-underscore.exe"
    exe_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(client.sys, "platform", "linux")
    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("CECLI_CE_UNDERSCORE", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(client.Path, "home", classmethod(lambda cls: tmp_path / "linux_home"))
    monkeypatch.setattr(interop, "is_wsl", lambda: True)
    monkeypatch.setattr(interop, "_windows_user_roots", lambda: [win_user])

    assert client.discover_bridge_file() == bridge_file
    assert client._find_binary() == exe_file
