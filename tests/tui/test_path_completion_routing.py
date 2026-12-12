"""Tests for routing path-like prefixes away from ngram matching."""

import pytest

from cecli.tui.app import TUI


@pytest.fixture
def tui():
    """Build a TUI instance without starting the Textual app."""
    return TUI.__new__(TUI)


@pytest.mark.parametrize(
    "prefix",
    [
        "/",
        "/tmp/project",
        "\\server\\share",
        "./",
        "./src",
        ".\\src",
        "../",
        "../other",
        "..\\other",
        "~/",
        "~/project",
        "~\\project",
        ".",
        "..",
        "~",
        "C:/",
        "C:/Users",
        "C:\\Users",
        "z:\\",
    ],
)
def test_path_like_prefixes_use_folder_listing(tui, prefix):
    """Explicit path indicators complete one directory layer at a time."""
    assert tui._is_path_like(prefix) is True


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "src",
        "src/lib",
        "docs/api/",
        "my dir/file",
        ".env",
        ".git/config",
        ".gitignore",
        "C:",
        "...",
        "~user",
        "..foo",
        "a/b",
    ],
)
def test_bare_names_and_relative_paths_use_ngram_matching(tui, prefix):
    """Bare names, dotfiles and nested relative paths keep index matching."""
    assert tui._is_path_like(prefix) is False
