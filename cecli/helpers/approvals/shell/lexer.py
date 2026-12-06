"""POSIX-ish shell lexer.

Contract used by the parser and resolver:

* ``tokenize(source) -> list[Token]``
* ``Token.kind`` is one of ``word``, ``op``, ``redir``, ``lparen``, ``rparen``,
  ``newline``, ``eof``.
* Operators are ``; && || | &``.
* A redirection token stores ``Redirect(op, target_word)`` in ``Token.redirect``.
* Words preserve quoting/escape structure and record ``dynamic`` and
  ``substitution`` (raw inner source for ``$(...)``/backticks).
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

from cecli.helpers.approvals.shell.ast import Redirect, Word

MAX_DEPTH = 128
OPERATORS = ("&&", "||", "|", ";", "&")
REDIRECT_OPS = (">>", ">|", "<>", ">", "<")


@dataclass(frozen=True)
class Token:
    kind: str
    value: str = ""
    word: Optional[Word] = None
    redirect: Optional[Redirect] = None


def tokenize(source: str) -> List[Token]:
    """Split ``source`` into tokens without ever raising on malformed input."""
    return _Lexer(source).run()


class _Lexer:
    def __init__(self, source: str):
        self.source = source
        self.length = len(source)
        self.index = 0
        self.tokens: List[Token] = []
        self.pending_heredocs: List[Tuple[str, bool]] = []

    def run(self) -> List[Token]:
        while self.index < self.length:
            char = self.source[self.index]

            if char in " \t\r":
                self.index += 1
                continue

            if char == "\\" and self._peek(1) == "\n":
                self.index += 2
                continue

            if char == "\n":
                self.tokens.append(Token("newline", "\n"))
                self.index += 1
                self._consume_heredocs()
                continue

            if char == "#":
                self._skip_comment()
                continue

            if char == "(":
                self.tokens.append(Token("lparen", char))
                self.index += 1
                continue

            if char == ")":
                self.tokens.append(Token("rparen", char))
                self.index += 1
                continue

            if self._match_redirect():
                continue

            if self._match_operator():
                continue

            word = self._scan_word()
            self.tokens.append(Token("word", word.value, word=word))

        if self.pending_heredocs:
            self._consume_heredocs()

        self.tokens.append(Token("eof"))

        return self.tokens

    def _match_operator(self) -> bool:
        for op in OPERATORS:
            if self.source.startswith(op, self.index):
                self.tokens.append(Token("op", op))
                self.index += len(op)
                return True

        return False

    def _match_redirect(self) -> bool:
        start = self.index
        index = start

        while index < self.length and self.source[index].isdigit():
            index += 1

        fd = self.source[start:index]

        if fd and (index >= self.length or self.source[index] not in "<>&"):
            return False

        if index < self.length and self.source[index] == "&":
            if self.source.startswith("&>>", index):
                return self._emit_redirect("&>>", index + 3)

            if self.source.startswith("&>", index):
                return self._emit_redirect("&>", index + 2)

            return False

        if index >= self.length or self.source[index] not in "<>":
            return False

        if self.source.startswith("<<<", index):
            return self._emit_redirect(fd + "<<<", index + 3)

        if self.source.startswith("<<-", index):
            return self._emit_heredoc(fd + "<<-", index + 3, strip_tabs=True)

        if self.source.startswith("<<", index):
            return self._emit_heredoc(fd + "<<", index + 2, strip_tabs=False)

        if self.source.startswith(">>&", index):
            return self._emit_redirect(fd + ">>&", self._fd_suffix_end(index + 3))

        if self.source.startswith(">&", index):
            return self._emit_redirect(
                fd + ">&" + self._fd_suffix(index + 2), self._fd_suffix_end(index + 2)
            )

        if self.source.startswith("<&", index):
            return self._emit_redirect(
                fd + "<&" + self._fd_suffix(index + 2), self._fd_suffix_end(index + 2)
            )

        for op in REDIRECT_OPS:
            if self.source.startswith(op, index):
                return self._emit_redirect(fd + op, index + len(op))

        return False

    def _emit_redirect(self, op: str, next_index: int) -> bool:
        self.index = next_index
        target = self._scan_redirect_target()
        self.tokens.append(Token("redir", op, redirect=Redirect(op, target)))

        return True

    def _emit_heredoc(self, op: str, next_index: int, strip_tabs: bool) -> bool:
        self.index = next_index
        target = self._scan_redirect_target()
        delimiter = target.value if target is not None else ""
        self.pending_heredocs.append((delimiter, strip_tabs))
        self.tokens.append(Token("redir", op, redirect=Redirect(op, target)))

        return True

    def _scan_redirect_target(self) -> Optional[Word]:
        while self.index < self.length and self.source[self.index] in " \t":
            self.index += 1

        if self.index >= self.length:
            return None

        char = self.source[self.index]

        if char in "\n;|&()<>":
            return None

        if char == "#":
            return None

        return self._scan_word()

    def _fd_suffix(self, index: int) -> str:
        end = self._fd_suffix_end(index)

        return self.source[index:end]

    def _fd_suffix_end(self, index: int) -> int:
        while index < self.length and (self.source[index].isdigit() or self.source[index] == "-"):
            index += 1
        return index

    def _scan_word(self) -> Word:
        start = self.index
        parts: List[str] = []
        quoted = False
        dynamic = False
        glob = False
        substitution: Optional[str] = None

        while self.index < self.length:
            char = self.source[self.index]

            if char in " \t\r\n":
                break

            if char in ";|&()<>":
                break

            if char == "'":
                quoted = True
                self._scan_single(parts)
                continue

            if char == '"':
                quoted = True
                sub, expanded = self._scan_double(parts)

                if expanded:
                    dynamic = True

                if sub is not None:
                    substitution = substitution if substitution is not None else sub

                continue

            if char == "\\":
                quoted = True
                self._scan_escape(parts)
                continue

            if char == "$":
                before = len(parts)
                sub = self._scan_dollar(parts)

                if len(parts) > before:
                    dynamic = True

                if sub is not None:
                    substitution = substitution if substitution is not None else sub

                continue

            if char == "`":
                sub = self._scan_backtick(parts)
                dynamic = True
                substitution = substitution if substitution is not None else sub
                continue

            parts.append(char)

            if char in "*?[":
                glob = True

            self.index += 1

        raw = self.source[start : self.index]
        value = "".join(parts)

        return Word(
            raw=raw,
            value=value,
            quoted=quoted,
            dynamic=dynamic,
            glob=glob,
            substitution=substitution,
        )

    def _scan_single(self, parts: List[str]) -> None:
        self.index += 1

        while self.index < self.length and self.source[self.index] != "'":
            parts.append(self.source[self.index])
            self.index += 1

        if self.index < self.length:
            self.index += 1

    def _scan_double(self, parts: List[str]) -> Tuple[Optional[str], bool]:
        self.index += 1
        substitution: Optional[str] = None
        expanded = False

        while self.index < self.length:
            char = self.source[self.index]

            if char == '"':
                self.index += 1
                break

            if char == "\\":
                self._scan_double_escape(parts)
                continue

            if char == "$":
                before = len(parts)
                sub = self._scan_dollar(parts)

                if len(parts) > before:
                    expanded = True

                if sub is not None:
                    substitution = substitution if substitution is not None else sub

                continue

            if char == "`":
                sub = self._scan_backtick(parts)
                expanded = True
                substitution = substitution if substitution is not None else sub
                continue

            parts.append(char)
            self.index += 1

        return substitution, expanded

    def _scan_double_escape(self, parts: List[str]) -> None:
        next_char = self._peek(1)

        if next_char == "\n":
            self.index += 2
            return

        if next_char in ('"', "\\", "$", "`"):
            parts.append(next_char)
            self.index += 2
            return

        parts.append("\\")
        self.index += 1

    def _scan_escape(self, parts: List[str]) -> None:
        next_char = self._peek(1)

        if next_char == "\n":
            self.index += 2
            return

        if next_char == "":
            parts.append("\\")
            self.index += 1
            return

        parts.append(next_char)
        self.index += 2

    def _scan_dollar(self, parts: List[str]) -> Optional[str]:
        next_char = self._peek(1)

        if next_char == "(":
            return self._scan_substitution(parts)

        if next_char == "{":
            end = self.source.find("}", self.index + 2)

            if end == -1:
                parts.append(self.source[self.index :])
                self.index = self.length
                return None

            parts.append(self.source[self.index : end + 1])
            self.index = end + 1
            return None

        if next_char and (next_char.isalnum() or next_char in "_@*#?$!-"):
            end = self.index + 1

            while end < self.length and (self.source[end].isalnum() or self.source[end] == "_"):
                end += 1

            if end == self.index + 1 and next_char in "_@*#?$!-":
                end = self.index + 2

            parts.append(self.source[self.index : end])
            self.index = end
            return None

        parts.append("$")
        self.index += 1

        return None

    def _scan_substitution(self, parts: List[str]) -> Optional[str]:
        start = self.index
        inner, end = self._balanced_paren(self.index + 1)
        parts.append(self.source[start:end])
        self.index = end

        return inner

    def _balanced_paren(self, index: int) -> Tuple[str, int]:
        position = index + 1
        inner_start = position
        depth = 1

        while position < self.length:
            char = self.source[position]

            if char == "\\":
                position += 2
                continue

            if char == "'":
                position = self._skip_single(position)
                continue

            if char == '"':
                position = self._skip_double(position)
                continue

            if char == "`":
                position = self._skip_backtick(position)
                continue

            if char == "(":
                depth += 1

                if depth > MAX_DEPTH:
                    return self.source[inner_start:], self.length

                position += 1
                continue

            if char == ")":
                depth -= 1

                if depth == 0:
                    return self.source[inner_start:position], position + 1

                position += 1
                continue

            position += 1

        return self.source[inner_start:], self.length

    def _scan_backtick(self, parts: List[str]) -> Optional[str]:
        start = self.index
        inner, end = self._backtick_span(start)
        parts.append(self.source[start:end])
        self.index = end

        return inner

    def _backtick_span(self, index: int) -> Tuple[str, int]:
        inner_start = index + 1
        position = inner_start

        while position < self.length:
            if self.source[position] == "\\":
                position += 2
                continue

            if self.source[position] == "`":
                return self.source[inner_start:position], position + 1

            position += 1

        return self.source[inner_start:], self.length

    def _skip_single(self, index: int) -> int:
        index += 1

        while index < self.length and self.source[index] != "'":
            index += 1

        if index < self.length:
            index += 1

        return index

    def _skip_double(self, index: int) -> int:
        index += 1

        while index < self.length:
            if self.source[index] == "\\":
                index += 2
                continue

            if self.source[index] == '"':
                return index + 1

            index += 1

        return self.length

    def _skip_backtick(self, index: int) -> int:
        return self._backtick_span(index)[1]

    def _skip_comment(self) -> None:
        while self.index < self.length and self.source[self.index] != "\n":
            self.index += 1

    def _consume_heredocs(self) -> None:
        while self.pending_heredocs:
            delimiter, strip_tabs = self.pending_heredocs.pop(0)
            self._skip_heredoc_body(delimiter, strip_tabs)

    def _skip_heredoc_body(self, delimiter: str, strip_tabs: bool) -> None:
        if not delimiter:
            return

        while self.index < self.length:
            line_end = self.source.find("\n", self.index)

            if line_end == -1:
                line_end = self.length

            line = self.source[self.index : line_end]
            self.index = line_end + 1 if line_end < self.length else self.length

            if strip_tabs:
                line = line.lstrip("\t")

            if line.rstrip("\r") == delimiter:
                return

    def _peek(self, offset: int) -> str:
        position = self.index + offset

        if position < self.length:
            return self.source[position]

        return ""
