"""Tool-level tests for MXC filesystem gates on ReadFile and WriteFile."""

import json
import os
from unittest.mock import MagicMock

from cecli.tools.read_file import Tool as ReadFileTool
from cecli.tools.write_file import Tool as WriteFileTool


def policy_config(root):
    return {
        "mxc": {
            "enabled": True,
            "request": {
                "version": "1.0.0",
                "filesystem": {
                    "readwritePaths": [os.path.join(root, "rw")],
                    "readonlyPaths": [os.path.join(root, "ro")],
                    "deniedPaths": [os.path.join(root, "rw", "secret")],
                },
            },
        }
    }


def make_coder(root):
    coder = MagicMock()
    coder.security_config = policy_config(root)
    coder.turn_count = 1
    coder.edit_allowed = True
    coder.large_file_token_threshold = 8192
    coder.abs_root_path.side_effect = lambda path: os.path.abspath(os.path.join(root, path))
    coder.get_rel_fname.side_effect = lambda path: os.path.relpath(path, root)

    return coder


def test_read_file_denies_path_outside_policy(tmp_path):
    coder = make_coder(str(tmp_path))

    response = ReadFileTool.execute(
        coder,
        read=[
            {
                "file_path": "outside.txt",
                "range_start": "1",
                "range_end": "2",
            }
        ],
    )
    payload = json.loads(str(response))

    assert any("MXC filesystem policy" in error for error in payload["errors"])


def test_read_file_allows_readonly_path(tmp_path):
    root = str(tmp_path)
    readonly = tmp_path / "ro"
    readonly.mkdir()
    target = readonly / "file.txt"
    target.write_text("hello\nworld\n", encoding="utf-8")
    coder = make_coder(root)

    response = ReadFileTool.execute(
        coder,
        read=[
            {
                "file_path": "ro/file.txt",
                "range_start": "1",
                "range_end": "2",
            }
        ],
    )
    payload = json.loads(str(response))

    assert not any("MXC filesystem policy" in error for error in payload["errors"])


def test_write_file_denies_readonly_path(tmp_path):
    coder = make_coder(str(tmp_path))
    target = tmp_path / "ro" / "file.txt"

    response = WriteFileTool.execute(
        coder,
        edits=[
            {
                "file_path": "ro/file.txt",
                "operation": "create",
                "text": "hello",
            }
        ],
    )
    payload = json.loads(str(response))

    assert not target.exists()
    assert any("MXC filesystem policy" in error for error in payload["errors"])


def test_write_file_denies_denied_path(tmp_path):
    coder = make_coder(str(tmp_path))
    target = tmp_path / "rw" / "secret" / "file.txt"

    response = WriteFileTool.execute(
        coder,
        edits=[
            {
                "file_path": "rw/secret/file.txt",
                "operation": "create",
                "text": "hello",
            }
        ],
    )
    payload = json.loads(str(response))

    assert not target.exists()
    assert any("MXC filesystem policy" in error for error in payload["errors"])


def test_file_tools_unaffected_when_mxc_disabled(tmp_path):
    coder = make_coder(str(tmp_path))
    coder.security_config = {}
    readonly = tmp_path / "ro"
    readonly.mkdir()
    (readonly / "file.txt").write_text("hello\n", encoding="utf-8")

    response = ReadFileTool.execute(
        coder,
        read=[
            {
                "file_path": "ro/file.txt",
                "range_start": "1",
                "range_end": "1",
            }
        ],
    )
    payload = json.loads(str(response))

    assert not any("MXC" in error for error in payload["errors"])
