"""Rich rendering for TUI markdown blocks."""

import io
from functools import lru_cache

from rich.console import Console
from rich.markdown import Heading
from rich.style import Style
from rich.text import Text
from rich.theme import Theme

from cecli.mdstream import NoInsetCodeBlock, NoInsetMarkdown


def render_markdown_lines(
    text: str, width: int, code_theme: str | None = None, style: str | None = None
) -> list:
    """Render markdown to ANSI and split it back into per-line ``Text`` objects."""
    mdargs = {}

    if code_theme:
        mdargs["code_theme"] = code_theme

    if style:
        mdargs["style"] = style

    console = _tui_console(max(width, 20))

    with console.capture() as capture:
        console.print(TuiMarkdown(text, **mdargs), end="")

    rendered = Text.from_ansi(capture.get())
    lines = list(rendered.split("\n", allow_blank=True))

    while lines and not lines[0].plain.strip():
        lines.pop(0)

    while lines and not lines[-1].plain.strip():
        lines.pop()

    return lines


class TuiHeading(Heading):
    """Heading that keeps its ``#`` markers and avoids underlines."""

    def on_enter(self, context):
        self.text = Text()
        context.enter_style(Style(bold=True))

    def __rich_console__(self, console, options):
        text = Text("#" * int(self.tag[1:]) + " ")
        text.append_text(self.text.copy())
        text.stylize("bold")

        yield text


class TuiCodeBlock(NoInsetCodeBlock):
    """Code block that renders markdown fences with TUI headings."""

    def __init__(self, lexer_name, theme, style="none"):
        super().__init__(lexer_name, theme)
        self._parent_style = style

    @classmethod
    def create(cls, markdown, token):
        node_info = token.info or ""
        lexer_name = node_info.partition(" ")[0]

        return cls(lexer_name or "text", markdown.code_theme, markdown.style)

    def __rich_console__(self, console, options):
        if self.lexer_name not in ("markdown", "md"):
            yield from super().__rich_console__(console, options)
            return

        yield TuiMarkdown(
            str(self.text).rstrip(),
            code_theme=self.theme or "default",
            style=self._parent_style,
        )


class TuiMarkdown(NoInsetMarkdown):
    """NoInsetMarkdown variant with TUI heading markers."""

    elements = {
        **NoInsetMarkdown.elements,
        "fence": TuiCodeBlock,
        "code_block": TuiCodeBlock,
        "heading_open": TuiHeading,
    }


_TUI_MARKDOWN_THEME = Theme({"markdown.block_quote": Style(dim=True)})


@lru_cache(maxsize=16)
def _tui_console(width: int) -> Console:
    """Return a reusable console for rendering markdown at ``width``."""
    return Console(
        file=io.StringIO(),
        theme=_TUI_MARKDOWN_THEME,
        width=width,
        force_terminal=True,
        color_system="truecolor",
        legacy_windows=False,
        soft_wrap=False,
    )
