//! Windowless whole-screen input for the Windows backend.
//!
//! Screen actions never resolve, raise, or activate a window. Pointer events
//! use absolute virtual-desktop coordinates in the same space as
//! [`super::screenshot::capture_full_screen`], normalized against
//! `SM_XVIRTUALSCREEN`, `SM_YVIRTUALSCREEN`, `SM_CXVIRTUALSCREEN`, and
//! `SM_CYVIRTUALSCREEN` by [`super::input::pointer_position_input`]. Keyboard
//! and text events go to the currently focused desktop control.
//!
//! Unlike windowed pointer actions, screen actions leave the pointer at the
//! target coordinate instead of restoring its previous position, because a
//! computer-use caller expects the visible cursor to end where it acted.

use std::thread::sleep;
use std::time::Duration;

use windows::Win32::UI::Input::KeyboardAndMouse::INPUT;

use crate::protocol::{
    error_kind, outcome, ActionArgs, ActionRequest, ActionResult, ErrorInfo, Point, PointerButton,
};
use crate::windows::clipboard::paste_text_via_clipboard;
use crate::windows::input::{self, parse};

/// Perform one windowless action at the current focus or screen coordinates.
pub fn perform(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    match request.action.as_str() {
        "click" | "double_click" | "right_click" => click(request),
        "hover" => hover(request),
        "drag" => drag(request),
        "select" => select(request),
        "scroll" => scroll(request),
        "keys" => keys(request),
        "type_text" | "text" => type_text(request),
        other => Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!("unknown screen action: {other}"),
        )),
    }
}

fn click(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let action = request.action.as_str();
    let point = input::require_point(request, action)?;
    let (default_button, default_count) = match action {
        "right_click" => (PointerButton::Right, 1),
        "double_click" => (PointerButton::Left, 2),
        _ => (PointerButton::Left, 1),
    };
    let button = input::requested_button(request, default_button)?;
    let count = request.args.click_count(default_count);
    let (down, up) = input::button_flags(button);

    input::send_global(&[input::pointer_position_input(point.x, point.y)])?;

    for index in 0..count {
        if index > 0 {
            sleep(Duration::from_millis(45));
        }

        input::send_global(&[input::mouse_input(down, 0), input::mouse_input(up, 0)])?;
    }

    Ok(completed(
        request,
        Some(count.to_string()),
        format!(
            "posted {count} {} click(s) at ({}, {}); pointer left at ({}, {}); synthetic pointer input is not verifiable",
            button.as_str(),
            point.x,
            point.y,
            point.x,
            point.y
        ),
        outcome::POINTER,
    ))
}

fn hover(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let point = input::require_point(request, "hover")?;

    input::send_global(&[input::pointer_position_input(point.x, point.y)])?;

    Ok(completed(
        request,
        None,
        format!(
            "pointer moved to ({}, {}); pointer left at target; hover is not verifiable",
            point.x, point.y
        ),
        outcome::POINTER,
    ))
}

fn select(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let from = input::require_point(request, "select")?;
    let to = required_to_point(&request.args)?;
    let (down, up) = input::button_flags(PointerButton::Left);

    let mut inputs = Vec::with_capacity(8);
    inputs.push(input::pointer_position_input(from.x, from.y));
    inputs.push(input::mouse_input(down, 0));
    inputs.push(input::mouse_input(up, 0));
    input::send_global(&inputs)?;

    sleep(Duration::from_millis(35));

    let mut shift_click = Vec::with_capacity(5);
    input::push_virtual_key(&mut shift_click, parse::vk::SHIFT, false)?;
    shift_click.push(input::pointer_position_input(to.x, to.y));
    shift_click.push(input::mouse_input(down, 0));
    shift_click.push(input::mouse_input(up, 0));
    input::push_virtual_key(&mut shift_click, parse::vk::SHIFT, true)?;
    input::send_global(&shift_click)?;

    Ok(completed(
        request,
        None,
        format!(
            "selected from ({}, {}) to ({}, {}) via click + Shift+Click; synthetic pointer input is not verifiable",
            from.x, from.y, to.x, to.y
        ),
        outcome::POINTER,
    ))
}

