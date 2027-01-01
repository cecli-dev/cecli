"""Tests for cli-81 — Configurable Timestamps for TUI Messages and History Files.

Covers:
- args.py: --timestamps / --timestamp-format parsing and defaults
- io.py: InputOutput._timestamp_prefix behavior (enabled/disabled, format, invalid-format fallback)
- io.py: history-file timestamp prefixes (input.history via add_to_input_history,
  chat.history via log_user_input / ai_output) — enabled and disabled paths
- tui/__init__.py: create_tui_io plumbing of timestamps args into TextualInputOutput
- TUI display (OutputContainer): timestamp rendering via _timestamp_line(),
  emitted by add_user_message() and start_response() when app.args.timestamps
  is enabled (plan steps 8-10 of .cecli.plans.md Section 9).
"""

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from cecli.io import InputOutput
from cecli.utils import ChdirTemporaryDirectory


@pytest.fixture
def io_disabled(tmp_path):
    """InputOutput with timestamps disabled (the default)."""
    chat_history = tmp_path / "chat.history"
    input_history = tmp_path / "input.history"
    return InputOutput(
        input_history_file=str(input_history),
        chat_history_file=str(chat_history),
        pretty=False,
        yes=True,
    )


@pytest.fixture
def io_enabled(tmp_path):
    """InputOutput with timestamps enabled and the default ISO 8601 format."""
    chat_history = tmp_path / "chat.history"
    input_history = tmp_path / "input.history"
    return InputOutput(
        input_history_file=str(input_history),
        chat_history_file=str(chat_history),
        pretty=False,
        yes=True,
        timestamps=True,
        timestamp_format="%Y-%m-%dT%H:%M:%S",
    )


class TestTimestampArgs:
    """--timestamps / --timestamp-format argument parsing."""

    def test_timestamps_default_false(self):
        from cecli.args import get_parser

        parser = get_parser(default_config_files=[], git_root=None)
        args = parser.parse_args([])
        assert args.timestamps is False

    def test_timestamps_flag_sets_true(self):
        from cecli.args import get_parser

        parser = get_parser(default_config_files=[], git_root=None)
        args = parser.parse_args(["--timestamps"])
        assert args.timestamps is True

    def test_timestamp_format_default_iso8601(self):
        from cecli.args import get_parser

        parser = get_parser(default_config_files=[], git_root=None)
        args = parser.parse_args([])
        assert args.timestamp_format == "%Y-%m-%dT%H:%M:%S"

    def test_timestamp_format_custom_value(self):
        from cecli.args import get_parser

        parser = get_parser(default_config_files=[], git_root=None)
        args = parser.parse_args(["--timestamp-format", "%H:%M"])
        assert args.timestamp_format == "%H:%M"


class TestTimestampPrefix:
    """InputOutput._timestamp_prefix behavior."""

    def test_empty_when_disabled(self, io_disabled):
        assert io_disabled.timestamps is False
        assert io_disabled._timestamp_prefix() == ""

    def test_defaults_stored(self, io_disabled):
        assert io_disabled.timestamp_format == "%Y-%m-%dT%H:%M:%S"

    def test_formatted_when_enabled(self, io_enabled):
        ts = io_enabled._timestamp_prefix()
        # Should parse back in the configured format
        datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")

    def test_custom_format_respected(self, tmp_path):
        io = InputOutput(
            input_history_file=str(tmp_path / "i.history"),
            chat_history_file=str(tmp_path / "c.history"),
            pretty=False,
            yes=True,
            timestamps=True,
            timestamp_format="%H:%M:%S",
        )
        ts = io._timestamp_prefix()
        datetime.strptime(ts, "%H:%M:%S")
        assert "T" not in ts  # not the ISO default

    def test_invalid_format_falls_back_to_iso(self, tmp_path):
        io = InputOutput(
            input_history_file=str(tmp_path / "i.history"),
            chat_history_file=str(tmp_path / "c.history"),
            pretty=False,
            yes=True,
            timestamps=True,
            timestamp_format="%Q invalid %",
        )
        ts = io._timestamp_prefix()
        # ISO 8601 fallback, seconds precision
        datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")


class TestInputHistoryTimestamps:
    """input.history entries via add_to_input_history."""

    def test_disabled_no_prefix(self, io_disabled):
        io_disabled.add_to_input_history("hello world")
        history = io_disabled.get_input_history()
        assert history == ["hello world"]

    def test_enabled_prefixes_entry(self, io_enabled):
        io_enabled.add_to_input_history("hello world")
        history = io_enabled.get_input_history()
        assert len(history) == 1
        entry = history[0]
        # "<ts> <original input>"
        ts_part, _, rest = entry.partition(" ")
        datetime.strptime(ts_part, "%Y-%m-%dT%H:%M:%S")
        assert rest == "hello world"


