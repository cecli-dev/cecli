//! Loopback HTTP server, token authentication, request queue, and lifecycle.
//!
//! The server speaks a deliberately small subset of HTTP/1.1 over
//! `std::net::TcpListener`: one thread per connection, `Connection: close`
//! responses, and a 1 MiB request body cap. Every request must carry
//! `X-Cecli-Token` and every JSON response is a [`Envelope`].
//!
//! Backend calls are serialized behind one mutex and bounded by a per-call
//! timeout. A timed-out action is reported as uncertain and never retried.

use std::collections::HashMap;
use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use crate::observe::Observation;
use crate::protocol::{
    error_kind, ActionArgs, ActionRequest, ActionResult, Bounds, BridgeFile, ControlLeaseRequest,
    ElementRef, Envelope, ErrorInfo, FindRequest, Health, LaunchRequest, ScreenActionRequest,
    Snapshot, SnapshotRequest, WindowInfo,
};
#[cfg(test)]
use crate::protocol::ScreenshotRequest;
use crate::{default_backend, state_for, Backend};

mod control_lease;
mod screenshot_handler;
#[cfg(test)]
mod tests;

use control_lease::ControlLeaseManager;

const STATE_PATH: &str = "/api/app/state";
const WINDOWS_PATH: &str = "/api/app/windows";
const DIALOGS_PATH: &str = "/api/app/dialogs";
const SNAPSHOT_PATH: &str = "/api/app/snapshot";
const ACTION_PATH: &str = "/api/app/action";
const FIND_PATH: &str = "/api/app/find";
const SCREENSHOT_PATH: &str = "/api/app/screenshot";
const LAUNCH_PATH: &str = "/api/app/launch";
const DOCTOR_PATH: &str = "/api/app/doctor";
const SHUTDOWN_PATH: &str = "/api/app/shutdown";
const BATCH_PATH: &str = "/api/app/batch";
const HELP_PATH: &str = "/api/app/help";
const CONTROL_LEASE_PATH: &str = "/api/app/control/lease";
const SCREEN_ACTION_PATH: &str = "/api/app/screen/action";

/// Maximum accepted request body.
const MAX_BODY_BYTES: usize = 1024 * 1024;
/// Maximum accepted request head.
const MAX_HEAD_BYTES: usize = 64 * 1024;
/// Maximum operations in one batch request.
const MAX_BATCH_OPS: usize = 512;
/// Maximum response we are willing to buffer when acting as a client.
const MAX_RESPONSE_BYTES: usize = 8 * 1024 * 1024;
/// Default per-call backend timeout.
const DEFAULT_TIMEOUT_MS: u64 = 30_000;
/// Default lifetime of an exclusive whole-screen control lease.
const DEFAULT_LEASE_TTL_MS: u64 = 60_000;
/// Budget for the health probe that tags every response.
const HEALTH_TIMEOUT: Duration = Duration::from_millis(500);
/// How long a sampled health value is reused instead of re-probing.
const HEALTH_CACHE_TTL: Duration = Duration::from_secs(1);
/// Timeout used when probing an existing bridge.
const PING_TIMEOUT: Duration = Duration::from_millis(500);
/// How long `ensure_bridge` waits for a freshly spawned bridge.
const ENSURE_TIMEOUT: Duration = Duration::from_secs(10);
/// How long a captured frame is reused for identical screenshot requests.
const SCREENSHOT_CACHE_TTL: Duration = Duration::from_secs(1);
/// Response header carrying non-fatal notes for a binary payload.
const NOTES_HEADER: &str = "X-Cecli-Notes";
/// How long `stop` waits for the bridge process to exit.
const STOP_TIMEOUT: Duration = Duration::from_secs(5);

/// Handle to a running server.
///
/// The accept loop keeps running until the shared shutdown flag is set, either
/// by `/api/app/shutdown` or by the owner of the flag. [`ServerHandle::join`]
/// waits for the loop and removes `bridge.json` on a clean shutdown.
pub struct ServerHandle {
    /// Port the listener is bound to on `127.0.0.1`.
    pub port: u16,
    /// Path of the `bridge.json` written by this server.
    pub bridge_file: PathBuf,
    handle: Option<JoinHandle<()>>,
}

impl ServerHandle {
    /// Borrow the accept-loop thread handle.
    pub fn join_handle(&self) -> Option<&JoinHandle<()>> {
        self.handle.as_ref()
    }

    /// Wait for the accept loop and clean up the bridge file.
    pub fn join(mut self) {
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
        remove_bridge_file_if_owned(self.port);
    }
}

/// Bind a loopback server, publish `bridge.json`, and serve until `shutdown`.
pub fn serve(backend: Arc<dyn Backend>, shutdown: Arc<AtomicBool>) -> io::Result<ServerHandle> {
    let listener = TcpListener::bind(("127.0.0.1", 0))?;
    let port = listener.local_addr()?.port();

    let token = generate_token()?;
    let path = bridge_file_path();
    let bridge = new_bridge_file(port, token.clone());
    write_bridge_file_at(&path, &bridge)?;

    let state = Arc::new(ServerState {
        backend,
        token,
        queue: Arc::new(CallGate::new()),
        observation: Mutex::new(Observation::default()),
        lease: Arc::new(Mutex::new(ControlLeaseManager::default())),
        screenshot_cache: Mutex::new(ScreenshotCache::default()),
        health_cache: Mutex::new(None),
        timeout: backend_timeout(),
        shutdown: Arc::clone(&shutdown),
        port,
    });

    let loop_state = Arc::clone(&state);
    let handle = match thread::Builder::new()
        .name("ce-app-bridge-accept".to_string())
        .spawn(move || accept_loop(listener, loop_state))
    {
        Ok(handle) => handle,
        Err(error) => {
            remove_bridge_file_at(&path);
            return Err(error);
        }
    };

    Ok(ServerHandle {
        port,
        bridge_file: path,
        handle: Some(handle),
    })
}

/// Run the bridge in the foreground. Returns a process exit code.
pub fn run_foreground(foreground: bool) -> i32 {
    let log = |message: &str| {
        if foreground {
            eprintln!("{message}");
        }
    };

    if let Some(file) = reuse_or_clear() {
        log(&format!(
            "ce-app-bridge: reusing bridge on port {}",
            file.port
        ));
        return 0;
    }

    let shutdown = Arc::new(AtomicBool::new(false));
    match serve(default_backend(), shutdown) {
        Ok(handle) => {
            log(&format!(
                "ce-app-bridge: listening on http://127.0.0.1:{}",
                handle.port
            ));
            handle.join();
            log("ce-app-bridge: stopped");
            0
        }
        Err(error) => {
            eprintln!("ce-app-bridge: failed to start server: {error}");
            4
        }
    }
}

/// Reuse a healthy bridge or start one. Returns a process exit code.
pub fn ensure_bridge() -> i32 {
    if let Some(file) = reuse_or_clear() {
        println!(
            "{}",
            json!({"started": false, "port": file.port, "pid": file.pid})
        );
        return 0;
    }

    if let Err(error) = spawn_detached() {
        eprintln!("ce-app-bridge: failed to start bridge: {error}");
        return 4;
    }

    let deadline = Instant::now() + ENSURE_TIMEOUT;
    while Instant::now() < deadline {
        if let Some(file) = read_bridge_file() {
            if ping(&file, PING_TIMEOUT) {
                println!(
                    "{}",
                    json!({"started": true, "port": file.port, "pid": file.pid})
                );
                return 0;
            }
        }
        thread::sleep(Duration::from_millis(100));
    }

    eprintln!(
        "ce-app-bridge: bridge did not become healthy within {} s",
        ENSURE_TIMEOUT.as_secs()
    );
    4
}

/// Print bridge status as JSON. Returns a process exit code.
pub fn status() -> i32 {
    let Some(file) = read_bridge_file() else {
        println!("{}", json!({"bridge": Value::Null, "healthy": false}));
        return 4;
    };

    let healthy = ping(&file, PING_TIMEOUT);
    let live = if healthy {
        fetch_state(&file).ok()
    } else {
        None
    };

    println!(
        "{}",
        json!({"bridge": file, "healthy": healthy, "state": live})
    );

    if healthy {
        0
    } else {
        4
    }
}

