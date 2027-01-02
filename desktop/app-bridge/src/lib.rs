//! Loopback bridge for native application control.
//!
//! The crate is shared by two transports: the Tauri desktop app calls the
//! [`Backend`] in-process, and the `app-harness` CLI talks HTTP to the same
//! server. The bridge is a mode of the signed `ce-underscore` binary; it is
//! never a separate executable.
//!
//! Contract highlights:
//!
//! - Zero state per invocation: a CLI run re-enumerates windows and element
//!   references only live for the duration of that run.
//! - One bridge per user, discovered through `bridge.json`.
//! - Platform calls are serialized; a timed-out call is reported as
//!   `delivered: true, verified: false, uncertain: true` and is never retried.
//!
//! Platform backends implement [`Backend`] in their own module and are selected
//! by [`default_backend`].

use std::sync::Arc;

pub mod dialog;
pub mod image;
pub mod keys;
pub mod observe;
pub mod protocol;
pub mod server;

pub mod backend;

#[cfg(target_os = "linux")]
pub mod linux;
#[cfg(target_os = "macos")]
pub mod macos;
#[cfg(target_os = "windows")]
pub mod windows;

pub use protocol::{
    ActionArgs, ActionRequest, ActionResult, Bounds, BridgeFile, CheckResult, ControlLeaseRequest,
    ControlLeaseResponse, DoctorReport, ElementRecord, ElementRef, Envelope, ErrorDetails,
    ErrorInfo, FindRequest, FindResult, Health, LaunchRequest, LaunchResult, MatchSpec, Point,
    PointerButton, ScreenActionRequest, ScreenshotMetadata, ScreenshotRequest, Snapshot,
    SnapshotRequest, StateInfo, StringMatch, WindowInfo,
};

use protocol::error_kind;

/// Platform operations the bridge exposes.
///
/// Implementations must be safe to share across threads. The server serializes
/// calls behind one queue, but a platform backend may still be probed from
/// status endpoints concurrently, so every method takes `&self`.
pub trait Backend: Send + Sync {
    /// Short backend name, e.g. `windows-uia`.
    fn name(&self) -> &'static str;

    /// Platform identifier reported in `bridge.json` and state.
    fn platform(&self) -> &'static str;

    /// Capabilities this backend supports, e.g. `snapshot`, `screenshot`.
    fn capabilities(&self) -> Vec<String>;

    /// Cheap health probe; must not block on the target application.
    fn health(&self) -> Health;

    /// Backend diagnostics without touching any target application.
    fn doctor(&self) -> DoctorReport;

    /// Visible top-level windows, freshly enumerated on every call.
    fn windows(&self) -> Result<Vec<WindowInfo>, ErrorInfo>;

    /// Accessibility snapshot for one window.
    fn snapshot(&self, request: &SnapshotRequest) -> Result<Snapshot, ErrorInfo>;

    /// Structured search evaluated during the accessibility walk.
    ///
    /// Backends that cannot stream the tree may keep this default; clients then
    /// receive an `unsupported` error instead of a partial result.
    fn find(&self, _request: &FindRequest) -> Result<FindResult, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "find is not implemented for this backend",
        ))
    }

    /// Run one semantic action or input operation.
    fn action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo>;

    /// Whole-screen input with no window or element resolution.
    ///
    /// The server enforces an exclusive control lease before calling this.
    /// Native backends keep the default and report `unsupported`; the fake
    /// backend implements it for tests and mockups.
    fn screen_action(&self, _request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "screen_action is not supported by this backend",
        ))
    }

    /// PNG bytes for one window, one element, or the whole desktop.
    fn screenshot(&self, request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo>;

    /// Optional raw RGBA capture hook used to skip PNG encoding for JPEG responses.
    fn screenshot_rgba(
        &self,
        _request: &ScreenshotRequest,
    ) -> Option<Result<(u32, u32, Vec<u8>), ErrorInfo>> {
        None
    }

    /// Optional direct JPEG capture hook that skips intermediate RGBA/PNG copies.
    fn screenshot_jpeg(
        &self,
        _request: &ScreenshotRequest,
        _max_side: Option<u32>,
        _quality: u8,
    ) -> Option<Result<Vec<u8>, ErrorInfo>> {
        None
    }

    /// Coordinate metadata for a full-screen capture.
    fn screenshot_metadata(
        &self,
        _request: &ScreenshotRequest,
    ) -> Result<ScreenshotMetadata, ErrorInfo> {
        Ok(ScreenshotMetadata::default())
    }

    /// Start an application and wait for its first window.
    ///
    /// Backends without a launcher keep this default and report `unsupported`.
    fn launch(&self, _request: &LaunchRequest) -> Result<LaunchResult, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "launch is not supported by this backend",
        ))
    }
}

/// Default window wait for [`LaunchRequest::wait_ms`] and its hard cap.
const DEFAULT_LAUNCH_WAIT_MS: u64 = 5_000;
const MAX_LAUNCH_WAIT_MS: u64 = 30_000;
/// Delay between window enumerations while waiting for a launch.
const LAUNCH_POLL_STEP: std::time::Duration = std::time::Duration::from_millis(150);