fn drag(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let from = input::require_point(request, "drag")?;
    let to = required_to_point(&request.args)?;
    let button = input::requested_button(request, PointerButton::Left)?;
    let duration = request.args.drag_duration();
    let (points, pause) = input::drag_steps(from, to, duration);
    let (down, up) = input::button_flags(button);

    input::send_global(&[input::pointer_position_input(from.x, from.y)])?;
    input::send_global(&[input::mouse_input(down, 0)])?;

    let mut move_error = None;

    for point in points {
        if let Err(error) = input::send_global(&[input::pointer_position_input(point.x, point.y)]) {
            move_error = Some(error);
            break;
        }

        sleep(pause);
    }

    if let Err(error) = input::send_global(&[input::mouse_input(up, 0)]) {
        if move_error.is_none() {
            move_error = Some(error);
        }
    }

    if let Some(error) = move_error {
        return Err(error);
    }

    Ok(completed(
        request,
        None,
        format!(
            "dragged {} from ({}, {}) to ({}, {}) in {duration} ms; pointer left at ({}, {}); synthetic pointer input is not verifiable",
            button.as_str(),
            from.x,
            from.y,
            to.x,
            to.y,
            to.x,
            to.y
        ),
        outcome::POINTER,
    ))
}

fn scroll(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let direction = required_direction(&request.args)?;
    let amount = request
        .args
        .amount
        .unwrap_or(input::DEFAULT_SCROLL_AMOUNT)
        .clamp(1, input::MAX_SCROLL_AMOUNT);
    let wheel = input::wheel_input(&direction, amount)?;
    let anchor = request.args.point;

    if let Some(point) = anchor {
        input::send_global(&[input::pointer_position_input(point.x, point.y)])?;
    }

    input::send_global(&[wheel])?;

    let message = match anchor {
        Some(point) => format!(
            "scrolled {direction} {amount} notch(es) at ({}, {}); pointer left at ({}, {}); synthetic wheel input is not verifiable",
            point.x, point.y, point.x, point.y
        ),
        None => format!(
            "scrolled {direction} {amount} notch(es) at the current pointer position; synthetic wheel input is not verifiable"
        ),
    };

    Ok(completed(
        request,
        Some(amount.to_string()),
        message,
        outcome::POINTER,
    ))
}

fn keys(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let specification = required_keys(&request.args)?;
    let steps = parse::parse_keys(specification)
        .map_err(|message| ErrorInfo::new(error_kind::INVALID_REQUEST, message))?;
    let mut events: Vec<INPUT> = Vec::new();

    for step in &steps {
        input::push_step(&mut events, step)?;
    }

    let key_count = steps.len();
    input::send_global(&events)?;

    Ok(completed(
        request,
        Some(key_count.to_string()),
        format!(
            "sent {key_count} global keypress(es) to the focused control; synthetic keystrokes are not verifiable"
        ),
        outcome::KEYSTROKE,
    ))
}

fn type_text(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    const KEY_DELAY: Duration = Duration::from_millis(12);

    let text = required_text(&request.args, request.action.as_str())?;
    let characters = text.chars().count();

    if characters > 1 && paste_text_via_clipboard(&text).unwrap_or(false) {
        return Ok(completed(
            request,
            Some(characters.to_string()),
            format!(
                "pasted {characters} character(s) into the focused control via clipboard; synthetic input is not verifiable"
            ),
            outcome::KEYSTROKE,
        ));
    }
    let mut events: Vec<INPUT> = Vec::with_capacity(2);
    let mut chars = text.chars().peekable();

    while let Some(character) = chars.next() {
        let virtual_key = match character {
            '\r' if chars.peek() == Some(&'\n') => continue,
            '\r' | '\n' => Some(parse::vk::ENTER),
            '\t' => Some(parse::vk::TAB),
            _ => None,
        };

        if let Some(key) = virtual_key {
            push_virtual_key_step(&mut events, key)?;
            flush_events(&mut events, Some(KEY_DELAY))?;
            continue;
        }

        // Send one UTF-16 code unit per SendInput call with a short pause so
        // async WinUI 3 / TSF input queues never drop or repeat characters.
        let mut units = [0u16; 2];

        for unit in character.encode_utf16(&mut units) {
            input::push_unicode(&mut events, *unit, false);
            input::push_unicode(&mut events, *unit, true);
            flush_events(&mut events, Some(KEY_DELAY))?;
        }
    }

    Ok(completed(
        request,
        Some(characters.to_string()),
        format!(
            "typed {characters} character(s) into the focused control; synthetic keystrokes are not verifiable"
        ),
        outcome::KEYSTROKE,
    ))
}

fn flush_events(events: &mut Vec<INPUT>, delay: Option<Duration>) -> Result<(), ErrorInfo> {
    if events.is_empty() {
        return Ok(());
    }

    input::send_global(events)?;
    events.clear();

    if let Some(duration) = delay {
        sleep(duration);
    }

    Ok(())
}

fn push_virtual_key_step(events: &mut Vec<INPUT>, key: u16) -> Result<(), ErrorInfo> {
    let step = parse::KeyStep {
        modifiers: parse::Modifiers::default(),
        base: parse::KeyBase::Virtual(key),
    };

    input::push_step(events, &step)
}

