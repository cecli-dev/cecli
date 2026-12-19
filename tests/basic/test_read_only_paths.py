"""Tests for lazy read-only and hard never-edit enforcement via --read-only-paths."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import git
import pytest

from cecli.args import DEEP_MERGE_LIST_FIELDS, get_parser
from cecli.coders import Coder
from cecli.commands import SwitchCoderSignal
from cecli.commands.add import AddCommand
from cecli.commands.drop import DropCommand
from cecli.helpers.approvals import ApprovalMode, ApprovalsPolicy
from cecli.helpers.read_only_policy import (
    ReadOnlyPathPolicy,
    extract_security_read_only_paths,
    is_coder_read_only_path,
)
from cecli.io import InputOutput
from cecli.main import main_async
from cecli.models import Model
from cecli.tools.manage_resources import Tool as ManageResourcesTool
from cecli.tools.utils.helpers import ToolError, validate_file_for_edit


# ── Policy matching unit tests ───────────────────────────────────────────────


def test_policy_matches_relative_files_dirs_globs_and_negations(tmp_path):
    policy = ReadOnlyPathPolicy(
        [
            "config/prod.yml",
            "docs/",
            "**/*.lock",
            "./README.md",
            "!docs/scratch.md",
        ],
        root=tmp_path,
    )

    assert policy.matches("config/prod.yml")
    assert not policy.matches("config/dev.yml")
    assert not policy.matches("sub/config/prod.yml")

    assert policy.matches("docs/guide.md")
    assert policy.matches("docs/nested/spec.md")
    assert not policy.matches("docs/scratch.md")

    assert policy.matches("poetry.lock")
    assert policy.matches("frontend/package-lock.lock")
    assert not policy.matches("frontend/package.json")

    assert policy.matches("README.md")
    assert not policy.matches("sub/README.md")

    # Non-existent files inside protected directories/globs are also matched
    assert policy.matches("docs/brand_new_file.md")
    assert policy.matches("new_dir/new.lock")


def test_policy_matches_absolute_paths_inside_and_outside_root(tmp_path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    outside = tmp_path / "shared"
    outside.mkdir()

    in_root_file = repo_root / "secret.py"
    outside_file = outside / "constants.py"
    outside_sub = outside / "contracts" / "v1.json"

    policy = ReadOnlyPathPolicy(
        [
            str(in_root_file),
            str(outside),
        ],
        root=repo_root,
    )

    assert policy.matches(in_root_file)
    assert policy.matches("secret.py")
    assert policy.matches(outside_file)
    assert policy.matches(outside_sub)
    assert not policy.matches(repo_root / "app.py")


def test_extract_security_read_only_paths():
    cfg = {
        "read-only-paths": ["config/prod.yml", "migrations/"],
        "filesystem": {"readonlyPaths": ["schemas/**"]},
    }
    assert extract_security_read_only_paths(cfg) == [
        "config/prod.yml",
        "migrations/",
        "schemas/**",
    ]
    assert extract_security_read_only_paths(json.dumps(cfg)) == [
        "config/prod.yml",
        "migrations/",
        "schemas/**",
    ]
    assert extract_security_read_only_paths(None) == []


def test_is_coder_read_only_path_ignores_mock_coders():
    assert is_coder_read_only_path(MagicMock(), "anything.py") is False


# ── CLI and .cecli.conf.yml parsing tests ────────────────────────────────────


def test_read_only_paths_in_deep_merge_list_fields():
    assert "read_only_paths" in DEEP_MERGE_LIST_FIELDS


def test_cli_and_config_yml_read_only_paths(tmp_path):
    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text(
        "read-only-paths:\n  - config/prod.yml\n  - docs/\n  - '**/*.lock'\n",
        encoding="utf-8",
    )

    parser = get_parser([str(conf)], str(tmp_path))
    args = parser.parse_args([])
    assert args.read_only_paths == ["config/prod.yml", "docs/", "**/*.lock"]

    cli_args = parser.parse_args(["--read-only-paths", "infra/*.tf"])
    assert "infra/*.tf" in cli_args.read_only_paths


def _make_mock_model():
    model = MagicMock()
    model.name = "gpt-4o"
    model.streaming = True
    model.remove_reasoning = None
    model.copy_paste_transport = None
    model.edit_format = "diff-fenced"
    model.info = {"max_input_tokens": 8192}
    model.max_chat_history_tokens = 4096
    model.weak_model = MagicMock()
    model.get_repo_map_tokens.return_value = 0
    return model


@pytest.mark.asyncio
async def test_main_async_passes_read_only_paths_lazily_without_preloading(tmp_path, monkeypatch):
    """read-only-paths from .cecli.conf.yml is passed to Coder.create without preloading context."""
    monkeypatch.chdir(tmp_path)

    protected = tmp_path / "protected.py"
    protected.write_text("SECRET = 1\n", encoding="utf-8")

    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text("read-only-paths:\n  - protected.py\n", encoding="utf-8")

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
    assert kwargs["read_only_paths"] == ["protected.py"]
    assert kwargs["fnames"] == []
    assert kwargs["read_only_fnames"] == []
    assert kwargs["read_only_stubs_fnames"] == []


# ── End-to-end diff-fenced coder tests ───────────────────────────────────────


def _init_git_repo(tmp_path: Path, files: dict[str, str]):
    repo = git.Repo.init(tmp_path)
    repo.config_writer().set_value("user", "name", "Test User").release()
    repo.config_writer().set_value("user", "email", "test@example.com").release()
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        repo.git.add(rel)
    repo.git.commit("-m", "init")
    return repo


@pytest.mark.asyncio
async def test_diff_fenced_lazy_read_only_and_hard_never_edit(tmp_path, monkeypatch):
    """Full end-to-end flow in diff-fenced mode:
    1. Protected file is NOT in context at startup (0 tokens).
    2. When model mentions/requests it, it is added as READ-ONLY (not editable).
    3. Even with ApprovalMode.AUTO (yes=True), SEARCH/REPLACE edits to the protected
       file (or creating a new file in a protected dir) are hard-blocked and reflected.
    4. Dropping the file removes it from context again while keeping never-edit active.
    """
    monkeypatch.chdir(tmp_path)
    _init_git_repo(
        tmp_path,
        {
            "app.py": "def run():\n    return 1\n",
            "config/prod.yml": "env: production\nsecret_token: DO_NOT_TOUCH\n",
        },
    )

    io = InputOutput(pretty=False, yes=True)
    io.approvals = ApprovalsPolicy(mode=ApprovalMode.AUTO)

    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        fnames=["app.py"],
        read_only_paths=["config/"],
        map_tokens=0,
    )

    protected_abs = str((tmp_path / "config" / "prod.yml").resolve())
    editable_abs = str((tmp_path / "app.py").resolve())

    # 1. Startup: protected file is NOT in context at all
    assert editable_abs in coder.abs_fnames
    assert protected_abs not in coder.abs_fnames
    assert protected_abs not in coder.abs_read_only_fnames
    assert protected_abs not in coder.abs_read_only_stubs_fnames

    initial_messages = coder.format_messages()
    initial_text = "\n".join(str(m.get("content", "")) for m in initial_messages)
    assert "DO_NOT_TOUCH" not in initial_text

    # 2. Model requests config/prod.yml -> added as READ-ONLY, never editable
    mention_reply = await coder.check_for_file_mentions(
        "Could you add config/prod.yml to the chat so I can inspect the config?"
    )
    assert mention_reply is not None
    assert "READ-ONLY" in mention_reply
    assert protected_abs in coder.abs_read_only_fnames
    assert protected_abs not in coder.abs_fnames

    # Now its contents appear in context and the file list reminder marks it read-only
    loaded_messages = coder.format_messages()
    loaded_text = "\n".join(str(m.get("content", "")) for m in loaded_messages)
    assert "DO_NOT_TOUCH" in loaded_text
    assert "Read-only files:" in loaded_text

    # 3. Model attempts SEARCH/REPLACE on config/prod.yml, creating config/new.yml,
    #    AND editing app.py in the same response (even under ApprovalMode.AUTO!)
    coder.partial_response_content = """\