class TestChatHistoryTimestamps:
    """chat.history entries via log_user_input / ai_output."""

    def _read(self, io):
        return Path(io.chat_history_file).read_text(encoding="utf-8")

    def test_user_input_disabled_no_timestamp(self, io_disabled):
        io_disabled.log_user_input("my prompt")
        text = self._read(io_disabled)
        assert "#### my prompt" in text
        assert not text.startswith("2")  # no leading year digit from a timestamp

    def test_user_input_enabled_has_timestamp(self, io_enabled):
        before = datetime.now().replace(microsecond=0)
        io_enabled.log_user_input("my prompt")
        text = self._read(io_enabled)
        assert "#### my prompt" in text
        # The timestamp line precedes the #### marker
        ts_line = text.strip().splitlines()[0]
        parsed = datetime.strptime(ts_line, "%Y-%m-%dT%H:%M:%S")
        assert parsed >= before

    def test_ai_output_disabled_no_timestamp(self, io_disabled):
        io_disabled.ai_output("assistant reply")
        text = self._read(io_disabled)
        assert "assistant reply" in text
        # ai_output writes a leading blank line: the reply is line 2, and no
        # timestamp line precedes it when timestamps are disabled.
        assert text.splitlines()[1] == "assistant reply"

    def test_ai_output_enabled_has_timestamp(self, io_enabled):
        io_enabled.ai_output("assistant reply")
        text = self._read(io_enabled)
        assert "assistant reply" in text
        ts_line = text.strip().splitlines()[0]
        datetime.strptime(ts_line, "%Y-%m-%dT%H:%M:%S")

    def test_tool_output_lines_not_timestamped(self, io_enabled):
        """Generic tool-output entries must stay per-message scope (plan assumption)."""
        io_enabled.append_chat_history("tool line\n", linebreak=True, blockquote=True)
        text = self._read(io_enabled)
        assert "tool line" in text
        # No ISO timestamp line for tool output
        for line in text.splitlines():
            if "tool line" in line:
                with pytest.raises(ValueError):
                    datetime.strptime(line.strip(), "%Y-%m-%dT%H:%M:%S")


class TestTuiCreateIoPlumbing:
    """create_tui_io passes timestamps args into TextualInputOutput."""

    def _fake_args(self):
        args = MagicMock()
        args.yes_always = False
        args.input_history_file = None
        args.chat_history_file = None
        args.user_input_color = None
        args.tool_output_color = None
        args.tool_warning_color = None
        args.tool_error_color = None
        args.completion_menu_color = None
        args.completion_menu_bg_color = None
        args.completion_menu_current_color = None
        args.completion_menu_current_bg_color = None
        args.assistant_output_color = None
        args.code_theme = "default"
        args.dry_run = False
        args.encoding = "utf-8"
        args.line_endings = "platform"
        args.multiline = False
        args.notifications = False
        args.notifications_command = None
        args.notification_bell = False
        args.verbose = False
        args.spinner = True
        args.markdown = False
        args.timestamps = True
        args.timestamp_format = "%H:%M:%S"
        return args

    def test_create_tui_io_passes_timestamps(self):
        from cecli.tui import create_tui_io

        io, out_q, in_q = create_tui_io(self._fake_args(), editing_mode=None)
        try:
            assert io.timestamps is True
            assert io.timestamp_format == "%H:%M:%S"
        finally:
            out_q.put({"type": "exit"})


class TestTuiDisplayTimestamps:
    """TUI output container timestamp rendering (plan steps 8-10).

    OutputContainer reads config from ``self.app.args``. ``app`` is a
    read-only Textual property, so these tests patch it with PropertyMock
    and capture writes through a mocked ``output()`` funnel.
    """

    def _patched_container(self, timestamps, fmt="%Y-%m-%dT%H:%M:%S"):
        """Return (container, patcher) with a mocked app exposing args."""
        pytest.importorskip("textual")
        from cecli.tui.widgets.output import OutputContainer

        container = OutputContainer()
        container.output = MagicMock()
        app = MagicMock()
        app.args = SimpleNamespace(timestamps=timestamps, timestamp_format=fmt)
        patcher = patch.object(
            OutputContainer, "app", new_callable=PropertyMock, return_value=app
        )
        return container, patcher

    @staticmethod
    def _plain(written):
        """Plain text of a written renderable (Text or str)."""
        return getattr(written, "plain", str(written))

    def test_timestamp_line_none_when_disabled(self):
        container, patcher = self._patched_container(timestamps=False)
        with patcher:
            assert container._timestamp_line() is None

    def test_timestamp_line_iso_when_enabled(self):
        container, patcher = self._patched_container(timestamps=True)
        with patcher:
            ts = container._timestamp_line()
        datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")

    def test_timestamp_line_custom_format(self):
        container, patcher = self._patched_container(timestamps=True, fmt="%H:%M")
        with patcher:
            ts = container._timestamp_line()
        datetime.strptime(ts, "%H:%M")
        assert "T" not in ts

    def test_start_response_emits_timestamp_when_enabled(self):
        container, patcher = self._patched_container(timestamps=True)
        with patcher:
            asyncio.run(container.start_response())
        assert container.output.call_count >= 1
        first = self._plain(container.output.call_args_list[0].args[0])
        datetime.strptime(first, "%Y-%m-%dT%H:%M:%S")

    def test_start_response_no_timestamp_when_disabled(self):
        container, patcher = self._patched_container(timestamps=False)
        with patcher:
            asyncio.run(container.start_response())
        container.output.assert_not_called()

    def test_add_user_message_emits_timestamp_when_enabled(self):
        container, patcher = self._patched_container(timestamps=True)
        with patcher:
            container.add_user_message("hi there")
        assert container.output.call_count >= 1
        first = self._plain(container.output.call_args_list[0].args[0])
        datetime.strptime(first, "%Y-%m-%dT%H:%M:%S")

    def test_add_user_message_no_timestamp_when_disabled(self):
        container, patcher = self._patched_container(timestamps=False)
        with patcher:
            container.add_user_message("hi there")
        # The > message lines still render, but none is a bare timestamp.
        assert container.output.call_count >= 1
        for call in container.output.call_args_list:
            with pytest.raises(ValueError):
                datetime.strptime(self._plain(call.args[0]).strip(), "%Y-%m-%dT%H:%M:%S")
