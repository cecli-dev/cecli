"""PowerShell tokenization, statement/pipeline splitting, and argument parsing."""

import base64
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

PS_SWITCH_PARAMS = {
    "-recurse",
    "-r",
    "-force",
    "-f",
    "-confirm",
    "-whatif",
    "-passthru",
    "-usebasicparsing",
    "-noclobber",
    "-append",
    "-nonewline",
    "-wait",
    "-nonewwindow",
    "-bypass",
}

PS_VALUE_PARAMS = {
    "-literalpath",
    "-lp",
    "-path",
    "-p",
    "-destination",
    "-d",
    "-uri",
    "-outfile",
    "-o",
    "-infile",
    "-body",
    "-method",
    "-headers",
    "-contenttype",
    "-value",
    "-include",
    "-exclude",
    "-filter",
    "-computername",
    "-name",
    "-displayname",
    "-filepath",
    "-argumentlist",
    "-workingdirectory",
    "-command",
    "-executionpolicy",
    "-scope",
    "-taskname",
    "-taskpath",
    "-action",
    "-trigger",
    "-principal",
    "-settings",
    "-itemtype",
    "-type",
    "-propertytype",
    "-encoding",
    "-credential",
    "-erroraction",
}


@dataclass
class PsArgs:
    """Parsed PowerShell cmdlet arguments split into operands, switches, and values."""

    operands: List[str] = field(default_factory=list)
    switches: Dict[str, bool] = field(default_factory=dict)
    values: Dict[str, List[str]] = field(default_factory=dict)

    def has(self, *names: str) -> bool:
        return any(self.switches.get(name, False) for name in names)

    def value(self, *names: str) -> Optional[str]:
        for name in names:
            found = self.values.get(name)

            if found:
                return found[-1]

        return None

    def all_values(self, *names: str) -> List[str]:
        result: List[str] = []

        for name in names:
            result.extend(self.values.get(name, []))

        return result


def parse_ps_args(argv: Sequence[str]) -> PsArgs:
    """Parse PowerShell ``-Parameter`` arguments and positional operands."""
    parsed = PsArgs()
    index = 0

    while index < len(argv):
        token = argv[index]

        if not token.startswith("-") or token == "-":
            parsed.operands.append(token)
            index += 1
            continue

        if token == "--":
            parsed.operands.extend(argv[index + 1 :])
            break

        flag_part, sep, inline_value = token.partition(":")
        lowered = flag_part.lower()

        if lowered in PS_SWITCH_PARAMS:
            if sep:
                parsed.switches[lowered] = inline_value.lower() not in {"$false", "false", "0"}
            else:
                parsed.switches[lowered] = True

            index += 1
            continue

        if lowered in PS_VALUE_PARAMS:
            if sep:
                parsed.values.setdefault(lowered, []).append(inline_value)
                index += 1
            elif index + 1 < len(argv):
                parsed.values.setdefault(lowered, []).append(argv[index + 1])
                index += 2
            else:
                index += 1

            continue

        if sep:
            parsed.values.setdefault(lowered, []).append(inline_value)
        else:
            parsed.switches[lowered] = True

        index += 1

    return parsed


def split_statements(script: str) -> List[str]:
    """Split PowerShell statements on ``;``, newlines, ``&&``, and ``||``."""
    statements: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    depth = 0
    index = 0
    length = len(script)

    while index < length:
        char = script[index]

        if quote == "'":
            current.append(char)

            if char == "'":
                if index + 1 < length and script[index + 1] == "'":
                    current.append("'")
                    index += 2
                    continue

                quote = None

            index += 1
            continue

        if quote == '"':
            if char == "`" and index + 1 < length:
                current.append(char)
                current.append(script[index + 1])
                index += 2
                continue

            current.append(char)

            if char == '"':
                quote = None

            index += 1
            continue

        if char == "`" and index + 1 < length:
            current.append(char)
            current.append(script[index + 1])
            index += 2
            continue

        if char in {"'", '"'}:
            quote = char
            current.append(char)
            index += 1
            continue

        if char in {"(", "{", "["}:
            depth += 1
            current.append(char)
            index += 1
            continue

        if char in {")", "}", "]"} and depth > 0:
            depth -= 1
            current.append(char)
            index += 1
            continue

        if depth == 0:
            if char in {";", "\n", "\r"}:
                statements.append("".join(current))
                current = []
                index += 1
                continue

            if script[index : index + 2] in {"&&", "||"}:
                statements.append("".join(current))
                current = []
                index += 2
                continue

        current.append(char)
        index += 1

    if current:
        statements.append("".join(current))

    return statements


