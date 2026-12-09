"""Tests for the TUI markdown block buffer and ANSI line renderer."""

from cecli.tui.markdown import (
    MarkdownStreamBuffer,
    SegmentKind,
    render_markdown_lines,
)
from cecli.tui.markdown.parsing import table_cells
from cecli.tui.markdown.stream import _FENCE_FLUSH_LINES, _QUOTE_FLUSH_LINES


def collect(chunks):
    buffer = MarkdownStreamBuffer()
    segments = []

    for chunk in chunks:
        segments.extend(buffer.feed(chunk))

    segments.extend(buffer.flush())

    return segments


def test_table_is_emitted_as_one_block_across_chunk_boundaries():
    segments = collect(["| a | b |\n", "|---|", "---|\n| 1 | 2 |\n"])

    assert len(segments) == 1
    assert segments[0].kind is SegmentKind.MARKDOWN
    assert segments[0].text == "| a | b |\n|---|---|\n| 1 | 2 |"


def test_text_after_table_is_reprocessed_as_plain_text():
    segments = collect(["| a | b |\n|---|---|\n| 1 | 2 |\nafter\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "| a | b |\n|---|---|\n| 1 | 2 |"),
        (SegmentKind.TEXT, "after"),
    ]


def test_pipe_line_without_delimiter_is_not_a_table():
    segments = collect(["a | b\nnot a delimiter\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.TEXT, "a | b"),
        (SegmentKind.TEXT, "not a delimiter"),
    ]


def test_pipe_prose_after_table_ends_the_table_block():
    segments = collect(["| a | b |\n|---|---|\n| 1 | 2 |\ncat x | grep y\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "| a | b |\n|---|---|\n| 1 | 2 |"),
        (SegmentKind.TEXT, "cat x | grep y"),
    ]


def test_table_without_outer_pipes_is_supported():
    segments = collect(["a | b\n---|---\n1 | 2\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "a | b\n---|---\n1 | 2"),
    ]


def test_reasoning_separators_are_literal_raw_segments():
    segments = collect(["--------------\nThe user asks.\n----------\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.RAW, "──────────────"),
        (SegmentKind.TEXT, "The user asks."),
        (SegmentKind.RAW, "──────────"),
    ]


def test_fenced_code_block_keeps_blank_lines_and_ignores_trailing_text():
    segments = collect(["before\n\n```python\nx = 1\n\ny = 2\n```\nafter\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.TEXT, "before"),
        (SegmentKind.BLANK, ""),
        (SegmentKind.MARKDOWN, "```python\nx = 1\n\ny = 2\n```"),
        (SegmentKind.TEXT, "after"),
    ]


def test_unclosed_fence_is_flushed_at_response_end():
    segments = collect(["```python\nx = 1\n"])

    assert len(segments) == 1
    assert segments[0].kind is SegmentKind.MARKDOWN
    assert segments[0].text == "```python\nx = 1"


def test_list_items_stream_before_the_block_ends():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("- one\n") == []

    segments = buffer.feed("- two\n")

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "- one"),
    ]

    assert buffer.feed("  continuation\n") == []
    assert [(segment.kind, segment.text) for segment in buffer.flush()] == [
        (SegmentKind.MARKDOWN, "- two\n  continuation"),
    ]


def test_heading_is_emitted_as_markdown():
    segments = collect(["# Title\ntext\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "# Title"),
        (SegmentKind.TEXT, "text"),
    ]


def test_thematic_rule_stays_literal_raw_text():
    segments = collect(["before\n---\nafter\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.TEXT, "before"),
        (SegmentKind.RAW, "---"),
        (SegmentKind.TEXT, "after"),
    ]


def test_trailing_partial_line_is_flushed():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("partial") == []

    segments = buffer.flush()

    assert [(segment.kind, segment.text) for segment in segments] == [(SegmentKind.TEXT, "partial")]


def test_renderer_preserves_table_rows_and_code_indentation():
    table_lines = render_markdown_lines("| a | b |\n|---|---|\n| 1 | 2 |", 60)
    table_text = "\n".join(line.plain.strip() for line in table_lines)

    assert "a" in table_text and "b" in table_text
    assert table_text.count("\n") >= 2

    code_lines = render_markdown_lines("```python\ndef f():\n    return 1\n```", 60)
    code_text = "\n".join(line.plain for line in code_lines)

    assert "    return 1" in code_text


def test_nested_markdown_fence_renders_markdown_headings():
    lines = render_markdown_lines("```markdown\n# Title\n\n## Sub\n```", 60)
    text = "\n".join(line.plain for line in lines)

    assert "# Title" in text
    assert "## Sub" in text


def test_renderer_keeps_links_instead_of_escaping_them():
    lines = render_markdown_lines("[docs](https://example.com)", 60)

    assert any(span.style.link == "https://example.com" for line in lines for span in line.spans)


def test_table_cells_ignore_escaped_pipes():
    assert [cell.strip() for cell in table_cells("| a \\| b | c |")] == ["a | b", "c"]


def test_table_cells_ignore_pipes_in_single_backtick_code_spans():
    assert [cell.strip() for cell in table_cells("| `a | b` | c |")] == [
        "`a | b`",
        "c",
    ]


def test_table_cells_ignore_pipes_in_multi_backtick_code_spans():
    row = "| ``a | b`` | `c | d` | e |"

    assert [cell.strip() for cell in table_cells(row)] == [
        "``a | b``",
        "`c | d`",
        "e",
    ]


def test_table_cells_keep_trailing_escaped_pipe():
    assert [cell.strip() for cell in table_cells("| a | b \\|")] == ["a", "b |"]


def test_table_with_escaped_pipes_is_emitted_as_one_block():
    segments = collect(["| a \\| b | c |\n|---|---|\n| 1 | 2 |\n"])

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "| a \\| b | c |\n|---|---|\n| 1 | 2 |"),
    ]


def test_table_with_code_span_pipes_is_emitted_as_one_block():
    rows = ["| `a | b` | c |\n", "|---|---|\n", "| ``1 | 2`` | 3 |\n"]

    assert [(segment.kind, segment.text) for segment in collect(rows)] == [
        (
            SegmentKind.MARKDOWN,
            "| `a | b` | c |\n|---|---|\n| ``1 | 2`` | 3 |",
        ),
    ]


def test_nested_list_items_stay_with_their_parent_item():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("- one\n") == []
    assert buffer.feed("  - sub\n") == []

    segments = buffer.feed("- two\n")

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "- one\n  - sub"),
    ]


def test_blank_line_between_streamed_items_is_preserved():
    buffer = MarkdownStreamBuffer()

    buffer.feed("- one\n")
    assert buffer.feed("\n") == []

    segments = buffer.feed("- two\n")

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.MARKDOWN, "- one"),
        (SegmentKind.BLANK, ""),
    ]