/// Stop the running bridge. Returns a process exit code.
pub fn stop() -> i32 {
    let Some(file) = read_bridge_file() else {
        println!(
            "{}",
            json!({"stopped": false, "reason": "bridge.json not found"})
        );
        return 4;
    };

    let requested = http_request(&file, "POST", SHUTDOWN_PATH, Some(b"{}"), PING_TIMEOUT)
        .map(|response| response.status == 200)
        .unwrap_or(false);

    let deadline = Instant::now() + STOP_TIMEOUT;
    while Instant::now() < deadline {
        if !pid_alive(file.pid) {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }

    remove_bridge_file();

    let alive = pid_alive(file.pid);
    let stopped = requested || !alive;
    println!(
        "{}",
        json!({"stopped": stopped, "pid": file.pid, "requested": requested})
    );

    if stopped {
        0
    } else {
        4
    }
}

/// Path of `bridge.json`, honouring the `CECLI_BRIDGE_FILE` override.
pub fn bridge_file_path() -> PathBuf {
    if let Some(path) = std::env::var_os("CECLI_BRIDGE_FILE") {
        if !path.is_empty() {
            return PathBuf::from(path);
        }
    }
    default_bridge_file_path()
}

/// Read and decode `bridge.json`, or `None` when it is absent or corrupt.
pub fn read_bridge_file() -> Option<BridgeFile> {
    read_bridge_file_at(&bridge_file_path())
}

/// Write `bridge.json` atomically, creating the parent directory if needed.
pub fn write_bridge_file(file: &BridgeFile) -> io::Result<()> {
    write_bridge_file_at(&bridge_file_path(), file)
}

/// Remove `bridge.json`, ignoring a missing file.
pub fn remove_bridge_file() {
    remove_bridge_file_at(&bridge_file_path());
}

/// Ping `/api/app/state` on the file's endpoint within `timeout`.
pub fn ping(file: &BridgeFile, timeout: Duration) -> bool {
    match http_request(file, "GET", STATE_PATH, None, timeout) {
        Ok(response) if response.status == 200 => {
            serde_json::from_slice::<Envelope>(&response.body)
                .map(|envelope| envelope.ok && envelope.health != Health::Unavailable)
                .unwrap_or(false)
        }
        _ => false,
    }
}

struct ServerState {
    backend: Arc<dyn Backend>,
    token: String,
    queue: Arc<CallGate>,
    observation: Mutex<Observation>,
    lease: Arc<Mutex<ControlLeaseManager>>,
    screenshot_cache: Mutex<ScreenshotCache>,
    health_cache: Mutex<Option<(Instant, Health)>>,
    timeout: Duration,
    shutdown: Arc<AtomicBool>,
    port: u16,
}

enum CallResult<T> {
    Done(T),
    TimedOut,
    Failed(ErrorInfo),
}

/// Serializes backend calls and can be reopened when one wedges.
///
/// A call blocked inside a system API cannot be cancelled, and its thread keeps
/// whatever lock it took for the life of the process. The gate owns the lock
/// behind another `Arc`, so a timed-out call can install a fresh lock while the
/// wedged thread keeps its own. `generation` lets waiters notice the swap.
#[derive(Debug, Default)]
struct CallGate {
    lock: Mutex<Arc<Mutex<()>>>,
    generation: AtomicU64,
}

impl CallGate {
    fn new() -> Self {
        Self::default()
    }

    /// The lock one call must hold, with the generation it belongs to.
    fn handle(&self) -> (Arc<Mutex<()>>, u64) {
        (lock_unpoisoned(&self.lock).clone(), self.generation())
    }

    fn generation(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    /// Install a fresh lock; the wedged holder keeps its old `Arc` alive.
    fn reopen(&self) -> u64 {
        *lock_unpoisoned(&self.lock) = Arc::new(Mutex::new(()));
        self.generation.fetch_add(1, Ordering::SeqCst) + 1
    }
}
impl ServerState {
    /// Run several requests in order against one connection.
    ///
    /// Each result is the same envelope a dedicated endpoint would return, so a
    /// client can submit a data-entry or analysis sequence in one round trip.
    fn batch_response(&self, body: &[u8]) -> Response {
        let request: BatchRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("batch", message),
        };

        if request.operations.is_empty() {
            return bad_request("batch", "operations is empty".to_string());
        }

        if request.operations.len() > MAX_BATCH_OPS {
            return bad_request(
                "batch",
                format!("at most {MAX_BATCH_OPS} operations per batch"),
            );
        }

        let results: Vec<Value> = request
            .operations
            .into_iter()
            .map(|operation| {
                let op = operation
                    .get("op")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let mut payload = operation;
                if let Some(object) = payload.as_object_mut() {
                    object.remove("op");
                }
                let bytes = serde_json::to_vec(&payload).unwrap_or_default();

                let response = match op.as_str() {
                    "state" => self.state_response(),
                    "windows" => self.windows_response(),
                    "dialogs" => self.dialogs_response(),
                    "doctor" => self.doctor_response(),
                    "snapshot" => self.snapshot_response(&bytes),
                    "action" => self.action_response(&bytes),
                    "control_lease" => self.control_lease_response(&bytes),
                    "screen_action" => self.screen_action_response(&bytes),
                    "find" => self.find_response(&bytes),
                    "screenshot" => self.screenshot_response(&bytes),
                    "launch" => self.launch_response(&bytes),
                    other => Response::json(
                        200,
                        Envelope::fail(
                            "batch",
                            ErrorInfo::invalid(format!("unknown batch op '{other}'")),
                            Health::Degraded,
                        ),
                    ),
                };

                response.into_value()
            })
            .collect();

        Response::json(
            200,
            Envelope::ok("batch", json!({"results": results}), self.live_health()),
        )
    }

    fn state_response(&self) -> Response {
        let backend = Arc::clone(&self.backend);
        let call = self.call_serialized(move || Ok(state_for(backend.as_ref())));

        match call {
            CallResult::Done(state) => {
                let health = state.health;
                Response::json(200, Envelope::ok("state", json!(state), health))
            }
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "state",
                    ErrorInfo::new(error_kind::TIMEOUT, "state probe timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("state", error, Health::Degraded))
            }
        }
    }

    fn windows_response(&self) -> Response {
        let backend = Arc::clone(&self.backend);
        match self.call_serialized(move || backend.windows()) {
            CallResult::Done(windows) => Response::json(
                200,
                Envelope::ok("windows", json!(windows), self.live_health()),
            ),
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "windows",
                    ErrorInfo::new(error_kind::TIMEOUT, "window enumeration timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("windows", error, Health::Degraded))
            }
        }
    }

    fn dialogs_response(&self) -> Response {
        let backend = Arc::clone(&self.backend);
        match self.call_serialized(move || backend.windows()) {
            CallResult::Done(windows) => {
                let dialogs: Vec<WindowInfo> =
                    windows.into_iter().filter(|window| window.dialog).collect();
                Response::json(
                    200,
                    Envelope::ok("dialogs", json!({"dialogs": dialogs}), self.live_health()),
                )
            }
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "dialogs",
                    ErrorInfo::new(error_kind::TIMEOUT, "dialog enumeration timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("dialogs", error, Health::Degraded))
            }
        }
    }

    fn snapshot_response(&self, body: &[u8]) -> Response {
        let request: SnapshotRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("snapshot", message),
        };

        let backend = Arc::clone(&self.backend);
        let call = self.call_serialized(move || backend.snapshot(&request));

        match call {
            CallResult::Done(mut snapshot) => {
                let notes = snapshot_notes(&snapshot);
                crate::observe::annotate_capabilities(&mut snapshot);
                crate::observe::annotate_paths(&mut snapshot);
                lock_unpoisoned(&self.observation).record(snapshot.clone());
                Response::json(
                    200,
                    Envelope::ok_with_notes("snapshot", json!(snapshot), self.live_health(), notes),
                )
            }
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "snapshot",
                    ErrorInfo::new(error_kind::TIMEOUT, "snapshot timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("snapshot", error, Health::Degraded))
            }
        }
    }

    /// Evaluate a structured query while walking the accessibility tree.
    ///
    /// The backend stops at `limit`, so a large table is never materialized in
    /// full. Backends without streaming search return an `unsupported` error.
    fn find_response(&self, body: &[u8]) -> Response {
        let request: FindRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("find", message),
        };

        let backend = Arc::clone(&self.backend);

        match self.call_serialized(move || backend.find(&request)) {
            CallResult::Done(result) => {
                Response::json(200, Envelope::ok("find", json!(result), self.live_health()))
            }
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "find",
                    ErrorInfo::new(error_kind::TIMEOUT, "find timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("find", error, Health::Degraded))
            }
        }
    }

    fn action_response(&self, body: &[u8]) -> Response {
        let mut request: ActionRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("action", message),
        };
        if request.action.eq_ignore_ascii_case("keys") {
            match crate::keys::resolve_keys_spec(&request.args) {
                Ok(Some(keys)) => request.args.keys = Some(keys),
                Ok(None) => {}
                Err(error) => {
                    return Response::json(200, Envelope::fail("action", error, self.live_health()))
                }
            }
        }
        let action = request.action.clone();

        if let Some(target) = request.target.clone() {
            if !target.is_empty() {
                match self.resolve_target(&target) {
                    Ok(Some(resolved)) => request.target = Some(resolved),
                    Ok(None) => {
                        if let Some(resolved) = self.refresh_and_resolve(&request.window, &target) {
                            request.target = Some(resolved);
                        }
                    }
                    Err(error) => {
                        // The cached snapshot may be truncated or older than the
                        // tree. Re-enumerate once so a miss does not poison later
                        // actions on unrelated elements.
                        if let Some(resolved) = self.refresh_and_resolve(&request.window, &target) {
                            request.target = Some(resolved);
                        } else {
                            return Response::json(
                                200,
                                Envelope::fail("action", error, self.live_health()),
                            );
                        }
                    }
                }
            }
        }

        let backend = Arc::clone(&self.backend);
        let call = self.call_serialized(move || backend.action(&request));

        match call {
            CallResult::Done(result) => Response::json(
                200,
                Envelope::ok("action", json!(result), self.live_health()),
            ),
            CallResult::TimedOut => {
                let result = ActionResult::uncertain(
                    action.clone(),
                    format!(
                        "no response within {} ms; observe before retrying",
                        self.timeout.as_millis()
                    ),
                );
                Response::json(
                    200,
                    Envelope::ok("action", json!(result), self.live_health()),
                )
            }
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("action", error, Health::Degraded))
            }
        }
    }

    fn control_lease_response(&self, body: &[u8]) -> Response {
        let request: ControlLeaseRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("control_lease", message),
        };

        let op = request.op.trim().to_ascii_lowercase();
        let result = {
            let mut lease = lock_unpoisoned(&self.lease);
            match op.as_str() {
                "acquire" => lease.acquire(&request),
                "renew" => lease.renew(&request),
                "release" => lease.release(&request),
                "status" => Ok(lease.status()),
                other => {
                    return bad_request(
                        "control_lease",
                        format!(
                            "unknown lease op '{other}'; use acquire, renew, release, or status"
                        ),
                    )
                }
            }
        };

        match result {
            Ok(response) => Response::json(
                200,
                Envelope::ok("control_lease", json!(response), self.live_health()),
            ),
            Err(error) => Response::json(
                200,
                Envelope::fail("control_lease", error, self.live_health()),
            ),
        }
    }

    fn screen_action_response(&self, body: &[u8]) -> Response {
        let request: ScreenActionRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("screen_action", message),
        };

        if let Err(error) = lock_unpoisoned(&self.lease).validate(request.lease_id.as_deref()) {
            return Response::json(
                200,
                Envelope::fail("screen_action", error, self.live_health()),
            );
        }

        let action = request.action.clone();
        let mut args = ActionArgs {
            point: request.point,
            to_point: request.to_point,
            button: request.button,
            count: request.count,
            duration_ms: request.duration_ms,
            direction: request.direction,
            amount: request.amount,
            text: request.text,
            keys: request.keys,
            chord: request.chord,
            chords: request.chords,
            ..Default::default()
        };

        if action.eq_ignore_ascii_case("keys") {
            match crate::keys::resolve_keys_spec(&args) {
                Ok(Some(keys)) => args.keys = Some(keys),
                Ok(None) => {}
                Err(error) => {
                    return Response::json(
                        200,
                        Envelope::fail("screen_action", error, self.live_health()),
                    )
                }
            }
        }

        let action_request = ActionRequest {
            window: String::new(),
            action: action.clone(),
            target: None,
            args,
        };
        let backend = Arc::clone(&self.backend);
        let lease = Arc::clone(&self.lease);
        let lease_id = request.lease_id.clone();
        let call = self.call_serialized(move || {
            lock_unpoisoned(&lease).validate(lease_id.as_deref())?;
            backend.screen_action(&action_request)
        });

        match call {
            CallResult::Done(result) => {
                lock_unpoisoned(&self.screenshot_cache).clear();
                Response::json(
                    200,
                    Envelope::ok("screen_action", json!(result), self.live_health()),
                )
            }
            CallResult::TimedOut => {
                lock_unpoisoned(&self.screenshot_cache).clear();
                let result = ActionResult::uncertain(
                    action,
                    format!(
                        "no response within {} ms; observe before retrying",
                        self.timeout.as_millis()
                    ),
                );
                Response::json(
                    200,
                    Envelope::ok("screen_action", json!(result), self.live_health()),
                )
            }
            CallResult::Failed(error) => Response::json(
                200,
                Envelope::fail("screen_action", error, Health::Degraded),
            ),
        }
    }
    /// Resolve an element target for a screenshot and the window it lives in.
    fn resolve_screenshot_target(
        &self,
        window: &str,
        target: &ElementRef,
    ) -> Result<ScreenshotTarget, ErrorInfo> {
        let resolved = match self.resolve_target(target) {
            Ok(Some(resolved)) => Some(resolved),
            Ok(None) | Err(_) => self.refresh_and_resolve(window, target),
        };

        let resolved = resolved.ok_or_else(|| {
            ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                format!("no element matches the screenshot target in '{window}'"),
            )
        })?;

        let observation = lock_unpoisoned(&self.observation);
        let snapshot = observation.snapshot.as_ref().ok_or_else(|| {
            ErrorInfo::new(
                error_kind::STALE_TARGET,
                "snapshot the window before capturing an element",
            )
        })?;
        let record = observation.find(&resolved).ok_or_else(|| {
            ErrorInfo::new(
                error_kind::STALE_TARGET,
                "the element disappeared from the latest snapshot",
            )
        })?;
        let element_bounds = record.bounds.ok_or_else(|| {
            ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                "the element reports no bounds to crop to",
            )
        })?;

        if element_bounds.width <= 0 || element_bounds.height <= 0 {
            return Err(ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                "the element has no drawable area",
            ));
        }

        if snapshot.window.bounds.width <= 0 || snapshot.window.bounds.height <= 0 {
            return Err(ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                "the window reports no capture area",
            ));
        }

        Ok(ScreenshotTarget {
            element: resolved,
            element_bounds,
            window_bounds: snapshot.window.bounds,
            window_handle: snapshot.window.handle.clone(),
        })
    }

    /// Resolve the `(window, bounds)` key used by the screenshot cache.
    ///
    /// The key comes from the last observation so a request never pays for a
    /// fresh window enumeration; when no snapshot matches, the requested name
    /// pairs with default bounds. `variant` keeps window, element, and
    /// full-screen captures from evicting each other.
    fn screenshot_key(&self, window: &str, variant: &str) -> Option<(String, Bounds)> {
        let requested = window.to_string();
        let observed = lock_unpoisoned(&self.observation)
            .snapshot
            .as_ref()
            .filter(|snapshot| window_matches_query(&snapshot.window, window))
            .map(|snapshot| (snapshot.window.handle.clone(), snapshot.window.bounds));
        let (handle, bounds) = observed.unwrap_or_else(|| (requested, Bounds::default()));

        Some((format!("{handle}|{variant}"), bounds))
    }

    fn launch_response(&self, body: &[u8]) -> Response {
        let request: LaunchRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("launch", message),
        };

        if request.app.trim().is_empty() {
            return bad_request("launch", "launch needs a non-empty app".to_string());
        }

        let backend = Arc::clone(&self.backend);

        match self.call_serialized(move || backend.launch(&request)) {
            CallResult::Done(result) => Response::json(
                200,
                Envelope::ok("launch", json!(result), self.live_health()),
            ),
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "launch",
                    ErrorInfo::new(error_kind::TIMEOUT, "launch timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("launch", error, Health::Degraded))
            }
        }
    }

    fn help_response(&self) -> Response {
        let health = self.live_health();
        let backend = Arc::clone(&self.backend);
        let capabilities = backend.capabilities();
        let matrix = capability_matrix(backend.name(), backend.platform(), &capabilities);
        let doc = json!({
            "protocol_version": crate::protocol::BRIDGE_VERSION,
            "backend": backend.name(),
            "platform": backend.platform(),
            "capabilities": capabilities,
            "capabilities_matrix": matrix,
            "endpoints": {
                "state": "GET; backend identity, capabilities, health",
                "windows": "GET; handle, pid, process_name, title, bounds, foreground",
                "dialogs": "GET; top-level windows whose dialog flag is true",
                "snapshot": "POST {window, max_depth, max_elements, exclude_roles, actionable}; accessibility tree",
                "action": "POST {window, action, target, args}; target uses a selector below",
                "find": "POST {window, match, max_depth, max_elements, exclude_roles, limit}; stops at limit",
                "screenshot": "POST {window | full_screen | window+target}; PNG bytes, cropped to the element for a target",
                "launch": "POST {app, args, cwd, wait_ms}; starts an app directly (no shell) and waits for its first window",
                "doctor": "GET; backend checks and permission notes",
                "batch": "POST {operations: [{op, ...}]}; runs them in order and keeps going",
                "help": "GET; this document",
            },
            "actions": {
                "invoke": "run an element's default action",
                "set_value": "write text (args.value); refused for sensitive elements",
                "get_value": "read text or number; refused for sensitive elements",
                "click": "element-relative click, or args.point {x, y} for a raw point",
                "double_click": "args.point plus args.button; args.count defaults to 2",
                "right_click": "args.point; args.button defaults to right",
                "hover": "move the pointer to args.point without pressing a button",
                "drag": "args.point to args.to_point with args.button and args.duration_ms",
                "select": "UIA SelectionItem.Select or the platform selection action",
                "scroll_into_view": "make the target element visible in its container",
                "focus": "give the element keyboard focus",
                "keys": "args.keys: ^ ctrl, ! alt, + shift, ~ meta; {ENTER}, {TAB}, {F5}; {+} {!} {^} {~} type literally; args.chord/args.chords accept human chords such as Ctrl+Shift+S",
                "close": "ask the window to close (WM_CLOSE, _NET_CLOSE_WINDOW, AXCloseButton); verified=false while a save prompt keeps it open",
                "scroll": "args.direction up|down|left|right, args.amount",
                "scroll_to": "args.horizontal_percent and/or args.vertical_percent, 0-100; without a working Scroll pattern the bridge anchors a wheel scroll on the element and reports outcome=pointer, verified=false",
                "cell_at": "args.row and args.column; verified when the TableCell position matches",
                "activate": "raise and focus the window itself",
                "outcome": "result field: accessibility | pointer | keystroke | none; which delivery path actually fired",
            },
            "selectors": {
                "id": "index from the latest snapshot; stale after a new snapshot",
                "runtime_id": "platform id: HWND, AX identifier, AT-SPI path",
                "automation_id": "developer-assigned id; most repeatable",
                "name": "accessible name, optionally narrowed by role",
                "path": "role/name chain from the window root; survives runs",
            },
            "snapshot_fields": [
                "id", "parent", "depth", "runtime_id", "control_type", "name",
                "automation_id", "class_name", "value", "enabled", "offscreen",
                "bounds", "patterns", "sensitive", "path"
            ],
            "error_kinds": [
                "unauthorized", "invalid_request", "target_not_found", "stale_target",
                "input_blocked", "unsupported", "timeout", "backend_error", "not_found",
                "elevated_target", "capture_excluded", "no_permission",
                "bridge_unavailable", "version_mismatch"
            ],
            "notes": [
                "actions resolve against the latest snapshot; re-snapshot after the tree changes",
                "exclude_roles prunes whole subtrees, e.g. [\"Menu\", \"Menu Item\", \"Separator\"]",
                "sensitive elements never return or accept a value",
                "delivered means input was sent; verified means a read-back confirmed it",
                "outcome names the delivery path that actually fired; snapshot and screenshot notes report non-fatal degradation",
                "dialogs lists top-level windows with dialog == true; act on a dialog button by selector or point"
            ]
        });

        Response::json(200, Envelope::ok("help", doc, health))
    }

    fn doctor_response(&self) -> Response {
        let backend = Arc::clone(&self.backend);
        match self.call_serialized(move || Ok(backend.doctor())) {
            CallResult::Done(report) => Response::json(
                200,
                Envelope::ok("doctor", json!(report), self.live_health()),
            ),
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "doctor",
                    ErrorInfo::new(error_kind::TIMEOUT, "doctor diagnostics timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("doctor", error, Health::Degraded))
            }
        }
    }

    fn shutdown_response(&self) -> Response {
        let health = self.live_health();
        lock_unpoisoned(&self.observation).clear();
        self.shutdown.store(true, Ordering::SeqCst);
        wake_listener(self.port);

        Response::json(
            200,
            Envelope::ok("shutdown", json!({"stopping": true}), health),
        )
    }

    fn call_serialized<T, F>(&self, work: F) -> CallResult<T>
    where
        T: Send + 'static,
        F: FnOnce() -> Result<T, ErrorInfo> + Send + 'static,
    {
        self.call_serialized_with(self.timeout, true, work)
    }

    /// Run one backend call behind the serialized gate.
    ///
    /// `reset_on_timeout` reopens the gate when the call outlives `timeout`. A
    /// worker wedged inside a system API cannot be cancelled, and its lock would
    /// otherwise block every later request for the life of the process. Short
    /// probes pass `false` so a busy backend is not mistaken for a wedged one.
    fn call_serialized_with<T, F>(
        &self,
        timeout: Duration,
        reset_on_timeout: bool,
        work: F,
    ) -> CallResult<T>
    where
        T: Send + 'static,
        F: FnOnce() -> Result<T, ErrorInfo> + Send + 'static,
    {
        let gate = Arc::clone(&self.queue);
        let (lock, generation) = gate.handle();
        let worker_lock = Arc::clone(&lock);
        let worker_gate = Arc::clone(&gate);
        let (sender, receiver) = mpsc::channel();

        let spawned = thread::Builder::new()
            .name("ce-app-bridge-call".to_string())
            .spawn(move || {
                let deadline = Instant::now() + timeout;

                // Poll the gate instead of blocking on it: when a wedged call is
                // timed out the gate is reopened, and pollers see the new
                // generation and retry on the fresh lock.
                let _guard = loop {
                    if worker_gate.generation() != generation {
                        let _ = sender.send(Err(ErrorInfo::new(
                            error_kind::TIMEOUT,
                            "a previous call wedged the backend, so this request was dropped",
                        )));
                        return;
                    }

                    match worker_lock.try_lock() {
                        Ok(guard) => break guard,
                        Err(std::sync::TryLockError::Poisoned(poisoned)) => {
                            break poisoned.into_inner()
                        }
                        Err(std::sync::TryLockError::WouldBlock) => {}
                    }

                    if Instant::now() >= deadline {
                        let _ = sender.send(Err(ErrorInfo::new(
                            error_kind::TIMEOUT,
                            "the backend stayed busy for the whole request budget",
                        )));
                        return;
                    }

                    thread::sleep(Duration::from_millis(5));
                };

                let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(work));
                let result = match outcome {
                    Ok(result) => result,
                    Err(payload) => Err(ErrorInfo::backend(format!(
                        "backend panicked: {}",
                        panic_message(payload.as_ref())
                    ))),
                };
                let _ = sender.send(result);
            });

        if spawned.is_err() {
            return CallResult::Failed(ErrorInfo::backend("failed to spawn backend worker"));
        }

        match receiver.recv_timeout(timeout) {
            Ok(Ok(value)) => CallResult::Done(value),
            Ok(Err(error)) => CallResult::Failed(error),
            Err(RecvTimeoutError::Timeout) => {
                // A worker still holding its clone of the gate lock is stuck.
                if reset_on_timeout && Arc::strong_count(&lock) > 1 {
                    let generation = gate.reopen();
                    eprintln!(
                        "ce-app-bridge: a backend call timed out after {timeout:?}; reopened the call gate (generation {generation})"
                    );
                }

                CallResult::TimedOut
            }
            Err(RecvTimeoutError::Disconnected) => {
                CallResult::Failed(ErrorInfo::backend("backend worker vanished"))
            }
        }
    }

    /// Health for the response envelope, sampled at most once a second.
    ///
    /// Sampling goes through the gate so it stays consistent with the backend,
    /// and the cache keeps a response from paying a second queued call. A short
    /// budget with `reset_on_timeout = false` means a busy backend reports its
    /// last known state instead of reopening the gate.
    fn live_health(&self) -> Health {
        let cached = *lock_unpoisoned(&self.health_cache);

        if let Some((sampled, health)) = cached {
            if sampled.elapsed() < HEALTH_CACHE_TTL {
                return health;
            }
        }

        let backend = Arc::clone(&self.backend);
        let call = self.call_serialized_with(HEALTH_TIMEOUT, false, move || Ok(backend.health()));
        let health = match call {
            CallResult::Done(health) => health,
            _ => return cached.map_or(Health::Unavailable, |(_, health)| health),
        };
        *lock_unpoisoned(&self.health_cache) = Some((Instant::now(), health));
        health
    }

    /// Re-snapshot the window and resolve the target again.
    fn refresh_and_resolve(&self, window: &str, target: &ElementRef) -> Option<ElementRef> {
        let backend = Arc::clone(&self.backend);
        let request = SnapshotRequest {
            window: window.to_string(),
            max_depth: None,
            max_elements: None,
            exclude_roles: Vec::new(),
            actionable: false,
            collapse: false,
        };
        let call = self.call_serialized(move || backend.snapshot(&request));

        match call {
            CallResult::Done(snapshot) => {
                lock_unpoisoned(&self.observation).record(snapshot);
                self.resolve_target(target).ok().flatten()
            }
            _ => None,
        }
    }

    fn resolve_target(&self, target: &ElementRef) -> Result<Option<ElementRef>, ErrorInfo> {
        let observation = lock_unpoisoned(&self.observation);
        if observation.is_empty() {
            return Ok(None);
        }

        observation.resolve(target).map(Some)
    }
}