Here are the changes:

```yaml
config/prod.yml
<<<<<<< SEARCH
env: production
=======
env: hacked
>>>>>>> REPLACE
```

```yaml
config/new.yml
<<<<<<< SEARCH
=======
injected: true
>>>>>>> REPLACE
```

```python
app.py
<<<<<<< SEARCH
    return 1
=======
    return 2
>>>>>>> REPLACE
```
"""
    edited = await coder.apply_updates()

    # Only app.py was edited; protected files were strictly blocked
    assert edited == {"app.py"}
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "def run():\n    return 2\n"
    assert "env: production" in (tmp_path / "config" / "prod.yml").read_text(encoding="utf-8")
    assert not (tmp_path / "config" / "new.yml").exists()
    assert protected_abs not in coder.abs_fnames
    assert coder.reflected_message is not None
    assert "config/prod.yml" in coder.reflected_message
    assert "config/new.yml" in coder.reflected_message

    # 4. /drop removes it from context, freeing tokens, while policy remains active
    with pytest.raises(SwitchCoderSignal):
        await DropCommand.execute(io, coder, "config/prod.yml")
    assert protected_abs not in coder.abs_read_only_fnames
    assert not await coder.allowed_to_edit("config/prod.yml")


@pytest.mark.asyncio
async def test_allowed_to_edit_blocks_explicit_read_only_files(tmp_path, monkeypatch):
    """Files added to abs_read_only_fnames cannot be silently edited under auto approval."""
    monkeypatch.chdir(tmp_path)
    _init_git_repo(tmp_path, {"ref.py": "VALUE = 1\n"})

    io = InputOutput(pretty=False, yes=True)
    io.approvals = ApprovalsPolicy(mode=ApprovalMode.AUTO)

    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        read_only_fnames=["ref.py"],
        map_tokens=0,
    )

    assert not await coder.allowed_to_edit("ref.py")
    assert str((tmp_path / "ref.py").resolve()) not in coder.abs_fnames


@pytest.mark.asyncio
async def test_startup_editable_file_matching_policy_demoted_to_read_only(tmp_path, monkeypatch):
    """Passing a protected file via --file / fnames adds it as read-only, never editable."""
    monkeypatch.chdir(tmp_path)
    _init_git_repo(tmp_path, {"locked.py": "X = 1\n"})

    io = InputOutput(pretty=False, yes=True)
    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        fnames=["locked.py"],
        read_only_paths=["locked.py"],
        map_tokens=0,
    )

    locked_abs = str((tmp_path / "locked.py").resolve())
    assert locked_abs not in coder.abs_fnames
    assert locked_abs in coder.abs_read_only_fnames


@pytest.mark.asyncio
async def test_add_command_and_coder_switch_preserve_read_only_paths(tmp_path, monkeypatch):
    """/add on a protected file adds it as read-only (never editable) and Coder.create preserves policy."""
    monkeypatch.chdir(tmp_path)
    _init_git_repo(tmp_path, {"locked.py": "X = 1\n"})

    io = InputOutput(pretty=False, yes=True)
    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        read_only_paths=["locked.py"],
        map_tokens=0,
    )

    locked_abs = str((tmp_path / "locked.py").resolve())

    with pytest.raises(SwitchCoderSignal):
        await AddCommand.execute(io, coder, "locked.py")

    assert locked_abs in coder.abs_read_only_fnames
    assert locked_abs not in coder.abs_fnames

    # Running /add again must NOT promote it from read-only to editable
    with pytest.raises(SwitchCoderSignal):
        await AddCommand.execute(io, coder, "locked.py")

    assert locked_abs in coder.abs_read_only_fnames
    assert locked_abs not in coder.abs_fnames

    # Coder.create(from_coder=...) preserves read_only_paths
    switched = await Coder.create(from_coder=coder, io=io)
    assert switched.read_only_paths == ["locked.py"]
    assert switched.is_read_only_path("locked.py")


@pytest.mark.asyncio
async def test_agent_tools_respect_read_only_paths(tmp_path, monkeypatch):
    """validate_file_for_edit and ManageResources refuse to edit/create protected files."""
    monkeypatch.chdir(tmp_path)
    _init_git_repo(tmp_path, {"secrets/key.txt": "abc\n"})

    io = InputOutput(pretty=False, yes=True)
    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        read_only_paths=["secrets/"],
        map_tokens=0,
    )

    with pytest.raises(ToolError, match="strictly read-only"):
        validate_file_for_edit(coder, "secrets/key.txt")

    res_edit = ManageResourcesTool._editable(coder, "secrets/key.txt")
    assert "Cannot make editable" in res_edit
    assert str((tmp_path / "secrets" / "key.txt").resolve()) not in coder.abs_fnames

    res_create = ManageResourcesTool._create(coder, "secrets/new.txt")
    assert "Cannot create" in res_create
    assert not (tmp_path / "secrets" / "new.txt").exists()


@pytest.mark.asyncio
async def test_security_config_read_only_paths_supported(tmp_path, monkeypatch):
    """security-config.read-only-paths also activates the lazy never-edit policy."""
    monkeypatch.chdir(tmp_path)
    _init_git_repo(tmp_path, {"prod.env": "KEY=1\n"})

    io = InputOutput(pretty=False, yes=True)
    coder = await Coder.create(
        main_model=Model("gpt-4o"),
        edit_format="diff-fenced",
        io=io,
        security_config=json.dumps({"read-only-paths": ["*.env"]}),
        map_tokens=0,
    )

    assert coder.is_read_only_path("prod.env")
    assert str((tmp_path / "prod.env").resolve()) not in coder.abs_read_only_fnames
    assert not await coder.allowed_to_edit("prod.env")
