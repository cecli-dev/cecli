"""Render the markdown fixture corpus through the TUI markdown pipeline."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.app import App, ComposeResult

from cecli.tui.widgets.output import OutputContainer

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "markdown"

ANCHORS = {
    "01_headings.md": ["# H1 Title", "###### H6 Title", "Setext H1", "Inline bold"],
    "02_tables.md": [
        "Simple table:",
        "timeout",
        "Aligned table:",
        "Prose with a pipe:",
        "cat x | grep y",
    ],
    "03_code_fences.md": [
        "Before.",
        "def greet(name):",
        "pip install example-package",
        '"a": 1',
        "still open",
    ],
    "04_lists.md": ["Unordered:", "nested ordered", "[ ] pending", "Loose list:"],
    "05_blockquotes.md": ["Simple quote", "## Quote heading", "quoted list", "inner"],
    "06_inline_links.md": ["Links: docs", "alt text", "not italic", "bold italic"],
    "07_rules_and_thinking.md": [
        "Before rule.",
        "After rule.",
        "Thinking content.",
        "Answer.",
    ],
    "08_mixed_document.md": [
        "# Mixed Document",
        "## Features",
        "## Configuration",
        "Detailed logging",
        "## Example",
        "Note: Preview",
        "Done.",
    ],
    "09_markdown_in_fence.md": [
        "# Project Title",
        "## Features",
        "pip install example-package",
        "## Quick Start",
    ],
    "10_edge_cases.md": [
        "indented code line",
        "html block",
        "Long line: Lorem ipsum",
        "Footnote text.",
    ],
}


class FixtureApp(App):
    """Headless app that hosts a single output container."""

    CSS = "OutputContainer { width: 100%; height: 100%; }"

    def __init__(self, render_markdown=True):
        super().__init__()
        self.render_markdown = render_markdown
        self.args = SimpleNamespace(code_theme="monokai", assistant_output_color=None)

    def compose(self) -> ComposeResult:
        """Yield the output container."""
        yield OutputContainer(id="output")


def container_lines(container):
    """Return the plain text of every rendered line in ``container``."""
    lines = []

    for block in container._store.blocks:
        for index in range(block.line_count):
            lines.append(block.line_text(index).rstrip())

    return lines


async def render_chunks(chunks, width=100, render_markdown=True):
    """Stream chunks through ``OutputContainer`` and return rendered lines."""
    app = FixtureApp(render_markdown=render_markdown)

    async with app.run_test(size=(width, 200)) as pilot:
        container = app.query_one("#output", OutputContainer)
        await pilot.pause()
        container.clear_output()
        await container.start_response()

        for chunk in chunks:
            await container.stream_chunk(chunk)

        await container.end_response()
        await pilot.pause()

        return container_lines(container)


async def render_fixture(text, width=100, render_markdown=True):
    """Render a markdown document through ``OutputContainer``."""
    return await render_chunks([text], width=width, render_markdown=render_markdown)


def test_fixture_corpus_is_complete():
    fixture_names = {path.name for path in FIXTURE_DIR.glob("*.md")}

    assert fixture_names == set(ANCHORS)


@pytest.mark.parametrize("path", sorted(FIXTURE_DIR.glob("*.md")), ids=lambda p: p.name)
async def test_markdown_fixture_renders_expected_content(path):
    lines = await render_fixture(path.read_text())
    rendered = "\n".join(lines)

    assert rendered.strip()
    assert lines[0].startswith("\u2022 ")

    for anchor in ANCHORS[path.name]:
        assert anchor in rendered


async def test_width_controls_the_full_render_width():
    text = "word " * 40

    narrow = await render_fixture(text, width=80)
    wide = await render_fixture(text, width=100)

    narrow_width = max(len(line) for line in narrow)
    wide_width = max(len(line) for line in wide)

    assert narrow_width <= 78
    assert wide_width <= 98
    assert wide_width > narrow_width


async def test_first_line_and_continuation_prefixes():
    lines = await render_fixture("First paragraph\n\nSecond paragraph\n")

    assert lines == ["\u2022 First paragraph", "", "  Second paragraph"]


async def test_wrapped_continuation_lines_keep_the_indent_prefix():
    text = " ".join(f"word{index}" for index in range(40))
    lines = await render_fixture(text)

    assert lines[0].startswith("\u2022 ")
    assert all(line.startswith("  ") for line in lines[1:] if line)


async def test_leading_blank_lines_do_not_consume_the_first_line_prefix():
    lines = await render_fixture("\n\nFirst line\n")

    assert lines == ["\u2022 First line"]


@pytest.mark.parametrize(
    "text,anchor",
    [
        ("# Heading\n", "# Heading"),
        ("| a | b |\n|---|---|\n| 1 | 2 |\n", "a"),
        ("```python\nx = 1\n```\n", "x = 1"),
        ("> quoted line\n", "quoted line"),
        ("- list item\n", "list item"),
    ],
    ids=["heading", "table", "fence", "quote", "list"],
)
async def test_block_constructs_get_the_first_line_prefix(text, anchor):
    lines = await render_fixture(text)
    rendered = "\n".join(lines)

    assert lines[0].startswith("\u2022 ")
    assert all(line.startswith("  ") for line in lines[1:] if line)
    assert anchor in rendered


async def test_repeated_blank_lines_are_collapsed():
    lines = await render_fixture("First\n\n\n\nSecond\n")

    assert lines == ["\u2022 First", "", "  Second"]


async def test_blank_lines_inside_a_fence_are_preserved():
    lines = await render_fixture("```python\nx = 1\n\ny = 2\n```\n")
    rendered = "\n".join(lines)

    assert "x = 1" in rendered
    assert "y = 2" in rendered
    assert "" in lines


async def test_clear_output_resets_state_and_response_prefix():
    app = FixtureApp()

    async with app.run_test(size=(100, 200)) as pilot:
        container = app.query_one("#output", OutputContainer)
        await pilot.pause()
        await container.start_response()
        await container.stream_chunk("First response\n")
        await container.end_response()
        await pilot.pause()

        assert container_lines(container) == ["\u2022 First response"]

        container.clear_output()

        assert container.line_count == 0
        assert container._first_line_of_response is True

        await container.start_response()
        await container.stream_chunk("Second response\n")
        await container.end_response()
        await pilot.pause()

        assert container_lines(container) == ["\u2022 Second response"]


async def test_consecutive_responses_start_a_new_prefixed_block():
    app = FixtureApp()

    async with app.run_test(size=(100, 200)) as pilot:
        container = app.query_one("#output", OutputContainer)
        await pilot.pause()

        await container.start_response()
        assert container._first_line_of_response is True
        await container.stream_chunk("First response\n")
        await container.end_response()

        await container.start_response()
        assert container._first_line_of_response is True
        await container.stream_chunk("Second response\n")
        await container.end_response()
        await pilot.pause()

        assert container_lines(container) == [
            "\u2022 First response",
            "",
            "\u2022 Second response",
        ]


@pytest.mark.parametrize(
    "text",
    [
        "| a | b |\n|---|---|\n| 1 | 2 |\n",
        "```python\nx = 1\ny = 2\n```\n",
    ],
    ids=["table", "fence"],
)
async def test_multi_chunk_streaming_matches_single_chunk(text):
    single = await render_fixture(text)
    split_at = len(text) // 2
    chunks = [text[:split_at], text[split_at:]]
    split = await render_chunks(chunks)

    assert split == single


async def test_render_markdown_disabled_keeps_plain_text_path():
    lines = await render_fixture("# Title\nBody\n", render_markdown=False)

    assert lines == ["\u2022 # Title", "  Body"]
