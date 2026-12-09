"""Deterministic command evaluation engine.

Pipeline: lex/parse -> resolve (cwd, env, substitutions, functions) -> command
effects -> category rules. The engine itself is policy-free: it returns the
highest-priority finding and the caller decides whether that category is
enabled in the current approval mode.
"""

import fnmatch
import os
import shlex
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from cecli.helpers.approvals.effects import analyzers as _analyzers  # noqa: F401
from cecli.helpers.approvals.effects import registry
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.paths import normalize_os, resolve_path
from cecli.helpers.approvals.rules import evaluate as evaluate_rules
from cecli.helpers.approvals.rules import raw as raw_rules
from cecli.helpers.approvals.shell.parser import parse
from cecli.helpers.approvals.shell.resolve import ResolvedCommand, resolve
from cecli.helpers.approvals.verdict import GuardVerdict

MAX_COMMAND_LENGTH = 1_048_576


def check_command(
    command: str,
    cwd: Optional[str] = None,
    home: Optional[str] = None,
    project_root: Optional[str] = None,
    os_name: Optional[str] = None,
    env: Optional[dict] = None,
    allowed_commands: Optional[Sequence[str]] = None,
) -> GuardVerdict:
    """Evaluate a command and return block/allow with rule metadata."""
    if not command or not command.strip():
        return GuardVerdict()

    if len(command) > MAX_COMMAND_LENGTH:
        return GuardVerdict(
            "block",
            "catastrophe",
            "guard/input-too-large",
            "command exceeds the guard input limit",
        )

    ctx = EvalContext(
        cwd=Path(os.path.abspath(cwd or os.getcwd())),
        home=Path(home or os.path.expanduser("~")),
        project_root=Path(os.path.abspath(project_root or cwd or os.getcwd())),
        os_name=os_name or _infer_os(cwd, home, project_root),
        env=env or {},
    )

    try:
        program = parse(command)
    except Exception:
        if allowed_commands and _matches_allowed_command(command, allowed_commands):
            return GuardVerdict()

        return _blocking_verdict(raw_rules.evaluate(command, [], ctx)) or GuardVerdict()

    commands = _expand_functions(program, resolve(program, ctx), ctx)
    commands = _flatten(commands)

    if allowed_commands:
        if len(commands) <= 1 and _matches_allowed_command(command, allowed_commands):
            return GuardVerdict()

        original_count = len(commands)
        filtered = [
            cmd for cmd in commands if not _resolved_command_matches_allowed(cmd, allowed_commands)
        ]

        if not filtered:
            return GuardVerdict()

        commands = filtered

        if len(commands) < original_count:
            raw_command = "\n".join(_resolved_command_text(cmd) for cmd in commands)
        else:
            raw_command = command
    else:
        raw_command = command

    verdict = _blocking_verdict(raw_rules.evaluate(raw_command, [], ctx))

    if verdict is not None:
        return verdict
    effects_by_pipeline = _collect_effects(commands, ctx)
    effects = [effect for group in effects_by_pipeline for effect in group]
    findings = evaluate_rules(commands, effects, effects_by_pipeline, ctx)

    return _blocking_verdict(findings) or GuardVerdict()


def _infer_os(cwd: Optional[str], home: Optional[str], project_root: Optional[str]) -> str:
    """Pick the OS dialect used to classify paths for this command.

    The host OS is the default, but a command evaluated against POSIX-style
    context paths (for example ``/home/user/project``) must use POSIX path
    semantics even when the host is Windows. Otherwise ``rm -rf /`` and other
    POSIX system paths would be treated as ordinary relative paths.
    """
    host = _host_os()

    if normalize_os(host) != "windows":
        return host

    candidates = (cwd, home, project_root)

    if not any(_is_posix_path(value) for value in candidates):
        return host

    home_text = str(home or "").replace("\\", "/").lower()

    if home_text.startswith("/users/"):
        return "darwin"

    return "linux"


def _is_posix_path(value) -> bool:
    if value is None:
        return False

    text = str(value).replace("\\", "/")

    return text.startswith("/") and not text.startswith("//")


def _host_os() -> str:
    import platform

    return platform.system().lower()


def _expand_functions(program, commands, ctx):
    """Resolve calls to functions defined in the same program."""
    expanded: List[ResolvedCommand] = list(commands)

    for command in commands:
        body = program.functions.get(command.name)

        if body is None:
            continue

        expanded.extend(resolve(body, ctx.child(command.cwd)))

    return expanded


def _flatten(commands: Iterable[ResolvedCommand]) -> List[ResolvedCommand]:
    flat: List[ResolvedCommand] = []
    seen = set()

    for command in commands:
        if id(command) in seen:
            continue

        seen.add(id(command))
        flat.append(command)
        flat.extend(_flatten(command.nested))

    return flat


def _collect_effects(commands: Sequence[ResolvedCommand], ctx: EvalContext):
    pipelines = {}

    for command in commands:
        command_ctx = ctx.child(command.cwd)
        effects = registry.emit(command, command_ctx)
        effects.extend(_redirect_effects(command, command_ctx))
        pipelines.setdefault(command.pipeline_id, []).extend(effects)

    return [pipelines[key] for key in sorted(pipelines)]


def _redirect_effects(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    effects = []

    for redirect in command.redirects:
        if redirect.op.startswith("<") or redirect.target is None:
            continue

        target = resolve_path(redirect.target.value, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(
                "fs.write",
                command.name,
                target,
                attributes={"redirect": True, "append": redirect.op == ">>"},
            )
        )

    return effects


def is_command_allowed(command: str, allowed_commands: Optional[Sequence[str]]) -> bool:
    """Whether a whole command or every sub-command is allowlisted."""
    if not command or not allowed_commands:
        return False

    ctx = EvalContext(
        cwd=Path(os.path.abspath(os.getcwd())),
        home=Path(os.path.expanduser("~")),
        project_root=Path(os.path.abspath(os.getcwd())),
        os_name=_infer_os(None, None, None),
        env={},
    )

    try:
        program = parse(command)
        commands = _expand_functions(program, resolve(program, ctx), ctx)
        commands = _flatten(commands)
    except Exception:
        return _matches_allowed_command(command, allowed_commands)

    if not commands:
        return _matches_allowed_command(command, allowed_commands)

    allowed = all(_resolved_command_matches_allowed(cmd, allowed_commands) for cmd in commands)

    if allowed:
        return True

    return len(commands) <= 1 and _matches_allowed_command(command, allowed_commands)


def _matches_allowed_command(command_text: str, allowed_commands: Sequence[str]) -> bool:
    if not command_text:
        return False

    text = command_text.strip()

    return any(fnmatch.fnmatch(text, str(pattern)) for pattern in allowed_commands)


def _resolved_command_text(command: ResolvedCommand) -> str:
    if command.source:
        return command.source

    return shlex.join(command.argv)


def _resolved_command_matches_allowed(
    command: ResolvedCommand, allowed_commands: Sequence[str]
) -> bool:
    candidates = [command.source] if command.source else []

    if command.argv:
        candidates.append(" ".join(command.argv))
        candidates.append(shlex.join(command.argv))

    return any(_matches_allowed_command(text, allowed_commands) for text in candidates)


def _blocking_verdict(findings) -> Optional[GuardVerdict]:
    if not findings:
        return None

    finding = findings[0]

    return GuardVerdict("block", finding.category, finding.rule, finding.reason)
