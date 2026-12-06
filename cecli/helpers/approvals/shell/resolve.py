"""Resolve a parsed program into commands with cwd/env state."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from cecli.helpers.approvals.effects.model import EvalContext
from cecli.helpers.approvals.shell.ast import Program, Redirect, Word
from cecli.helpers.approvals.shell.parser import parse

WRAPPERS = {
    "sudo",
    "doas",
    "pkexec",
    "env",
    "command",
    "builtin",
    "exec",
    "nohup",
    "time",
    "nice",
    "ionice",
    "stdbuf",
    "unbuffer",
    "setsid",
}


def _is_assignment(text: str) -> bool:
    head, separator, _ = text.partition("=")

    return bool(separator and head and head.replace("_", "a").isalnum())


def _expand(value: str, env: Mapping[str, str]) -> Optional[str]:
    """Expand simple ``$VAR``/``${VAR}`` references, or return None if dynamic."""
    result = []
    index = 0

    while index < len(value):
        char = value[index]

        if char != "$":
            result.append(char)
            index += 1
            continue

        if value[index + 1 : index + 2] == "{":
            end = value.find("}", index + 2)

            if end == -1:
                return None

            name = value[index + 2 : end]
            index = end + 1
        else:
            end = index + 1

            while end < len(value) and (value[end].isalnum() or value[end] == "_"):
                end += 1

            name = value[index + 1 : end]
            index = end

        if not name:
            result.append("$")
            continue

        if name not in env:
            return None

        result.append(env[name])

    return "".join(result)


@dataclass
class ResolvedCommand:
    argv: List[str]
    words: List[Word]
    raw_words: List[Word]
    cwd: Path
    redirects: List[Redirect] = field(default_factory=list)
    nested: List["ResolvedCommand"] = field(default_factory=list)
    source: str = ""
    pipeline_id: int = -1
    assigned_env: Dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        if not self.argv:
            return ""

        return os.path.basename(self.argv[0]).lower()

    def word(self, index: int) -> Optional[Word]:
        if 0 <= index < len(self.words):
            return self.words[index]

        return None


def _strip_wrappers(argv: List[str]) -> List[str]:
    index = 0

    while index < len(argv):
        name = os.path.basename(argv[index]).lower()

        if name in WRAPPERS:
            next_index = index + 1

            while next_index < len(argv) and argv[next_index].startswith("-"):
                next_index += 1

            while next_index < len(argv) and _is_assignment(argv[next_index]):
                next_index += 1

            if name == "env" and next_index >= len(argv):
                break

            index = next_index
            continue

        break

    return argv[index:]


def resolve(
    program: Program,
    ctx: EvalContext,
    depth: int = 0,
    pipeline_ids: Optional[List[int]] = None,
) -> List[ResolvedCommand]:
    """Resolve a program, tracking ``cd`` and simple assignments."""
    if depth > 8:
        return []

    if pipeline_ids is None:
        pipeline_ids = [0]

    env: Dict[str, str] = dict(ctx.env)
    assigned_env: Dict[str, str] = {}
    env.setdefault("HOME", str(ctx.home))
    env.setdefault("PWD", str(ctx.cwd))
    cwd = ctx.cwd
    resolved: List[ResolvedCommand] = []

    for pipeline in program.pipelines:
        pipeline_id = pipeline_ids[0]
        pipeline_ids[0] += 1

        for command in pipeline.commands:
            values = _resolve_values(command.words, env)

            if values is None:
                continue

            assignments = []

            while values and _is_assignment(values[0]):
                assignments.append(values.pop(0))

            for assignment in assignments:
                name, _, value = assignment.partition("=")
                env[name] = value
                assigned_env[name] = value

            if not values:
                continue

            stripped = _strip_wrappers(values)

            if not stripped:
                continue

            name = os.path.basename(stripped[0]).lower()

            if name == "cd":
                cwd = _apply_cd(stripped[1:], cwd, ctx)
                continue

            if name == "export":
                _apply_export(stripped[1:], env, assigned_env)
                continue

            nested: List[ResolvedCommand] = []

            for word in command.words:
                if not word.substitution:
                    continue

                try:
                    nested_program = parse(word.substitution)
                except Exception:
                    continue

                nested.extend(resolve(nested_program, ctx.child(cwd), depth + 1, pipeline_ids))

            nested.extend(
                _extract_multiplexer_nested(stripped, ctx.child(cwd), depth, pipeline_ids)
            )

            resolved.append(
                ResolvedCommand(
                    argv=stripped,
                    words=command.words,
                    raw_words=list(command.words),
                    cwd=cwd,
                    redirects=list(command.redirects),
                    nested=nested,
                    source=command.source,
                    pipeline_id=pipeline_id,
                    assigned_env=dict(assigned_env),
                )
            )

    return resolved


def _resolve_values(words: List[Word], env: Mapping[str, str]) -> Optional[List[str]]:
    values: List[str] = []

    for word in words:
        if word.dynamic and word.substitution is None:
            expanded = _expand(word.value, env)
            values.append(word.value if expanded is None else expanded)
            continue

        values.append(word.value)

    return values


def _apply_cd(args: List[str], cwd: Path, ctx: EvalContext) -> Path:
    if not args or args[0] == "-":
        return cwd

    target = args[0]

    if target == "~":
        return ctx.home

    if target.startswith("~/"):
        return ctx.home / target[2:]

    path = Path(target)

    if not path.is_absolute():
        path = cwd / path

    try:
        return Path(os.path.normpath(str(path)))
    except ValueError:
        return cwd


def _apply_export(
    args: List[str],
    env: Dict[str, str],
    assigned_env: Optional[Dict[str, str]] = None,
) -> None:
    for arg in args:
        name, separator, value = arg.partition("=")

        if separator and name:
            env[name] = value

            if assigned_env is not None:
                assigned_env[name] = value


TMUX_SHELL_SUBCOMMANDS = {
    "new-window",
    "neww",
    "new-session",
    "new",
    "split-window",
    "splitw",
    "send-keys",
    "send",
}
TMUX_GLOBAL_VALUE_FLAGS = {"-L", "-S", "-f", "-T"}
TMUX_SUB_VALUE_FLAGS = {"-t", "-n", "-c", "-s", "-F", "-l", "-p", "-e", "-x", "-y"}
TMUX_KEY_SUFFIXES = {"enter", "c-m", "kpenter", "return"}
SCREEN_VALUE_FLAGS = {"-S", "-c", "-e", "-h", "-p", "-s", "-t", "-T", "-Logfile"}


def _extract_multiplexer_nested(
    argv: List[str],
    ctx: EvalContext,
    depth: int,
    pipeline_ids: List[int],
) -> List[ResolvedCommand]:
    """Parse shell command strings passed to ``tmux`` or ``screen``."""
    import shlex

    if len(argv) < 2:
        return []

    name = os.path.basename(argv[0]).lower()
    snippet: Optional[str] = None

    if name == "tmux":
        snippet = _tmux_command_string(argv[1:])
    elif name == "screen":
        rest = _screen_command_args(argv[1:])

        if len(rest) == 1:
            snippet = rest[0]
        elif len(rest) > 1:
            snippet = shlex.join(rest)

    if not snippet or not snippet.strip():
        return []

    try:
        nested_program = parse(snippet)
    except Exception:
        return []

    return resolve(nested_program, ctx, depth + 1, pipeline_ids)


def _tmux_command_string(args: List[str]) -> Optional[str]:
    index = 0

    while index < len(args) and args[index].startswith("-"):
        flag = args[index]
        index += 2 if flag in TMUX_GLOBAL_VALUE_FLAGS else 1

    if index >= len(args):
        return None

    subcommand = args[index].lower()

    if subcommand not in TMUX_SHELL_SUBCOMMANDS:
        return None

    index += 1

    while index < len(args) and args[index].startswith("-"):
        flag = args[index]

        if flag == "--":
            index += 1
            break

        index += 2 if flag in TMUX_SUB_VALUE_FLAGS else 1

    rest = args[index:]

    if subcommand in {"send-keys", "send"}:
        rest = [token for token in rest if token.lower() not in TMUX_KEY_SUFFIXES]

    if not rest:
        return None

    if len(rest) == 1:
        return rest[0]

    return " ".join(rest)


def _screen_command_args(args: List[str]) -> List[str]:
    index = 0

    while index < len(args) and args[index].startswith("-"):
        flag = args[index]

        if flag == "--":
            index += 1
            break

        if flag in SCREEN_VALUE_FLAGS or (len(flag) > 2 and flag.endswith("S")):
            index += 2
        else:
            index += 1

    return args[index:]
