"""Tests for per-step workflow ``post_run`` hooks."""

from types import SimpleNamespace

import pytest

from cecli.helpers.workflows.hooks import (
    WorkflowRunContext,
    run_post_run_task_hooks,
    run_pre_run_task_hooks,
    run_preflight_hook,
)
from cecli.helpers.workflows.models import WorkflowConfig

STEPS = {"start": "start prompt", "fix": "fix prompt"}


async def jump_to_fix(coder, context):
    return context.jump("fix", "only this prompt")


def stop_run(coder, context):
    return context.stop()


def return_tuple(coder, context):
    return ("fix", "tuple prompt")


def continue_run(coder, context):
    return True


def _context(post_run, step_name="start", status="ok", error=None, workflow=None, root="/tmp"):
    task = SimpleNamespace(post_run=post_run)
    workflow = workflow or WorkflowConfig(name="demo", tasks=[])
    return WorkflowRunContext(
        coder=SimpleNamespace(root=str(root)),
        workflow=workflow,
        task=task,
        steps=dict(STEPS),
        step_name=step_name,
        prompt=STEPS[step_name],
        status=status,
        error=error,
    )


def _pre_run_context(pre_run, step_name="start", workflow=None, root="/tmp"):
    task = SimpleNamespace(pre_run=pre_run)
    workflow = workflow or WorkflowConfig(name="demo", tasks=[])
    return WorkflowRunContext(
        coder=SimpleNamespace(root=str(root)),
        workflow=workflow,
        task=task,
        steps=dict(STEPS),
        step_name=step_name,
        prompt=STEPS[step_name],
    )


def test_jump_sets_directive_and_returns_true():
    context = _context(jump_to_fix)

    assert context.jump("fix", "new") is True
    assert context.directive == ("fix", "new")


def test_stop_sets_false_directive():
    context = _context(stop_run)

    assert context.stop() is False
    assert context.directive is False


def test_available_steps_is_a_copy():
    context = _context(None)

    available = context.available_steps
    available["start"] = "changed"

    assert context.steps["start"] == "start prompt"
    assert context.available_steps == STEPS


@pytest.mark.asyncio
async def test_string_hook_resolves_and_jumps():
    context = _context(f"{__name__}:jump_to_fix")

    result = await run_post_run_task_hooks(context.coder, context)

    assert result == ("fix", "only this prompt")
    assert context.directive == ("fix", "only this prompt")


@pytest.mark.asyncio
async def test_hook_can_return_a_tuple_directly():
    context = _context(return_tuple)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "tuple prompt")


@pytest.mark.asyncio
async def test_false_stops_the_run():
    context = _context(stop_run)

    assert await run_post_run_task_hooks(context.coder, context) is False


@pytest.mark.asyncio
async def test_true_continues():
    context = _context(continue_run)

    assert await run_post_run_task_hooks(context.coder, context) is None


@pytest.mark.asyncio
async def test_no_hook_continues():
    context = _context(None)

    assert await run_post_run_task_hooks(context.coder, context) is None


def test_task_level_post_run_is_parsed_from_yaml_shape():
    wf = WorkflowConfig.from_dict(
        {
            "name": "demo",
            "tasks": [
                {
                    "name": "start",
                    "prompt": "go",
                    "post_run": "mod:fn",
                }
            ],
        }
    )

    assert wf.tasks[0].post_run == "mod:fn"
    assert wf.to_dict()["tasks"][0]["post_run"] == "mod:fn"


def test_single_post_run_entry_is_not_a_list():
    wf = WorkflowConfig.from_dict(
        {"name": "demo", "tasks": [{"prompt": "go", "post_run": "mod:fn"}]}
    )

    assert wf.tasks[0].post_run == "mod:fn"


@pytest.mark.asyncio
async def test_python_file_with_post_run_method(tmp_path):
    hook_file = tmp_path / "hooks.py"
    hook_file.write_text(
        "async def post_run(coder, context):\n" '    return context.jump("fix", "from file")\n',
        encoding="utf-8",
    )
    context = _context(str(hook_file))

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from file")


@pytest.mark.asyncio
async def test_inline_python_definition():
    context = _context("""
async def post_run(coder, context):
    return context.jump("fix", "inline def")
""")

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "inline def")


@pytest.mark.asyncio
async def test_inline_python_body():
    context = _context("""
if context.status == "error":
    return context.jump("fix", "inline body")

return True
""")

    assert await run_post_run_task_hooks(context.coder, context) is None

    context.status = "error"
    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "inline body")


@pytest.mark.asyncio
async def test_bare_method_name_is_not_resolved():
    context = _context("jump_to_fix")

    assert await run_post_run_task_hooks(context.coder, context) is None


def test_context_exposes_hook_helpers():
    from cecli.hooks import HookHelpers

    context = _context(None)

    assert context.HookHelpers is HookHelpers


@pytest.mark.asyncio
async def test_inline_hook_can_use_hook_helpers():
    context = _context("""
if context.HookHelpers is HookHelpers:
    return context.jump("fix", "helpers available")

return True
""")

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "helpers available")


