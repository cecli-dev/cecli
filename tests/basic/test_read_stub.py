"""Tests for the --read-stub / --read-only-stub CLI flag and .cecli.conf.yml parameter."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cecli import utils
from cecli.args import DEEP_MERGE_LIST_FIELDS, get_parser
from cecli.main import main_async


def test_read_stub_in_deep_merge_list_fields():
    """read_stub is included in DEEP_MERGE_LIST_FIELDS so config lists deep-merge."""
    assert "read_stub" in DEEP_MERGE_LIST_FIELDS


def test_cli_read_stub_default_is_none(tmp_path):
    """Omitting --read-stub leaves args.read_stub as None."""
    parser = get_parser([], str(tmp_path))
    args = parser.parse_args([])
    assert args.read_stub is None


def test_cli_read_stub_and_alias(tmp_path):
    """Both --read-stub and --read-only-stub append to args.read_stub."""
    parser = get_parser([], str(tmp_path))
    args = parser.parse_args(
        [
            "--read-stub",
            "alpha.py",
            "--read-only-stub",
            "beta.py",
            "--read-stub",
            "stubs/*.py",
        ]
    )
    assert args.read_stub == ["alpha.py", "beta.py", "stubs/*.py"]


def test_config_yml_read_stub_single_value(tmp_path):
    """A single read-stub entry in .cecli.conf.yml is parsed into args.read_stub."""
    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text("read-stub: single_stub.py\n", encoding="utf-8")

    parser = get_parser([str(conf)], str(tmp_path))
    args = parser.parse_args([])
    assert args.read_stub == ["single_stub.py"]


def test_config_yml_read_stub_list_values(tmp_path):
    """A YAML list under read-stub in .cecli.conf.yml is parsed into args.read_stub."""
    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text(
        "read-stub:\n  - stub_one.py\n  - stub_two.py\n  - docs/*.md\n",
        encoding="utf-8",
    )

    parser = get_parser([], str(tmp_path))
    args = parser.parse_args(["--config", str(conf)])
    assert args.read_stub == ["stub_one.py", "stub_two.py", "docs/*.md"]


def test_config_yml_read_stub_with_cli_flag(tmp_path):
    """CLI --read-stub parses cleanly when .cecli.conf.yml also sets read-stub."""
    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text("read-stub:\n  - from_config.py\n", encoding="utf-8")

    parser = get_parser([str(conf)], str(tmp_path))
    args = parser.parse_args(["--read-stub", "from_cli.py"])
    assert "from_cli.py" in args.read_stub


def test_read_stub_glob_and_directory_expansion(tmp_path):
    """Glob patterns and directories from read-stub expand to resolved file paths."""
    direct = tmp_path / "direct.py"
    direct.write_text("# direct\n", encoding="utf-8")

    glob_dir = tmp_path / "globs"
    glob_dir.mkdir()
    glob_a = glob_dir / "a.py"
    glob_b = glob_dir / "b.py"
    glob_txt = glob_dir / "ignore.txt"
    glob_a.write_text("# a\n", encoding="utf-8")
    glob_b.write_text("# b\n", encoding="utf-8")
    glob_txt.write_text("ignored\n", encoding="utf-8")

    nested_dir = tmp_path / "nested" / "sub"
    nested_dir.mkdir(parents=True)
    nested_file = nested_dir / "deep.py"
    nested_file.write_text("# deep\n", encoding="utf-8")

    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text(
        f"read-stub:\n"
        f"  - {direct}\n"
        f"  - {glob_dir / '*.py'}\n"
        f"  - {tmp_path / 'nested'}\n",
        encoding="utf-8",
    )

    parser = get_parser([str(conf)], str(tmp_path))
    args = parser.parse_args([])

    expanded = utils.expand_glob_patterns(args.read_stub or [])
    resolved = []
    for fn in expanded:
        path = Path(fn).expanduser().resolve()
        if path.is_dir():
            resolved.extend(str(f) for f in path.rglob("*") if f.is_file())
        else:
            resolved.append(str(path))

    assert set(resolved) == {
        str(direct.resolve()),
        str(glob_a.resolve()),
        str(glob_b.resolve()),
        str(nested_file.resolve()),
    }


def _make_mock_model():
    model = MagicMock()
    model.name = "gpt-4o"
    model.streaming = True
    model.remove_reasoning = None
    model.copy_paste_transport = None
    model.edit_format = "agent"
    model.info = {"max_input_tokens": 8192}
    model.max_chat_history_tokens = 4096
    model.weak_model = MagicMock()
    model.get_repo_map_tokens.return_value = 0
    return model


@pytest.mark.asyncio
async def test_main_async_passes_read_stub_from_cli_to_coder(tmp_path, monkeypatch):
    """main_async expands --read-stub / --read-only-stub and passes read_only_stubs_fnames to Coder.create."""
    monkeypatch.chdir(tmp_path)

    stub_a = tmp_path / "stub_a.py"
    stub_a.write_text("# a\n", encoding="utf-8")
    stub_dir = tmp_path / "stubs"
    stub_dir.mkdir()
    stub_b = stub_dir / "stub_b.py"
    stub_b.write_text("# b\n", encoding="utf-8")

    mock_coder = MagicMock()
    mock_create = AsyncMock(return_value=mock_coder)
    mock_mcp = MagicMock()
    mock_mcp.connect_all = AsyncMock()

    with (
        patch("cecli.onboarding.select_default_model", AsyncMock(return_value="gpt-4o")),
        patch("cecli.models.Model", return_value=_make_mock_model()),
        patch("cecli.coders.Coder.create", mock_create),
        patch("cecli.mcp.McpServerManager", return_value=mock_mcp),
        patch("cecli.hooks.HookService.get_registry", return_value=MagicMock()),
        patch("cecli.main.check_and_load_imports", AsyncMock()),
        patch("cecli.main.register_models", return_value=None),
        patch("cecli.main.register_litellm_models", return_value=None),
        patch("cecli.helpers.agents.overrides.refresh_agent_overrides"),
        patch("cecli.helpers.worktrees.WorktreeManager.sweep_stale"),
    ):
        result = await main_async(
            argv=[
                "--no-git",
                "--no-tui",
                "--no-pretty",
                "--no-check-update",
                "--no-show-model-warnings",
                "--read-stub",
                str(stub_a),
                "--read-only-stub",
                str(stub_dir),
            ],
            force_git_root=str(tmp_path),
            return_coder=True,
        )

    assert result is mock_coder
    kwargs = mock_create.await_args.kwargs
    assert set(kwargs["read_only_stubs_fnames"]) == {
        str(stub_a.resolve()),
        str(stub_b.resolve()),
    }


@pytest.mark.asyncio
async def test_main_async_passes_read_stub_from_cecli_conf_yml_to_coder(tmp_path, monkeypatch):
    """main_async reads read-stub from .cecli.conf.yml and passes read_only_stubs_fnames to Coder.create."""
    monkeypatch.chdir(tmp_path)

    stub_one = tmp_path / "one.py"
    stub_two = tmp_path / "two.py"
    stub_one.write_text("# one\n", encoding="utf-8")
    stub_two.write_text("# two\n", encoding="utf-8")

    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text(
        f"read-stub:\n  - {stub_one}\n  - {stub_two}\n",
        encoding="utf-8",
    )

    mock_coder = MagicMock()
    mock_create = AsyncMock(return_value=mock_coder)
    mock_mcp = MagicMock()
    mock_mcp.connect_all = AsyncMock()

    with (
        patch("cecli.onboarding.select_default_model", AsyncMock(return_value="gpt-4o")),
        patch("cecli.models.Model", return_value=_make_mock_model()),
        patch("cecli.coders.Coder.create", mock_create),
        patch("cecli.mcp.McpServerManager", return_value=mock_mcp),
        patch("cecli.hooks.HookService.get_registry", return_value=MagicMock()),
        patch("cecli.main.check_and_load_imports", AsyncMock()),
        patch("cecli.main.register_models", return_value=None),
        patch("cecli.main.register_litellm_models", return_value=None),
        patch("cecli.helpers.agents.overrides.refresh_agent_overrides"),
        patch("cecli.helpers.worktrees.WorktreeManager.sweep_stale"),
    ):
        result = await main_async(
            argv=[
                "--no-git",
                "--no-tui",
                "--no-pretty",
                "--no-check-update",
                "--no-show-model-warnings",
            ],
            force_git_root=str(tmp_path),
            return_coder=True,
        )

    assert result is mock_coder
    kwargs = mock_create.await_args.kwargs
    assert set(kwargs["read_only_stubs_fnames"]) == {
        str(stub_one.resolve()),
        str(stub_two.resolve()),
    }
