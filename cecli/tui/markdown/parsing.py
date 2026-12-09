"""Stateless markdown line classification and table/fence parsing helpers."""

import re

from cecli.reasoning_tags import REASONING_END, REASONING_START


def fence_start(line: str):
    """Return ``(marker, info)`` when a line opens a fenced code block."""
    match = _FENCE_RE.match(line)

    if not match:
        return None

    return match.group(1), match.group(2)


def is_fence_close(line: str, marker: str) -> bool:
    """Return whether a line closes a fence opened with ``marker``."""
    if not marker:
        return False

    stripped = line.strip()

    if not stripped or stripped[0] != marker[0]:
        return False

    return len(stripped) >= len(marker) and set(stripped) == {marker[0]}


def fence_lexer(info: str) -> str:
    """Return the lower-cased lexer name from a fence info string."""
    return info.strip().partition(" ")[0].lower()


def is_quote(line: str) -> bool:
    return bool(_QUOTE_RE.match(line))


def quote_content(line: str) -> str:
    """Return a blockquote line without its leading marker."""
    stripped = line.lstrip(" \t")

    if not stripped.startswith(">"):
        return stripped

    return stripped[1:]


def is_quote_break(line: str) -> bool:
    """Return whether a quote line separates two quoted paragraphs."""
    return not quote_content(line).strip()


def is_safe_quote_boundary(line: str) -> bool:
    """Return whether a quote line can end an incrementally flushed chunk."""
    content = quote_content(line).strip()

    if not content:
        return False

    if fence_start(content) or is_heading(content) or is_thematic_break(content):
        return False

    return not (is_list_item(content) or is_quote(content))


def is_indented_code(line: str) -> bool:
    return bool(_INDENTED_CODE_RE.match(line))


def is_list_item(line: str) -> bool:
    return bool(_LIST_ITEM_RE.match(line))


def indent_width(line: str) -> int:
    """Return the leading whitespace width of a line, treating tabs as four."""
    width = 0

    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4
        else:
            break

    return width


def is_list_continuation(line: str, list_indent: int) -> bool:
    """Return whether a line continues content under a list item."""
    return indent_width(line) >= list_indent + 2


def looks_like_table_row(line: str) -> bool:
    """Return whether a line could be the header of a markdown table."""
    stripped = line.strip()

    if "|" not in stripped:
        return False

    return stripped.startswith("|") or len(table_cells(line)) > 1


def table_cells(line: str) -> list:
    """Split a row into cells, ignoring escaped and code-span pipes."""
    cells = _split_table_row(line.strip())

    if cells and cells[0] == "":
        cells.pop(0)

    if cells and cells[-1] == "":
        cells.pop()

    return cells


def is_table_delimiter(line: str, header: str) -> bool:
    """Return whether ``line`` is a delimiter row matching ``header``."""
    stripped = line.strip()

    if "|" not in stripped:
        return False

    cells = stripped.split("|")

    if cells and cells[0] == "":
        cells.pop(0)

    if cells and cells[-1] == "":
        cells.pop()

    if not cells or not all(_TABLE_CELL_RE.match(cell) for cell in cells):
        return False

    return len(cells) == len(table_cells(header))


def is_reasoning_marker(line: str) -> bool:
    """Return whether a line is a bare cecli thinking-block separator."""
    return line.rstrip() in _REASONING_MARKERS


def literal_reasoning_marker(line: str) -> str:
    """Keep a thinking separator literal so markdown does not render a rule."""
    return line.replace("-", "─")


def is_heading(line: str) -> bool:
    return bool(_HEADING_RE.match(line))


def is_thematic_break(line: str) -> bool:
    return bool(_THEMATIC_RE.match(line))


def is_html_block_start(line: str) -> bool:
    return bool(_HTML_RE.match(line))


def _split_table_row(line: str) -> list:
    """Split a row on pipes that are neither escaped nor inside code spans.

    markdown-it's table rule splits code-span pipes as if they were
    separators; keeping them in the cell leaves the complete source row
    grouped so the renderer decides how to lay it out.
    """
    cells = []
    current = []
    index = 0

    while index < len(line):
        char = line[index]

        if char == "\\" and index + 1 < len(line) and line[index + 1] == "|":
            current.append("|")
            index += 2
            continue

        if char == "`":
            run = _backtick_run_length(line, index)
            close = _find_closing_backticks(line, index + run, run)

            if close is not None:
                current.append(line[index : close + run])
                index = close + run
                continue

            current.append(line[index : index + run])
            index += run
            continue

        if char == "|":
            cells.append("".join(current))
            current = []
            index += 1
            continue

        current.append(char)
        index += 1

    cells.append("".join(current))

    return cells


def _backtick_run_length(line: str, index: int) -> int:
    run = 1

    while index + run < len(line) and line[index + run] == "`":
        run += 1

    return run


def _find_closing_backticks(line: str, start: int, run: int):
    index = start

    while index < len(line):
        if line[index] != "`":
            index += 1
            continue

        length = _backtick_run_length(line, index)

        if length == run:
            return index

        index += length

    return None


_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]|$)")
_THEMATIC_RE = re.compile(r"^[ \t]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+")
_QUOTE_RE = re.compile(r"^[ \t]{0,3}>")
_INDENTED_CODE_RE = re.compile(r"^(?: {4}|\t)")
_HTML_RE = re.compile(r"^[ \t]{0,3}<(?:[A-Za-z][\w-]*(?:[ \t]|/?>)|!--)")
_TABLE_CELL_RE = re.compile(r"^[ \t]*:?-+:?[ \t]*$")
_REASONING_MARKERS = frozenset({REASONING_START.strip(), REASONING_END.strip()})
