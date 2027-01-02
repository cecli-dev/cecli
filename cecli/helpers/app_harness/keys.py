"""Human-readable key chords translated to the bridge's SendKeys syntax.

``chord_to_sendkeys`` accepts ``Ctrl+A``, ``Alt+F4`` or ``Cmd+Shift+S`` and
returns the ``^a`` / ``!{F4}`` / ``~+s`` string the bridge already understands.
"""

from __future__ import annotations

import re
from typing import Sequence

_FUNCTION_KEY = re.compile(r"^f([1-9]|1[0-9]|2[0-4])$")
_SENDKEYS_SPECIALS = "^!+~%(){}[]"
_MODIFIER_ALIASES = {
    "ctrl": "^",
    "control": "^",
    "ctl": "^",
    "^": "^",
    "shift": "+",
    "shift": "+",
    "+": "+",
    "alt": "!",
    "option": "!",
    "opt": "!",
    "!": "!",
    "cmd": "~",
    "command": "~",
    "meta": "~",
    "win": "~",
    "windows": "~",
    "super": "~",
    "~": "~",
}
_NAMED_KEYS = {
    "enter": "{ENTER}",
    "return": "{ENTER}",
    "escape": "{ESC}",
    "esc": "{ESC}",
    "tab": "{TAB}",
    "backspace": "{BACKSPACE}",
    "back": "{BACKSPACE}",
    "bspace": "{BACKSPACE}",
    "delete": "{DELETE}",
    "del": "{DELETE}",
    "insert": "{INSERT}",
    "ins": "{INSERT}",
    "home": "{HOME}",
    "end": "{END}",
    "pageup": "{PGUP}",
    "pgup": "{PGUP}",
    "pagedown": "{PGDN}",
    "pgdn": "{PGDN}",
    "space": "{SPACE}",
    "spacebar": "{SPACE}",
    "up": "{UP}",
    "down": "{DOWN}",
    "left": "{LEFT}",
    "right": "{RIGHT}",
    "arrowup": "{UP}",
    "arrowdown": "{DOWN}",
    "arrowleft": "{LEFT}",
    "arrowright": "{RIGHT}",
    "printscreen": "{PRTSC}",
    "prtsc": "{PRTSC}",
    "pause": "{PAUSE}",
    "capslock": "{CAPSLOCK}",
    "numlock": "{NUMLOCK}",
    "scrolllock": "{SCROLLLOCK}",
    "apps": "{APPS}",
    "menu": "{APPS}",
}
_LITERAL_ALIASES = {
    "plus": "+",
    "minus": "-",
    "dash": "-",
    "equal": "=",
    "equals": "=",
    "comma": ",",
    "period": ".",
    "dot": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "backtick": "`",
}


def chord_to_sendkeys(chord: str) -> str:
    """Translate one human-readable chord such as ``Ctrl+Shift+S``."""

    if not isinstance(chord, str) or not chord.strip():
        raise ValueError("chord must not be empty")

    parts = _split_chord(chord)
    *modifier_tokens, key_token = parts
    prefix: list[str] = []

    for token in modifier_tokens:
        modifier = _MODIFIER_ALIASES.get(token.casefold())

        if modifier is None:
            raise ValueError(f"unknown modifier {token!r} in chord {chord!r}")

        if modifier not in prefix:
            prefix.append(modifier)

    if not key_token:
        raise ValueError(f"chord {chord!r} has modifiers but no key")

    return "".join(prefix) + _key_sendkeys(key_token, bool(prefix))


def chords_to_sendkeys(chords: Sequence[str]) -> str:
    """Translate several chords and join them in the order given."""

    if isinstance(chords, str) or not isinstance(chords, (list, tuple)):
        raise ValueError("chords must be a sequence of chord strings")

    if not chords:
        raise ValueError("chords must not be empty")

    return "".join(chord_to_sendkeys(chord) for chord in chords)


def normalize_keys_spec(
    keys: str | None = None,
    *,
    chord: str | None = None,
    chords: Sequence[str] | None = None,
) -> str:
    """Validate that exactly one key specification was given and return it."""

    provided = sum(value is not None for value in (keys, chord, chords))

    if provided != 1:
        raise ValueError("provide exactly one of keys, chord or chords")

    if keys is not None:
        if not isinstance(keys, str) or not keys.strip():
            raise ValueError("keys must not be empty")

        return keys

    if chord is not None:
        return chord_to_sendkeys(chord)

    return chords_to_sendkeys(chords or [])


def canonicalize_sendkeys(spec: str) -> str:
    """Normalize human-readable chords and ``{ALIAS}`` tokens into canonical SendKeys syntax."""

    text = spec.strip()

    if not text:
        return spec

    prefixed_named = re.fullmatch(r"([\^!+~%]+)([A-Za-z][A-Za-z0-9]+)", text)

    if prefixed_named is not None:
        mods, key_name = prefixed_named.groups()
        folded = key_name.casefold()

        if folded in _NAMED_KEYS:
            return mods + _NAMED_KEYS[folded]

        if _FUNCTION_KEY.match(folded):
            return mods + "{" + folded.upper() + "}"

    if text.startswith(("^", "!", "+", "~", "%")) or "{" in text or "}" in text:
        return re.sub(
            r"\{([^{}]+)\}",
            lambda match: _NAMED_KEYS.get(match.group(1).strip().casefold(), match.group(0)),
            spec,
        )

    try:
        return chord_to_sendkeys(text)
    except ValueError:
        return spec


def _split_chord(chord: str) -> list[str]:
    """Split on ``+`` while letting a trailing ``+`` mean the plus key."""

    text = chord.strip()

    if text == "+":
        return ["+"]

    if text.endswith("++"):
        head = text[:-2].strip()
        modifiers = [part.strip() for part in head.split("+")] if head else []

        return modifiers + ["+"]

    return [part.strip() for part in text.split("+")]


def _key_sendkeys(token: str, is_modified: bool) -> str:
    """Translate the non-modifier part of a chord."""

    name = token.casefold()

    if name in _NAMED_KEYS:
        return _NAMED_KEYS[name]

    if _FUNCTION_KEY.match(name):
        return "{" + name.upper() + "}"

    if name in _LITERAL_ALIASES:
        return _key_sendkeys(_LITERAL_ALIASES[name], is_modified)

    if len(token) == 1:
        if token == " ":
            return "{SPACE}"

        if token in _SENDKEYS_SPECIALS:
            return "{" + token + "}"

        if is_modified and token.isalpha():
            return token.lower()

        return token

    raise ValueError(f"unknown key name {token!r}")
