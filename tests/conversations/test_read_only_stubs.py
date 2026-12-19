"""Tests for read-only stub generation, caching, reminders, and tool parity."""

import os
import time
import types
import uuid
from pathlib import Path

import pytest

from cecli.helpers.conversation import ConversationService, MessageTag
from cecli.io import InputOutput
from cecli.tools.manage_resources import Tool as ManageResourcesTool
from cecli.tools.utils.helpers import ToolError, validate_file_for_edit


SAMPLE_PYTHON_MODULE = """\
import math


class Calculator:
    \"\"\"Simple calculator class.\"\"\"

    def add(self, a: int, b: int) -> int:
        secret_internal_add_body = "UNIQUE_ADD_BODY_SENTINEL"
        return a + b + len(secret_internal_add_body) - len(secret_internal_add_body)

    def multiply(self, a: int, b: int) -> int:
        secret_internal_mul_body = "UNIQUE_MUL_BODY_SENTINEL"
        return a * b + len(secret_internal_mul_body) - len(secret_internal_mul_body)


def helper_function(x: float) -> float:
    secret_helper_body = "UNIQUE_HELPER_BODY_SENTINEL"
    return math.sqrt(x) + len(secret_helper_body) - len(secret_helper_body)
"""


class DummyModel:
    def token_count(self, text) -> int:
        return len(str(text).split())


class FakeCoder:
    def __init__(self, root: Path, edit_format: str = "diff-fenced", hashlines: bool = False):
        self.uuid = str(uuid.uuid4())
        self.root = str(root)
        self.io = InputOutput(yes=True)
        self.main_model = DummyModel()
        self.edit_format = edit_format
        self.hashlines = hashlines
        self.file_diffs = True
        self.context_management_enabled = False
        self.large_file_token_threshold = 25000
        self.abs_fnames = set()
        self.abs_read_only_fnames = set()
        self.abs_read_only_stubs_fnames = set()
        self.recently_removed = {}
        self.args = types.SimpleNamespace(use_reminders=True)
        self.tui = None
        self.turn_count = 0

    def get_rel_fname(self, fname: str) -> str:
        return os.path.relpath(fname, self.root)

    def abs_root_path(self, path: str) -> str:
        p = Path(path)
        if not p.is_absolute():
            p = Path(self.root) / p
        return str(p.resolve())

    def get_media_messages(self, media_files):
        return []


@pytest.fixture
def cleanup_coder():
    coders = []

    def _register(coder):
        coders.append(coder)
        return coder

    yield _register

    for coder in coders:
        ConversationService.get_manager(coder).reset()
        ConversationService.get_files(coder).clear_file_cache()


def test_read_only_stub_emits_outline_in_non_agent_mode(tmp_path, cleanup_coder):
    """Stub files emit structural outlines even when context_management_enabled is False."""
    code_file = tmp_path / "calc.py"
    code_file.write_text(SAMPLE_PYTHON_MODULE, encoding="utf-8")

    regular_file = tmp_path / "full.py"
    regular_file.write_text(SAMPLE_PYTHON_MODULE, encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="diff-fenced", hashlines=False))
    coder.abs_read_only_stubs_fnames.add(str(code_file))
    coder.abs_read_only_fnames.add(str(regular_file))

    chunks = ConversationService.get_chunks(coder)
    messages = chunks.add_readonly_files_messages()

    by_path = {}
    for msg in messages:
        if "calc.py" in msg["content"]:
            by_path["stub"] = msg["content"]
        elif "full.py" in msg["content"]:
            by_path["full"] = msg["content"]

    assert "stub" in by_path and "full" in by_path

    # Regular read-only file includes full body
    assert "Original File Contents For:" in by_path["full"]
    assert "UNIQUE_ADD_BODY_SENTINEL" in by_path["full"]

    # Read-only stub file includes structural outline and omits implementation bodies
    assert "Read-Only File Stub (Outline) For:" in by_path["stub"]
    assert "calc.py (stub)" in by_path["stub"]
    assert "class Calculator" in by_path["stub"]
    assert "def add" in by_path["stub"]
    assert "def helper_function" in by_path["stub"]
    assert "UNIQUE_ADD_BODY_SENTINEL" not in by_path["stub"]
    assert "UNIQUE_MUL_BODY_SENTINEL" not in by_path["stub"]
    assert "UNIQUE_HELPER_BODY_SENTINEL" not in by_path["stub"]


