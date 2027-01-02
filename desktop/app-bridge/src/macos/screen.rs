use crate::protocol::error_kind::NO_PERMISSION;
use crate::protocol::{outcome, ActionRequest, ActionResult, ErrorInfo, Point, PointerButton};

use super::{completed, input, permissions, requested_button};

const DEFAULT_SCREEN_SCROLL_AMOUNT: i32 = 3;

pub(super) fn perform(request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
    let plan = plan_screen_action(request)?;
    ensure_screen_input_allowed()?;
    execute_screen_action(request, plan)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) enum ScreenActionPlan {
    Click {
        point: Point,
        button: PointerButton,
        count: u32,
    },
    Hover {
        point: Point,
    },
    Drag {
        from: Point,
        to: Point,
        button: PointerButton,
        duration_ms: u64,
    },
    Scroll {
        point: Option<Point>,
        direction: String,
        amount: i32,
    },
    Keys {
        keys: String,
    },
    Text {
        text: String,
    },
}

pub(super) fn plan_screen_action(request: &ActionRequest) -> Result<ScreenActionPlan, ErrorInfo> {
    let action = request.action.to_ascii_lowercase();

    match action.as_str() {
        "click" | "double_click" | "right_click" | "hover" => plan_pointer_action(request, &action),
        "drag" => plan_drag_action(request),
        "scroll" => plan_scroll_action(request),
        "keys" => plan_keys_action(request),
        "type_text" | "text" => plan_text_action(request, &action),
        other => Err(ErrorInfo::invalid(format!(
            "unknown screen action: {other}"
        ))),
    }
}

fn plan_pointer_action(
    request: &ActionRequest,
    action: &str,
) -> Result<ScreenActionPlan, ErrorInfo> {
    let point = request
        .args
        .point
        .ok_or_else(|| ErrorInfo::invalid(format!("{action} requires point")))?;
    let default_button = if action == "right_click" {
        PointerButton::Right
    } else {
        PointerButton::Left
    };
    let button = requested_button(request, default_button)?;

    if action == "hover" {
        return Ok(ScreenActionPlan::Hover { point });
    }

    let default_count = if action == "double_click" { 2 } else { 1 };
    let count = request.args.click_count(default_count);
    Ok(ScreenActionPlan::Click {
        point,
        button,
        count,
    })
}

fn plan_drag_action(request: &ActionRequest) -> Result<ScreenActionPlan, ErrorInfo> {
    let from = request
        .args
        .point
        .ok_or_else(|| ErrorInfo::invalid("drag requires point"))?;
    let to = request
        .args
        .to_point
        .ok_or_else(|| ErrorInfo::invalid("drag requires to_point"))?;
    let button = requested_button(request, PointerButton::Left)?;
    Ok(ScreenActionPlan::Drag {
        from,
        to,
        button,
        duration_ms: request.args.drag_duration(),
    })
}

fn plan_scroll_action(request: &ActionRequest) -> Result<ScreenActionPlan, ErrorInfo> {
    let direction = request
        .args
        .direction
        .as_deref()
        .unwrap_or("down")
        .trim()
        .to_ascii_lowercase();
    input::validate_scroll_direction(&direction)?;
    Ok(ScreenActionPlan::Scroll {
        point: request.args.point,
        direction,
        amount: request.args.amount.unwrap_or(DEFAULT_SCREEN_SCROLL_AMOUNT),
    })
}

fn plan_keys_action(request: &ActionRequest) -> Result<ScreenActionPlan, ErrorInfo> {
    let keys = request
        .args
        .keys
        .as_deref()
        .ok_or_else(|| ErrorInfo::invalid("keys requires keys"))?;
    let steps = input::parse::parse_keys(keys).map_err(ErrorInfo::invalid)?;
    if steps.is_empty() {
        return Err(ErrorInfo::invalid("keys is empty"));
    }

    Ok(ScreenActionPlan::Keys {
        keys: keys.to_string(),
    })
}

fn plan_text_action(request: &ActionRequest, action: &str) -> Result<ScreenActionPlan, ErrorInfo> {
    let text = request
        .args
        .text
        .as_deref()
        .ok_or_else(|| ErrorInfo::invalid(format!("{action} requires text")))?;
    if text.is_empty() {
        return Err(ErrorInfo::invalid(format!(
            "{action} requires non-empty text"
        )));
    }

    Ok(ScreenActionPlan::Text {
        text: text.to_string(),
    })
}