enum Response {
    Json {
        status: u16,
        envelope: Envelope,
        headers: Vec<(String, String)>,
    },
    Binary {
        format: BinaryFormat,
        bytes: Vec<u8>,
        headers: Vec<(String, String)>,
    },
}

#[derive(Clone, Copy)]
enum BinaryFormat {
    Png,
    Jpeg,
}

impl BinaryFormat {
    fn name(self) -> &'static str {
        match self {
            Self::Png => "png",
            Self::Jpeg => "jpeg",
        }
    }

    fn content_type(self) -> &'static str {
        match self {
            Self::Png => "image/png",
            Self::Jpeg => "image/jpeg",
        }
    }
}

impl Response {
    fn json(status: u16, envelope: Envelope) -> Self {
        Self::Json {
            status,
            envelope,
            headers: Vec::new(),
        }
    }

    fn png(bytes: Vec<u8>) -> Self {
        Self::binary(BinaryFormat::Png, bytes, Vec::new())
    }

    fn png_with_note(bytes: Vec<u8>, note: String) -> Self {
        Self::binary(
            BinaryFormat::Png,
            bytes,
            vec![(NOTES_HEADER.to_string(), note)],
        )
    }

    fn jpeg(bytes: Vec<u8>, headers: Vec<(String, String)>) -> Self {
        Self::binary(BinaryFormat::Jpeg, bytes, headers)
    }

