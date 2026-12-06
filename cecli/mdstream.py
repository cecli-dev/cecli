#!/usr/bin/env python

import io
import time

from pygments.token import (
    Comment,
    Error,
    Generic,
    Keyword,
    Literal,
    Name,
    Number,
    Operator,
    Punctuation,
    String,
)
from pygments.token import Text as TokenText
from rich.console import Console
from rich.live import Live
from rich.markdown import CodeBlock, Heading, Markdown
from rich.style import Style
from rich.syntax import Syntax, SyntaxTheme
from rich.text import Text

from cecli.decoding import safe_open
from cecli.dump import dump  # noqa: F401

_text_prefix = """
# Header

Lorem Ipsum is simply dummy text of the printing and typesetting industry.
Lorem Ipsum has been the industry's standard dummy text ever since the 1500s,
when an unknown printer took a galley of type and scrambled it to make a type
specimen book. It has survived not only five centuries, but also the leap into
electronic typesetting, remaining essentially unchanged. It was popularised in
the 1960s with the release of Letraset sheets containing Lorem Ipsum passages,
and more recently with desktop publishing software like Aldus PageMaker
including versions of Lorem Ipsum.



## Sub header

- List 1
- List 2
- List me
- List you



```python
"""

_text_suffix = """
```

## Sub header too

The end.

"""  # noqa: E501


class NoInsetCodeBlock(CodeBlock):
    """A code block with syntax highlighting and no padding."""

    def __rich_console__(self, console, options):
        code = str(self.text).rstrip()

        if self.lexer_name in ("markdown", "md"):
            yield NoInsetMarkdown(code, code_theme=self.theme or "default")
            return

        theme = TerminalSyntaxTheme() if self.theme in (None, "", "default") else self.theme
        syntax = Syntax(
            code,
            self.lexer_name,
            theme=theme,
            word_wrap=True,
            padding=(0, 0),
            background_color="default",
        )
        yield syntax


class LeftHeading(Heading):
    """A heading class that underlines headers without adding a border."""

    def __rich_console__(self, console, options):
        text = Text(str(self.text), style="bold underline")

        if self.tag == "h1":
            # Full-width underline for top-level headings
            text.justify = "left"

        yield text


class NoInsetMarkdown(Markdown):
    """Markdown with background-free code blocks and compact headings."""

    elements = {
        **Markdown.elements,
        "fence": NoInsetCodeBlock,
        "code_block": NoInsetCodeBlock,
        "heading_open": LeftHeading,
    }


class TerminalSyntaxTheme(SyntaxTheme):
    """Syntax theme that uses the terminal's ANSI palette and paints no background."""

    _styles = {
        TokenText: Style(),
        Comment: Style(color="bright_black", italic=True),
        Error: Style(color="red"),
        Keyword: Style(color="bright_blue", bold=True),
        Keyword.Type: Style(color="bright_cyan"),
        Operator: Style(color="bright_cyan"),
        Punctuation: Style(color="bright_black"),
        Name: Style(),
        Name.Attribute: Style(color="bright_yellow"),
        Name.Builtin: Style(color="bright_blue"),
        Name.Class: Style(color="bright_yellow", bold=True),
        Name.Decorator: Style(color="bright_magenta"),
        Name.Function: Style(color="bright_green"),
        Name.Tag: Style(color="bright_blue"),
        Literal: Style(),
        Number: Style(color="bright_cyan"),
        String: Style(color="green"),
        String.Doc: Style(color="green", italic=True),
        Generic.Heading: Style(bold=True, underline=True),
        Generic.Subheading: Style(bold=True),
        Generic.Strong: Style(bold=True),
        Generic.Emph: Style(italic=True),
        Generic.Deleted: Style(color="red"),
        Generic.Inserted: Style(color="green"),
    }

    def get_style_for_token(self, token_type):
        """Walk up the token tree until a styled token type is found."""

        while token_type not in self._styles and token_type.parent is not None:
            token_type = token_type.parent

        return self._styles.get(token_type, Style())

    def get_background_style(self):
        return Style()


