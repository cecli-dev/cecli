"""Tests for the built-in /use-skill command and non-agent skills discovery."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from cecli.coders import Coder
from cecli.commands import CommandRegistry, Commands, UseSkillCommand
from cecli.commands.skills_helpers.list import cmd_list
from cecli.helpers.conversation import ConversationService, MessageTag
from cecli.helpers.skills import SkillsManager
from cecli.io import InputOutput
from cecli.models import Model


def _write_skill(base_dir: Path, name: str, description: str, body: str) -> Path:
    skill_dir = base_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


class _FakeCoder:
    """Minimal weak-referenceable coder stub for unit tests."""

    def __init__(
        self,
        *,
        skills_manager=None,
        root=None,
        main_model=None,
        weak_model=None,
        messages=None,
    ):
        self.skills_manager = skills_manager
        self.root = root
        self.primary_root = root
        self.main_model = main_model
        self.weak_model = weak_model
        self._messages = (
            messages if messages is not None else [{"role": "system", "content": "sys"}]
        )
        self.generate = AsyncMock()
        self.run_one = AsyncMock()

    def format_chat_chunks(self):
        return list(self._messages)


@pytest.fixture
def isolated_skills_dir(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write_skill(
        skills_dir,
        "catch-up",
        "Summarize the current conversation",
        "Give a concise catch-up summary.",
    )
    _write_skill(
        skills_dir,
        "audit",
        "Audit the current diff",
        "List potential bugs and edge cases.",
    )
    return skills_dir


@pytest.fixture
def mock_io():
    io = MagicMock()
    io.tool_output = MagicMock()
    io.tool_error = MagicMock()
    return io


class TestUseSkillCommand:
    def test_command_is_registered_and_uses_full_args_completion(self):
        assert CommandRegistry.get_command("use-skill") is UseSkillCommand
        assert "/use-skill" in Commands.FULL_ARGS_COMPLETION_COMMANDS

    @pytest.mark.parametrize("args", ["", "--list", "list"])
    async def test_listing_variants_print_available_skills(
        self, isolated_skills_dir, mock_io, args
    ):
        manager = SkillsManager([str(isolated_skills_dir)])
        coder = _FakeCoder(skills_manager=manager)
        result = await UseSkillCommand.execute(mock_io, coder, args)
        assert result is None
        outputs = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
        assert any("catch-up" in line and "audit" in line for line in outputs)
        mock_io.tool_error.assert_not_called()

    async def test_default_mode_sends_once_without_mutating_history(
        self, isolated_skills_dir, mock_io
    ):
        model = MagicMock()
        model.simple_send_with_retries = AsyncMock(return_value=("Summary text.", None))
        base_messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        coder = _FakeCoder(
            skills_manager=SkillsManager([str(isolated_skills_dir)]),
            main_model=model,
            messages=base_messages,
        )

        result = await UseSkillCommand.execute(mock_io, coder, "catch-up focus on auth")
        assert result == "Summary text."
        mock_io.assistant_output.assert_called_once_with("Summary text.")
        mock_io.tool_output.assert_not_called()
        coder.run_one.assert_not_awaited()

        call = model.simple_send_with_retries.await_args
        sent_messages = call.args[0]
        assert call.kwargs == {"coder": coder, "include_tools": False}
        assert sent_messages[:-1] == base_messages
        assert sent_messages[-1]["role"] == "user"
        assert "# Skill Task: catch-up" in sent_messages[-1]["content"]
        assert "Give a concise catch-up summary." in sent_messages[-1]["content"]
        assert "## Additional Context\n\nfocus on auth" in sent_messages[-1]["content"]
        assert len(coder._messages) == 2

    async def test_dry_run_prints_prompt_without_calling_model(self, isolated_skills_dir, mock_io):
        model = MagicMock()
        model.simple_send_with_retries = AsyncMock()
        coder = _FakeCoder(
            skills_manager=SkillsManager([str(isolated_skills_dir)]),
            main_model=model,
        )

        prompt = await UseSkillCommand.execute(mock_io, coder, "--dry-run catch-up extra note")
        assert "# Skill Task: catch-up" in prompt
        assert "extra note" in prompt
        model.simple_send_with_retries.assert_not_awaited()
        coder.generate.assert_not_awaited()

    async def test_prompt_includes_skill_resource_paths(self, isolated_skills_dir, mock_io):
        skill_dir = _write_skill(
            isolated_skills_dir,
            "resourceful",
            "Uses bundled resources",
            "Follow the bundled guide.",
        )
        ref_path = skill_dir / "references" / "guide.md"
        ref_path.parent.mkdir()
        ref_path.write_text("guide", encoding="utf-8")
        script_path = skill_dir / "scripts" / "run.py"
        script_path.parent.mkdir()
        script_path.write_text("print('ok')", encoding="utf-8")
        asset_path = skill_dir / "assets" / "diagram.png"
        asset_path.parent.mkdir()
        asset_path.write_bytes(b"png")
        coder = _FakeCoder(skills_manager=SkillsManager([str(isolated_skills_dir)]))

        prompt = await UseSkillCommand.execute(mock_io, coder, "--dry-run resourceful")
        assert str(ref_path.resolve()) in prompt
        assert str(script_path.resolve()) in prompt
        assert str(asset_path.resolve()) in prompt

    async def test_apply_mode_uses_run_one(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(skills_manager=SkillsManager([str(isolated_skills_dir)]))
        await UseSkillCommand.execute(mock_io, coder, "--apply audit check bounds")
        coder.run_one.assert_awaited_once()
        prompt = coder.run_one.await_args.args[0]
        assert coder.run_one.await_args.kwargs["preproc"] is False
        assert "# Skill Task: audit" in prompt
        assert "check bounds" in prompt
        coder.generate.assert_not_awaited()

    async def test_conflicting_flags_and_missing_skill(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(skills_manager=SkillsManager([str(isolated_skills_dir)]))
        await UseSkillCommand.execute(mock_io, coder, "--dry-run --apply catch-up")
        mock_io.tool_error.assert_called_with("Choose either --dry-run or --apply, not both.")

        mock_io.tool_error.reset_mock()
        await UseSkillCommand.execute(mock_io, coder, "does-not-exist")
        mock_io.tool_error.assert_called_with("Skill 'does-not-exist' not found.")

    async def test_error_paths_no_model_empty_and_exception(self, isolated_skills_dir, mock_io):
        manager = SkillsManager([str(isolated_skills_dir)])
        coder_no_model = _FakeCoder(skills_manager=manager)
        await UseSkillCommand.execute(mock_io, coder_no_model, "catch-up")
        mock_io.tool_error.assert_called_with("No model is configured for /use-skill.")

        empty_model = MagicMock()
        empty_model.simple_send_with_retries = AsyncMock(return_value=("   ", None))
        coder_empty = _FakeCoder(skills_manager=manager, main_model=empty_model)
        mock_io.tool_error.reset_mock()
        assert await UseSkillCommand.execute(mock_io, coder_empty, "catch-up") is None
        mock_io.tool_error.assert_called_with("Model returned an empty response.")

        failing_model = MagicMock()
        failing_model.simple_send_with_retries = AsyncMock(side_effect=RuntimeError("boom"))
        coder_fail = _FakeCoder(skills_manager=manager, main_model=failing_model)
        mock_io.tool_error.reset_mock()
        assert await UseSkillCommand.execute(mock_io, coder_fail, "catch-up") is None
        mock_io.tool_error.assert_called_with("Error invoking skill 'catch-up': boom")

    def test_reuses_existing_skills_manager_when_present(self, isolated_skills_dir):
        existing = SkillsManager([str(isolated_skills_dir)])
        coder = _FakeCoder(skills_manager=existing)
        assert UseSkillCommand._manager(coder) is existing

    @pytest.mark.parametrize(
        "args, expected",
        [
            ("", ["--dry-run", "--apply", "--list", "audit", "catch-up"]),
            ("--", ["--dry-run", "--apply", "--list"]),
            ("--list ", []),
            ("--dry-run ", ["audit", "catch-up"]),
            ("--apply c", ["catch-up"]),
            ("catch-up ", []),
            ("--dry-run catch-up ", []),
        ],
    )
    def test_completions(self, isolated_skills_dir, args, expected):
        coder = _FakeCoder(skills_manager=SkillsManager([str(isolated_skills_dir)]))
        assert UseSkillCommand.get_completions(None, coder, args) == expected

    def test_get_help_documents_modes(self):
        help_text = UseSkillCommand.get_help()
        assert "/use-skill" in help_text
        assert "--list" in help_text
        assert "--dry-run" in help_text
        assert "--apply" in help_text


class TestNonAgentSkillsDiscovery:
    @pytest.mark.parametrize("edit_format", ["diff", "diff-fenced"])
    async def test_non_agent_coder_initializes_skills_manager_without_autoload(
        self, isolated_skills_dir, tmp_path, edit_format
    ):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        model = Model("gpt-4o")
        model.simple_send_with_retries = AsyncMock(return_value=("One-shot summary.", None))
        coder = await Coder.create(
            main_model=model,
            edit_format=edit_format,
            io=io,
            args=SimpleNamespace(
                agent_config=json.dumps(
                    {
                        "skills_paths": [str(isolated_skills_dir)],
                        "skills_includelist": ["catch-up"],
                        "skills_excludelist": ["audit"],
                        "skills_init": ["catch-up"],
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

        # Discovery works, filters apply, and skills_init is NOT auto-loaded in non-agent mode.
        assert coder.skills_manager is not None
        assert [s.name for s in coder.skills_manager.find_skills()] == ["catch-up"]
        assert coder.skills_manager._loaded_skills == set()

        # /skills list works directly in diff and diff-fenced modes.
        list_result = await cmd_list(io, coder)
        assert "list-skills" in list_result

        # /use-skill invokes once and leaves conversation history untouched.
        before = list(coder.format_chat_chunks())
        result = await UseSkillCommand.execute(io, coder, "catch-up")
        after = list(coder.format_chat_chunks())

        assert result == "One-shot summary."
        assert len(after) == len(before)
        assert not any("catch-up" in str(m.get("content", "")) for m in after)
        assert (
            ConversationService.get_manager(coder).get_messages_dict(tag=MessageTag.ACTIVE_SKILLS)
            == []
        )

    async def test_invalid_agent_config_json_falls_back_gracefully(self, tmp_path):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        coder = await Coder.create(
            main_model=Model("gpt-4o"),
            edit_format="diff",
            io=io,
            args=SimpleNamespace(
                agent_config="{not-json",
                tui=False,
                debug=False,
                use_enhanced_map=False,
            ),
            use_git=False,
            root=str(tmp_path),
            stream=False,
            map_tokens=0,
        )
        assert isinstance(coder.skills_manager, SkillsManager)
