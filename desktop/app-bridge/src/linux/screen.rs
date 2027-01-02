use crate::protocol::{outcome, ActionRequest, ActionResult, ErrorInfo, Point, PointerButton};

use super::input::InputEnvironment;
use super::{input_result, LinuxBackend, DEFAULT_SCROLL_NOTCHES};

pub(super) fn perform(
    backend: &LinuxBackend,
    request: &ActionRequest,
) -> Result<ActionResult, ErrorInfo> {
    let action = parse_screen_action(request)?;
    backend.run_screen_action(action, &InputEnvironment::current())
}

#[derive(Debug)]
pub(super) enum ScreenAction {
    Pointer {
        action: String,
        point: Point,
        button: PointerButton,
        count: u32,
    },
    Drag {
        point: Point,
        to_point: Point,
        button: PointerButton,
        duration_ms: u64,
    },
    Scroll {
        direction: String,
        amount: i32,
        point: Option<Point>,
    },
    Keys {
        keys: String,
    },
    Text {
        action: String,
        text: String,
    },
}

impl LinuxBackend {
    pub(super) fn run_screen_action(
        &self,
        action: ScreenAction,
        environment: &InputEnvironment,
    ) -> Result<ActionResult, ErrorInfo> {
        if let Some(error) = environment.screen_action_block() {
            return Err(error);
        }

        match action {
            ScreenAction::Pointer {
                action,
                point,
                button,
                count,
            } => self.run_screen_pointer(action, point, button, count),
            ScreenAction::Drag {
                point,
                to_point,
                button,
                duration_ms,
            } => self.run_screen_drag(point, to_point, button, duration_ms),
            ScreenAction::Scroll {
                direction,
                amount,
                point,
            } => self.run_screen_scroll(direction, amount, point),
            ScreenAction::Keys { keys } => self.run_screen_keys(keys),
            ScreenAction::Text { action, text } => self.run_screen_text(action, text),
        }
    }

    fn run_screen_pointer(
        &self,
        action: String,
        point: Point,
        button: PointerButton,
        count: u32,
    ) -> Result<ActionResult, ErrorInfo> {
        let events = self.with_input(|input| {
            if action == "hover" {
                input.move_to(point.x, point.y)
            } else {
                input.click_at(point.x, point.y, button, count)
            }
        })?;
        let message = if action == "hover" {
            format!("moved the pointer to ({}, {}) with XTEST", point.x, point.y)
        } else {
            format!(
                "posted {count} {} click(s) at ({}, {}) with XTEST",
                button.as_str(),
                point.x,
                point.y
            )
        };

        Ok(input_result(&action, outcome::POINTER, events, message))
    }

    fn run_screen_drag(
        &self,
        point: Point,
        to_point: Point,
        button: PointerButton,
        duration_ms: u64,
    ) -> Result<ActionResult, ErrorInfo> {
        let events = self.with_input(|input| input.drag(point, to_point, button, duration_ms))?;
        let message = format!(
            "dragged {} from ({}, {}) to ({}, {}) with XTEST",
            button.as_str(),
            point.x,
            point.y,
            to_point.x,
            to_point.y
        );

        Ok(input_result("drag", outcome::POINTER, events, message))
    }

    fn run_screen_scroll(
        &self,
        direction: String,
        amount: i32,
        point: Option<Point>,
    ) -> Result<ActionResult, ErrorInfo> {
        let events = self.with_input(|input| {
            let mut events = 0u32;

            if let Some(point) = point {
                events += input.move_to(point.x, point.y)?;
            }

            events += input.scroll(&direction, amount)?;

            Ok(events)
        })?;
        let message = match point {
            Some(point) => format!(
                "scrolled {direction} at ({}, {}) with XTEST",
                point.x, point.y
            ),
            None => format!("scrolled {direction} at the current pointer with XTEST"),
        };

        Ok(input_result("scroll", outcome::POINTER, events, message))
    }

    fn run_screen_keys(&self, keys: String) -> Result<ActionResult, ErrorInfo> {
        let events = self.with_input(|input| input.send_keys(&keys))?;
        let message = format!("sent {events} XTEST key events to the focused window");

        Ok(input_result("keys", outcome::KEYSTROKE, events, message))
    }