class MarkdownStream:
    """Streaming markdown renderer that progressively displays content with a live updating window.

    Uses rich.console and rich.live to render markdown content with smooth scrolling
    and partial updates. Maintains a sliding window of visible content while streaming
    in new markdown text.
    """

    live = None  # Rich Live display instance
    when = 0  # Timestamp of last update
    min_delay = 1.0 / 20  # Minimum time between updates (20fps)
    live_window = 6  # Number of lines to keep visible at bottom during streaming

    def __init__(self, mdargs=None):
        """Initialize the markdown stream.

        Args:
            mdargs (dict, optional): Additional arguments to pass to rich Markdown renderer
        """
        self.printed = []  # Stores lines that have already been printed

        if mdargs:
            self.mdargs = mdargs
        else:
            self.mdargs = dict()

        # Defer Live creation until the first update.
        self.live = None
        self._live_started = False

    def _render_markdown_to_lines(self, text):
        """Render markdown text to a list of lines.

        Args:
            text (str): Markdown text to render

        Returns:
            list: List of rendered lines with line endings preserved
        """
        # Render the markdown to a string buffer
        string_io = io.StringIO()
        console = Console(file=string_io, force_terminal=True)
        markdown = NoInsetMarkdown(text, **self.mdargs)
        console.print(markdown)
        output = string_io.getvalue()

        # Split rendered output into lines
        return output.splitlines(keepends=True)

    def __del__(self):
        """Destructor to ensure Live display is properly cleaned up."""
        if self.live:
            try:
                self.live.stop()
            except Exception:
                pass  # Ignore any errors during cleanup

    def update(self, text, final=False):
        """Update the displayed markdown content.

        Args:
            text (str): The markdown text received so far
            final (bool): If True, this is the final update and we should clean up

        Splits the output into "stable" older lines and the "last few" lines
        which aren't considered stable. They may shift around as new chunks
        are appended to the markdown text.

        The stable lines emit to the console above the Live window.
        The unstable lines emit into the Live window so they can be repainted.

        Markdown going to the console works better in terminal scrollback buffers.
        The live window doesn't play nice with terminal scrollback.
        """
        # On the first call, stop the spinner and start the Live renderer
        if not getattr(self, "_live_started", False):
            self.live = Live(Text(""), refresh_per_second=1.0 / self.min_delay)
            self.live.start()
            self._live_started = True

        now = time.time()
        # Throttle updates to maintain smooth rendering
        if not final and now - self.when < self.min_delay:
            return
        self.when = now

        # Measure render time and adjust min_delay to maintain smooth rendering
        start = time.time()
        lines = self._render_markdown_to_lines(text)
        render_time = time.time() - start

        # Set min_delay to render time plus a small buffer
        self.min_delay = min(max(render_time * 10, 1.0 / 20), 2)

        total_lines = len(lines)
        num_lines = total_lines

        # Only treat complete blocks (terminated by a blank line) as stable: the
        # last block may still be receiving tokens, so any line in it can change
        # after it has been printed.
        if not final:
            stable_limit = total_lines - self.live_window

            for index in range(min(stable_limit, total_lines) - 1, -1, -1):
                if not lines[index].strip():
                    num_lines = index + 1
                    break
            else:
                num_lines = 0

        num_printed = len(self.printed)
        show = num_lines - num_printed

        if show > 0:
            show_lines = "".join(lines[num_printed:num_lines])
            self.live.console.print(Text.from_ansi(show_lines))
            self.printed = lines[:num_lines]

        # Handle final update cleanup
        if final:
            self.live.update(Text(""))
            self.live.stop()
            self.live = None
            return

        # Update the live window with remaining lines
        rest = "".join(lines[num_lines:])
        self.live.update(Text.from_ansi(rest))

    def find_minimal_suffix(self, text, match_lines=50):
        """
        Splits text into chunks on blank lines "\n\n".
        """


if __name__ == "__main__":
    with safe_open("cecli/io.py", "r") as f:
        code = f.read()
    _text = _text_prefix + code + _text_suffix
    _text = _text * 10

    pm = MarkdownStream()
    print("Using NoInsetMarkdown for code blocks with padding=0")
    for i in range(6, len(_text), 5):
        pm.update(_text[:i])
        time.sleep(0.01)

    pm.update(_text, final=True)
