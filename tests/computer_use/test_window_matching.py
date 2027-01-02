"""Unit tests for ranked focus_window target resolution."""

from __future__ import annotations

from cecli.helpers.computer_use.utils.windows import _resolve_window_target


class _FakeWindowBackend:
    def __init__(self, windows):
        self._windows = windows

    def windows(self):
        return list(self._windows)


def test_notepad_prefers_notepad_process_and_suffix_over_edge_tab():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-edge",
                "title": "How to copy into Notepad - Microsoft Edge",
                "process_name": "msedge.exe",
            },
            {
                "handle": "h-note",
                "title": "Untitled - Notepad",
                "process_name": "Notepad.exe",
            },
        ]
    )

    assert _resolve_window_target(backend, "Notepad") == ("h-note", "Untitled - Notepad")


def test_title_suffix_beats_earlier_title_substring_even_without_process_name():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-edge",
                "title": "Notepad tutorial - Personal - Microsoft Edge",
                "process_name": "",
            },
            {
                "handle": "h-note",
                "title": "notes.txt - Notepad",
                "process_name": "",
            },
        ]
    )

    assert _resolve_window_target(backend, "Notepad") == ("h-note", "notes.txt - Notepad")


def test_non_browser_title_substring_beats_browser_title_substring():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-chrome",
                "title": "Scratchpad notes - Google Chrome",
                "process_name": "chrome.exe",
            },
            {
                "handle": "h-app",
                "title": "My Scratchpad Editor",
                "process_name": "editor.exe",
            },
        ]
    )

    assert _resolve_window_target(backend, "Scratchpad") == ("h-app", "My Scratchpad Editor")


def test_exact_handle_and_exact_title_win():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "1234",
                "title": "Inbox - Mail",
                "process_name": "mail.exe",
            },
            {
                "handle": "5678",
                "title": "Mail",
                "process_name": "other.exe",
            },
        ]
    )

    assert _resolve_window_target(backend, "1234") == ("1234", "Inbox - Mail")
    assert _resolve_window_target(backend, "mail") == ("5678", "Mail")


def test_process_substring_beats_title_substring():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-browser",
                "title": "VS Code docs - Google Chrome",
                "process_name": "chrome.exe",
            },
            {
                "handle": "h-code",
                "title": "goal_loop.py",
                "process_name": "Code.exe",
            },
        ]
    )

    assert _resolve_window_target(backend, "code") == ("h-code", "goal_loop.py")


def test_strips_zero_width_space_in_edge_window_title():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-edge",
                "title": "Reddit - Personal - Microsoft\u200b Edge",
                "process_name": "msedge.exe",
            }
        ]
    )

    assert _resolve_window_target(backend, "Microsoft Edge") == (
        "h-edge",
        "Reddit - Personal - Microsoft\u200b Edge",
    )
    assert _resolve_window_target(backend, "Reddit - Personal - Microsoft Edge") == (
        "h-edge",
        "Reddit - Personal - Microsoft\u200b Edge",
    )


def test_active_document_title_match_prefers_non_active_browser_match():
    backend = _FakeWindowBackend(
        [
            {
                "handle": "h-note",
                "title": "*Post 1 - r/Unexpected Hole in one - Notepad",
                "process_name": "Notepad.exe",
                "foreground": True,
            },
            {
                "handle": "h-chrome",
                "title": "Hole in one : r/Unexpected - Google Chrome",
                "process_name": "chrome.exe",
                "foreground": False,
            },
        ]
    )

    assert _resolve_window_target(backend, "Hole in one") == (
        "h-chrome",
        "Hole in one : r/Unexpected - Google Chrome",
    )