    fn run_screen_text(&self, action: String, text: String) -> Result<ActionResult, ErrorInfo> {
        let events = self.with_input(|input| input.send_text(&text))?;
        let message = format!(
            "typed {} character(s) with XTEST into the focused window",
            text.chars().count()
        );

        Ok(input_result(&action, outcome::KEYSTROKE, events, message))
    }
}

pub(super) fn parse_screen_action(request: &ActionRequest) -> Result<ScreenAction, ErrorInfo> {
    let action = request.action.as_str();

    match action {
        "click" | "double_click" | "right_click" | "hover" => parse_pointer_action(request, action),
        "drag" => parse_drag_action(request),
        "scroll" => parse_scroll_action(request),
        "keys" => parse_keys_action(request),
        "type_text" | "text" => parse_text_action(request, action),
        other => Err(ErrorInfo::invalid(format!(
            "unknown screen action: {other}"
        ))),
    }
}

fn parse_pointer_action(request: &ActionRequest, action: &str) -> Result<ScreenAction, ErrorInfo> {
    let point = request
        .args
        .point
        .ok_or_else(|| ErrorInfo::invalid(format!("{action} requires args.point")))?;
    let explicit_button = request
        .args
        .button
        .as_deref()
        .map(str::trim)
        .is_some_and(|name| !name.is_empty());
    let button = if explicit_button {
        request.args.pointer_button()?
    } else if action == "right_click" {
        PointerButton::Right
    } else {
        PointerButton::Left
    };
    let default_count = if action == "double_click" { 2 } else { 1 };
    let count = request.args.click_count(default_count);

    Ok(ScreenAction::Pointer {
        action: action.to_string(),
        point,
        button,
        count,
    })
}

fn parse_drag_action(request: &ActionRequest) -> Result<ScreenAction, ErrorInfo> {
    let point = request
        .args
        .point
        .ok_or_else(|| ErrorInfo::invalid("drag requires args.point"))?;
    let to_point = request
        .args
        .to_point
        .ok_or_else(|| ErrorInfo::invalid("drag requires args.to_point"))?;
    let button = request.args.pointer_button()?;

    Ok(ScreenAction::Drag {
        point,
        to_point,
        button,
        duration_ms: request.args.drag_duration(),
    })
}

fn parse_scroll_action(request: &ActionRequest) -> Result<ScreenAction, ErrorInfo> {
    let direction = request
        .args
        .direction
        .clone()
        .unwrap_or_else(|| "down".to_string());
    validate_scroll_direction(&direction)?;
    let amount = request.args.amount.unwrap_or(DEFAULT_SCROLL_NOTCHES);

    Ok(ScreenAction::Scroll {
        direction,
        amount,
        point: request.args.point,
    })
}

fn parse_keys_action(request: &ActionRequest) -> Result<ScreenAction, ErrorInfo> {
    let keys = request.args.keys.clone().ok_or_else(|| {
        ErrorInfo::invalid("keys requires args.keys with a tmux-style key specification")
    })?;

    if keys.is_empty() {
        return Err(ErrorInfo::invalid(
            "keys is empty; pass a tmux-style specification such as '^s' or '{ENTER}'",
        ));
    }

    Ok(ScreenAction::Keys { keys })
}

fn parse_text_action(request: &ActionRequest, action: &str) -> Result<ScreenAction, ErrorInfo> {
    let text = request
        .args
        .text
        .clone()
        .ok_or_else(|| ErrorInfo::invalid(format!("{action} requires args.text")))?;

    if text.is_empty() {
        return Err(ErrorInfo::invalid(format!(
            "{action} requires non-empty args.text"
        )));
    }

    Ok(ScreenAction::Text {
        action: action.to_string(),
        text,
    })
}

fn validate_scroll_direction(direction: &str) -> Result<(), ErrorInfo> {
    match direction.to_ascii_lowercase().as_str() {
        "up" | "down" | "left" | "right" => Ok(()),
        other => Err(ErrorInfo::invalid(format!(
            "unsupported scroll direction '{other}'; expected up, down, left, or right"
        ))),
    }
}
