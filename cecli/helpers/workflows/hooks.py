"""Per-step workflow hooks, independent of the native agent hooks.

A task may declare a single ``async def post_run(coder, context)`` hook, as
a callable, a ``.py`` file, inline Python, or a ``module:function`` reference.
The runner calls it after the step finishes; its return value chooses the next
queued action: ``True`` continues, ``False`` stops the run, and
``(step, prompt)`` jumps to another step with an optional replacement prompt.
``HookHelpers`` is available to a hook as ``context.HookHelpers`` and as a
module global in file and inline hooks.

Bare file names resolve first against the workflow's ``assets/<name>/``
folder, then the worker root, then the workflow file's directory. Only values
that look like a short file path are treated as paths, so long inline Python
is never mistaken for a filename.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import re
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .models import WorkflowConfig

logger = logging.getLogger(__name__)


@dataclass
class WorkflowRunContext:
    """State handed to a task's ``post_run`` hook.

    ``steps`` is the immutable ``{step name: original prompt}`` map from the
    workflow definition. Jumps only reorder the live queue, so looping never
    mutates or duplicates these entries.
    """

    coder: Any
    workflow: WorkflowConfig
    task: Any
    steps: Dict[str, str]
    step_name: str
    prompt: str
    status: str = "ok"
    error: Optional[str] = None
    directive: Any = None

    @property
    def available_steps(self) -> Dict[str, str]:
        """Original ``{name: prompt}`` definitions, never modified by jumps."""
        return dict(self.steps)

    @property
    def HookHelpers(self) -> Any:
        """The ``HookHelpers`` class for tool, model and decision helpers."""
        from cecli.hooks import HookHelpers

        return HookHelpers

    def jump(self, step: str, prompt: Optional[str] = None) -> bool:
        """Queue *step* next, optionally replacing its prompt entirely."""
        self.directive = (step, prompt)
        return True

    def stop(self) -> bool:
        """Stop processing the queue after this step."""
        self.directive = False
        return False


async def run_post_run_task_hooks(coder: Any, context: WorkflowRunContext) -> Any:
    """Run the current step's ``post_run`` hook.

    Returns ``False`` to stop, a ``(step, prompt)`` tuple to jump, or
    ``None``/``True`` to continue with the queue. The first hook that redirects
    control flow wins.
    """
    spec = getattr(context.task, "post_run", None)
    if spec is None:
        return None

    result = await _execute_spec(
        coder,
        context,
        spec,
        workflow=context.workflow,
        attr_name="post_run",
        label="workflow task hook",
        default=None,
        warn_non_async=True,
    )

    if context.directive is not None:
        return context.directive

    return _normalize(result)


async def run_preflight_hook(coder: Any, wf: WorkflowConfig) -> bool:
    """Run the workflow's ``preflight`` hook before any worker is spawned.

    Returns ``False`` when the workflow should be skipped; a missing hook or an
    unexpected hook failure fails open with ``True``.
    """
    spec = getattr(wf, "preflight", None)

    if spec is None:
        return True

    result = await _execute_spec(
        coder,
        wf,
        spec,
        workflow=wf,
        attr_name="preflight",
        second_arg_name="workflow",
        label="workflow preflight hook",
        default=True,
        warn_non_async=False,
        single_arg_default="coder",
    )

    return bool(result)


async def run_pre_run_task_hooks(coder: Any, context: WorkflowRunContext) -> bool:
    """Run the current step's ``pre_run`` hook before executing the step.

    Returns ``False`` when the task step should be skipped; a missing hook or an
    unexpected hook failure fails open with ``True``.
    """
    spec = getattr(context.task, "pre_run", None)

    if spec is None:
        return True

    result = await _execute_spec(
        coder,
        context,
        spec,
        workflow=context.workflow,
        attr_name="pre_run",
        label="workflow task pre_run hook",
        default=True,
        warn_non_async=False,
    )

    return bool(result)


def _normalize(result: Any):
    """Collapse a hook result into ``False``, a ``(step, prompt)`` tuple, or None."""
    if result is False:
        return False

    if isinstance(result, (tuple, list)) and result and result[0] not in (None, True):
        step = str(result[0])
        prompt = result[1] if len(result) > 1 else None
        return (step, None if prompt is None else str(prompt))

    return None


async def _execute_spec(
    coder: Any,
    second_arg: Any,
    spec: Any,
    *,
    workflow: Any = None,
    attr_name: str = "post_run",
    second_arg_name: str = "context",
    label: str = "workflow task hook",
    default: Any = None,
    warn_non_async: bool = True,
    single_arg_default: str = "second",
) -> Any:
    """Resolve and execute one callable or string hook specification."""
    try:
        fn = (
            spec
            if callable(spec)
            else _resolve_spec(
                str(spec),
                coder,
                workflow,
                attr_name=attr_name,
                second_arg_name=second_arg_name,
            )
        )
    except Exception:
        logger.warning("%s %r failed", label, spec, exc_info=True)
        return default

    if fn is None:
        logger.warning("%s not found: %r", label, spec)
        return default

    if warn_non_async and isinstance(spec, str) and not inspect.iscoroutinefunction(fn):
        logger.warning("%s %r should be async", label, spec)

    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        parameters = {}

    param_names = list(parameters)

    try:
        if len(param_names) == 1:
            if single_arg_default == "coder":
                arg = second_arg if param_names[0] in ("workflow", "wf") else coder
            else:
                arg = coder if param_names[0] == "coder" else second_arg

            result = fn(arg)
        else:
            result = fn(coder, second_arg)

        if inspect.isawaitable(result):
            result = await result
    except Exception:
        logger.warning("%s %r failed", label, spec, exc_info=True)
        return default

    return result


def _resolve_spec(
    spec: str,
    coder: Any,
    workflow: Any = None,
    *,
    attr_name: str = "post_run",
    second_arg_name: str = "context",
) -> Optional[Callable]:
    """Resolve a file, module reference, inline definition, or inline body."""
    text = spec.strip()

    if not text:
        return None

    path = _file_hook_path(text, coder, workflow)

    if path is not None:
        module = _load_module(path, workflow)
        return getattr(module, attr_name, None) if module is not None else None

    fn = _resolve_callable(text, coder, workflow)

    if fn is not None:
        return fn

    if _is_file_specifier(text):
        return None

    if _looks_inline(text):
        return _resolve_inline(text, attr_name=attr_name, second_arg_name=second_arg_name)

    return None


def _resolve_callable(spec: str, coder: Any, workflow: Any = None) -> Optional[Callable]:
    """Resolve ``module:func``, ``module.func`` or ``file.py:func``."""
    import importlib

    module_part, _, attr = spec.rpartition(":")
    if not module_part:
        module_part, _, attr = spec.rpartition(".")

    if not module_part or not attr:
        return None

    if _is_file_specifier(module_part):
        path = _resolve_path(module_part, coder, workflow)
        if not path.is_file():
            return None

        module = _load_module(path, workflow)
        if module is None:
            return None
    else:
        try:
            module = importlib.import_module(module_part)
        except ImportError:
            return None

    return getattr(module, attr, None)


def _is_file_specifier(text: str) -> bool:
    """Return True only for short, path-shaped file references.

    Inline Python can be arbitrarily long and contain quotes, punctuation and
    code tokens. Paths may contain spaces, but only when they still look like a
    ``.py`` file, so single-line statements such as ``return True`` never match.
    """
    if not text or len(text) > 260 or "\n" in text or "\r" in text:
        return False

    if not re.fullmatch(r"[A-Za-z0-9_@%+.,:~/\\ -]+", text):
        return False

    module_part = text if re.match(r"^[A-Za-z]:[\\/]", text) else text.rsplit(":", 1)[0]

    if " " in module_part and not module_part.endswith(".py"):
        return False

    return module_part.endswith(".py") or "/" in module_part or "\\" in module_part


def _file_hook_path(text: str, coder: Any, workflow: Any) -> Optional[Path]:
    """Treat a whole ``.py`` path as a module exposing ``post_run``."""
    if not text.endswith(".py") or not _is_file_specifier(text):
        return None

    path = _resolve_path(text, coder, workflow)
    return path if path.is_file() else None


def _load_module(path: Path, workflow: Any = None):
    """Load a Python hook file through the plugin module cache."""
    from cecli.helpers.plugin_manager import load_module

    assets_entry = _assets_sys_path_entry(path, workflow)
    added_entry = assets_entry is not None and assets_entry not in sys.path

    if added_entry:
        sys.path.insert(0, assets_entry)

    try:
        module = load_module(path)
    except Exception:
        logger.warning("could not load workflow task hook %s", path, exc_info=True)
        return None
    finally:
        if added_entry:
            try:
                sys.path.remove(assets_entry)
            except ValueError:
                pass

    if module is not None:
        _install_helper_namespace(module)

    return module


def _install_helper_namespace(module: Any) -> None:
    """Expose ``HookHelpers`` to a loaded hook module without an import."""
    from cecli.hooks import HookHelpers

    if "HookHelpers" not in vars(module):
        module.HookHelpers = HookHelpers


def _looks_inline(text: str) -> bool:
    """Distinguish inline Python from a bare/dotted callable reference."""
    if "\n" in text or re.match(r"^(async\s+)?def\s+", text):
        return True

    if re.fullmatch(r"[A-Za-z_]\w*", text):
        return False

    if re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)+", text):
        return False

    return True


def _resolve_inline(
    source: str,
    *,
    attr_name: str = "post_run",
    second_arg_name: str = "context",
) -> Optional[Callable]:
    """Load inline Python as a temporary module exposing *attr_name*."""
    source = textwrap.dedent(source).strip()
    escaped = re.escape(attr_name)

    if re.search(rf"(?m)^\s*def\s+{escaped}\s*\(", source):
        logger.warning("inline workflow hook should use 'async def %s(...)'", attr_name)

    if not re.search(rf"(?m)^\s*(?:async\s+)?def\s+{escaped}\s*\(", source):
        source = f"async def {attr_name}(coder, {second_arg_name}):\n" + textwrap.indent(
            source, " "
        )

    source = source.rstrip() + "\n"
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"cecli_workflow_hook_{digest}.py"

    try:
        compile(source, str(path), "exec")
    except SyntaxError as exc:
        logger.warning("invalid inline workflow hook (%s): %s", exc.msg, exc.text)
        return None

    if not path.is_file() or path.read_text(encoding="utf-8") != source:
        path.write_text(source, encoding="utf-8")

    module = _load_module(path)

    return getattr(module, attr_name, None) if module is not None else None


def _resolve_path(value: str, coder: Any, workflow: Any = None) -> Path:
    """Resolve a relative hook file path.

    Relative paths prefer the workflow's ``assets/<name>/`` folder so each
    workflow can ship its own helper scripts without colliding with the worker
    root; nested paths such as ``lib/checks.py`` resolve there too. Explicit
    dot-prefixed paths skip the asset folder and fall back to the worker root
    and then the workflow file's directory.
    """
    path = Path(value).expanduser()
    if path.is_absolute():
        return path

    root = getattr(coder, "root", None)
    root_candidate = Path(root).expanduser() / path if root else Path.cwd() / path

    candidates = []
    assets_dir = getattr(workflow, "assets_dir", None)
    if assets_dir is not None and not value.startswith("."):
        candidates.append(Path(assets_dir) / path)

    candidates.append(root_candidate)

    source = getattr(workflow, "source_path", None)
    if source:
        candidates.append(Path(source).expanduser().parent / path)

    for candidate in candidates:
        if candidate.exists():
            return candidate

    return candidates[0]


def _assets_sys_path_entry(path: Path, workflow: Any) -> Optional[str]:
    """Return the asset folder to put on ``sys.path`` while loading *path*."""
    assets_dir = getattr(workflow, "assets_dir", None)
    if assets_dir is None:
        return None

    assets_root = Path(assets_dir).expanduser().resolve()

    try:
        path.resolve().relative_to(assets_root)
    except ValueError:
        return None

    return str(assets_root)