fn ensure_screen_input_allowed() -> Result<(), ErrorInfo> {
    if permissions::accessibility_trusted() && permissions::post_event_access_granted() {
        return Ok(());
    }

    Err(ErrorInfo::new(
        NO_PERMISSION,
        "whole-screen input requires Accessibility permission; grant it in System Settings > Privacy & Security > Accessibility (and enable Input Monitoring if macOS requests it)",
    ))
}

fn execute_screen_action(
    request: &ActionRequest,
    plan: ScreenActionPlan,
) -> Result<ActionResult, ErrorInfo> {
    match plan {
        ScreenActionPlan::Click {
            point,
            button,
            count,
        } => execute_click(request, point, button, count),
        ScreenActionPlan::Hover { point } => execute_hover(request, point),
        ScreenActionPlan::Drag {
            from,
            to,
            button,
            duration_ms,
        } => execute_drag(request, from, to, button, duration_ms),
        ScreenActionPlan::Scroll {
            point,
            direction,
            amount,
        } => execute_scroll(request, point, &direction, amount),
        ScreenActionPlan::Keys { keys } => execute_keys(request, &keys),
        ScreenActionPlan::Text { text } => execute_text(request, &text),
    }
}

fn execute_click(
    request: &ActionRequest,
    point: Point,
    button: PointerButton,
    count: u32,
) -> Result<ActionResult, ErrorInfo> {
    let posted = input::click_at_global(point.x, point.y, button, count)?;
    Ok(completed(
        &request.action,
        outcome::POINTER,
        false,
        None,
        Some(format!(
            "posted {posted} global {} click event(s) at ({}, {}); pointer left at target; not verified",
            button.as_str(),
            point.x,
            point.y
        )),
    ))
}

fn execute_hover(request: &ActionRequest, point: Point) -> Result<ActionResult, ErrorInfo> {
    input::move_to_global(point.x, point.y)?;
    Ok(completed(
        &request.action,
        outcome::POINTER,
        false,
        None,
        Some(format!(
            "moved the global pointer to ({}, {}); not verified",
            point.x, point.y
        )),
    ))
}

fn execute_drag(
    request: &ActionRequest,
    from: Point,
    to: Point,
    button: PointerButton,
    duration_ms: u64,
) -> Result<ActionResult, ErrorInfo> {
    let posted = input::drag_global(from, to, button, duration_ms)?;
    Ok(completed(
        &request.action,
        outcome::POINTER,
        false,
        None,
        Some(format!(
            "posted {posted} global drag event(s) from ({}, {}) to ({}, {}); pointer left at destination; not verified",
            from.x, from.y, to.x, to.y
        )),
    ))
}

fn execute_scroll(
    request: &ActionRequest,
    point: Option<Point>,
    direction: &str,
    amount: i32,
) -> Result<ActionResult, ErrorInfo> {
    let posted = input::scroll_wheel_global(point, direction, amount)?;
    let location = match point {
        Some(point) => format!("at ({}, {})", point.x, point.y),
        None => "at the current pointer".to_string(),
    };
    Ok(completed(
        &request.action,
        outcome::POINTER,
        false,
        None,
        Some(format!(
            "posted {posted} global scroll wheel event(s) {direction} amount {amount} {location}; not verified"
        )),
    ))
}

fn execute_keys(request: &ActionRequest, keys: &str) -> Result<ActionResult, ErrorInfo> {
    let posted = input::post_key_events_global(keys)?;
    Ok(completed(
        &request.action,
        outcome::KEYSTROKE,
        false,
        None,
        Some(format!(
            "posted {posted} global key event(s) to the focused application; not verified"
        )),
    ))
}

fn execute_text(request: &ActionRequest, text: &str) -> Result<ActionResult, ErrorInfo> {
    let posted = input::type_text_global(text)?;
    Ok(completed(
        &request.action,
        outcome::KEYSTROKE,
        false,
        None,
        Some(format!(
            "posted {posted} global text event(s) to the focused application; not verified"
        )),
    ))
}