def test_read_only_stub_emits_outline_in_agent_mode(tmp_path, cleanup_coder):
    """In agent mode, stub files emit structural outlines rather than full hashline JSON."""
    stub_file = tmp_path / "calc.py"
    stub_file.write_text(SAMPLE_PYTHON_MODULE, encoding="utf-8")

    full_file = tmp_path / "full.py"
    full_file.write_text(SAMPLE_PYTHON_MODULE, encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="agent", hashlines=True))
    coder.abs_read_only_stubs_fnames.add(str(stub_file))
    coder.abs_read_only_fnames.add(str(full_file))

    chunks = ConversationService.get_chunks(coder)
    messages = chunks.add_readonly_files_messages()

    stub_msg = next(m["content"] for m in messages if "calc.py" in m["content"])
    full_msg = next(m["content"] for m in messages if "full.py" in m["content"])

    assert "Read-Only File Stub (Outline) For:" in stub_msg
    assert "class Calculator" in stub_msg
    assert "UNIQUE_ADD_BODY_SENTINEL" not in stub_msg
    assert '"prefixed_contents"' not in stub_msg

    # Regular read-only file in agent mode still receives full JSON payload
    assert '"prefixed_contents"' in full_msg
    assert "UNIQUE_ADD_BODY_SENTINEL" in full_msg


def test_non_code_file_stub_falls_back_to_truncated_preview(tmp_path, cleanup_coder):
    """Non-code files without a tree-sitter outline produce a compact truncated preview."""
    long_doc = tmp_path / "notes.md"
    long_lines = [f"Line {i:03d}: documentation entry number {i}" for i in range(1, 101)]
    long_doc.write_text("\n".join(long_lines) + "\n", encoding="utf-8")

    short_doc = tmp_path / "short.txt"
    short_doc.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    wide_json = tmp_path / "minified.json"
    wide_json.write_text('{"payload": "' + ("x" * 500) + '"}\n', encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="diff-fenced"))
    conv_files = ConversationService.get_files(coder)

    long_stub = conv_files.get_file_stub(str(long_doc), force_stub=True)
    assert "# No outline available" not in long_stub
    assert "Truncated preview (100 lines total" in long_stub
    assert "1|Line 001:" in long_stub
    assert "100|Line 100:" in long_stub
    assert "..." in long_stub
    assert len(long_stub.splitlines()) < 50

    short_stub = conv_files.get_file_stub(str(short_doc), force_stub=True)
    assert "# No outline available" not in short_stub
    assert "Preview (3 lines;" in short_stub
    assert "1|alpha" in short_stub
    assert "3|gamma" in short_stub

    wide_stub = conv_files.get_file_stub(str(wide_json), force_stub=True)
    assert "... (+" in wide_stub


def test_code_file_without_defs_falls_back_to_preview(tmp_path, cleanup_coder):
    """A code file with no def/import tags falls back to a preview instead of being dropped."""
    script = tmp_path / "script.py"
    script.write_text("x = 1\ny = 2\nz = x + y\n", encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="diff-fenced"))
    coder.abs_read_only_stubs_fnames.add(str(script))

    messages = ConversationService.get_chunks(coder).add_readonly_files_messages()
    assert len(messages) == 1
    assert "script.py (stub)" in messages[0]["content"]
    assert "1|x = 1" in messages[0]["content"]


def test_stub_cache_invalidates_on_disk_change_without_emitting_diff(tmp_path, cleanup_coder):
    """Modifying a stubbed file refreshes its stub and does not emit a full-file diff."""
    code_file = tmp_path / "mod.py"
    code_file.write_text("def first_func():\n    return 1\n", encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="diff-fenced"))
    coder.abs_read_only_stubs_fnames.add(str(code_file))

    chunks = ConversationService.get_chunks(coder)
    manager = ConversationService.get_manager(coder)

    msgs1 = chunks.add_readonly_files_messages()
    assert "def first_func" in msgs1[0]["content"]
    assert "def second_func" not in msgs1[0]["content"]

    # Update the file with a strictly newer mtime
    code_file.write_text(
        "def first_func():\n    return 1\n\ndef second_func():\n    return 2\n",
        encoding="utf-8",
    )
    future_mtime = time.time() + 5
    os.utime(code_file, (future_mtime, future_mtime))

    msgs2 = chunks.add_readonly_files_messages()
    assert "def first_func" in msgs2[0]["content"]
    assert "def second_func" in msgs2[0]["content"]

    # No full-file DIFFS message should have been generated for a stubbed file
    diff_messages = manager.get_messages_dict(tag=MessageTag.DIFFS)
    assert diff_messages == []


