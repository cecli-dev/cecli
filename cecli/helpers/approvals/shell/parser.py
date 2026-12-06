"""Shell parser producing :class:`Program` from lexer tokens.

Contract: ``parse(source) -> Program``. Pipelines carry their connector
(``;``, ``&&``, ``||``, ``|``, ``&``) and ``SimpleCommand.source`` holds the raw
command text when practical. Function definitions populate ``Program.functions``
and their bodies are also analyzed by the engine.
"""

from typing import Dict, List, Optional, Tuple

from cecli.helpers.approvals.shell.ast import (
    Pipeline,
    Program,
    Redirect,
    SimpleCommand,
    Word,
)
from cecli.helpers.approvals.shell.lexer import Token, tokenize

STRUCTURAL_KEYWORDS = {
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "for",
    "select",
    "in",
    "do",
    "done",
    "while",
    "until",
    "case",
    "esac",
    "function",
    "!",
}
HEADER_KEYWORDS = {"for", "select", "case"}
LIST_OPERATORS = {";", "&&", "||", "&"}


def parse(source: str) -> Program:
    """Parse ``source`` into a :class:`Program`."""
    return _build_program(tokenize(source))


def _build_program(tokens: List[Token]) -> Program:
    remaining, functions = _split_functions(tokens)
    program = Program(pipelines=_parse_tokens(remaining), functions=functions)

    for body in list(functions.values()):
        for nested_name, nested_body in body.functions.items():
            functions.setdefault(nested_name, nested_body)

        program.pipelines.extend(body.pipelines)

    return program


def _split_functions(tokens: List[Token]) -> Tuple[List[Token], Dict[str, Program]]:
    remaining: List[Token] = []
    functions: Dict[str, Program] = {}
    index = 0

    while index < len(tokens):
        match = _match_function(tokens, index)

        if match is None:
            remaining.append(tokens[index])
            index += 1
            continue

        name, body_start, body_end, next_index = match
        functions[name] = _build_program(tokens[body_start:body_end])
        index = next_index

    return remaining, functions


def _match_function(tokens: List[Token], index: int) -> Optional[Tuple[str, int, int, int]]:
    token = tokens[index]

    if token.kind != "word":
        return None

    if token.value == "function":
        name_token, cursor = _next_significant(tokens, index + 1)

        if name_token is None or not _valid_name(name_token.value):
            return None

        brace_token, brace_index = _next_significant(tokens, cursor + 1)

        if brace_token is None or brace_token.kind != "word" or brace_token.value != "{":
            return None

        return _function_span(name_token.value, brace_index, tokens)

    if not _valid_name(token.value):
        return None

    if index + 2 >= len(tokens):
        return None

    if tokens[index + 1].kind != "lparen" or tokens[index + 2].kind != "rparen":
        return None

    brace_token, brace_index = _next_significant(tokens, index + 3)

    if brace_token is None or brace_token.kind != "word" or brace_token.value != "{":
        return None

    return _function_span(token.value, brace_index, tokens)


def _function_span(name: str, brace_index: int, tokens: List[Token]) -> Tuple[str, int, int, int]:
    depth = 0
    body_start = brace_index + 1

    for cursor in range(brace_index, len(tokens)):
        token = tokens[cursor]

        if token.kind != "word":
            continue

        if token.value == "{":
            depth += 1
            continue

        if token.value == "}":
            depth -= 1

            if depth == 0:
                return name, body_start, cursor, cursor + 1

    return name, body_start, len(tokens), len(tokens)


def _next_significant(tokens: List[Token], index: int) -> Tuple[Optional[Token], int]:
    while index < len(tokens) and tokens[index].kind in ("newline", "eof"):
        index += 1

    if index >= len(tokens):
        return None, index

    return tokens[index], index


def _valid_name(value: str) -> bool:
    if not value or value in STRUCTURAL_KEYWORDS:
        return False

    return all(char.isalnum() or char in "_-" for char in value)


def _parse_tokens(tokens: List[Token]) -> List[Pipeline]:
    pipelines: List[Pipeline] = []
    words: List[Word] = []
    redirects: List[Redirect] = []
    pipeline: Optional[Pipeline] = None
    connector: Optional[str] = None
    header = False

    def flush() -> None:
        nonlocal pipeline, words, redirects, connector

        if not words and not redirects:
            connector = None
            return

        command = SimpleCommand(
            words=words,
            redirects=redirects,
            connector=connector,
            source=_command_source(words, redirects),
        )

        if pipeline is None:
            pipeline = Pipeline()
            pipelines.append(pipeline)

        pipeline.commands.append(command)
        words = []
        redirects = []
        connector = None

    for token in tokens:
        kind = token.kind

        if kind == "word":
            value = token.word.value if token.word is not None else token.value

            if not words and value in STRUCTURAL_KEYWORDS:
                if value in HEADER_KEYWORDS:
                    header = True

                continue

            if header and value == "in":
                header = False
                continue

            if header and value == "do":
                header = False
                continue

            if value in ("{", "}"):
                flush()
                pipeline = None
                connector = None
                header = False
                continue

            if token.word is not None:
                words.append(token.word)

            continue

        if kind == "redir":
            if token.redirect is not None:
                redirects.append(token.redirect)

            continue

        if kind == "op":
            if token.value == "|":
                flush()
                connector = "|"
                continue

            if token.value not in LIST_OPERATORS:
                continue

            flush()
            pipeline = None
            connector = token.value
            header = False
            continue

        if kind == "newline":
            if connector == "|":
                continue

            flush()
            pipeline = None
            connector = None
            header = False
            continue

        if kind in ("lparen", "rparen"):
            flush()
            pipeline = None
            connector = None
            header = False
            continue

    flush()

    return pipelines


def _command_source(words: List[Word], redirects: List[Redirect]) -> str:
    parts = [word.raw for word in words if word.raw]

    for redirect in redirects:
        text = redirect.op

        if redirect.target is not None and redirect.target.raw:
            text = f"{text} {redirect.target.raw}"

        parts.append(text)

    return " ".join(parts)
