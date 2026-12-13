//! Human-readable key chords converted to SendKeys syntax.
//!
//! `action: "keys"` historically needs a SendKeys spec (`^s`, `{ENTER}`).
//! `args.chord` and `args.chords` let a caller write `Ctrl+Shift+S` or
//! `["Ctrl+A", "Delete"]` instead; this module translates them, so every
//! backend keeps receiving the same `args.keys` string.

use crate::protocol::{error_kind, ActionArgs, ErrorInfo};

/// Modifier prefixes, in the order they are emitted.
const MODIFIERS: [(&str, char); 7] = [
    ("ctrl", '^'),
    ("control", '^'),
    ("alt", '!'),
    ("option", '!'),
    ("menu", '!'),
    ("shift", '+'),
    ("meta", '~'),
];

/// Spellings that mean the Windows/meta key.
const META_NAMES: [&str; 4] = ["cmd", "command", "win", "super"];

/// Named keys and the SendKeys token they map to.
const NAMED_KEYS: [(&str, &str); 34] = [
    ("enter", "ENTER"),
    ("return", "ENTER"),
    ("tab", "TAB"),
    ("esc", "ESC"),
    ("escape", "ESC"),
    ("space", "SPACE"),
    ("backspace", "BACKSPACE"),
    ("bs", "BACKSPACE"),
    ("delete", "DELETE"),
    ("del", "DELETE"),
    ("insert", "INSERT"),
    ("ins", "INSERT"),
    ("home", "HOME"),
    ("end", "END"),
    ("pageup", "PGUP"),
    ("pgup", "PGUP"),
    ("pagedown", "PGDN"),
    ("pgdn", "PGDN"),
    ("up", "UP"),
    ("down", "DOWN"),
    ("left", "LEFT"),
    ("right", "RIGHT"),
    ("f1", "F1"),
    ("f2", "F2"),
    ("f3", "F3"),
    ("f4", "F4"),
    ("f5", "F5"),
    ("f6", "F6"),
    ("f7", "F7"),
    ("f8", "F8"),
    ("f9", "F9"),
    ("f10", "F10"),
    ("f11", "F11"),
    ("f12", "F12"),
];

/// Literal symbols that a chord names instead of typing.
const SYMBOL_KEYS: [(&str, char); 4] =
    [("plus", '+'), ("caret", '^'), ("tilde", '~'), ("bang", '!')];

/// Characters SendKeys reads as syntax and therefore needs braced.
const LITERAL_CHARS: [char; 10] = ['+', '^', '~', '!', '(', ')', '{', '}', '[', ']'];

/// Translate one chord such as `Ctrl+Shift+S` into a SendKeys spec.
///
/// # Errors
///
/// `invalid_request` for an empty chord, a modifier without a key, an unknown
/// key name, or a non-printable literal.
pub fn chord_to_sendkeys(chord: &str) -> Result<String, ErrorInfo> {
    let trimmed = chord.trim();

    if trimmed.is_empty() {
        return Err(invalid("chord is empty"));
    }

    let (body, literal_plus) = if trimmed == "+" {
        ("", true)
    } else if let Some(body) = trimmed.strip_suffix("++") {
        (body, true)
    } else {
        (trimmed, false)
    };

    let mut modifiers = String::new();

    if literal_plus {
        for token in body.split('+').filter(|token| !token.trim().is_empty()) {
            modifiers.push(modifier_flag(token)?);
        }

        return Ok(format!("{modifiers}{{+}}"));
    }

    let tokens: Vec<&str> = body.split('+').collect();
    let (key_token, modifier_tokens) = tokens
        .split_last()
        .ok_or_else(|| invalid("chord is empty"))?;
    let key_token = key_token.trim();

    if key_token.is_empty() {
        return Err(invalid(format!("chord '{chord}' has no key")));
    }

    for token in modifier_tokens {
        modifiers.push(modifier_flag(token)?);
    }

    let key = normalize_key(key_token, &modifiers)?;

    Ok(format!("{modifiers}{key}"))
}

/// Translate several chords, concatenated in order.
pub fn chords_to_sendkeys(chords: &[String]) -> Result<String, ErrorInfo> {
    if chords.is_empty() {
        return Err(invalid("chords is empty"));
    }

    let mut spec = String::new();

    for chord in chords {
        spec.push_str(&chord_to_sendkeys(chord)?);
    }

    Ok(spec)
}

