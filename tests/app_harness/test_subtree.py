"""Tests for client-side subtree scoping."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cecli.helpers.app_harness import cli  # noqa: E402
from cecli.helpers.app_harness.client import AppClient  # noqa: E402
from cecli.helpers.app_harness.models import Element, Snapshot  # noqa: E402


def _ids(elements: list[Element]) -> list[int]:
    return [element.id for element in elements]


def test_subtree_includes_root_and_descendants(fake_bridge):
    snapshot = AppClient().snapshot("Excel")

    assert _ids(snapshot.subtree(0)) == [0, 1, 2, 3]
    assert _ids(snapshot.subtree(snapshot.find(name="Address"))) == [1, 3]


def test_subtree_max_depth_is_relative_to_root(fake_bridge):
    snapshot = AppClient().snapshot("Excel")

    assert _ids(snapshot.subtree(0, max_depth=0)) == [0]
    assert _ids(snapshot.subtree(0, max_depth=1)) == [0, 1, 2]
    assert _ids(snapshot.subtree(1, max_depth=0)) == [1]
    assert _ids(snapshot.subtree(1, max_depth=1)) == [1, 3]
    assert _ids(snapshot.subtree(1)) == [1, 3]


def test_subtree_missing_root_raises(fake_bridge):
    snapshot = AppClient().snapshot("Excel")

    with pytest.raises(ValueError):
        snapshot.subtree(99)


def test_subtree_skips_cycles(fake_bridge):
    snapshot = Snapshot(
        elements=[
            Element(id=1, parent=2, depth=0),
            Element(id=2, parent=1, depth=1),
        ]
    )

    assert _ids(snapshot.subtree(1)) == [1, 2]


def test_descendants_exclude_the_root(fake_bridge):
    snapshot = AppClient().snapshot("Excel")

    assert _ids(snapshot.descendants(0)) == [1, 2, 3]
    assert snapshot.descendants(2) == []


def test_ancestors_are_ordered_root_to_parent(fake_bridge):
    snapshot = AppClient().snapshot("Excel")
    password = snapshot.find(name="Password")

    assert _ids(snapshot.ancestors(password)) == [0, 1]
    assert snapshot.ancestors(0) == []


def test_children_are_direct_only(fake_bridge):
    snapshot = AppClient().snapshot("Excel")

    assert _ids(snapshot.children(0)) == [1, 2]
    assert _ids(snapshot.children(1)) == [3]
    assert snapshot.children(3) == []


def test_snapshot_root_filters_and_rebases_indentation(fake_bridge, capsys):
    code = cli.main(
        [
            "snapshot",
            "--window",
            "Excel",
            "--root",
            "Edit[name='Address']",
            "--format",
            "lines",
        ]
    )
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "[1]" in line or "[3]" in line]

    assert code == 0
    assert lines == [
        '[1] Edit "Address"',
        '  [3] Edit "Password" (sensitive, offscreen, disabled)',
    ]
    assert '[2] Button "Save"' not in out


def test_snapshot_root_subtree_depth_keeps_only_the_root(fake_bridge, capsys):
    code = cli.main(
        [
            "snapshot",
            "--window",
            "Excel",
            "--root",
            "Edit[name='Address']",
            "--subtree-depth",
            "0",
            "--format",
            "lines",
        ]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert '[1] Edit "Address"' in out
    assert "[3]" not in out


def test_snapshot_root_json_payload(fake_bridge, capsys):
    code = cli.main(
        [
            "--json",
            "snapshot",
            "--window",
            "Excel",
            "--root",
            "Edit[name='Address']",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["root"] == {
        "id": 1,
        "control_type": "Edit",
        "name": "Address",
        "path": None,
    }
    assert [element["id"] for element in payload["elements"]] == [1, 3]


def test_snapshot_root_not_found_is_refused(fake_bridge, capsys):
    code = cli.main(["snapshot", "--window", "Excel", "--root", "Button[name='Missing']"])
    captured = capsys.readouterr()

    assert code == 2
    assert "no element matches --root" in captured.err


def test_snapshot_root_must_be_unambiguous(fake_bridge, capsys):
    code = cli.main(["snapshot", "--window", "Excel", "--root", "Edit"])
    captured = capsys.readouterr()

    assert code == 2
    assert "matched 2 elements" in captured.err
