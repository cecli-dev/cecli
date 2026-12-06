"""Small POSIX-ish flag parser used by command handlers.

``parse`` keeps bundled short flags (``-rf``), ``--name=value``, and optional
value flags working without modelling every command's full argument grammar.
"""

from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Set, Tuple


@dataclass
class ParsedArgs:
    argv: List[str]
    flags: Set[str] = field(default_factory=set)
    values: dict = field(default_factory=dict)
    operands: List[str] = field(default_factory=list)

    def has(self, *names: str) -> bool:
        return any(name in self.flags for name in names)

    def value(self, name: str, default: Optional[str] = None) -> Optional[str]:
        values = self.values.get(name)
        return values[-1] if values else default

    def all_values(self, name: str) -> List[str]:
        return list(self.values.get(name, []))


def parse(
    argv: Sequence[str],
    value_flags: Iterable[str] = (),
    short_value_flags: Iterable[str] = (),
) -> ParsedArgs:
    """Parse flags and operands from ``argv`` (excluding the command name)."""
    value_flags = set(value_flags)
    short_value_flags = set(short_value_flags)
    parsed = ParsedArgs(argv=list(argv))
    index = 0
    end_of_options = False

    while index < len(argv):
        arg = argv[index]

        if end_of_options or arg == "-" or not arg.startswith("-"):
            parsed.operands.append(arg)
            index += 1
            continue

        if arg == "--":
            end_of_options = True
            index += 1
            continue

        if arg.startswith("--"):
            name, separator, value = arg.partition("=")
            parsed.flags.add(name)

            if name in value_flags:
                if separator:
                    parsed.values.setdefault(name, []).append(value)
                elif index + 1 < len(argv):
                    parsed.values.setdefault(name, []).append(argv[index + 1])
                    index += 1

            index += 1
            continue

        if len(arg) == 2 and arg[1] in short_value_flags:
            parsed.flags.add(arg)

            if index + 1 < len(argv):
                parsed.values.setdefault(arg, []).append(argv[index + 1])
                index += 1

            index += 1
            continue

        for letter in arg[1:]:
            flag = f"-{letter}"
            parsed.flags.add(flag)

            if flag in short_value_flags:
                if index + 1 < len(argv):
                    parsed.values.setdefault(flag, []).append(argv[index + 1])
                    index += 1

                break

        index += 1

    return parsed


def split_assignments(argv: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Return leading ``NAME=value`` assignments and the remaining argv."""
    assignments: List[str] = []
    index = 0

    while index < len(argv):
        head, separator, _ = argv[index].partition("=")

        if not separator or not head or not head.replace("_", "a").isalnum():
            break

        assignments.append(argv[index])
        index += 1

    return assignments, list(argv[index:])