def test_converting_between_stub_and_full_read_only_updates_message(tmp_path, cleanup_coder):
    """Moving a file between abs_read_only_stubs_fnames and abs_read_only_fnames updates prompt."""
    code_file = tmp_path / "calc.py"
    code_file.write_text(SAMPLE_PYTHON_MODULE, encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="diff-fenced"))
    chunks = ConversationService.get_chunks(coder)
    manager = ConversationService.get_manager(coder)

    # Start as stub
    coder.abs_read_only_stubs_fnames.add(str(code_file))
    chunks.add_readonly_files_messages()
    ro_msgs = manager.get_messages_dict(tag=MessageTag.READONLY_FILES)
    assert len(ro_msgs) == 1
    assert "UNIQUE_ADD_BODY_SENTINEL" not in ro_msgs[0]["content"]

    # Promote to full read-only
    coder.abs_read_only_stubs_fnames.remove(str(code_file))
    coder.abs_read_only_fnames.add(str(code_file))
    chunks.add_readonly_files_messages()
    ro_msgs = manager.get_messages_dict(tag=MessageTag.READONLY_FILES)
    assert len(ro_msgs) == 1
    assert "UNIQUE_ADD_BODY_SENTINEL" in ro_msgs[0]["content"]

    # Demote back to stub
    coder.abs_read_only_fnames.remove(str(code_file))
    coder.abs_read_only_stubs_fnames.add(str(code_file))
    chunks.add_readonly_files_messages()
    ro_msgs = manager.get_messages_dict(tag=MessageTag.READONLY_FILES)
    assert len(ro_msgs) == 1
    assert "Read-Only File Stub (Outline) For:" in ro_msgs[0]["content"]
    assert "UNIQUE_ADD_BODY_SENTINEL" not in ro_msgs[0]["content"]


def test_file_list_reminder_includes_read_only_stub_files(tmp_path, cleanup_coder):
    """add_file_list_reminder lists read-only stub files alongside read-only and editable files."""
    ro_file = tmp_path / "ro.py"
    stub_file = tmp_path / "stub.py"
    edit_file = tmp_path / "edit.py"
    for f in (ro_file, stub_file, edit_file):
        f.write_text("x = 1\n", encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path))
    coder.abs_read_only_fnames.add(str(ro_file))
    coder.abs_read_only_stubs_fnames.add(str(stub_file))
    coder.abs_fnames.add(str(edit_file))

    ConversationService.get_chunks(coder).add_file_list_reminder()
    reminders = ConversationService.get_manager(coder).get_messages_dict(tag=MessageTag.REMINDER)
    assert len(reminders) == 1
    content = reminders[0]["content"]
    assert "Read-only files:" in content
    assert "  - ro.py" in content
    assert "Read-only stub files:" in content
    assert "  - stub.py (stub)" in content
    assert "Editable files:" in content
    assert "  - edit.py" in content


def test_validate_file_for_edit_blocks_read_only_stub_file(tmp_path, cleanup_coder):
    """validate_file_for_edit rejects edits to files in abs_read_only_stubs_fnames."""
    stub_file = tmp_path / "protected.py"
    stub_file.write_text("def foo():\n    return 1\n", encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="agent"))
    abs_path = coder.abs_root_path(str(stub_file))
    coder.abs_read_only_stubs_fnames.add(abs_path)

    with pytest.raises(ToolError, match="is read-only"):
        validate_file_for_edit(coder, "protected.py")


def test_manage_resources_handles_read_only_stub_files(tmp_path, cleanup_coder):
    """ManageResources can remove or promote files tracked in abs_read_only_stubs_fnames."""
    f1 = tmp_path / "one.py"
    f2 = tmp_path / "two.py"
    f1.write_text("def one(): pass\n", encoding="utf-8")
    f2.write_text("def two(): pass\n", encoding="utf-8")

    coder = cleanup_coder(FakeCoder(tmp_path, edit_format="agent"))
    abs1 = coder.abs_root_path(str(f1))
    abs2 = coder.abs_root_path(str(f2))
    coder.abs_read_only_stubs_fnames.update({abs1, abs2})

    # Remove stub file
    remove_res = ManageResourcesTool._remove(coder, "one.py")
    assert "Removed: one.py" in remove_res
    assert abs1 not in coder.abs_read_only_stubs_fnames

    # Promote stub file to editable
    edit_res = ManageResourcesTool._editable(coder, "two.py")
    assert "Made editable (moved): two.py" in edit_res
    assert abs2 not in coder.abs_read_only_stubs_fnames
    assert abs2 in coder.abs_fnames


def test_repomap_get_file_stub_preserves_no_outline_sentinel_for_non_code(tmp_path):
    """RepoMap.get_file_stub keeps returning '# No outline available' when no defs/imports exist."""
    from cecli.repomap import RepoMap

    io = InputOutput(yes=True)
    plain = tmp_path / "plain.txt"
    plain.write_text("just plain text\nline 2\n", encoding="utf-8")

    no_defs = tmp_path / "no_defs.py"
    no_defs.write_text("x = 1\ny = x + 2\n", encoding="utf-8")

    assert RepoMap.get_file_stub(str(plain), io, line_numbers=True) == "# No outline available"
    assert RepoMap.get_file_stub(str(no_defs), io, line_numbers=True) == "# No outline available"
