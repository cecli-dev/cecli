"""Shared flag scanning and effect helpers for cloud/database/registry CLIs."""

import re
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.flags import ParsedArgs, parse
from cecli.helpers.approvals.effects.model import Effect
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

SQL_DELETE_PATTERNS = (
    r"\bdrop\s+(?:database|schema|table|collection|index)\b",
    r"\bdelete\s+from\b",
    r"\bflushall\b",
    r"\bflushdb\b",
    r"\bdeletemany\s*\(",
    r"\bdropdatabase\s*\(",
    r"\bdropcollection\s*\(",
)


def _destroy_effects(
    command: ResolvedCommand, args: ParsedArgs, tokens: Sequence[str]
) -> List[Effect]:
    raw_args = command.argv[1:]

    if tokens and tokens[0] == "destroy":
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, destroy=True)]

    if (
        tokens
        and tokens[0] == "apply"
        and any(argument in {"-destroy", "--destroy"} for argument in raw_args)
    ):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, destroy=True)]

    return []


def _sql_effects(
    command: ResolvedCommand,
    value_flags: Sequence[str] = (),
    short_value_flags: Set[str] = frozenset(),
) -> List[Effect]:
    script = " ".join(command.argv[1:]).lower()

    if any(re.search(pattern, script) for pattern in SQL_DELETE_PATTERNS):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, database=True)]

    return []


def _method(args: ParsedArgs) -> str:
    return (args.value("-X") or args.value("--method") or "").lower()


def _token_after(tokens: Sequence[str], name: str) -> Optional[str]:
    for index, token in enumerate(tokens):
        if token == name and index + 1 < len(tokens):
            return tokens[index + 1]

    return None


def _last_token(tokens: Sequence[str], skip: int = 0) -> Optional[str]:
    remaining = [token for token in tokens[skip:] if not token.startswith("-")]

    return remaining[-1] if remaining else None


def _has_sequence(tokens: Sequence[str], sequence: Sequence[str]) -> bool:
    width = len(sequence)

    return any(
        list(tokens[index : index + width]) == list(sequence)
        for index in range(len(tokens) - width + 1)
    )


def _repo_route(endpoint: Optional[str], prefix: str) -> bool:
    if not endpoint:
        return False

    path = endpoint.split("?", 1)[0].strip("/")
    parts = [part for part in path.split("/") if part]

    if prefix == "repos":
        return len(parts) == 3 and parts[0] == "repos" and all(parts[1:])

    return len(parts) == 2 and parts[0] == prefix and all(parts[1:])


def _scan(
    argv: Sequence[str],
    value_flags: Sequence[str] = (),
    short_value_flags: Iterable[str] = (),
) -> Tuple[ParsedArgs, List[str]]:
    """Return parsed flags and lowercase operands with flag values removed."""
    long_values = set(value_flags)
    short_values = set(short_value_flags)
    expanded = _expand_attached_values(argv, short_values)
    args = parse(expanded, value_flags=long_values, short_value_flags=short_values)

    return args, _tokens(argv, long_values, short_values)


def _tokens(argv: Sequence[str], value_flags: Set[str], short_value_flags: Set[str]) -> List[str]:
    tokens: List[str] = []
    index = 0

    while index < len(argv):
        arg = argv[index]

        if arg == "--":
            index += 1
            continue

        if arg.startswith("--"):
            if "=" not in arg and arg in value_flags:
                index += 1

            index += 1
            continue

        if arg.startswith("-") and arg != "-":
            head = arg.split("=", 1)[0]

            if "=" not in arg and head in value_flags:
                index += 1
            elif len(arg) == 2 and arg[1] in short_value_flags:
                index += 1
            elif len(arg) > 2 and "=" not in arg and _consumes_next(arg, short_value_flags):
                index += 1

            index += 1
            continue

        tokens.append(arg.lower())
        index += 1

    return tokens


def _consumes_next(arg: str, short_value_flags: Set[str]) -> bool:
    letters = arg[1:]

    for position, letter in enumerate(letters):
        if letter in short_value_flags:
            return position == len(letters) - 1

    return False


def _expand_attached_values(argv: Sequence[str], short_value_flags: Set[str]) -> List[str]:
    expanded: List[str] = []

    for arg in argv:
        if len(arg) <= 2 or arg.startswith("--") or not arg.startswith("-"):
            expanded.append(arg)
            continue

        pieces: List[str] = []
        index = 1

        while index < len(arg):
            flag = f"-{arg[index]}"

            if arg[index] in short_value_flags:
                pieces.append(flag)
                value = arg[index + 1 :]

                if value.startswith("="):
                    value = value[1:]

                if value:
                    pieces.append(value)

                index = len(arg)
                continue

            pieces.append(flag)
            index += 1

        expanded.extend(pieces)

    return expanded


def _effect(kind: str, command: ResolvedCommand, **attributes) -> Effect:
    return Effect(kind, command.name, attributes=attributes)