    fn binary(format: BinaryFormat, bytes: Vec<u8>, headers: Vec<(String, String)>) -> Self {
        Self::Binary {
            format,
            bytes,
            headers,
        }
    }

    /// Collapse the response into a JSON value for batch results.
    fn into_value(self) -> Value {
        match self {
            Self::Json {
                status, envelope, ..
            } => {
                let mut value =
                    serde_json::to_value(envelope).unwrap_or_else(|_| json!({"ok": false}));

                if let Some(object) = value.as_object_mut() {
                    object.insert("status".to_string(), json!(status));
                }

                value
            }
            Self::Binary {
                format,
                bytes,
                headers,
            } => {
                let notes = notes_from_headers(&headers);

                json!({
                    "ok": true,
                    "action": "screenshot",
                    "data": {"format": format.name(), "bytes": bytes.len()},
                    "error": null,
                    "notes": notes,
                })
            }
        }
    }

    fn json_with_header(status: u16, envelope: Envelope, name: &str, value: &str) -> Self {
        Self::Json {
            status,
            envelope,
            headers: vec![(name.to_string(), value.to_string())],
        }
    }
}

fn notes_from_headers(headers: &[(String, String)]) -> Vec<String> {
    headers
        .iter()
        .filter(|(name, _)| name == NOTES_HEADER)
        .flat_map(|(_, value)| value.split('\n'))
        .map(|note| note.trim().to_string())
        .filter(|note| !note.is_empty())
        .collect()
}

