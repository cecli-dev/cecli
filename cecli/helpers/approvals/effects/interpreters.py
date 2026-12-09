"""Effect handlers for shells, inline interpreters, and payload decoders."""

import ast
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler, handlers
from cecli.helpers.approvals.effects.vocabulary import (
    EXEC_DECODE_PAYLOAD,
    EXEC_INTERPRETER_RUN,
    EXEC_SHELL_RUN,
    FS_DELETE,
    FS_WRITE,
    NETWORK_DOWNLOAD,
    NETWORK_UPLOAD,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

SHELL_COMMANDS = ("sh", "bash", "zsh", "dash", "ksh", "fish", "ash")
INLINE_COMMANDS = ("node", "nodejs", "ruby", "perl", "php")
DECODE_COMMANDS = ("base64", "xxd", "zcat", "gunzip", "gzip", "uudecode", "pbpaste")
SUBPROCESS_CALLS = {"run", "call", "check_call", "check_output", "Popen"}
DOWNLOAD_CALLS = {"urllib.request.urlretrieve", "urllib.request.urlopen", "requests.get"}
UPLOAD_CALLS = {"requests.post", "requests.put", "requests.patch"}
SUBSTITUTION_PATTERN = re.compile(r"<\(([^()]*)\)")
HEREDOC_PATTERN = re.compile(
    r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*\n(.*?)\n\1", re.DOTALL
)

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


@_chain(*SHELL_COMMANDS)
def shell_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Run inline shell scripts and expose their nested command effects."""
    effects = _previous_effects(command, ctx)
    effects.extend(_process_substitution_effects(command))
    args = _parse(command.argv[1:], short_value_flags=("-c",))
    script = args.value("-c")

    if script is not None:
        effects.append(Effect(EXEC_SHELL_RUN, command.name, attributes={"script": script}))
        effects.extend(_nested_shell_effects(script, command, ctx))
    elif not args.operands or "-s" in args.flags:
        effects.append(Effect(EXEC_SHELL_RUN, command.name, attributes={}))

    return _finish(effects)


@handler("eval")
def eval_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Evaluate a shell string and inspect the commands it contains."""
    script = " ".join(command.argv[1:])

    if not script:
        return []

    effects = [Effect(EXEC_SHELL_RUN, command.name, attributes={"script": script})]
    effects.extend(_nested_shell_effects(script, command, ctx))
    return _finish(effects)


@_chain("python", "python2", "python3")
def python_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Statically extract effects from inline Python code."""
    effects = _previous_effects(command, ctx)
    args = _parse(command.argv[1:], short_value_flags=("-c",))
    code = args.value("-c")

    if code is None and "-" in args.operands:
        code = _heredoc_code(command.source)

    if code is None:
        if "-" in args.operands:
            effects.append(
                Effect(EXEC_INTERPRETER_RUN, command.name, attributes={"unparsed": True})
            )

        return _finish(effects)

    effects.extend(_python_effects(code, command, ctx))
    return _finish(effects)


@_chain(*INLINE_COMMANDS)
def inline_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Record inline code passed to node, ruby, perl, or php."""
    effects = _previous_effects(command, ctx)
    flag = "-r" if command.name == "php" else "-e"
    args = _parse(command.argv[1:], short_value_flags=("-e", "-r"))
    code = args.value(flag)

    if code is None and "-" in args.operands:
        code = _heredoc_code(command.source)

    if code is not None:
        effects.append(Effect(EXEC_INTERPRETER_RUN, command.name, attributes={"code": code}))

    return _finish(effects)


@_chain(*DECODE_COMMANDS)
def decode_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Decoded payloads hide their real command until execution."""
    effects = _previous_effects(command, ctx)
    args = _parse(
        command.argv[1:],
        long_value_flags=("--wrap",),
        short_value_flags=("-w", "-o"),
    )

    if not _is_decoding(command.name, args):
        return _finish(effects)

    source = args.operands[0] if args.operands else command.name
    effects.append(Effect(EXEC_DECODE_PAYLOAD, command.name, attributes={"source": source}))
    return _finish(effects)


@_chain("source", ".")
def source_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Sourcing a file executes it in the current shell."""
    effects = _previous_effects(command, ctx)
    effects.extend(_process_substitution_effects(command))
    args = _parse(command.argv[1:])

    if args.operands and "<(" not in args.operands[0]:
        path = paths.resolve_path(args.operands[0], command.cwd, ctx)
        effects.append(
            Effect(
                EXEC_INTERPRETER_RUN,
                command.name,
                target=path,
                attributes={"sourced": True},
            )
        )

    return _finish(effects)


def _nested_shell_effects(script: str, command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    from cecli.helpers.approvals.effects import registry
    from cecli.helpers.approvals.shell.parser import parse
    from cecli.helpers.approvals.shell.resolve import resolve

    if not script:
        return []

    try:
        program = parse(script)
    except Exception:
        return []

    child_ctx = ctx.child(command.cwd)

    try:
        nested = resolve(program, child_ctx)
    except Exception:
        return []

    effects = []

    for nested_command in nested:
        try:
            effects.extend(registry.emit(nested_command, child_ctx))
        except Exception:
            continue

    return effects


def _process_substitution_effects(command: ResolvedCommand) -> List[Effect]:
    effects = []
    seen = set()

    for text in _command_texts(command):
        for match in SUBSTITUTION_PATTERN.finditer(text):
            inner = match.group(1)

            if inner in seen or not re.search(r"\b(?:curl|wget)\b", inner):
                continue

            seen.add(inner)
            effects.append(Effect(NETWORK_DOWNLOAD, command.name, attributes={"source": inner}))
            effects.append(Effect(EXEC_SHELL_RUN, command.name, attributes={"script": inner}))

    return effects


def _command_texts(command: ResolvedCommand) -> List[str]:
    texts = [command.source]
    texts.extend(command.argv[1:])
    texts.extend(word.raw for word in command.words)
    texts.extend(word.value for word in command.words)
    return [text for text in texts if text]


def _python_effects(code: str, command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, TypeError, ValueError):
        return [
            Effect(
                EXEC_INTERPRETER_RUN,
                command.name,
                attributes={"unparsed": True, "code": code},
            )
        ]

    effects = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            effects.extend(_python_call_effects(node, command, ctx))

    return effects


def _python_call_effects(
    node: ast.Call, command: ResolvedCommand, ctx: EvalContext
) -> List[Effect]:
    name = _call_name(node.func)

    if name == "shutil.rmtree":
        path = _resolve_literal(_literal_string(node, 0), command, ctx)

        if path is None and node.args:
            path = _node_home_path(node.args[0], command, ctx)

        return _path_effect(FS_DELETE, command, path, recursive=True)

    if name in {"os.remove", "os.unlink"}:
        path = _resolve_literal(_literal_string(node, 0), command, ctx)
        return _path_effect(FS_DELETE, command, path)

    if name in {"os.system", "os.popen"}:
        script = _literal_string(node, 0)
        return _shell_effect(command, script)

    if name.startswith("subprocess.") and name.split(".")[-1] in SUBPROCESS_CALLS:
        script = _literal_command(node, 0)
        return _shell_effect(command, script)

    if name in {"open", "builtins.open"}:
        path = _resolve_literal(_literal_string(node, 0), command, ctx)
        mode = _literal_string(node, 1) or _keyword_string(node, "mode")

        if path is not None and mode and any(flag in mode for flag in "wax"):
            return [Effect(FS_WRITE, command.name, target=path)]

        return []

    if name in DOWNLOAD_CALLS:
        url = _literal_string(node, 0)
        return [Effect(NETWORK_DOWNLOAD, command.name, attributes={"url": url or ""})]

    if name in UPLOAD_CALLS:
        url = _literal_string(node, 0)
        return [Effect(NETWORK_UPLOAD, command.name, attributes={"url": url or ""})]

    return []


def _shell_effect(command: ResolvedCommand, script: Optional[str]) -> List[Effect]:
    if script is None:
        return []

    return [Effect(EXEC_SHELL_RUN, command.name, attributes={"script": script})]


def _path_effect(
    kind: str,
    command: ResolvedCommand,
    path: Optional[Path],
    recursive: bool = False,
) -> List[Effect]:
    if path is None:
        return []

    return [Effect(kind, command.name, target=path, attributes={"recursive": recursive})]


def _node_home_path(node, command: ResolvedCommand, ctx: EvalContext):
    if isinstance(node, ast.Call):
        name = _call_name(node.func)

        if name in {"Path.home", "os.path.expanduser"}:
            return ctx.home

        if name == "os.getcwd":
            return command.cwd

    return None


def _resolve_literal(
    text: Optional[str], command: ResolvedCommand, ctx: EvalContext
) -> Optional[Path]:
    if text is None:
        return None

    return paths.resolve_path(text, command.cwd, ctx)


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id

    if isinstance(func, ast.Attribute):
        prefix = _call_name(func.value)
        return f"{prefix}.{func.attr}" if prefix else func.attr

    return ""


def _literal_string(node: ast.Call, index: int) -> Optional[str]:
    if index >= len(node.args):
        return None

    value = node.args[index]

    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value

    return None


def _keyword_string(node: ast.Call, name: str) -> Optional[str]:
    for keyword in node.keywords:
        if keyword.arg == name:
            value = keyword.value

            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value

    return None


def _literal_command(node: ast.Call, index: int) -> Optional[str]:
    if index >= len(node.args):
        return None

    value = node.args[index]

    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value

    if isinstance(value, (ast.List, ast.Tuple)):
        parts = []

        for element in value.elts:
            if not isinstance(element, ast.Constant) or not isinstance(element.value, str):
                return None

            parts.append(element.value)

        return shlex.join(parts)

    return None


def _is_decoding(name: str, args: _Args) -> bool:
    if name == "base64":
        return args.has("-d", "--decode")

    if name == "xxd":
        return args.has("-r")

    if name == "gzip":
        return args.has("-d", "--decompress")

    return name in {"zcat", "gunzip", "uudecode", "pbpaste"}


def _heredoc_code(source: str) -> Optional[str]:
    match = HEREDOC_PATTERN.search(source or "")
    return match.group(2) if match else None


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