/// Effective `args.keys` for a `keys` action.
///
/// Exactly one of `keys`, `chord`, or `chords` may be set; an empty `keys`
/// string counts as absent so a caller can send `{keys: "", chord: "Ctrl+S"}`.
pub fn resolve_keys_spec(args: &ActionArgs) -> Result<Option<String>, ErrorInfo> {
    let keys = args
        .keys
        .as_deref()
        .map(str::trim)
        .filter(|keys| !keys.is_empty());
    let provided = usize::from(keys.is_some())
        + usize::from(args.chord.is_some())
        + usize::from(args.chords.is_some());

    if provided > 1 {
        return Err(invalid(
            "provide only one of args.keys, args.chord, or args.chords",
        ));
    }

    if let Some(keys) = keys {
        return Ok(Some(keys.to_string()));
    }

    if let Some(chord) = args.chord.as_deref() {
        return Ok(Some(chord_to_sendkeys(chord)?));
    }

    if let Some(chords) = args.chords.as_deref() {
        return Ok(Some(chords_to_sendkeys(chords)?));
    }

    Ok(None)
}

fn modifier_flag(token: &str) -> Result<char, ErrorInfo> {
    let name = token.trim().to_ascii_lowercase();

    for (candidate, flag) in MODIFIERS {
        if name == candidate {
            return Ok(flag);
        }
    }

    if META_NAMES.contains(&name.as_str()) {
        return Ok('~');
    }

    Err(invalid(format!(
        "'{token}' is not a modifier; expected ctrl, alt, shift, or meta"
    )))
}

fn normalize_key(token: &str, modifiers: &str) -> Result<String, ErrorInfo> {
    let lowered = token.to_ascii_lowercase();

    if modifier_flag(&lowered).is_ok() {
        return Err(invalid(format!(
            "chord ends with the modifier '{token}'; add a key"
        )));
    }

    for (name, key) in NAMED_KEYS {
        if lowered == name {
            return Ok(format!("{{{key}}}"));
        }
    }

    for (name, symbol) in SYMBOL_KEYS {
        if lowered == name {
            return Ok(format!("{{{symbol}}}"));
        }
    }

    let mut chars = token.chars();
    let (Some(first), None) = (chars.next(), chars.next()) else {
        return Err(invalid(format!("unknown key '{token}'")));
    };

    if first.is_control() || first.is_whitespace() {
        return Err(invalid(format!("key '{token}' is not printable")));
    }

    let has_command_modifier =
        modifiers.contains('^') || modifiers.contains('!') || modifiers.contains('~');
    let character = if has_command_modifier && !modifiers.contains('+') {
        first.to_ascii_lowercase()
    } else {
        first
    };

    if LITERAL_CHARS.contains(&character) {
        return Ok(format!("{{{character}}}"));
    }

    Ok(character.to_string())
}