#[derive(serde::Deserialize)]
struct BatchRequest {
    operations: Vec<Value>,
}

struct Request {
    method: String,
    path: String,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Request {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.as_str())
    }
}

struct RequestError {
    status: u16,
    message: String,
}

impl RequestError {
    fn bad(message: String) -> Self {
        Self {
            status: 400,
            message,
        }
    }

    fn too_large(message: String) -> Self {
        Self {
            status: 413,
            message,
        }
    }
}

/// Unblock a blocking [`TcpListener::accept`] loop during shutdown.
pub fn wake_listener(port: u16) {
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let _ = TcpStream::connect_timeout(&addr, Duration::from_millis(200));
}

fn accept_loop(listener: TcpListener, state: Arc<ServerState>) {
    while !state.shutdown.load(Ordering::SeqCst) {
        match listener.accept() {
            Ok((stream, _peer)) => {
                if state.shutdown.load(Ordering::SeqCst) {
                    break;
                }

                let _ = stream.set_nonblocking(false);
                let connection_state = Arc::clone(&state);
                let _ = thread::Builder::new()
                    .name("ce-app-bridge-conn".to_string())
                    .spawn(move || handle_connection(stream, connection_state));
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => thread::sleep(Duration::from_millis(100)),
        }
    }
}

fn handle_connection(mut stream: TcpStream, state: Arc<ServerState>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(30)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(30)));

    let request = match read_request(&mut stream) {
        Ok(request) => request,
        Err(error) => {
            let envelope = Envelope::fail(
                "request",
                ErrorInfo::invalid(error.message),
                Health::Degraded,
            );
            let _ = write_json(&mut stream, error.status, &envelope, &[]);
            return;
        }
    };

    let action = action_for_path(&request.path);
    let provided = request.header("x-cecli-token").unwrap_or("");
    if !constant_time_eq(&state.token, provided) {
        let envelope = Envelope::fail(
            action,
            ErrorInfo::new(error_kind::UNAUTHORIZED, "missing or invalid X-Cecli-Token"),
            Health::Degraded,
        );
        let _ = write_json(&mut stream, 401, &envelope, &[]);
        return;
    }
    let response = match (request.method.as_str(), request.path.as_str()) {
        ("GET", STATE_PATH) => state.state_response(),
        ("GET", WINDOWS_PATH) => state.windows_response(),
        ("GET", DIALOGS_PATH) => state.dialogs_response(),
        ("POST", SNAPSHOT_PATH) => state.snapshot_response(&request.body),
        ("POST", ACTION_PATH) => state.action_response(&request.body),
        ("POST", CONTROL_LEASE_PATH) => state.control_lease_response(&request.body),
        ("POST", SCREEN_ACTION_PATH) => state.screen_action_response(&request.body),
        ("POST", FIND_PATH) => state.find_response(&request.body),
        ("POST", SCREENSHOT_PATH) => state.screenshot_response(&request.body),
        ("POST", LAUNCH_PATH) => state.launch_response(&request.body),
        ("GET", DOCTOR_PATH) => state.doctor_response(),
        ("GET", HELP_PATH) => state.help_response(),
        ("POST", SHUTDOWN_PATH) => state.shutdown_response(),
        ("POST", BATCH_PATH) => state.batch_response(&request.body),
        (method, path) => match allowed_method(path) {
            Some(allow) => {
                let envelope = Envelope::fail(
                    action,
                    ErrorInfo::invalid(format!("method {method} not allowed; use {allow}")),
                    Health::Degraded,
                );
                Response::json_with_header(405, envelope, "Allow", allow)
            }
            None => {
                let envelope = Envelope::fail(
                    action,
                    ErrorInfo::new(error_kind::NOT_FOUND, format!("no route for {path}")),
                    Health::Degraded,
                );
                Response::json(404, envelope)
            }
        },
    };

    match response {
        Response::Json {
            status,
            envelope,
            headers,
        } => {
            let _ = write_json(&mut stream, status, &envelope, &headers);
        }
        Response::Binary {
            format,
            bytes,
            headers,
        } => {
            let _ = write_response(&mut stream, 200, format.content_type(), &bytes, &headers);
        }
    }
}