def test_streamed_ordered_list_keeps_numbering():
    buffer = MarkdownStreamBuffer()
    segments = []
    segments.extend(buffer.feed("2. second\n"))
    segments.extend(buffer.feed("3. third\n"))
    segments.extend(buffer.flush())

    assert [segment.text for segment in segments] == ["2. second", "3. third"]

    rendered = "\n".join(
        line.plain.strip()
        for segment in segments
        for line in render_markdown_lines(segment.text, 60)
    )

    assert "2 second" in rendered
    assert "3 third" in rendered


def test_quote_streams_at_quoted_paragraph_breaks():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("> first\n> line\n") == []

    segments = buffer.feed(">\n")

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.QUOTE, "> first\n> line\n>"),
    ]

    assert buffer.feed("> second\n") == []
    assert [(segment.kind, segment.text) for segment in buffer.flush()] == [
        (SegmentKind.QUOTE, "> second"),
    ]


def test_streamed_quote_keeps_nested_content_intact():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("> text\n> - a\n> - b\n") == []

    segments = buffer.feed(">\n")

    assert [(segment.kind, segment.text) for segment in segments] == [
        (SegmentKind.QUOTE, "> text\n> - a\n> - b\n>"),
    ]


def test_long_quote_streams_before_the_block_ends():
    buffer = MarkdownStreamBuffer()
    payload = "".join(f"> line {index}\n" for index in range(_QUOTE_FLUSH_LINES))

    segments = buffer.feed(payload)

    assert segments
    assert segments[0].kind is SegmentKind.QUOTE


def test_non_markdown_fence_streams_before_the_block_ends():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("```python\n") == []

    payload = "".join(f"value_{index} = {index}\n" for index in range(_FENCE_FLUSH_LINES))
    segments = buffer.feed(payload)

    assert len(segments) == 1
    assert segments[0].kind is SegmentKind.MARKDOWN
    assert segments[0].text.startswith("```python\n")
    assert segments[0].text.endswith("\n```")


def test_markdown_fence_is_buffered_until_it_closes():
    buffer = MarkdownStreamBuffer()

    assert buffer.feed("```markdown\n") == []

    payload = "".join(f"# Heading {index}\n" for index in range(_FENCE_FLUSH_LINES + 2))

    assert buffer.feed(payload) == []


def test_streamed_fence_matches_single_block_rendering():
    code_lines = [
        "value = 1",
        "",
        "other = 2",
        "",
        "third = 3",
        "",
        "fourth = 4",
        "",
        "fifth = 5",
        "",
        "sixth = 6",
    ]
    markdown = "```python\n" + "\n".join(code_lines) + "\n```"
    buffer = MarkdownStreamBuffer()
    segments = buffer.feed(markdown + "\n") + buffer.flush()
    streamed = []

    for segment in segments:
        if segment.kind is SegmentKind.BLANK:
            streamed.append("")
        else:
            streamed.extend(line.plain.rstrip() for line in render_markdown_lines(segment.text, 50))

    expected = [line.plain.rstrip() for line in render_markdown_lines(markdown, 50)]

    assert streamed == expected


def test_heading_keeps_markers_and_inline_styles():
    lines = render_markdown_lines("# Heading with **bold** and `code`", 60)
    text = "\n".join(line.plain for line in lines)
    spans = [span for line in lines for span in line.spans]

    assert text.startswith("# Heading with bold and code")
    assert any(span.style.bold for span in spans)
    assert any(span.style.bgcolor is not None for span in spans)
    assert not any(span.style.underline for span in spans)


def test_nested_markdown_fence_inherits_parent_style():
    lines = render_markdown_lines("```markdown\n# Title\n```", 60, style="red")
    colored = [span for line in lines for span in line.spans if span.style.color is not None]

    assert colored
    assert all(getattr(span.style.color, "number", None) == 1 for span in colored)


def test_indented_reasoning_marker_is_not_a_reasoning_marker():
    line = " " + "-" * 14

    assert [(segment.kind, segment.text) for segment in collect([line + "\n"])] == [
        (SegmentKind.RAW, line),
    ]


def test_thematic_break_with_other_lengths_is_not_a_reasoning_marker():
    line = "-" * 7

    assert [(segment.kind, segment.text) for segment in collect([line + "\n"])] == [
        (SegmentKind.RAW, line),
    ]
