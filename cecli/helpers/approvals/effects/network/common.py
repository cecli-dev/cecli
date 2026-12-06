"""Shared flag parsing, URL/remote/address helpers for network command handlers."""

import re
from typing import List, Optional, Sequence, Set

from cecli.helpers.approvals.effects.flags import ParsedArgs, parse
from cecli.helpers.approvals.effects.model import Effect
from cecli.helpers.approvals.shell.resolve import ResolvedCommand


def _first_url(operands: Sequence[str]) -> Optional[str]:
    for operand in operands:
        if _looks_like_url(operand):
            return operand

    return operands[0] if operands else None


def _looks_like_url(value: str) -> bool:
    if "://" in value:
        return True

    return bool(re.match(r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?(?:/|$)", value.lower()))


def _remote_operand(value: str) -> Optional[str]:
    """Return ``value`` when it names a remote scp/rsync location."""
    if ":" not in value:
        return None

    if re.match(r"^[A-Za-z]:[\\/]", value):
        return None

    return value


def _remote_host(value: str) -> str:
    host = value.split(":", 1)[0]

    if "@" in host:
        host = host.rsplit("@", 1)[1]

    return host


def _is_listen_address(address: str) -> bool:
    return bool(re.match(r"^(tcp|udp)(4|6)?-listen", address.lower()))


def _is_connect_address(address: str) -> bool:
    return bool(re.match(r"^(tcp|udp)(4|6)?:", address.lower()))


def _address_host_port(addresses: Sequence[str], listens: bool) -> tuple:
    for address in addresses:
        lowered = address.lower()

        if listens and not _is_listen_address(address):
            continue

        if not listens and not _is_connect_address(address):
            continue

        text = lowered.split("exec", 1)[0]
        match = re.search(r"(?::|listen:)([^:,]+):(\d+)", text)

        if match:
            return match.group(1), match.group(2)

        match = re.search(r"listen:(\d+)", text)

        if match:
            return None, match.group(1)

    return None, None


def _parse(
    argv: Sequence[str],
    value_flags: Sequence[str] = (),
    short_value_flags: Set[str] = frozenset(),
) -> ParsedArgs:
    """Parse ``argv`` after expanding attached short-flag values."""
    short_value_flags = set(short_value_flags)
    expanded = _expand_attached_values(argv, short_value_flags)

    return parse(expanded, value_flags=value_flags, short_value_flags=short_value_flags)


def _expand_attached_values(argv: Sequence[str], short_value_flags: Set[str]) -> List[str]:
    """Split tokens such as ``-qO-`` and ``-o/tmp/x`` into flag/value tokens."""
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
