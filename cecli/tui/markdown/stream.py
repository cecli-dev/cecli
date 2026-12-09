"""Incremental markdown block buffering for the TUI write path."""

from dataclasses import dataclass
from enum import Enum, auto

from cecli.tui.markdown.parsing import (
    fence_lexer,
    fence_start,
    indent_width,
    is_fence_close,
    is_heading,
    is_html_block_start,
    is_indented_code,
    is_list_continuation,
    is_list_item,
    is_quote,
    is_quote_break,
    is_reasoning_marker,
    is_safe_quote_boundary,
    is_table_delimiter,
    is_thematic_break,
    literal_reasoning_marker,
    looks_like_table_row,
    table_cells,
)

_FENCE_FLUSH_LINES = 8
_QUOTE_FLUSH_LINES = 24


class SegmentKind(Enum):
    TEXT = auto()
    MARKDOWN = auto()
    BLANK = auto()
    RAW = auto()
    QUOTE = auto()


@dataclass
class StreamSegment:
    """A piece of streamed content ready for the TUI write path."""

    text: str
    kind: SegmentKind = SegmentKind.TEXT


class MarkdownStreamBuffer:
    """Split streamed text into line segments and incremental markdown blocks.

    The buffer is line oriented. ``feed()`` accepts arbitrary chunks, keeps a
    trailing partial line, and returns ``StreamSegment`` objects. A block is
    emitted when it completes, while long lists, blockquotes, and fenced code
    also emit completed prefixes before the block ends. A line that merely
    looked like the start of a block but did not become one is emitted as
    plain text.

    Tables are emitted only once the block ends because the renderer needs the
    header and delimiter row before it can size any cell.
    """

    def __init__(self):
        self._pending = ""
        self._state = _State.IDLE
        self._kind = None
        self._confirmed = False
        self._lines = []
        self._pending_blanks = []
        self._fence_marker = ""
        self._fence_can_stream = False
        self._fence_streamed = False
        self._list_indent = 0
        self._table_columns = 0
        self._table_outer = False

    def feed(self, text: str) -> list[StreamSegment]:
        """Consume a chunk of streamed text."""
        self._pending += text
        segments = []

        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            self._consume(line, segments)

        return segments

    def flush(self) -> list[StreamSegment]:
        """Flush the trailing partial line and any in-progress block."""
        segments = []

        if self._pending:
            line = self._pending
            self._pending = ""
            self._consume(line, segments)

        if self._state is _State.COLLECTING:
            self._flush_block(segments)
            self._reset()

        return segments

    def reset(self):
        """Discard all buffered content."""
        self._pending = ""
        self._reset()

    def _consume(self, line: str, segments: list):
        """Process one complete source line."""
        while True:
            if self._state is _State.IDLE:
                self._consume_idle(line, segments)
                return

            action = self._advance(line, segments)

            if action is None:
                return

            if action == "reject":
                for buffered in self._lines:
                    segments.append(StreamSegment(buffered, SegmentKind.TEXT))

                self._reset()
                continue

            if action == "consumed":
                self._flush_block(segments)
                self._reset()
                return

            self._flush_block(segments)
            self._reset()

    def _consume_idle(self, line: str, segments: list):
        """Handle a line while no block is being collected."""
        if not line.strip():
            segments.append(StreamSegment(line, SegmentKind.BLANK))
            return

        if is_reasoning_marker(line):
            segments.append(StreamSegment(literal_reasoning_marker(line), SegmentKind.RAW))
            return

        kind = self._classify(line)

        if kind is None:
            segments.append(StreamSegment(line, SegmentKind.TEXT))
            return

        if kind is _BlockKind.HEADING:
            segments.append(StreamSegment(line, SegmentKind.MARKDOWN))
            return

        if kind is _BlockKind.THEMATIC:
            segments.append(StreamSegment(line, SegmentKind.RAW))
            return

        self._state = _State.COLLECTING
        self._kind = kind
        self._confirmed = kind is not _BlockKind.TABLE
        self._lines = [line]
        self._pending_blanks = []

        if kind is _BlockKind.FENCE:
            marker, info = fence_start(line)
            self._fence_marker = marker
            self._fence_can_stream = fence_lexer(info) not in ("markdown", "md")

        if kind is _BlockKind.LIST:
            self._list_indent = indent_width(line)

    def _advance(self, line: str, segments: list):
        """Advance the current block with a new line.

        Returns ``None`` when the line was consumed, ``"complete"`` when the
        block ended and the line should be reprocessed, ``"consumed"`` when
        the line ended the block and belongs to it, or ``"reject"`` when the
        candidate turned out not to be markdown at all.
        """
        if self._kind is _BlockKind.FENCE:
            closing = is_fence_close(line, self._fence_marker)
            self._lines.append(line)

            if closing:
                return "consumed"

            if self._fence_can_stream and len(self._lines) > _FENCE_FLUSH_LINES:
                self._emit_fence_chunk(segments)

            return None

        if self._kind is _BlockKind.TABLE:
            return self._advance_table(line)

        if self._kind is _BlockKind.LIST:
            return self._advance_list(line, segments)

        if self._kind is _BlockKind.QUOTE:
            return self._advance_quote(line, segments)

        if self._kind is _BlockKind.INDENTED_CODE:
            return self._advance_indented_code(line)

        if self._kind is _BlockKind.HTML:
            if not line.strip():
                return "complete"

            self._lines.append(line)
            return None

        return "complete"

    def _advance_table(self, line: str):
        if not self._confirmed:
            if is_table_delimiter(line, self._lines[0]):
                self._lines.append(line)
                self._confirmed = True
                self._table_columns = len(table_cells(self._lines[0]))
                self._table_outer = self._lines[0].lstrip().startswith("|")
                return None

            return "reject"

        if (
            line.strip()
            and "|" in line
            and len(table_cells(line)) == self._table_columns
            and (not self._table_outer or line.lstrip().startswith("|"))
        ):
            self._lines.append(line)
            return None

        return "complete"

    def _advance_list(self, line: str, segments: list):
        if not line.strip():
            self._pending_blanks.append(line)
            return None

        if is_list_item(line) and indent_width(line) <= self._list_indent:
            self._emit_list_item(segments)

        if is_list_item(line) or is_list_continuation(line, self._list_indent):
            self._lines.extend(self._pending_blanks)
            self._pending_blanks = []
            self._lines.append(line)
            return None

        return "complete"

    def _advance_quote(self, line: str, segments: list):
        if not line.strip():
            self._pending_blanks.append(line)
            return None

        if not is_quote(line):
            return "complete"

        self._lines.extend(self._pending_blanks)
        self._pending_blanks = []
        self._lines.append(line)

        if is_quote_break(line) and len(self._lines) > 1:
            self._emit_block(segments, self._lines, SegmentKind.QUOTE)
            self._lines = []
            return None

        if len(self._lines) >= _QUOTE_FLUSH_LINES and is_safe_quote_boundary(line):
            self._emit_block(segments, self._lines, SegmentKind.QUOTE)
            self._lines = []

        return None

    def _advance_indented_code(self, line: str):
        if not line.strip() or is_indented_code(line):
            self._lines.append(line)
            return None

        return "complete"

    def _flush_block(self, segments: list):
        """Emit the current block and any deferred blank lines."""
        lines = list(self._lines)
        trailing_blanks = 0

        while lines and not lines[-1].strip():
            lines.pop()
            trailing_blanks += 1

        streamed_opener = (
            self._kind is _BlockKind.FENCE and self._fence_streamed and len(lines) == 1
        )

        if lines and not streamed_opener:
            if self._kind is _BlockKind.TABLE and not self._confirmed:
                for line in lines:
                    segments.append(StreamSegment(line, SegmentKind.TEXT))
            elif self._kind is _BlockKind.HTML:
                for line in lines:
                    segments.append(StreamSegment(line, SegmentKind.RAW))
            else:
                if self._kind is _BlockKind.QUOTE:
                    kind = SegmentKind.QUOTE
                else:
                    kind = SegmentKind.MARKDOWN

                segments.append(StreamSegment("\n".join(lines), kind))

        if trailing_blanks or self._pending_blanks:
            segments.append(StreamSegment("", SegmentKind.BLANK))

        self._pending_blanks = []
        self._lines = []

    def _reset(self):
        self._state = _State.IDLE
        self._kind = None
        self._confirmed = False
        self._lines = []
        self._pending_blanks = []
        self._fence_marker = ""
        self._fence_can_stream = False
        self._fence_streamed = False
        self._list_indent = 0
        self._table_columns = 0
        self._table_outer = False

    def _classify(self, line: str):
        """Return the block kind a line could start, if any."""
        if fence_start(line):
            return _BlockKind.FENCE

        if is_html_block_start(line):
            return _BlockKind.HTML

        if is_heading(line):
            return _BlockKind.HEADING

        if is_quote(line):
            return _BlockKind.QUOTE

        if is_thematic_break(line):
            return _BlockKind.THEMATIC

        if is_indented_code(line):
            return _BlockKind.INDENTED_CODE

        if is_list_item(line):
            return _BlockKind.LIST

        if looks_like_table_row(line):
            return _BlockKind.TABLE

        return None

    def _emit_block(self, segments: list, lines: list, kind: SegmentKind):
        """Emit ``lines`` joined as a single markdown segment."""
        if not lines:
            return

        segments.append(StreamSegment("\n".join(lines), kind))

    def _emit_list_item(self, segments: list):
        """Emit the completed list item and any blank line separating items."""
        if not self._lines:
            return

        self._emit_block(segments, self._lines, SegmentKind.MARKDOWN)
        self._lines = []

        if self._pending_blanks:
            segments.append(StreamSegment("", SegmentKind.BLANK))
            self._pending_blanks = []

    def _emit_fence_chunk(self, segments: list):
        """Emit buffered fence lines as a self-contained fenced chunk.

        Blank lines at the chunk edges are emitted as blank segments because
        the renderer trims leading and trailing blank output lines.
        """
        if len(self._lines) <= 1:
            return

        self._fence_streamed = True

        opening = self._lines[0]
        body = self._lines[1:]
        lead = 0

        while lead < len(body) and not body[lead].strip():
            lead += 1

        tail = len(body)

        while tail > lead and not body[tail - 1].strip():
            tail -= 1

        for _ in range(lead):
            segments.append(StreamSegment("", SegmentKind.BLANK))

        if tail > lead:
            chunk = [opening, *body[lead:tail], self._fence_marker]
            self._emit_block(segments, chunk, SegmentKind.MARKDOWN)

        for _ in range(len(body) - tail):
            segments.append(StreamSegment("", SegmentKind.BLANK))

        self._lines = [opening]


class _BlockKind(Enum):
    FENCE = auto()
    TABLE = auto()
    HEADING = auto()
    THEMATIC = auto()
    LIST = auto()
    QUOTE = auto()
    INDENTED_CODE = auto()
    HTML = auto()


class _State(Enum):
    IDLE = auto()
    COLLECTING = auto()
