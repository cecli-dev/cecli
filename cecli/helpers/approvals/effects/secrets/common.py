"""Shared argument parsing, chaining, and effect helpers for secret handlers."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler, handlers
from cecli.helpers.approvals.effects.vocabulary import (
    FS_WRITE,
    SECRET_READ_ENV,
    SECRET_READ_KEY,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

_PREVIOUS_HANDLERS: Dict[str, object] = {}


@dataclass
class _Args:
    operands: List[str] = field(default_factory=list)
    flags: Set[str] = field(default_factory=set)
    values: Dict[str, List[str]] = field(default_factory=dict)

    def has(self, *names: str) -> bool:
        return any(name in self.flags for name in names)

    def value(self, name: str) -> Optional[str]:
        found = self.values.get(name)
        return found[-1] if found else None

    def all_values(self, name: str) -> List[str]:
        return list(self.values.get(name, []))


def _chain(*names: str):
    """Decorator that preserves handlers registered before this module."""

    def decorator(func):
        for name in names:
            existing = handlers().get(name)

            if existing is not None:
                _PREVIOUS_HANDLERS[name] = existing

        return handler(*names)(func)

    return decorator


def _previous_effects(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    func = _PREVIOUS_HANDLERS.get(command.name)

    if func is None:
        return []

    return list(func(command, ctx) or [])


def _redirect_write_effects(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    effects = []

    for redirect in command.redirects:
        if redirect.target is None or redirect.target.dynamic:
            continue

        path = paths.resolve_path(redirect.target.value, command.cwd, ctx)
        _append_write(effects, command, path)

    return effects


def _append_read(effects: List[Effect], command: ResolvedCommand, path: Optional[Path]) -> None:
    if path is None:
        return

    if paths.is_env_file(path):
        effects.append(Effect(SECRET_READ_ENV, command.name, target=path))
    elif paths.is_credential(path):
        effects.append(Effect(SECRET_READ_KEY, command.name, target=path))


def _append_write(effects: List[Effect], command: ResolvedCommand, path: Optional[Path]) -> None:
    if path is None:
        return

    if not (paths.is_env_file(path) or paths.is_credential(path)):
        return

    for index, effect in enumerate(effects):
        if effect.kind == FS_WRITE and effect.target == path:
            attributes = dict(effect.attributes)
            attributes["credential"] = True
            effects[index] = Effect(FS_WRITE, effect.command, target=path, attributes=attributes)
            return

    effects.append(Effect(FS_WRITE, command.name, target=path, attributes={"credential": True}))


def _values(args: _Args, *names: str) -> List[str]:
    values = []

    for name in names:
        values.extend(args.all_values(name))

    return values


def _finish(effects: List[Effect]) -> List[Effect]:
    seen = set()
    result = []

    for effect in effects:
        key = (
            effect.kind,
            str(effect.target) if effect.target is not None else None,
            tuple(sorted((name, str(value)) for name, value in effect.attributes.items())),
        )

        if key in seen:
            continue

        seen.add(key)
        result.append(effect)

    return result


def _parse(
    argv: Sequence[str],
    long_value_flags: Sequence[str] = (),
    short_value_flags: Sequence[str] = (),
) -> _Args:
    long_value_flags = set(long_value_flags)
    short_value_flags = set(short_value_flags)
    args = _Args()
    index = 0
    end_of_options = False

    while index < len(argv):
        arg = argv[index]

        if end_of_options or arg == "-" or not arg.startswith("-"):
            args.operands.append(arg)
            index += 1
            continue

        if arg == "--":
            end_of_options = True
            index += 1
            continue

        if arg.startswith("--"):
            name, separator, value = arg.partition("=")
            args.flags.add(name)

            if name in long_value_flags:
                if separator:
                    args.values.setdefault(name, []).append(value)
                elif index + 1 < len(argv):
                    args.values.setdefault(name, []).append(argv[index + 1])
                    index += 1

            index += 1
            continue

        letters = arg[1:]
        offset = 0

        while offset < len(letters):
            flag = f"-{letters[offset]}"
            args.flags.add(flag)

            if flag in short_value_flags:
                attached = letters[offset + 1 :]

                if attached:
                    args.values.setdefault(flag, []).append(attached)
                elif index + 1 < len(argv):
                    args.values.setdefault(flag, []).append(argv[index + 1])
                    index += 1

                break

            offset += 1

        index += 1

    return args