/// Spawn `request.app` directly and wait for the first window it owns.
///
/// The executable is never run through a shell. A window counts as the
/// launch's own when its pid matches the spawned process, or when its handle
/// did not exist before the spawn: launchers such as `explorer.exe` or a UWP
/// host start the real UI process and hand off there.
///
/// # Errors
///
/// `invalid_request` for an empty `app`; `backend_error` when the process
/// cannot be started. A launch that produces no window in time still succeeds,
/// with `window` absent.
pub fn launch_app(
    backend: &dyn Backend,
    request: &LaunchRequest,
) -> Result<LaunchResult, ErrorInfo> {
    if request.app.trim().is_empty() {
        return Err(ErrorInfo::invalid("launch needs a non-empty app"));
    }

    let before: std::collections::HashSet<String> = backend
        .windows()
        .unwrap_or_default()
        .into_iter()
        .map(|window| window.handle)
        .collect();

    let mut command = std::process::Command::new(&request.app);
    command.args(&request.args);

    if let Some(cwd) = request
        .cwd
        .as_deref()
        .map(str::trim)
        .filter(|cwd| !cwd.is_empty())
    {
        command.current_dir(cwd);
    }

    let mut child = command.spawn().map_err(|error| {
        ErrorInfo::new(
            error_kind::BACKEND_ERROR,
            format!("could not start '{}': {error}", request.app),
        )
    })?;
    let pid = child.id();

    // Reap the child so a long-lived bridge does not collect zombies.
    std::thread::spawn(move || {
        let _ = child.wait();
    });

    let wait = std::time::Duration::from_millis(
        request
            .wait_ms
            .unwrap_or(DEFAULT_LAUNCH_WAIT_MS)
            .min(MAX_LAUNCH_WAIT_MS),
    );
    let deadline = std::time::Instant::now() + wait;

    let matched = loop {
        let windows = backend.windows().unwrap_or_default();

        if let Some(window) = windows
            .into_iter()
            .find(|window| window.pid == pid || !before.contains(&window.handle))
        {
            break Some(window);
        }

        if std::time::Instant::now() >= deadline {
            break None;
        }

        std::thread::sleep(LAUNCH_POLL_STEP);
    };

    Ok(LaunchResult {
        app: request.app.clone(),
        pid: Some(pid),
        window: matched,
    })
}
/// Backend used when the bridge runs in this process.
pub fn default_backend() -> Arc<dyn Backend> {
    if std::env::var("CECLI_BRIDGE_BACKEND")
        .map(|value| value.eq_ignore_ascii_case("fake"))
        .unwrap_or(false)
    {
        return Arc::new(backend::fake::FakeBackend::ready());
    }
    #[cfg(target_os = "windows")]
    {
        Arc::new(windows::WindowsBackend::new())
    }

    #[cfg(target_os = "macos")]
    {
        Arc::new(macos::MacBackend::new())
    }

    #[cfg(target_os = "linux")]
    {
        Arc::new(linux::LinuxBackend::new())
    }

    #[cfg(not(any(target_os = "windows", target_os = "macos", target_os = "linux")))]
    {
        Arc::new(UnsupportedBackend)
    }
}

/// Backend stub used on platforms without a native implementation.
#[derive(Debug, Default)]
pub struct UnsupportedBackend;

impl Backend for UnsupportedBackend {
    fn name(&self) -> &'static str {
        "unsupported"
    }

    fn platform(&self) -> &'static str {
        std::env::consts::OS
    }

    fn capabilities(&self) -> Vec<String> {
        Vec::new()
    }

    fn health(&self) -> Health {
        Health::Unavailable
    }

    fn doctor(&self) -> DoctorReport {
        DoctorReport {
            platform: self.platform().to_string(),
            backend: self.name().to_string(),
            health: Health::Unavailable,
            notes: vec!["no native backend for this platform".to_string()],
            ..Default::default()
        }
    }

    fn windows(&self) -> Result<Vec<WindowInfo>, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "no native backend for this platform",
        ))
    }

    fn snapshot(&self, _request: &SnapshotRequest) -> Result<Snapshot, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "no native backend for this platform",
        ))
    }

    fn action(&self, _request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "no native backend for this platform",
        ))
    }

    fn screenshot(&self, _request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo> {
        Err(ErrorInfo::new(
            error_kind::UNSUPPORTED,
            "no native backend for this platform",
        ))
    }
}

/// Run the bridge in the foreground. Returns a process exit code.
pub fn run_bridge(foreground: bool) -> i32 {
    server::run_foreground(foreground)
}

/// Start the bridge if no healthy one is running. Returns a process exit code.
pub fn ensure_bridge() -> i32 {
    server::ensure_bridge()
}

/// Print bridge status as JSON. Returns a process exit code.
pub fn bridge_status() -> i32 {
    server::status()
}

/// Stop the running bridge. Returns a process exit code.
pub fn stop_bridge() -> i32 {
    server::stop()
}

/// Build a state payload from a backend.
pub fn state_for(backend: &dyn Backend) -> StateInfo {
    StateInfo {
        platform: backend.platform().to_string(),
        version: protocol::BRIDGE_VERSION.to_string(),
        backend: backend.name().to_string(),
        capabilities: backend.capabilities(),
        health: backend.health(),
        pid: std::process::id(),
        mode: "bridge".to_string(),
        protocol_version: protocol::BRIDGE_VERSION.to_string(),
    }
}
