//! Windows backend: window enumeration, UI Automation, input, and screenshots.
//!
//! Owned by the Windows team. T5 implements enumeration, state, windows, and
//! doctor. UIA snapshots, actions, input, and screenshots land in later tasks.

#[cfg(windows)]
pub mod actions;
#[cfg(windows)]
mod clipboard;
#[cfg(windows)]
pub mod element;
#[cfg(windows)]
pub mod enumerate;
#[cfg(windows)]
pub mod input;
#[cfg(windows)]
pub mod screen;
#[cfg(windows)]
pub mod screenshot;
#[cfg(windows)]
pub mod uia;
use crate::protocol::{
    ActionRequest, ActionResult, DoctorReport, ErrorInfo, Health, LaunchRequest, LaunchResult,
    ScreenshotMetadata, ScreenshotRequest, Snapshot, SnapshotRequest, WindowInfo,
};
use std::sync::{Mutex, Once};

use crate::Backend;

/// Windows backend handle.
#[derive(Debug, Default)]
pub struct WindowsBackend {
    snapshot_cache: Mutex<Option<uia::UiaSnapshotCache>>,
}

impl WindowsBackend {
    /// Create a backend bound to this process.
    pub fn new() -> Self {
        enable_dpi_awareness();

        Self {
            snapshot_cache: Mutex::new(None),
        }
    }

    fn close_action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        let window = enumerate::resolve_window(&request.window)?;
        let verified = input::close_window(&window)?;

        Ok(ActionResult {
            action: "close".to_string(),
            delivered: true,
            verified,
            uncertain: false,
            value: None,
            message: None,
            outcome: Some(crate::protocol::outcome::NONE.to_string()),
        })
    }
}

impl Backend for WindowsBackend {
    fn name(&self) -> &'static str {
        "windows-uia"
    }

    fn platform(&self) -> &'static str {
        "windows"
    }

    fn capabilities(&self) -> Vec<String> {
        [
            "windows",
            "snapshot",
            "action",
            "screen_action",
            "screenshot",
            "doctor",
            "uia",
            "cell_at",
            "scroll_to",
            "dialogs",
            "launch",
            "close",
        ]
        .iter()
        .map(|value| (*value).to_string())
        .collect()
    }

    fn health(&self) -> Health {
        if enumerate::probe_enumeration() {
            Health::Ready
        } else {
            Health::Degraded
        }
    }

    fn doctor(&self) -> DoctorReport {
        DoctorReport {
            platform: self.platform().to_string(),
            backend: self.name().to_string(),
            health: self.health(),
            checks: {
                let mut checks = enumerate::doctor_checks();
                checks.push(uia::doctor_check());
                checks
            },
            notes: vec![
                "Windows needs no accessibility or screen-recording grant for this backend."
                    .to_string(),
            ],
            ..Default::default()
        }
    }

    fn windows(&self) -> Result<Vec<WindowInfo>, ErrorInfo> {
        enumerate::enumerate_windows()
    }

    fn snapshot(&self, request: &SnapshotRequest) -> Result<Snapshot, ErrorInfo> {
        let window = enumerate::resolve_window(&request.window)?;
        let outcome = uia::snapshot_with_cache(&window, request)?;
        *self
            .snapshot_cache
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(outcome.cache);
        Ok(outcome.snapshot)
    }

    fn action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        let action = request.action.as_str();
        let explicit = matches!(action, "activate" | "focus");
        let foreground = request.args.delivery_mode.is_foreground();
        let target = enumerate::resolve_window(&request.window).ok();
        let mut front_failed = false;

        if foreground && !explicit {
            front_failed = !target.as_ref().is_some_and(input::bring_to_front);
        }

        let background = if explicit || foreground {
            None
        } else {
            Some(input::ForegroundGuard::capture(target.as_ref()))
        };

        let mut result = match action {
            "keys" | "scroll" | "focus" | "activate" => input::perform(self, request),
            "click" | "double_click" | "right_click" | "hover" if request.args.point.is_some() => {
                input::perform(self, request)
            }
            "drag" => input::perform(self, request),
            "close" => self.close_action(request),
            _ => actions::perform(self, request),
        };

        if foreground && !explicit && front_failed {
            if let Ok(action_result) = result.as_mut() {
                append_note(
                    action_result,
                    "could not bring the target window to the front",
                );
            }
        }

        if let Some(mut guard) = background {
            if !guard.finish() {
                if let Ok(action_result) = result.as_mut() {
                    append_note(
                        action_result,
                        "the previous foreground window could not be restored",
                    );
                }
            }
        }

        result
    }
    fn screen_action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        screen::perform(request)
    }

    fn screenshot(&self, request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo> {
        if request.full_screen {
            return screenshot::capture_full_screen();
        }

        let window = enumerate::resolve_window(&request.window)?;
        screenshot::capture(&window)
    }

    fn screenshot_rgba(
        &self,
        request: &ScreenshotRequest,
    ) -> Option<Result<(u32, u32, Vec<u8>), ErrorInfo>> {
        if request.full_screen {
            return Some(screenshot::capture_full_screen_rgba());
        }

        let window = match enumerate::resolve_window(&request.window) {
            Ok(window) => window,
            Err(error) => return Some(Err(error)),
        };

        Some(screenshot::capture_window_rgba(&window))
    }

    fn screenshot_jpeg(
        &self,
        request: &ScreenshotRequest,
        max_side: Option<u32>,
        quality: u8,
    ) -> Option<Result<Vec<u8>, ErrorInfo>> {
        if request.full_screen {
            return Some(screenshot::capture_full_screen_jpeg(max_side, quality));
        }

        None
    }

    fn screenshot_metadata(
        &self,
        request: &ScreenshotRequest,
    ) -> Result<ScreenshotMetadata, ErrorInfo> {
        if request.full_screen {
            return screenshot::capture_full_screen_metadata();
        }

        Ok(ScreenshotMetadata::default())
    }

    fn launch(&self, request: &LaunchRequest) -> Result<LaunchResult, ErrorInfo> {
        crate::launch_app(self, request)
    }
}

fn append_note(result: &mut ActionResult, note: &str) {
    match result.message.as_mut() {
        Some(message) => {
            message.push_str("; ");
            message.push_str(note);
        }
        None => result.message = Some(note.to_string()),
    }
}

fn enable_dpi_awareness() {
    static INIT: Once = Once::new();

    INIT.call_once(|| {
        #[cfg(windows)]
        unsafe {
            use windows::Win32::UI::HiDpi::{
                SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
                DPI_AWARENESS_CONTEXT_SYSTEM_AWARE,
            };

            if SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).is_err() {
                let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_SYSTEM_AWARE);
            }
        }
    });
}
