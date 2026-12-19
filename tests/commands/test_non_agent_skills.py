"""Tests for loading and removing skills in non-agent edit modes (issue #782)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cecli.coders import Coder
from cecli.commands.skills import SkillsCommand
from cecli.commands.skills_helpers.load import cmd_load
from cecli.commands.skills_helpers.remove import cmd_remove
from cecli.helpers.conversation import ConversationService, MessageTag
from cecli.helpers.skills import SkillsManager, _skill_state_store
from cecli.io import InputOutput
from cecli.models import Model


def _write_skill(base_dir: Path, name: str, description: str, body: str) -> Path:
    skill_dir = base_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


@pytest.fixture
def isolated_skills_dir(tmp_path, monkeypatch):
    """Isolate Path.home() so global skills on the host don't leak into tests."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write_skill(
        skills_dir,
        "alpha-skill",
        "Alpha helper skill",
        "# Alpha Instructions\n\nFollow alpha steps carefully.",
    )
    _write_skill(
        skills_dir,
        "beta-skill",
        "Beta helper skill",
        "# Beta Instructions\n\nFollow beta steps carefully.",
    )
    return skills_dir


@pytest.fixture
def mock_io():
    io = MagicMock()
    io.tool_output = MagicMock()
    io.tool_error = MagicMock()
    io.tool_warning = MagicMock()
    return io


class _FakeCoder:
    """Minimal weak-referenceable coder stub for unit tests."""

    def __init__(self, edit_format, uuid=None, skills_manager=None):
        self.edit_format = edit_format
        self.uuid = uuid
        self.skills_manager = skills_manager


