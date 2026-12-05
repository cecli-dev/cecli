"""Round-trip tests for creator hook persistence, loading, and reload diagnostics."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from cecli.helpers.creator import hook_helpers
from cecli.helpers.creator.utils import reload_hooks
from cecli.hooks import HookRegistry, HookService, HookType
from cecli.tools.manage_extensions import Tool as ManageExtensionsTool

SAMPLE_PRE_TOOL_HOOK = """
from cecli.hooks import BaseHook, HookType


class GuardHook(BaseHook):
    type = HookType.PRE_TOOL

    async def execute(self, coder, metadata):
        return True
"""


class _DummyCoder:
    def __init__(self, root, uuid="creator-hook-test"):
        self.uuid = uuid
        self.root = str(root)
        self.io = MagicMock()
        self.args = SimpleNamespace(hooks=None)


def _make_coder(root, uuid="creator-hook-test"):
    return _DummyCoder(root, uuid=uuid)


def test_build_hook_fragment_roundtrip_loads_into_registry(tmp_path):
    """build_hook_fragment -> YAML -> HookRegistry registers exactly one hook."""
    scope_dir = tmp_path / ".cecli"
    coder = _make_coder(tmp_path, uuid="roundtrip-1")

    fragment, notes = hook_helpers.build_hook_fragment(
        coder,
        scope_dir,
        name="GuardHook",
        config={"priority": 5},
        content=SAMPLE_PRE_TOOL_HOOK,
    )

    assert notes
    assert "GuardHook" in fragment["hooks"]
    assert "path" in fragment["hooks"]["GuardHook"]

    config_file = scope_dir / "creator.yml"
    config_file.write_text(yaml.safe_dump(fragment), encoding="utf-8")

    try:
        registry = HookRegistry(coder)
        loaded = registry.load_hooks_from_config(config_file)

        assert loaded == ["GuardHook"]
        assert registry.diagnostics == []

        pre_tool_hooks = registry.hook_manager.get_hooks(HookType.PRE_TOOL.value)
        assert len(pre_tool_hooks) == 1
        assert pre_tool_hooks[0].name == "GuardHook"
        assert pre_tool_hooks[0].type == HookType.PRE_TOOL
        assert pre_tool_hooks[0].priority == 5
    finally:
        HookService.destroy_instances(coder.uuid)


def test_name_keyed_command_hook_requires_type(tmp_path):
    """Name-keyed command hooks load when type is set and record diagnostics when omitted."""
    coder = _make_coder(tmp_path, uuid="cmd-hook-1")
    registry = HookRegistry(coder)

    config_file = tmp_path / "hooks.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "hooks": {
                    "good_cmd": {"type": "pre_tool", "command": "echo ok"},
                    "missing_type_cmd": {"command": "echo nope"},
                }
            }
        ),
        encoding="utf-8",
    )

    try:
        loaded = registry.load_hooks_from_config(config_file)

        assert loaded == ["good_cmd"]
        assert registry.hook_manager.hook_exists("good_cmd")
        assert not registry.hook_manager.hook_exists("missing_type_cmd")
        assert any("missing_type_cmd" in d and "type" in d for d in registry.diagnostics)
    finally:
        HookService.destroy_instances(coder.uuid)


def test_container_hook_type_conflict_is_rejected(tmp_path):
    """A Python hook whose class type conflicts with its container type is rejected."""
    hook_file = tmp_path / "guard_hook.py"
    hook_file.write_text(SAMPLE_PRE_TOOL_HOOK, encoding="utf-8")

    config_file = tmp_path / "hooks.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "hooks": {
                    "post_tool": [
                        {"name": "guard_hook", "path": str(hook_file)},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    coder = _make_coder(tmp_path, uuid="conflict-1")
    try:
        registry = HookRegistry(coder)
        loaded = registry.load_hooks_from_config(config_file)

        assert loaded == []
        assert not registry.hook_manager.hook_exists("guard_hook")
        assert any("conflicts" in d for d in registry.diagnostics)
    finally:
        HookService.destroy_instances(coder.uuid)


def test_reload_hooks_surfaces_loaded_names_and_diagnostics(tmp_path, monkeypatch):
    """reload_hooks includes loaded hook names and surfaces loader diagnostics."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty_home")

    coder = _make_coder(tmp_path, uuid="reload-diag-1")
    hook_file = tmp_path / ".cecli" / "hooks" / "guard_hook.py"
    hook_file.parent.mkdir(parents=True)
    hook_file.write_text(SAMPLE_PRE_TOOL_HOOK, encoding="utf-8")

    config = {
        "hooks": {
            "guard_hook": {"path": str(hook_file)},
            "broken_hook": {"path": str(tmp_path / "missing.py")},
        }
    }

    try:
        messages = reload_hooks(coder, config=config)
    finally:
        HookService.destroy_instances(coder.uuid)
        HookService.destroy_registry(coder.uuid)

    assert any("Hooks reloaded (1): GuardHook" in m for m in messages)
    assert any("Hook loader warning:" in m and "missing.py" in m for m in messages)


