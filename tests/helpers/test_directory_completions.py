"""Tests for the shared single-directory completion helper."""

from cecli.helpers.file_system import directory_completions


def _make_tree(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "sub").mkdir()
    (root / "sub" / "nested.py").write_text("pass\n", encoding="utf-8")
    (root / "alpha.py").write_text("pass\n", encoding="utf-8")
    (root / "beta.md").write_text("pass\n", encoding="utf-8")
    (root / ".hidden").write_text("pass\n", encoding="utf-8")
    return root


def test_lists_files_and_directories_with_separator(tmp_path):
    """A trailing separator lists the directory contents one layer deep."""
    root = _make_tree(tmp_path)

    assert directory_completions("sub/", root) == ["sub/nested.py"]
    assert "sub/" in directory_completions("", root)
    assert "alpha.py" in directory_completions("", root)


def test_does_not_descend_into_subdirectories(tmp_path):
    """Only the named directory is read, so nested entries never appear."""
    root = _make_tree(tmp_path)

    assert directory_completions("", root) == [".hidden", "alpha.py", "beta.md", "sub/"]


def test_match_prefix_is_stricter_than_substring(tmp_path):
    """Prefix matching ignores names where the query appears in the middle."""
    root = _make_tree(tmp_path)
    (root / "xxalpha.txt").write_text("pass\n", encoding="utf-8")

    assert "xxalpha.txt" in directory_completions("alpha", root)
    assert "xxalpha.txt" not in directory_completions("alpha", root, match_prefix=True)


def test_hidden_modes(tmp_path):
    """Hidden entries are included, hidden, or gated by the typed prefix."""
    root = _make_tree(tmp_path)

    assert ".hidden" in directory_completions("", root, hidden=True)
    assert ".hidden" not in directory_completions("", root, hidden=False)
    assert ".hidden" not in directory_completions("", root, hidden=None)
    assert ".hidden" in directory_completions(".h", root, hidden=None)


def test_include_directories_false_skips_directories(tmp_path):
    """Directories are excluded rather than merged into file results."""
    root = _make_tree(tmp_path)
    results = directory_completions("", root, include_directories=False)

    assert "sub/" not in results
    assert "alpha.py" in results


def test_include_files_false_returns_only_directories(tmp_path):
    """Folder browsing for the /workspace command lists no files."""
    root = _make_tree(tmp_path)

    assert directory_completions("", root, include_files=False) == ["sub/"]


def test_parent_and_home_drill_in_completions(tmp_path):
    """Bare ``..`` and ``~`` suggest the trailing-separator form."""
    root = _make_tree(tmp_path)

    assert directory_completions("..", root) == ["../"]
    assert directory_completions("~", root) == ["~/"]
    assert directory_completions("..", root, include_files=False) == ["../"]
    assert directory_completions("..", root, include_directories=False) == []


def test_home_prefix_expands_to_user_home(tmp_path, monkeypatch):
    """``~/`` resolves against the caller's home directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _make_tree(tmp_path)

    assert "~/alpha.py" in directory_completions("~/", tmp_path)


def test_windows_separators_are_preserved(tmp_path):
    """Backslash prefixes keep backslash separators in the results."""
    root = _make_tree(tmp_path)

    assert directory_completions("sub\\", root) == ["sub\\nested.py"]


def test_missing_or_unresolvable_directory_returns_empty(tmp_path):
    """Missing directories and unknown users degrade to no suggestions."""
    root = _make_tree(tmp_path)

    assert directory_completions("missing/", root) == []
    assert directory_completions("~definitely-not-a-user/", root) == []


def test_absolute_prefix_is_used_directly(tmp_path):
    """Absolute prefixes ignore the root argument."""
    other = _make_tree(tmp_path / "other")
    root = _make_tree(tmp_path / "root")

    assert f"{other}/alpha.py" in directory_completions(f"{other}/", root)
