"""Tests for the built-in /use-skill command."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from cecli.coders import Coder
from cecli.commands import CommandRegistry, Commands, UseSkillCommand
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
        args=None,
        root=None,
        main_model=None,
        weak_model=None,
        messages=None,
    ):
        self.skills_manager = skills_manager
        self.args = args
        self.root = root
        self.primary_root = root
        self.main_model = main_model
        self.weak_model = weak_model
        self._messages = messages if messages is not None else [{"role": "system", "content": "sys"}]
        self.generate = AsyncMock()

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

    async def test_no_args_prints_usage_and_available_skills(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}))
        )
        result = await UseSkillCommand.execute(mock_io, coder, "")
        assert result is None
        outputs = [call.args[0] for call in mock_io.tool_output.call_args_list if call.args]
        assert any("Usage: /use-skill" in line for line in outputs)
        assert any("audit, catch-up" in line for line in outputs)

    async def test_default_mode_sends_once_without_mutating_history(
        self, isolated_skills_dir, mock_io
    ):
        model = MagicMock()
        model.simple_send_with_retries = AsyncMock(return_value=("Summary text.", None))
        base_messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        coder = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]})),
            main_model=model,
            messages=base_messages,
        )

        result = await UseSkillCommand.execute(mock_io, coder, "catch-up focus on auth")
        assert result == "Summary text."
        mock_io.tool_output.assert_called_once_with("Summary text.")
        coder.generate.assert_not_awaited()

        sent_messages = model.simple_send_with_retries.await_args.args[0]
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
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]})),
            main_model=model,
        )

        prompt = await UseSkillCommand.execute(mock_io, coder, "--dry-run catch-up extra note")
        assert "# Skill Task: catch-up" in prompt
        assert "extra note" in prompt
        model.simple_send_with_retries.assert_not_awaited()
        coder.generate.assert_not_awaited()

    async def test_apply_mode_delegates_to_coder_generate(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}))
        )
        await UseSkillCommand.execute(mock_io, coder, "--apply audit check bounds")
        coder.generate.assert_awaited_once()
        kwargs = coder.generate.await_args.kwargs
        assert kwargs["preproc"] is False
        assert "# Skill Task: audit" in kwargs["user_message"]
        assert "check bounds" in kwargs["user_message"]

    async def test_conflicting_flags_and_missing_skill(self, isolated_skills_dir, mock_io):
        coder = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}))
        )
        await UseSkillCommand.execute(mock_io, coder, "--dry-run --apply catch-up")
        mock_io.tool_error.assert_called_with("Choose either --dry-run or --apply, not both.")

        mock_io.tool_error.reset_mock()
        await UseSkillCommand.execute(mock_io, coder, "does-not-exist")
        mock_io.tool_error.assert_called_with("Skill 'does-not-exist' not found.")

    async def test_error_paths_no_model_empty_and_exception(self, isolated_skills_dir, mock_io):
        coder_no_model = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}))
        )
        await UseSkillCommand.execute(mock_io, coder_no_model, "catch-up")
        mock_io.tool_error.assert_called_with("No model is configured for /use-skill.")

        empty_model = MagicMock()
        empty_model.simple_send_with_retries = AsyncMock(return_value=("   ", None))
        coder_empty = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]})),
            main_model=empty_model,
        )
        mock_io.tool_error.reset_mock()
        assert await UseSkillCommand.execute(mock_io, coder_empty, "catch-up") is None
        mock_io.tool_error.assert_called_with("Model returned an empty response.")

        failing_model = MagicMock()
        failing_model.simple_send_with_retries = AsyncMock(side_effect=RuntimeError("boom"))
        coder_fail = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]})),
            main_model=failing_model,
        )
        mock_io.tool_error.reset_mock()
        assert await UseSkillCommand.execute(mock_io, coder_fail, "catch-up") is None
        mock_io.tool_error.assert_called_with("Error invoking skill 'catch-up': boom")

    def test_manager_respects_filters_and_invalid_json(self, isolated_skills_dir):
        coder = _FakeCoder(
            args=SimpleNamespace(
                agent_config=json.dumps(
                    {
                        "skills_paths": [str(isolated_skills_dir)],
                        "skills_includelist": ["catch-up"],
                        "skills_excludelist": ["audit"],
                    }
                )
            )
        )
        assert [s.name for s in UseSkillCommand._manager(coder).find_skills()] == ["catch-up"]

        coder_bad = _FakeCoder(args=SimpleNamespace(agent_config="{not-json"))
        assert isinstance(UseSkillCommand._manager(coder_bad), SkillsManager)

    def test_reuses_existing_skills_manager_when_present(self, isolated_skills_dir):
        existing = SkillsManager([str(isolated_skills_dir)])
        coder = _FakeCoder(skills_manager=existing)
        assert UseSkillCommand._manager(coder) is existing

    @pytest.mark.parametrize(
        "args, expected",
        [
            ("", ["--dry-run", "--apply", "audit", "catch-up"]),
            ("--", ["--dry-run", "--apply"]),
            ("--dry-run ", ["audit", "catch-up"]),
            ("--apply c", ["catch-up"]),
            ("catch-up ", []),
            ("--dry-run catch-up ", []),
        ],
    )
    def test_completions(self, isolated_skills_dir, args, expected):
        coder = _FakeCoder(
            args=SimpleNamespace(agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}))
        )
        assert UseSkillCommand.get_completions(None, coder, args) == expected

    def test_get_help_documents_modes(self):
        help_text = UseSkillCommand.get_help()
        assert "/use-skill" in help_text
        assert "--dry-run" in help_text
        assert "--apply" in help_text

    async def test_diff_fenced_coder_end_to_end_leaves_history_clean(
        self, isolated_skills_dir, tmp_path
    ):
        io = InputOutput(yes=True, pretty=False, fancy_input=False)
        model = Model("gpt-4o")
        model.simple_send_with_retries = AsyncMock(return_value=("One-shot summary.", None))
        coder = await Coder.create(
            main_model=model,
            edit_format="diff-fenced",
            io=io,
            args=SimpleNamespace(
                agent_config=json.dumps({"skills_paths": [str(isolated_skills_dir)]}),
                tui=False,
                debug=False,
                use_enhanced_map=False,
            ),
            use_git=False,
            root=str(tmp_path),
            stream=False,
            map_tokens=0,
        )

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