def split_pipeline(statement: str) -> List[str]:
    """Split a PowerShell statement into pipeline stages on unquoted ``|``."""
    stages: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    depth = 0
    index = 0
    length = len(statement)

    while index < length:
        char = statement[index]

        if quote == "'":
            current.append(char)

            if char == "'":
                if index + 1 < length and statement[index + 1] == "'":
                    current.append("'")
                    index += 2
                    continue

                quote = None

            index += 1
            continue

        if quote == '"':
            if char == "`" and index + 1 < length:
                current.append(char)
                current.append(statement[index + 1])
                index += 2
                continue

            current.append(char)

            if char == '"':
                quote = None

            index += 1
            continue

        if char == "`" and index + 1 < length:
            current.append(char)
            current.append(statement[index + 1])
            index += 2
            continue

        if char in {"'", '"'}:
            quote = char
            current.append(char)
            index += 1
            continue

        if char in {"(", "{", "["}:
            depth += 1
            current.append(char)
            index += 1
            continue

        if char in {")", "}", "]"} and depth > 0:
            depth -= 1
            current.append(char)
            index += 1
            continue

        if depth == 0 and char == "|":
            stages.append("".join(current))
            current = []
            index += 1
            continue

        current.append(char)
        index += 1

    if current:
        stages.append("".join(current))

    return stages


def tokenize_stage(stage: str) -> List[str]:
    """Tokenize a PowerShell pipeline stage respecting quotes and backtick escapes."""
    tokens: List[str] = []
    current: List[str] = []
    has_token = False
    quote: Optional[str] = None
    depth = 0
    index = 0
    length = len(stage)

    while index < length:
        char = stage[index]

        if quote == "'":
            if char == "'":
                if index + 1 < length and stage[index + 1] == "'":
                    current.append("'")
                    index += 2
                    continue

                quote = None
            else:
                current.append(char)

            index += 1
            continue

        if quote == '"':
            if char == "`" and index + 1 < length:
                current.append(stage[index + 1])
                index += 2
                continue

            if char == '"':
                quote = None
            else:
                current.append(char)

            index += 1
            continue

        if char == "`" and index + 1 < length:
            has_token = True
            current.append(stage[index + 1])
            index += 2
            continue

        if char in {"'", '"'}:
            has_token = True
            quote = char
            index += 1
            continue

        if char == "(":
            has_token = True
            depth += 1
            current.append(char)
            index += 1
            continue

        if char == ")" and depth > 0:
            depth -= 1
            current.append(char)
            index += 1
            continue

        if depth == 0 and char.isspace():
            if has_token:
                tokens.append("".join(current))
                current = []
                has_token = False

            index += 1
            continue

        has_token = True
        current.append(char)
        index += 1

    if has_token:
        tokens.append("".join(current))

    return tokens


def decode_utf16le_base64(payload: str) -> Optional[str]:
    """Decode a PowerShell UTF-16LE base64 ``-EncodedCommand`` payload."""
    cleaned = re.sub(r"\s+", "", payload)

    if not cleaned:
        return None

    padding = (-len(cleaned)) % 4
    padded = cleaned + ("=" * padding)

    try:
        raw = base64.b64decode(padded, validate=True)
    except Exception:
        return None

    if len(raw) >= 2 and len(raw) % 2 == 0:
        try:
            text = raw.decode("utf-16le").strip("\x00").strip()

            if text:
                return text
        except UnicodeDecodeError:
            pass

    try:
        text = raw.decode("utf-8").strip()
        return text or None
    except UnicodeDecodeError:
        return None