fn completed(
    request: &ActionRequest,
    value: Option<String>,
    message: String,
    action_outcome: &str,
) -> ActionResult {
    ActionResult {
        action: request.action.clone(),
        delivered: true,
        verified: false,
        uncertain: false,
        value,
        message: Some(message),
        outcome: Some(action_outcome.to_string()),
    }
}

fn required_to_point(args: &ActionArgs) -> Result<Point, ErrorInfo> {
    args.to_point
        .ok_or_else(|| ErrorInfo::invalid("drag requires args.to_point for the destination"))
}

fn required_direction(args: &ActionArgs) -> Result<String, ErrorInfo> {
    let direction = args
        .direction
        .as_deref()
        .map(str::trim)
        .filter(|direction| !direction.is_empty())
        .ok_or_else(|| {
            ErrorInfo::invalid("scroll requires args.direction (up, down, left, or right)")
        })?;

    Ok(direction.to_ascii_lowercase())
}

fn required_keys(args: &ActionArgs) -> Result<&str, ErrorInfo> {
    args.keys
        .as_deref()
        .filter(|keys| !keys.is_empty())
        .ok_or_else(|| ErrorInfo::invalid("keys requires args.keys"))
}

fn required_text<'a>(args: &'a ActionArgs, action: &str) -> Result<&'a str, ErrorInfo> {
    args.text
        .as_deref()
        .ok_or_else(|| ErrorInfo::invalid(format!("{action} requires args.text")))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(action: &str) -> ActionRequest {
        ActionRequest {
            window: String::new(),
            action: action.to_string(),
            target: None,
            args: ActionArgs::default(),
        }
    }

    #[test]
    fn pointer_actions_require_a_point() {
        for action in ["click", "double_click", "right_click", "hover"] {
            let error = perform(&request(action)).unwrap_err();
            assert_eq!(error.kind, error_kind::INVALID_REQUEST, "{action}");
            assert!(error.message.contains("args.point"), "{action}: {error}");
        }
    }

    #[test]
    fn drag_requires_point_and_to_point() {
        let missing_from = perform(&request("drag")).unwrap_err();
        assert_eq!(missing_from.kind, error_kind::INVALID_REQUEST);
        assert!(missing_from.message.contains("args.point"));

        let mut only_from = request("drag");
        only_from.args.point = Some(Point { x: 10, y: 20 });
        let missing_to = perform(&only_from).unwrap_err();
        assert_eq!(missing_to.kind, error_kind::INVALID_REQUEST);
        assert!(missing_to.message.contains("args.to_point"));
    }

    #[test]
    fn scroll_requires_direction_and_rejects_unknown_directions() {
        for direction in [None, Some(""), Some("   ")] {
            let mut request = request("scroll");
            request.args.direction = direction.map(str::to_string);
            let error = perform(&request).unwrap_err();
            assert_eq!(error.kind, error_kind::INVALID_REQUEST);
            assert!(error.message.contains("args.direction"));
        }

        let mut invalid = request("scroll");
        invalid.args.direction = Some("sideways".to_string());
        let error = perform(&invalid).unwrap_err();
        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
        assert!(error.message.contains("unsupported scroll direction"));

        assert_eq!(
            required_direction(&ActionArgs {
                direction: Some(" DOWN ".to_string()),
                ..Default::default()
            })
            .unwrap(),
            "down"
        );
    }

    #[test]
    fn keys_and_text_require_their_payloads() {
        let missing_keys = perform(&request("keys")).unwrap_err();
        assert_eq!(missing_keys.kind, error_kind::INVALID_REQUEST);
        assert!(missing_keys.message.contains("args.keys"));

        let mut empty_keys = request("keys");
        empty_keys.args.keys = Some(String::new());
        assert_eq!(
            perform(&empty_keys).unwrap_err().kind,
            error_kind::INVALID_REQUEST
        );

        let mut invalid_keys = request("keys");
        invalid_keys.args.keys = Some("{NOPE}".to_string());
        assert_eq!(
            perform(&invalid_keys).unwrap_err().kind,
            error_kind::INVALID_REQUEST
        );

        for action in ["type_text", "text"] {
            let error = perform(&request(action)).unwrap_err();
            assert_eq!(error.kind, error_kind::INVALID_REQUEST, "{action}");
            assert!(error.message.contains("args.text"), "{action}: {error}");
        }
    }

    #[test]
    fn unknown_screen_actions_are_invalid() {
        let error = perform(&request("levitate")).unwrap_err();
        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
        assert!(error.message.contains("unknown screen action"));
    }
}