@pytest.mark.asyncio
async def test_manage_extensions_verifies_hook_registration(tmp_path, monkeypatch):
    """ManageExtensions reports Registered <name> (<type>) on success and failure otherwise."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty_home")

    coder = _make_coder(tmp_path, uuid="manage-ext-hook-1")

    with patch("cecli.tools.manage_extensions.is_creator_coder", return_value=True):
        try:
            ok_response = await ManageExtensionsTool.execute(
                coder,
                action="add",
                type="hook",
                scope="local",
                name="guard_hook",
                content=SAMPLE_PRE_TOOL_HOOK,
            )
            ok_messages = [item["content"] for item in ok_response.to_dict()["result"]]
            assert any("Registered GuardHook (pre_tool)" in m for m in ok_messages)

            bad_response = await ManageExtensionsTool.execute(
                coder,
                action="add",
                type="hook",
                scope="local",
                name="bad_hook",
                config={"path": str(tmp_path / "does_not_exist.py")},
            )
            bad_messages = [item["content"] for item in bad_response.to_dict()["result"]]
            assert any("Hook 'bad_hook' did not load" in m for m in bad_messages)
        finally:
            HookService.destroy_instances(coder.uuid)
            HookService.destroy_registry(coder.uuid)


def test_value_shape_discriminates_hook_named_like_hook_type_and_typo_lists(tmp_path):
    """Dict entries work even when named like a HookType; typo'd list keys are rejected."""
    coder = _make_coder(tmp_path, uuid="shape-discrim-1")
    config_file = tmp_path / "hooks.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "hooks": {
                    "start": {"type": "pre_tool", "command": "echo named-start"},
                    "pre_toool": [{"name": "typo_hook", "command": "echo nope"}],
                }
            }
        ),
        encoding="utf-8",
    )

    try:
        registry = HookRegistry(coder)
        loaded = registry.load_hooks_from_config(config_file)

        assert loaded == ["start"]
        assert registry.hook_manager.hook_exists("start")
        assert not registry.hook_manager.hook_exists("typo_hook")
        assert any("Invalid hook type 'pre_toool'" in d for d in registry.diagnostics)
    finally:
        HookService.destroy_instances(coder.uuid)


def test_priority_override_resorts_already_registered_hook(tmp_path):
    """Updating priority on an already-registered hook re-sorts execution order."""
    coder = _make_coder(tmp_path, uuid="resort-prio-1")
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    hook_a = hooks_dir / "hook_a.py"
    hook_a.write_text(
        """
from cecli.hooks import BaseHook, HookType


class HookA(BaseHook):
    type = HookType.PRE_TOOL

    async def execute(self, coder, metadata):
        return True
""",
        encoding="utf-8",
    )
    hook_b = hooks_dir / "hook_b.py"
    hook_b.write_text(
        """
from cecli.hooks import BaseHook, HookType


class HookB(BaseHook):
    type = HookType.PRE_TOOL

    async def execute(self, coder, metadata):
        return True
""",
        encoding="utf-8",
    )

    config_file = tmp_path / "hooks.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "hooks": {
                    "HookA": {"path": str(hook_a), "priority": 20},
                    "HookB": {"path": str(hook_b), "priority": 1},
                }
            }
        ),
        encoding="utf-8",
    )

    try:
        registry = HookRegistry(coder)
        registry.load_hooks_from_directory(hooks_dir)
        registry.load_hooks_from_config(config_file)

        ordered = [h.name for h in registry.hook_manager.get_hooks(HookType.PRE_TOOL.value)]
        assert ordered == ["HookB", "HookA"]
    finally:
        HookService.destroy_instances(coder.uuid)