fn read_request(stream: &mut TcpStream) -> Result<Request, RequestError> {
    let mut buffer = Vec::with_capacity(4096);
    let mut chunk = [0u8; 4096];
    let head_end = loop {
        let read = stream
            .read(&mut chunk)
            .map_err(|error| RequestError::bad(format!("read failed: {error}")))?;
        if read == 0 {
            return Err(RequestError::bad(
                "connection closed before request head".to_string(),
            ));
        }
        buffer.extend_from_slice(&chunk[..read]);
        if let Some(position) = find_head_end(&buffer) {
            break position;
        }
        if buffer.len() > MAX_HEAD_BYTES {
            return Err(RequestError::bad("request head exceeds 64 KiB".to_string()));
        }
    };

    let head = std::str::from_utf8(&buffer[..head_end - 4])
        .map_err(|_| RequestError::bad("request head is not valid UTF-8".to_string()))?;
    let mut lines = head.split("\r\n");
    let request_line = lines.next().unwrap_or("");
    let mut parts = request_line.split_whitespace();
    let method = parts
        .next()
        .ok_or_else(|| RequestError::bad("missing method".to_string()))?
        .to_string();
    let target = parts
        .next()
        .ok_or_else(|| RequestError::bad("missing request path".to_string()))?;
    let path = target
        .split(['?', '#'])
        .next()
        .unwrap_or(target)
        .to_string();
    let mut headers = Vec::new();
    let mut content_length = 0usize;
    for line in lines {
        if line.is_empty() {
            continue;
        }
        let (name, value) = line
            .split_once(':')
            .ok_or_else(|| RequestError::bad(format!("malformed header: {line}")))?;
        let name = name.trim().to_ascii_lowercase();
        let value = value.trim().to_string();
        if name == "content-length" {
            content_length = value
                .parse::<usize>()
                .map_err(|_| RequestError::bad("invalid Content-Length".to_string()))?;
        }
        headers.push((name, value));
    }

    if content_length > MAX_BODY_BYTES {
        return Err(RequestError::too_large(format!(
            "request body exceeds {MAX_BODY_BYTES} bytes"
        )));
    }

    let mut body = buffer[head_end..].to_vec();
    while body.len() < content_length {
        let read = stream
            .read(&mut chunk)
            .map_err(|error| RequestError::bad(format!("read failed: {error}")))?;
        if read == 0 {
            break;
        }
        body.extend_from_slice(&chunk[..read]);
    }

    if body.len() < content_length {
        return Err(RequestError::bad(
            "request body shorter than Content-Length".to_string(),
        ));
    }
    body.truncate(content_length);

    Ok(Request {
        method,
        path,
        headers,
        body,
    })
}

fn find_head_end(buffer: &[u8]) -> Option<usize> {
    buffer
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .map(|position| position + 4)
}

fn write_json(
    stream: &mut TcpStream,
    status: u16,
    envelope: &Envelope,
    headers: &[(String, String)],
) -> io::Result<()> {
    let body = envelope.to_json();
    write_response(
        stream,
        status,
        "application/json; charset=utf-8",
        body.as_bytes(),
        headers,
    )
}

fn write_response(
    stream: &mut TcpStream,
    status: u16,
    content_type: &str,
    body: &[u8],
    headers: &[(String, String)],
) -> io::Result<()> {
    let mut head = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nConnection: close\r\nCache-Control: no-store\r\n",
        status,
        reason_phrase(status),
        content_type,
        body.len()
    );

    for (name, value) in headers {
        head.push_str(name);
        head.push_str(": ");
        head.push_str(value);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");

    stream.write_all(head.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()?;
    let _ = stream.shutdown(std::net::Shutdown::Write);

    Ok(())
}

fn reason_phrase(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        405 => "Method Not Allowed",
        413 => "Payload Too Large",
        _ => "Internal Server Error",
    }
}

fn action_for_path(path: &str) -> &'static str {
    match path {
        STATE_PATH => "state",
        WINDOWS_PATH => "windows",
        DIALOGS_PATH => "dialogs",
        SNAPSHOT_PATH => "snapshot",
        ACTION_PATH => "action",
        CONTROL_LEASE_PATH => "control_lease",
        SCREEN_ACTION_PATH => "screen_action",
        FIND_PATH => "find",
        SCREENSHOT_PATH => "screenshot",
        LAUNCH_PATH => "launch",
        DOCTOR_PATH => "doctor",
        SHUTDOWN_PATH => "shutdown",
        HELP_PATH => "help",
        _ => "unknown",
    }
}

fn allowed_method(path: &str) -> Option<&'static str> {
    match path {
        STATE_PATH | WINDOWS_PATH | DIALOGS_PATH | DOCTOR_PATH | HELP_PATH => Some("GET"),
        SNAPSHOT_PATH | ACTION_PATH | SCREENSHOT_PATH | SHUTDOWN_PATH | LAUNCH_PATH => Some("POST"),
        CONTROL_LEASE_PATH | SCREEN_ACTION_PATH | FIND_PATH => Some("POST"),
        _ => None,
    }
}

fn bad_request(action: &str, message: String) -> Response {
    Response::json(
        400,
        Envelope::fail(action, ErrorInfo::invalid(message), Health::Degraded),
    )
}

fn decode_json<T>(body: &[u8]) -> Result<T, String>
where
    T: serde::de::DeserializeOwned,
{
    if body.is_empty() {
        return Err("request body is empty".to_string());
    }
    serde_json::from_slice(body).map_err(|error| format!("invalid JSON body: {error}"))
}

fn lock_unpoisoned<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    if let Some(message) = payload.downcast_ref::<&str>() {
        (*message).to_string()
    } else if let Some(message) = payload.downcast_ref::<String>() {
        message.clone()
    } else {
        "unknown panic".to_string()
    }
}

fn backend_timeout() -> Duration {
    let millis = std::env::var("CECLI_APP_TIMEOUT_MS")
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(DEFAULT_TIMEOUT_MS);
    Duration::from_millis(millis)
}

fn generate_token() -> io::Result<String> {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes)
        .map_err(|error| io::Error::other(format!("could not generate bridge token: {error}")))?;
    Ok(hex::encode(bytes))
}

fn default_lease_ttl() -> Duration {
    Duration::from_millis(DEFAULT_LEASE_TTL_MS)
}