fn invalid(message: impl Into<String>) -> ErrorInfo {
    ErrorInfo::new(error_kind::INVALID_REQUEST, message)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args() -> ActionArgs {
        ActionArgs::default()
    }

    #[test]
    fn translates_modifiers_and_named_keys() {
        assert_eq!(chord_to_sendkeys("Ctrl+S").unwrap(), "^s");
        assert_eq!(chord_to_sendkeys("ctrl+enter").unwrap(), "^{ENTER}");
        assert_eq!(chord_to_sendkeys("Alt+F4").unwrap(), "!{F4}");
        assert_eq!(chord_to_sendkeys("Shift+Tab").unwrap(), "+{TAB}");
        assert_eq!(chord_to_sendkeys("Meta+Space").unwrap(), "~{SPACE}");
        assert_eq!(
            chord_to_sendkeys("Control+Alt+Delete").unwrap(),
            "^!{DELETE}"
        );
        assert_eq!(chord_to_sendkeys("cmd+k").unwrap(), "~k");
        assert_eq!(chord_to_sendkeys("win+r").unwrap(), "~r");
    }

    #[test]
    fn keeps_uppercase_only_with_shift() {
        assert_eq!(chord_to_sendkeys("Ctrl+Shift+S").unwrap(), "^+S");
        assert_eq!(chord_to_sendkeys("A").unwrap(), "A");
    }

    #[test]
    fn treats_plus_as_a_literal_key() {
        assert_eq!(chord_to_sendkeys("Ctrl++").unwrap(), "^{+}");
        assert_eq!(chord_to_sendkeys("Ctrl+Plus").unwrap(), "^{+}");
        assert_eq!(chord_to_sendkeys("+").unwrap(), "{+}");
    }

    #[test]
    fn braces_sendkeys_syntax_characters() {
        assert_eq!(chord_to_sendkeys("Ctrl+^").unwrap(), "^{^}");
        assert_eq!(chord_to_sendkeys("Alt+!").unwrap(), "!{!}");
        assert_eq!(chord_to_sendkeys("Shift+(").unwrap(), "+{(}");
        assert_eq!(chord_to_sendkeys("Ctrl+Tilde").unwrap(), "^{~}");
        assert_eq!(chord_to_sendkeys("Ctrl+Bang").unwrap(), "^{!}");
        assert_eq!(chord_to_sendkeys("Ctrl+Caret").unwrap(), "^{^}");
    }

    #[test]
    fn maps_every_named_key() {
        let expected = [
            ("return", "{ENTER}"),
            ("esc", "{ESC}"),
            ("backspace", "{BACKSPACE}"),
            ("bs", "{BACKSPACE}"),
            ("del", "{DELETE}"),
            ("ins", "{INSERT}"),
            ("home", "{HOME}"),
            ("end", "{END}"),
            ("pgup", "{PGUP}"),
            ("pgdn", "{PGDN}"),
            ("up", "{UP}"),
            ("down", "{DOWN}"),
            ("left", "{LEFT}"),
            ("right", "{RIGHT}"),
        ];

        for (name, key) in expected {
            assert_eq!(chord_to_sendkeys(name).unwrap(), key);
        }

        for index in 9..=12 {
            assert_eq!(
                chord_to_sendkeys(&format!("f{index}")).unwrap(),
                format!("{{F{index}}}")
            );
        }
    }

    #[test]
    fn concatenates_chord_sequences() {
        let chords = vec!["Ctrl+A".to_string(), "Delete".to_string()];
        assert_eq!(chords_to_sendkeys(&chords).unwrap(), "^a{DELETE}");
        assert_eq!(
            chords_to_sendkeys(&[]).unwrap_err().kind,
            error_kind::INVALID_REQUEST
        );
    }

    #[test]
    fn rejects_empty_modifier_only_and_unknown_chords() {
        for chord in [
            "",
            "   ",
            "Ctrl",
            "Ctrl+Shift",
            "Ctrl+Nope",
            "Ctrl+",
            "Ctrl+ab",
        ] {
            let error = chord_to_sendkeys(chord).unwrap_err();
            assert_eq!(error.kind, error_kind::INVALID_REQUEST, "chord {chord:?}");
        }
    }

    #[test]
    fn resolve_prefers_keys_and_rejects_conflicts() {
        let mut only_chord = args();
        only_chord.chord = Some("Ctrl+S".to_string());
        assert_eq!(
            resolve_keys_spec(&only_chord).unwrap().as_deref(),
            Some("^s")
        );

        let mut only_chords = args();
        only_chords.chords = Some(vec!["Ctrl+A".to_string(), "Backspace".to_string()]);
        assert_eq!(
            resolve_keys_spec(&only_chords).unwrap().as_deref(),
            Some("^a{BACKSPACE}")
        );

        let mut literal = args();
        literal.keys = Some("{ENTER}".to_string());
        assert_eq!(
            resolve_keys_spec(&literal).unwrap().as_deref(),
            Some("{ENTER}")
        );

        let mut empty_keys = args();
        empty_keys.keys = Some(String::new());
        empty_keys.chord = Some("Tab".to_string());
        assert_eq!(
            resolve_keys_spec(&empty_keys).unwrap().as_deref(),
            Some("{TAB}")
        );

        let mut conflict = args();
        conflict.keys = Some("^s".to_string());
        conflict.chord = Some("Ctrl+S".to_string());
        assert_eq!(
            resolve_keys_spec(&conflict).unwrap_err().kind,
            error_kind::INVALID_REQUEST
        );

        let mut chords_conflict = args();
        chords_conflict.chords = Some(vec!["Tab".to_string()]);
        chords_conflict.chord = Some("Tab".to_string());
        assert_eq!(
            resolve_keys_spec(&chords_conflict).unwrap_err().kind,
            error_kind::INVALID_REQUEST
        );

        assert_eq!(resolve_keys_spec(&args()).unwrap(), None);
    }
}