@pytest.mark.asyncio
async def test_file_hook_can_use_hook_helpers(tmp_path):
    hook_file = tmp_path / "helpers_hook.py"
    hook_file.write_text(
        "async def post_run(coder, context):\n"
        "    assert context.HookHelpers is HookHelpers\n"
        '    return context.jump("fix", "file helpers")\n',
        encoding="utf-8",
    )
    context = _context(str(hook_file))

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "file helpers")


@pytest.mark.asyncio
async def test_bare_hook_file_resolves_in_workflow_assets(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = tmp_path / "assets" / "nightly"
    assets.mkdir(parents=True)
    (assets / "hooks.py").write_text(
        "async def post_run(coder, context):\n" '    return context.jump("fix", "from asset")\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _context("hooks.py", workflow=workflow, root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from asset")


@pytest.mark.asyncio
async def test_workflow_asset_beats_same_named_root_file(tmp_path):
    workflow_file = tmp_path / "workflows" / "nightly.yml"
    workflow_file.parent.mkdir(parents=True)
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = workflow_file.parent / "assets" / "nightly"
    assets.mkdir(parents=True)
    (assets / "hooks.py").write_text(
        "async def post_run(coder, context):\n" '    return context.jump("fix", "from asset")\n',
        encoding="utf-8",
    )
    (tmp_path / "hooks.py").write_text(
        "async def post_run(coder, context):\n" '    return context.jump("fix", "from root")\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _context("hooks.py", workflow=workflow, root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from asset")


@pytest.mark.asyncio
async def test_asset_file_plus_function_resolves(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = tmp_path / "assets" / "nightly"
    assets.mkdir(parents=True)
    (assets / "gate.py").write_text(
        'def should_stop(coder, context):\n    return context.jump("fix", "gate")\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _context("gate.py:should_stop", workflow=workflow, root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "gate")


@pytest.mark.asyncio
async def test_long_inline_body_is_not_treated_as_a_path(tmp_path):
    context = _context(
        """
if "some/missing/path" in context.prompt:
    return context.jump("fix", "inline")

return True
""",
        root=tmp_path,
    )

    assert await run_post_run_task_hooks(context.coder, context) is None

    context.prompt = "some/missing/path"
    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "inline")


@pytest.mark.asyncio
async def test_nested_asset_hook_path_resolves(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    checks = tmp_path / "assets" / "nightly" / "lib"
    checks.mkdir(parents=True)
    (checks / "checks.py").write_text(
        "async def post_run(coder, context):\n"
        '    return context.jump("fix", "from nested asset")\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _context("lib/checks.py", workflow=workflow, root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from nested asset")


@pytest.mark.asyncio
async def test_asset_hook_can_import_nested_helper(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = tmp_path / "assets" / "nightly"
    lib = assets / "lib"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("", encoding="utf-8")
    (lib / "util.py").write_text("MESSAGE = 'from nested helper'\n", encoding="utf-8")
    (assets / "hooks.py").write_text(
        "from lib import util\n\n"
        "async def post_run(coder, context):\n"
        '    return context.jump("fix", util.MESSAGE)\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _context("hooks.py", workflow=workflow, root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from nested helper")


@pytest.mark.asyncio
async def test_hook_file_path_with_spaces_resolves(tmp_path):
    hooks_dir = tmp_path / "my dir"
    hooks_dir.mkdir()
    hook_file = hooks_dir / "hooks.py"
    hook_file.write_text(
        "async def post_run(coder, context):\n"
        '    return context.jump("fix", "from spaced path")\n',
        encoding="utf-8",
    )
    context = _context(str(hook_file), root=tmp_path)

    assert await run_post_run_task_hooks(context.coder, context) == ("fix", "from spaced path")


def test_single_line_inline_statement_is_not_a_file_specifier():
    from cecli.helpers.workflows.hooks import _is_file_specifier

    assert _is_file_specifier("return True") is False


@pytest.mark.asyncio
async def test_pre_run_hook_resolves_bare_asset_file(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = tmp_path / "assets" / "nightly"
    assets.mkdir(parents=True)
    (assets / "pre.py").write_text(
        "async def pre_run(coder, context):\n" '    return context.jump("fix", "pre asset")\n',
        encoding="utf-8",
    )

    workflow = WorkflowConfig(name="nightly", tasks=[], source_path=str(workflow_file))
    context = _pre_run_context("pre.py", workflow=workflow, root=tmp_path)

    assert await run_pre_run_task_hooks(context.coder, context) is True
    assert context.directive == ("fix", "pre asset")


@pytest.mark.asyncio
async def test_preflight_hook_resolves_bare_asset_file(tmp_path):
    workflow_file = tmp_path / "nightly.yml"
    workflow_file.write_text("name: nightly\ntasks: []\n", encoding="utf-8")
    assets = tmp_path / "assets" / "nightly"
    assets.mkdir(parents=True)
    (assets / "preflight.py").write_text(
        "async def preflight(coder, workflow):\n    return False\n",
        encoding="utf-8",
    )

    workflow = WorkflowConfig(
        name="nightly",
        tasks=[],
        source_path=str(workflow_file),
        preflight="preflight.py",
    )
    coder = SimpleNamespace(root=str(tmp_path))

    assert await run_preflight_hook(coder, workflow) is False