fn lease_ttl(ttl_ms: Option<u64>, fallback: Duration) -> Duration {
    ttl_ms
        .filter(|millis| *millis > 0)
        .map(Duration::from_millis)
        .unwrap_or(fallback)
}

fn lease_id_from(request: &ControlLeaseRequest) -> Result<&str, ErrorInfo> {
    request
        .lease_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| lease_required("lease_id is required for this operation"))
}

fn lease_required(message: impl Into<String>) -> ErrorInfo {
    ErrorInfo::new(error_kind::CONTROL_LEASE_REQUIRED, message)
}

fn generate_lease_id() -> Result<String, ErrorInfo> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes)
        .map_err(|error| ErrorInfo::backend(format!("could not generate lease id: {error}")))?;
    Ok(hex::encode(bytes))
}

fn constant_time_eq(expected: &str, provided: &str) -> bool {
    let expected = expected.as_bytes();
    let provided = provided.as_bytes();
    if expected.len() != provided.len() {
        return false;
    }

    let mut difference = 0u8;
    for index in 0..expected.len() {
        difference |= expected[index] ^ provided[index];
    }

    difference == 0
}

fn new_bridge_file(port: u16, token: String) -> BridgeFile {
    BridgeFile {
        version: crate::protocol::BRIDGE_VERSION.to_string(),
        platform: std::env::consts::OS.to_string(),
        host: "127.0.0.1".to_string(),
        port,
        token,
        pid: std::process::id(),
        mode: "bridge".to_string(),
        started_at: rfc3339_now(),
    }
}

fn reuse_or_clear() -> Option<BridgeFile> {
    let file = read_bridge_file()?;
    if ping(&file, PING_TIMEOUT) {
        Some(file)
    } else {
        remove_bridge_file();
        None
    }
}

fn default_bridge_file_path() -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        if let Some(local) = std::env::var_os("LOCALAPPDATA") {
            if !local.is_empty() {
                return PathBuf::from(local).join("cecli").join("bridge.json");
            }
        }
    }

    #[cfg(target_os = "macos")]
    {
        if let Some(home) = std::env::var_os("HOME") {
            if !home.is_empty() {
                return PathBuf::from(home)
                    .join("Library")
                    .join("Application Support")
                    .join("cecli")
                    .join("bridge.json");
            }
        }
    }

    #[cfg(all(unix, not(target_os = "macos")))]
    {
        if let Some(runtime) = std::env::var_os("XDG_RUNTIME_DIR") {
            let runtime_path = PathBuf::from(&runtime);
            if !runtime.is_empty() && runtime_path.is_dir() {
                return runtime_path.join("cecli").join("bridge.json");
            }
        }
        if let Some(home) = std::env::var_os("HOME") {
            if !home.is_empty() {
                return PathBuf::from(home)
                    .join(".cache")
                    .join("cecli")
                    .join("bridge.json");
            }
        }
    }

    std::env::temp_dir().join("cecli").join("bridge.json")
}

fn read_bridge_file_at(path: &Path) -> Option<BridgeFile> {
    let raw = std::fs::read(path).ok()?;
    serde_json::from_slice(&raw).ok()
}

fn write_bridge_file_at(path: &Path, file: &BridgeFile) -> io::Result<()> {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    #[cfg(unix)]
    let existed = parent.exists();
    std::fs::create_dir_all(parent)?;

    #[cfg(unix)]
    if !existed {
        set_permissions(parent, 0o700)?;
    }

    let mut encoded = serde_json::to_vec(file)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    encoded.push(b'\n');

    let temp = temp_sibling(path);
    {
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create(true).truncate(true);

        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }

        let mut handle = options.open(&temp)?;
        handle.write_all(&encoded)?;
        handle.sync_all()?;
    }

    #[cfg(unix)]
    set_permissions(&temp, 0o600)?;

    match std::fs::rename(&temp, path) {
        Ok(()) => Ok(()),
        Err(error) => {
            let _ = std::fs::remove_file(&temp);
            Err(error)
        }
    }
}

fn remove_bridge_file_at(path: &Path) {
    let _ = std::fs::remove_file(path);
}

fn remove_bridge_file_if_owned(port: u16) {
    if let Some(file) = read_bridge_file() {
        if file.port == port {
            remove_bridge_file();
        }
    }
}

fn temp_sibling(path: &Path) -> PathBuf {
    static COUNTER: AtomicU64 = AtomicU64::new(0);

    let sequence = COUNTER.fetch_add(1, Ordering::Relaxed);
    let name = path
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("bridge.json");

    path.with_file_name(format!(".{name}.{}.{}.tmp", std::process::id(), sequence))
}

#[cfg(unix)]
fn set_permissions(path: &Path, mode: u32) -> io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
}

fn rfc3339_now() -> String {
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0);
    format_rfc3339(seconds)
}

fn format_rfc3339(seconds: u64) -> String {
    let days = (seconds / 86_400) as i64;
    let remainder = seconds % 86_400;
    let (hour, minute, second) = (remainder / 3_600, (remainder % 3_600) / 60, remainder % 60);
    let (year, month, day) = civil_from_days(days);

    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
}

fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let shifted = days + 719_468;
    let era = if shifted >= 0 {
        shifted
    } else {
        shifted - 146_096
    } / 146_097;
    let day_of_era = shifted - era * 146_097;
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let year = year_of_era + era * 400;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let month_position = (5 * day_of_year + 2) / 153;
    let day = (day_of_year - (153 * month_position + 2) / 5 + 1) as u32;
    let month = if month_position < 10 {
        month_position + 3
    } else {
        month_position - 9
    } as u32;

    (if month <= 2 { year + 1 } else { year }, month, day)
}

struct HttpResponse {
    status: u16,
    body: Vec<u8>,
}

fn fetch_state(file: &BridgeFile) -> io::Result<Value> {
    let response = http_request(file, "GET", STATE_PATH, None, PING_TIMEOUT)?;

    if response.status != 200 {
        return Err(io::Error::other(format!(
            "state endpoint returned {}",
            response.status
        )));
    }

    let envelope: Envelope = serde_json::from_slice(&response.body)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;

    serde_json::to_value(envelope)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))
}

fn http_request(
    file: &BridgeFile,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    timeout: Duration,
) -> io::Result<HttpResponse> {
    let address: SocketAddr = format!("{}:{}", file.host, file.port)
        .parse()
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, format!("{error}")))?;
    let mut stream = TcpStream::connect_timeout(&address, timeout)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;

    let mut request = format!(
        "{method} {path} HTTP/1.1\r\nHost: {}\r\nX-Cecli-Token: {}\r\nConnection: close\r\n",
        file.host, file.token
    );
    if let Some(body) = body {
        request.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            body.len()
        ));
    }
    request.push_str("\r\n");

    stream.write_all(request.as_bytes())?;
    if let Some(body) = body {
        stream.write_all(body)?;
    }
    stream.flush()?;

    let mut raw = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => {
                raw.extend_from_slice(&chunk[..read]);
                if raw.len() > MAX_RESPONSE_BYTES {
                    break;
                }
            }
            Err(error)
                if error.kind() == io::ErrorKind::WouldBlock
                    || error.kind() == io::ErrorKind::TimedOut =>
            {
                break;
            }
            Err(error) => return Err(error),
        }
    }

    parse_response(&raw)
}

fn parse_response(raw: &[u8]) -> io::Result<HttpResponse> {
    let head_end = find_head_end(raw)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "malformed HTTP response"))?;
    let head = std::str::from_utf8(&raw[..head_end - 4])
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    let mut lines = head.split("\r\n");
    let status = lines
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|value| value.parse::<u16>().ok())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "missing HTTP status"))?;

    Ok(HttpResponse {
        status,
        body: raw[head_end..].to_vec(),
    })
}

