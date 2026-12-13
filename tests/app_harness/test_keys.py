"""Tests for human-readable key chord translation and the keys helpers."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cecli.helpers.app_harness.client import AppClient, AppHarnessError  # noqa: E402
from cecli.helpers.app_harness.keys import (  # noqa: E402
    chord_to_sendkeys,
    chords_to_sendkeys,
    normalize_keys_spec,
)


@pytest.mark.parametrize(
    ("chord", "expected"),
    [
        ("Ctrl+A", "^a"),
        ("Ctrl+Shift+S", "^+s"),
        ("ctrl+shift+tab", "^+{TAB}"),
        ("Alt+F4", "!{F4}"),
        ("Cmd+C", "~c"),
        ("Meta+C", "~c"),
        ("Win+R", "~r"),
        ("Super+R", "~r"),
        ("Ctrl+Alt+Delete", "^!{DELETE}"),
        ("Ctrl+Enter", "^{ENTER}"),
        ("Enter", "{ENTER}"),
        ("Return", "{ENTER}"),
        ("Escape", "{ESC}"),
        ("Delete", "{DELETE}"),
        ("Space", "{SPACE}"),
        ("F5", "{F5}"),
        ("F24", "{F24}"),
        ("Ctrl++", "^{+}"),
        ("Ctrl+Plus", "^{+}"),
        ("+", "{+}"),
        ("Ctrl+Equal", "^="),
        ("a", "a"),
    ],
)
def test_chord_to_sendkeys_translates_common_chords(chord, expected):
    assert chord_to_sendkeys(chord) == expected


def test_chord_to_sendkeys_deduplicates_modifiers():
    assert chord_to_sendkeys("Ctrl+Control+A") == "^a"


@pytest.mark.parametrize("chord", ["", "   ", "Ctrl+", "Ctrl+Foo", "Hyper+X", "Ctrl+Ctrl"])
def test_chord_to_sendkeys_rejects_invalid_chords(chord):
    with pytest.raises(ValueError):
        chord_to_sendkeys(chord)


def test_chords_to_sendkeys_joins_in_order():
    assert chords_to_sendkeys(["Ctrl+A", "Delete", "Enter"]) == "^a{DELETE}{ENTER}"


@pytest.mark.parametrize("chords", ["Ctrl+A", [], 1])
def test_chords_to_sendkeys_rejects_bad_sequences(chords):
    with pytest.raises(ValueError):
        chords_to_sendkeys(chords)


def test_normalize_keys_spec_returns_the_single_specification():
    assert normalize_keys_spec("^s") == "^s"
    assert normalize_keys_spec(chord="Ctrl+S") == "^s"
    assert normalize_keys_spec(chords=["Ctrl+S", "Enter"]) == "^s{ENTER}"


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"keys": "^s", "chord": "Ctrl+S"}, {"chord": "Ctrl+S", "chords": ["Enter"]}],
)
def test_normalize_keys_spec_requires_exactly_one_specification(kwargs):
    with pytest.raises(ValueError):
        normalize_keys_spec(**kwargs)


def test_client_keys_translates_a_chord(fake_bridge):
    result = AppClient().keys("Excel", chord="Ctrl+Shift+S")

    assert result.ok
    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^+s"


def test_client_keys_translates_several_chords(fake_bridge):
    AppClient().keys("Excel", chords=["Ctrl+A", "Delete"])

    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^a{DELETE}"


def test_client_keys_passes_through_sendkeys(fake_bridge):
    AppClient().keys("Excel", "^s")

    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^s"


def test_client_keys_requires_a_specification(fake_bridge):
    with pytest.raises(AppHarnessError) as info:
        AppClient().keys("Excel")

    assert info.value.kind == "invalid_request"


def test_client_keys_rejects_an_unknown_chord(fake_bridge):
    with pytest.raises(AppHarnessError) as info:
        AppClient().keys("Excel", chord="Hyper+X")

    assert info.value.kind == "invalid_request"
    assert not fake_bridge.action_requests


def test_client_send_keys_accepts_a_chord(fake_bridge):
    AppClient().send_keys("Excel", "Ctrl+A")

    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^a"


def test_client_send_keys_accepts_several_chords(fake_bridge):
    AppClient().send_keys("Excel", ["Ctrl+A", "Enter"])

    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^a{ENTER}"


def test_client_send_keys_preserves_sendkeys_syntax(fake_bridge):
    AppClient().send_keys("Excel", "{ENTER}")

    assert fake_bridge.action_requests[-1]["args"]["keys"] == "{ENTER}"


def test_locator_keys_targets_the_resolved_element(fake_bridge):
    AppClient().locator("Excel", "Button").keys(chord="Ctrl+S")

    request = fake_bridge.action_requests[-1]

    assert request["action"] == "keys"
    assert request["target"]["id"] == 2
    assert request["args"]["keys"] == "^s"


def test_locator_send_keys_targets_the_resolved_element(fake_bridge):
    AppClient().locator("Excel", "Button").send_keys(["Ctrl+A", "Delete"])

    request = fake_bridge.action_requests[-1]

    assert request["action"] == "keys"
    assert request["target"]["id"] == 2
    assert request["args"]["keys"] == "^a{DELETE}"
