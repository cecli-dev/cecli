#!/usr/bin/env python3
"""Render the TUI markdown fixture corpus for visual debugging.

Usage:
    python scripts/render_markdown_fixtures.py
    python scripts/render_markdown_fixtures.py 02_tables.md --styles
"""

import argparse
import asyncio
from pathlib import Path
from types import SimpleNamespace

from textual.app import App, ComposeResult

from cecli.tui.widgets.output import OutputContainer

FIXTURE_DIR = Path(__file__).parent.parent / "tests" / "tui" / "fixtures" / "markdown"


class FixtureApp(App):
    """Headless app that hosts a single output container."""

    CSS = "OutputContainer { width: 100%; height: 100%; }"
    render_markdown = True
    args = SimpleNamespace(code_theme="monokai", assistant_output_color=None)

    def compose(self) -> ComposeResult:
        """Yield the output container."""
        yield OutputContainer(id="output")


def block_lines(container):
    """Return the plain text of every rendered line in ``container``."""
    lines = []

    for block in container._store.blocks:
        for index in range(block.line_count):
            lines.append(block.line_text(index).rstrip())

    return lines


def block_styles(container):
    """Return styled spans from every rendered block in ``container``."""
    styled = []

    for block in container._store.blocks:
        for start, end, style in zip(
            block.span_starts,
            block.span_ends,
            block.span_styles,
        ):
            styled.append((block.text[start:end], style))

    return styled


async def render_fixtures(paths, width: int, show_styles: bool) -> None:
    """Render each fixture and print the result."""
    app = FixtureApp()

    async with app.run_test(size=(width, 200)) as pilot:
        container = app.query_one("#output", OutputContainer)

        for path in paths:
            container.clear_output()
            await container.start_response()
            await container.stream_chunk(path.read_text())
            await container.end_response()
            await pilot.pause()

            print("=" * 20, path.name, "=" * 20)

            for line in block_lines(container):
                print(line)

            if show_styles:
                print("-" * 20, "styles")

                for text, style in block_styles(container):
                    print(repr(text), style)

            print()


def main():
    """Parse arguments and render the selected fixtures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "fixtures",
        nargs="*",
        help="Fixture file names to render (default: all fixtures)",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=100,
        help="Rendering width in cells (default: 100)",
    )
    parser.add_argument(
        "--styles",
        action="store_true",
        help="Print styled spans for each rendered block",
    )
    args = parser.parse_args()

    if args.fixtures:
        paths = [FIXTURE_DIR / name for name in args.fixtures]
    else:
        paths = sorted(FIXTURE_DIR.glob("*.md"))

    asyncio.run(render_fixtures(paths, args.width, args.styles))


if __name__ == "__main__":
    main()