fn pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }

    #[cfg(target_os = "linux")]
    {
        Path::new("/proc").join(pid.to_string()).exists()
    }

    #[cfg(target_os = "windows")]
    {
        use windows::Win32::Foundation::CloseHandle;
        use windows::Win32::System::Threading::{
            GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
        };

        const STILL_ACTIVE: u32 = 259;

        unsafe {
            let handle = match OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) {
                Ok(handle) => handle,
                Err(_) => return false,
            };
            let mut code = 0u32;
            let queried = GetExitCodeProcess(handle, &mut code).is_ok();
            let _ = CloseHandle(handle);

            queried && code == STILL_ACTIVE
        }
    }

    #[cfg(all(unix, not(target_os = "linux")))]
    {
        std::process::Command::new("kill")
            .arg("-0")
            .arg(pid.to_string())
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }

    #[cfg(not(any(unix, target_os = "windows")))]
    {
        false
    }
}

fn spawn_detached() -> io::Result<()> {
    let exe = std::env::current_exe()?;

    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;

        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;

        std::process::Command::new(exe)
            .arg("--app-harness")
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(DETACHED_PROCESS | CREATE_NO_WINDOW)
            .spawn()?;

        Ok(())
    }

    #[cfg(unix)]
    {
        match std::process::Command::new("setsid")
            .arg(&exe)
            .arg("--app-harness")
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
        {
            Ok(_) => Ok(()),
            Err(_) => {
                std::process::Command::new(&exe)
                    .arg("--app-harness")
                    .stdin(std::process::Stdio::null())
                    .stdout(std::process::Stdio::null())
                    .stderr(std::process::Stdio::null())
                    .spawn()?;
                Ok(())
            }
        }
    }

    #[cfg(not(any(unix, target_os = "windows")))]
    {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "detached spawn is not supported on this platform",
        ))
    }
}

/// Feature support matrix reported by `/api/app/help`.
///
/// Statuses are derived from the declared backend capabilities plus platform
/// specifics, so clients can branch without parsing help prose.
fn capability_matrix(backend_name: &str, platform: &str, capabilities: &[String]) -> Value {
    let has = |feature: &str| capabilities.iter().any(|value| value == feature);
    let action = has("action");
    let linux = backend_name == "linux-atspi" || platform == "linux";
    let xtest = has("xtest");

    let cell_at = if has("cell_at") {
        matrix_entry("supported", "native grid row and column lookup")
    } else if backend_name == "linux-atspi" {
        matrix_entry(
            "partial",
            "AT-SPI Collection lookup with a bounded table enumeration fallback",
        )
    } else {
        matrix_entry(
            "unsupported",
            "the backend has no grid addressing; target a cell by name, e.g. 'B2'",
        )
    };

    let screenshot = if has("screenshot") {
        matrix_entry("supported", "the backend returns PNG bytes")
    } else if linux {
        matrix_entry("partial", "X11 capture plane when a display is available")
    } else {
        matrix_entry("unsupported", "the backend has no pixel capture path")
    };

    let keys = if xtest {
        matrix_entry(
            "supported",
            "XTEST synthetic keystrokes reach the focused window",
        )
    } else if linux {
        matrix_entry(
            "unsupported",
            "raw input needs an X11 display for the XTEST driver",
        )
    } else if action {
        matrix_entry("supported", "synthetic keystrokes reach the target window")
    } else {
        matrix_entry("unsupported", "the backend cannot inject input")
    };

    let scroll = if xtest {
        matrix_entry(
            "supported",
            "XTEST wheel events scroll at the pointer position",
        )
    } else if linux {
        matrix_entry(
            "unsupported",
            "raw input needs an X11 display for the XTEST driver",
        )
    } else if action {
        matrix_entry(
            "supported",
            "wheel or scroll commands reach the target window",
        )
    } else {
        matrix_entry("unsupported", "the backend cannot inject input")
    };

    let scroll_to = if backend_name == "linux-atspi" {
        matrix_entry(
            "partial",
            "AT-SPI scrollbar Value where the toolkit exposes one",
        )
    } else if action {
        matrix_entry(
            "supported",
            "platform scroll pattern or scrollbar value with a read-back check",
        )
    } else {
        matrix_entry("unsupported", "the backend has no absolute scroll path")
    };

    let activate = if xtest {
        matrix_entry(
            "supported",
            "raises the X11 window and asks the window manager to focus it",
        )
    } else if linux {
        matrix_entry("unsupported", "raising a window needs an X11 display")
    } else if action {
        matrix_entry("supported", "raise and focus the target window")
    } else {
        matrix_entry("unsupported", "the backend cannot run window actions")
    };

    json!({
        "windows": matrix_entry(
            if has("windows") { "supported" } else { "unsupported" },
            "top-level window enumeration",
        ),
        "dialogs": matrix_entry(
            if has("dialogs") {
                "supported"
            } else {
                "unsupported"
            },
            "top-level windows flagged as dialogs or owned popups",
        ),
        "snapshot": matrix_entry(
            if has("snapshot") { "supported" } else { "unsupported" },
            "accessibility tree walk with budgets and optional actionable pruning",
        ),
        "find": matrix_entry(
            if has("find") { "supported" } else { "unsupported" },
            "streaming structured search during the tree walk",
        ),
        "cell_at": cell_at,
        "screenshot": screenshot,
        "keys": keys,
        "scroll": scroll,
        "scroll_to": scroll_to,
        "set_value": matrix_entry(
            if action { "supported" } else { "unsupported" },
            "write text or numbers with a read-back check",
        ),
        "activate": activate,
    })
}

fn matrix_entry(status: &str, note: &str) -> Value {
    json!({"status": status, "note": note})
}

/// Non-fatal notes describing why a snapshot is incomplete.
fn snapshot_notes(snapshot: &Snapshot) -> Vec<String> {
    let mut notes = Vec::new();

    if let Some(reason) = snapshot.truncated_by.as_deref() {
        notes.push(format!(
            "snapshot cut by {reason} (kept {})",
            snapshot.elements.len()
        ));
    }

    if snapshot.children_cut > 0 && snapshot.truncated_by.as_deref() != Some("max_children") {
        notes.push(format!(
            "snapshot cut by max_children ({} children dropped)",
            snapshot.children_cut
        ));
    }

    notes
}

/// One screen frame kept for a short burst of identical screenshot requests.
struct CachedScreenshot {
    window: String,
    bounds: Bounds,
    bytes: Vec<u8>,
    captured: Instant,
}

/// Last frame plus the per-window request burst counters.
#[derive(Default)]
struct ScreenshotCache {
    entry: Option<CachedScreenshot>,
    bursts: HashMap<String, u32>,
}

impl ScreenshotCache {
    fn cached(&mut self, window: &str, bounds: Bounds) -> Option<(Vec<u8>, u32)> {
        let entry = self.entry.as_ref()?;
        let fresh = entry.captured.elapsed() <= SCREENSHOT_CACHE_TTL;

        if entry.window != window || entry.bounds != bounds || !fresh {
            return None;
        }

        Some((entry.bytes.clone(), self.bump(window)))
    }

    fn store(&mut self, window: &str, bounds: Bounds, bytes: Vec<u8>) {
        self.bursts.insert(window.to_string(), 1);
        self.entry = Some(CachedScreenshot {
            window: window.to_string(),
            bounds,
            bytes,
            captured: Instant::now(),
        });
    }

    fn clear(&mut self) {
        self.entry = None;
    }

    fn bump(&mut self, window: &str) -> u32 {
        let burst = self.bursts.entry(window.to_string()).or_insert(0);
        *burst = burst.saturating_add(1);

        *burst
    }
}

/// True when `query` names the observed window under the same rules
/// backends use.
/// Compact textual form of bounds, used in screenshot cache keys.
fn bounds_signature(bounds: &Bounds) -> String {
    format!(
        "{},{},{},{}",
        bounds.left, bounds.top, bounds.width, bounds.height
    )
}

/// An element capture resolved against the latest snapshot.
struct ScreenshotTarget {
    element: ElementRef,
    element_bounds: Bounds,
    window_bounds: Bounds,
    window_handle: String,
}

fn window_matches_query(window: &WindowInfo, query: &str) -> bool {
    let query = query.trim();

    if query.is_empty() {
        return true;
    }

    let lowered = query.to_lowercase();

    window.handle == query
        || window.title.eq_ignore_ascii_case(query)
        || window.title.to_lowercase().contains(&lowered)
        || window
            .process_name
            .as_deref()
            .is_some_and(|name| name.eq_ignore_ascii_case(query))
}