class TestNonAgentSkillCommands:
    """Verify /skills load and /skills remove work in non-agent edit modes."""

    @pytest.mark.parametrize("edit_format", ["diff-fenced", "whole", "udiff", "ask"])
    async def test_cmd_load_and_remove_in_non_agent_modes(
        self, isolated_skills_dir, mock_io, edit_format
    ):
        coder = _FakeCoder(edit_format=edit_format, uuid=f"uuid-{edit_format}")
        try:
            coder.skills_manager = SkillsManager([str(isolated_skills_dir)], coder=coder)

            load_result = await cmd_load(mock_io, coder, "alpha-skill")
            assert "Successfully executed load-skill." in load_result
            assert "alpha-skill" in coder.skills_manager._loaded_skills

            # Ensure stray debug output of edit_format was removed
            output_calls = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
            assert edit_format not in output_calls
            assert any("Skill 'alpha-skill' loaded successfully." in msg for msg in output_calls)

            # Loading the same skill twice is a safe no-op / deduped
            mock_io.tool_output.reset_mock()
            await cmd_load(mock_io, coder, "alpha-skill")
            output_calls = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
            assert any("already loaded" in msg for msg in output_calls)

            # Removing unloads cleanly
            mock_io.tool_output.reset_mock()
            remove_result = await cmd_remove(mock_io, coder, "alpha-skill")
            assert "Successfully executed remove-skill." in remove_result
            assert "alpha-skill" not in coder.skills_manager._loaded_skills
            output_calls = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
            assert any("removed successfully" in msg for msg in output_calls)
        finally:
            _skill_state_store.pop(coder.uuid, None)

    async def test_cmd_load_multiple_skills_and_missing_skill(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(edit_format="diff-fenced", uuid="uuid-multi")
        try:
            coder.skills_manager = SkillsManager([str(isolated_skills_dir)], coder=coder)
            await cmd_load(mock_io, coder, "alpha-skill missing-skill beta-skill")
            assert coder.skills_manager._loaded_skills == {"alpha-skill", "beta-skill"}
        finally:
            _skill_state_store.pop(coder.uuid, None)

    async def test_cmd_load_without_args_shows_usage(self, mock_io):
        coder = _FakeCoder(edit_format="diff-fenced", skills_manager=None)
        await cmd_load(mock_io, coder, "")
        output_calls = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
        assert any("Usage: /skills load <skill-name>" in msg for msg in output_calls)

    async def test_cmd_load_without_skills_manager(self, mock_io):
        coder = _FakeCoder(edit_format="diff-fenced", skills_manager=None)
        await cmd_load(mock_io, coder, "alpha-skill")
        output_calls = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
        assert any("Skills manager is not initialized" in msg for msg in output_calls)

    async def test_skills_command_dispatches_load_and_remove_in_non_agent_mode(
        self, isolated_skills_dir, mock_io
    ):
        coder = _FakeCoder(edit_format="diff-fenced", uuid="uuid-dispatch")
        try:
            coder.skills_manager = SkillsManager([str(isolated_skills_dir)], coder=coder)
            await SkillsCommand.execute(mock_io, coder, "load alpha-skill")
            assert "alpha-skill" in coder.skills_manager._loaded_skills

            await SkillsCommand.execute(mock_io, coder, "remove alpha-skill")
            assert "alpha-skill" not in coder.skills_manager._loaded_skills
        finally:
            _skill_state_store.pop(coder.uuid, None)

    def test_skills_command_help_reflects_non_agent_support(self):
        help_text = SkillsCommand.get_help()
        assert "work in any edit mode" in help_text
        assert "without tool calls" in help_text


class TestNonAgentCoderSkillContextInjection:
    """Verify non-agent coders initialize SkillsManager and inject skill context messages."""

    async def test_diff_fenced_coder_injects_and_prunes_skill_messages(
        self, isolated_skills_dir, tmp_path
    ):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        args = SimpleNamespace(
            agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}),
            tui=False,
            debug=False,
            use_enhanced_map=False,
        )
        model = Model("gpt-4o")
        coder = await Coder.create(
            main_model=model,
            edit_format="diff-fenced",
            io=io,
            args=args,
            use_git=False,
            root=str(tmp_path),
            stream=False,
            map_tokens=0,
        )
        try:
            assert coder.skills_manager is not None
            discovered = {s.name for s in coder.skills_manager.find_skills()}
            assert {"alpha-skill", "beta-skill"} <= discovered

            # Before loading, no active skill messages exist
            messages_before = coder.format_chat_chunks()
            assert not any(
                "Follow alpha steps carefully." in str(m.get("content", ""))
                for m in messages_before
            )

            # Load skill via command path (no tool calls)
            await cmd_load(io, coder, "alpha-skill")
            messages_after = coder.format_chat_chunks()
            skill_msgs = [
                m
                for m in messages_after
                if isinstance(m.get("content"), str)
                and "Follow alpha steps carefully." in m["content"]
            ]
            assert len(skill_msgs) == 1
            assert skill_msgs[0]["role"] == "user"
            assert "tool_calls" not in skill_msgs[0]
            assert 'type="active_skill"' in skill_msgs[0]["content"]

            # Repeated format_chat_chunks does not duplicate the skill message
            messages_again = coder.format_chat_chunks()
            skill_msgs_again = [
                m
                for m in messages_again
                if isinstance(m.get("content"), str)
                and "Follow alpha steps carefully." in m["content"]
            ]
            assert len(skill_msgs_again) == 1

            # Verify ConversationManager tagged it as ACTIVE_SKILLS
            active_skill_msgs = ConversationService.get_manager(coder).get_messages_dict(
                tag=MessageTag.ACTIVE_SKILLS
            )
            assert len(active_skill_msgs) == 1

            # Removing the skill prunes the message on next format_chat_chunks
            await cmd_remove(io, coder, "alpha-skill")
            messages_removed = coder.format_chat_chunks()
            assert not any(
                "Follow alpha steps carefully." in str(m.get("content", ""))
                for m in messages_removed
            )
            assert (
                ConversationService.get_manager(coder).get_messages_dict(
                    tag=MessageTag.ACTIVE_SKILLS
                )
                == []
            )
        finally:
            _skill_state_store.pop(coder.uuid, None)

    async def test_get_skills_config_respects_filters_and_handles_invalid_json(
        self, isolated_skills_dir, tmp_path
    ):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        args = SimpleNamespace(
            agent_config=json.dumps(
                {
                    "skills_paths": [str(isolated_skills_dir)],
                    "skills_includelist": ["alpha-skill"],
                    "skills_excludelist": ["beta-skill"],
                    "skills_init": ["alpha-skill"],
                }
            ),
            tui=False,
            debug=False,
            use_enhanced_map=False,
        )
        coder = await Coder.create(
            main_model=Model("gpt-4o"),
            edit_format="whole",
            io=io,
            args=args,
            use_git=False,
            root=str(tmp_path),
            stream=False,
            map_tokens=0,
        )
        try:
            assert coder.skills_manager is not None
            assert "alpha-skill" in coder.skills_manager._loaded_skills
            assert "beta-skill" not in coder.skills_manager._loaded_skills
            assert [s.name for s in coder.skills_manager.find_skills()] == ["alpha-skill"]

            # Excluding skills context block disables configured skills_init/paths
            coder_excluded = await Coder.create(
                main_model=Model("gpt-4o"),
                edit_format="whole",
                io=io,
                args=SimpleNamespace(
                    agent_config=json.dumps(
                        {
                            "skills_paths": [str(isolated_skills_dir)],
                            "skills_init": ["alpha-skill"],
                            "exclude_context_blocks": ["skills"],
                        }
                    ),
                    tui=False,
                    debug=False,
                    use_enhanced_map=False,
                ),
                use_git=False,
                root=str(tmp_path),
                stream=False,
                map_tokens=0,
            )
            try:
                assert coder_excluded.skills_manager._loaded_skills == set()
            finally:
                _skill_state_store.pop(coder_excluded.uuid, None)

            # Invalid JSON falls back cleanly to default skills dirs
            coder_bad = await Coder.create(
                main_model=Model("gpt-4o"),
                edit_format="whole",
                io=io,
                args=SimpleNamespace(
                    agent_config="{not valid json",
                    tui=False,
                    debug=False,
                    use_enhanced_map=False,
                ),
                use_git=False,
                root=str(tmp_path),
                stream=False,
                map_tokens=0,
            )
            try:
                assert coder_bad.skills_manager is not None
            finally:
                _skill_state_store.pop(coder_bad.uuid, None)
        finally:
            _skill_state_store.pop(coder.uuid, None)

    async def test_loaded_skills_persist_across_mode_switch(self, isolated_skills_dir, tmp_path):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        args = SimpleNamespace(
            agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}),
            tui=False,
            debug=False,
            use_enhanced_map=False,
        )
        coder = await Coder.create(
            main_model=Model("gpt-4o"),
            edit_format="diff-fenced",
            io=io,
            args=args,
            use_git=False,
            root=str(tmp_path),
            stream=False,
            map_tokens=0,
        )
        try:
            await cmd_load(io, coder, "alpha-skill")
            assert "alpha-skill" in coder.skills_manager._loaded_skills

            switched = await Coder.create(
                main_model=Model("gpt-4o"),
                edit_format="whole",
                io=io,
                from_coder=coder,
            )
            assert switched.uuid == coder.uuid
            assert "alpha-skill" in switched.skills_manager._loaded_skills

            messages = switched.format_chat_chunks()
            assert any(
                "Follow alpha steps carefully." in str(m.get("content", "")) for m in messages
            )
        finally:
            _skill_state_store.pop(coder.uuid, None)
