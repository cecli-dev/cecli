use std::env;
use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStderr, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[cfg(unix)]
use std::os::unix::process::CommandExt;

use tauri::webview::{PermissionKind, PermissionResponse};
use tauri::{AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};

mod bridge_mode;

const DARK_THEME: &str = "dark";
const LIGHT_THEME: &str = "light";

/// Bundled logo used for the window icon.
///
/// Windows resolves `default_window_icon()` from the executable's icon resource,
/// which is only present when the binary is linked with one. Debug builds run
/// through `cargo run` have none, so the title bar falls back to the generic
/// system placeholder. Embedding the PNG keeps the real logo in that case.
const WINDOW_ICON_PNG: &[u8] = include_bytes!("../icons/128x128.png");

/// Owns the Python bridge child process for the lifetime of the application.
struct BridgeState(Mutex<Option<Child>>);

const OVERLAY_WINDOW_LABEL: &str = "voice-overlay";
const DEFAULT_OVERLAY_WIDTH: f64 = 380.0;
const DEFAULT_OVERLAY_HEIGHT: f64 = 68.0;
const MIN_OVERLAY_WIDTH: f64 = 104.0;
const MAX_OVERLAY_WIDTH: f64 = 560.0;
const MIN_OVERLAY_HEIGHT: f64 = 28.0;
const MAX_OVERLAY_HEIGHT: f64 = 520.0;

#[derive(Default)]
struct OverlayWindowState {
    port: Option<u16>,
    active: bool,
    overlay_position: Option<tauri::PhysicalPosition<i32>>,
}

struct OverlayState(Mutex<OverlayWindowState>);

/// In-process app-harness bridge hosted by the desktop window.
#[derive(Clone)]
struct BridgeHostState {
    shutdown: Arc<AtomicBool>,
    join: Arc<Mutex<Option<thread::JoinHandle<()>>>>,
    port: Option<u16>,
}

static RESOURCE_DIR: OnceLock<Option<PathBuf>> = OnceLock::new();

static APP_DATA_DIR: OnceLock<Option<PathBuf>> = OnceLock::new();

/// Hide the console window Windows attached to this console-subsystem binary.
///
/// The window is only hidden, not detached, so stdout/stderr stay valid for the
/// Python bridge; users never see a stray terminal behind the app.
#[cfg(windows)]
fn hide_console_window() {
    use windows::Win32::System::Console::GetConsoleWindow;
    use windows::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_HIDE};

    unsafe {
        let window = GetConsoleWindow();
        if !window.0.is_null() {
            let _ = ShowWindow(window, SW_HIDE);
        }
    }
}

/// Process entry point. Mode dispatch happens before Tauri initializes.
fn main() {
    match bridge_mode::parse_mode(env::args_os().skip(1)) {
        bridge_mode::Mode::Desktop => run_desktop(),
        mode => std::process::exit(bridge_mode::run(mode)),
    }
}

/// Open the desktop window, hosting the Python UI and the app-harness bridge.
fn run_desktop() {
    #[cfg(windows)]
    hide_console_window();
    #[cfg(target_os = "linux")]
    {
        ensure_runtime_dir();
        configure_webkit();
    }

    let bridge_host = start_bridge_host();
    let bridge_fallback = bridge_host.clone();
    let theme_shutdown = Arc::new(AtomicBool::new(false));
    let theme_watcher_shutdown = Arc::clone(&theme_shutdown);

    let app = match tauri::Builder::default()
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(OverlayState(Mutex::new(OverlayWindowState::default())))
        .invoke_handler(tauri::generate_handler![set_overlay_mode, start_overlay_drag])
        .setup(move |app| {
            if let Some(host) = bridge_host {
                app.manage(host);
            }

            let _ = RESOURCE_DIR.set(app.path().resource_dir().ok());
            let _ = APP_DATA_DIR.set(app.path().app_local_data_dir().ok());

            let child = match open_bridge_window(app.handle(), Arc::clone(&theme_watcher_shutdown))
            {
                Ok(child) => child,
                Err(error) => {
                    if let Some(state) = app.try_state::<BridgeHostState>() {
                        stop_bridge_host(state.inner());
                    }

                    fail_startup(error.as_ref())
                }
            };

            app.manage(BridgeState(Mutex::new(Some(child))));

            Ok(())
        })
        .build(tauri::generate_context!())
    {
        Ok(app) => app,
        Err(err) => {
            if let Some(host) = bridge_fallback.as_ref() {
                stop_bridge_host(host);
            }

            fail_startup(&err);
        }
    };

    app.run(move |app_handle, event| {
        if matches!(event, RunEvent::Exit) {
            if let Some(state) = app_handle.try_state::<BridgeState>() {
                if let Ok(mut guard) = state.0.lock() {
                    if let Some(mut child) = guard.take() {
                        terminate(&mut child);
                    }
                }
            }

            theme_shutdown.store(true, Ordering::SeqCst);

            if let Some(state) = app_handle.try_state::<BridgeHostState>() {
                stop_bridge_host(state.inner());
            }
        }
    });
}

/// Resolve the workspace and the bridge, wait for it, then open the window.
///
/// Failures come back to the caller, which reports them instead of vanishing
/// behind a bare exit code.
fn open_bridge_window(
    app: &AppHandle,
    theme_shutdown: Arc<AtomicBool>,
) -> Result<Child, Box<dyn std::error::Error>> {
    let workspace = resolve_workspace();
    log_startup(&format!("workspace: {}", workspace.display()));

    let port = resolve_port()?;
    let bridge = locate_bridge()?;
    let mut child = spawn_bridge(&bridge, &workspace, port)?;

    if let Err(err) = wait_for_bridge(&mut child, port, bridge_timeout(&bridge)) {
        terminate(&mut child);
        return Err(err.into());
    }

    if let Err(err) = build_window(app, port, theme_shutdown) {
        terminate(&mut child);
        return Err(err);
    }

    Ok(child)
}

/// Reuse a healthy bridge, otherwise serve one on a background thread.
///
/// Returns `None` when another process already publishes `bridge.json` or the
/// thread cannot start. A failure is logged and never aborts the GUI: the UI
/// keeps working without native app control.
fn start_bridge_host() -> Option<BridgeHostState> {
    if let Some(file) = ce_app_bridge::server::read_bridge_file() {
        if ce_app_bridge::server::ping(&file, Duration::from_millis(500)) {
            eprintln!("app-harness bridge already running on port {}", file.port);
            return None;
        }
    }

    let shutdown = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&shutdown);
    let (port_tx, port_rx) = std::sync::mpsc::channel();

    let join = match thread::Builder::new()
        .name("ce-app-bridge".to_string())
        .spawn(
            move || match ce_app_bridge::server::serve(ce_app_bridge::default_backend(), flag) {
                Ok(handle) => {
                    let _ = port_tx.send(Ok(handle.port));
                    handle.join();
                }
                Err(error) => {
                    let _ = port_tx.send(Err(error.to_string()));
                }
            },
        ) {
        Ok(join) => join,
        Err(error) => {
            eprintln!("app-harness bridge thread failed: {error}");
            return None;
        }
    };

    let port = match port_rx.recv_timeout(Duration::from_secs(5)) {
        Ok(Ok(port)) => {
            eprintln!("app-harness bridge listening on http://127.0.0.1:{port}");
            Some(port)
        }
        Ok(Err(error)) => {
            eprintln!("app-harness bridge failed to start: {error}");
            None
        }
        Err(error) => {
            eprintln!("app-harness bridge did not report a port: {error}");
            shutdown.store(true, Ordering::SeqCst);
            None
        }
    };

    Some(BridgeHostState {
        shutdown,
        join: Arc::new(Mutex::new(Some(join))),
        port,
    })
}

/// Signal the hosted bridge and give it a moment to remove `bridge.json`.
fn stop_bridge_host(state: &BridgeHostState) {
    state.shutdown.store(true, Ordering::SeqCst);
    if let Some(port) = state.port {
        ce_app_bridge::server::wake_listener(port);
    }

    let Ok(mut guard) = state.join.lock() else {
        return;
    };

    let Some(handle) = guard.take() else {
        return;
    };

    let deadline = Instant::now() + Duration::from_millis(1000);

    while !handle.is_finished() && Instant::now() < deadline {
        thread::sleep(Duration::from_millis(20));
    }

    // Joining a live accept loop would block exit; leave that thread behind.
    if handle.is_finished() {
        let _ = handle.join();
    }
}

/// Ensure `XDG_RUNTIME_DIR` points to an existing directory before GTK/dconf
/// or the app-harness bridge initializes.
///
/// On WSLg, `/run/user/<uid>` can disappear while `/mnt/wslg/runtime-dir`
/// remains mounted and writable; preferring it restores both dconf and the
/// Wayland socket. On other broken Linux sessions, fall back to a private
/// per-user temp directory.
#[cfg(target_os = "linux")]
fn ensure_runtime_dir() {
    if let Some(current) = env::var_os("XDG_RUNTIME_DIR") {
        if !current.is_empty() && Path::new(&current).is_dir() {
            return;
        }
    }

    if is_wsl() {
        let wslg = Path::new("/mnt/wslg/runtime-dir");
        if wslg.is_dir() {
            env::set_var("XDG_RUNTIME_DIR", wslg);
            return;
        }
    }

    let uid = unsafe { libc::geteuid() };
    let fallback = env::temp_dir().join(format!("cecli-runtime-{uid}"));

    if ensure_private_dir(&fallback, uid) {
        env::set_var("XDG_RUNTIME_DIR", &fallback);
        return;
    }

    if let Some(home) = env::var_os("HOME").filter(|value| !value.is_empty()) {
        let private = PathBuf::from(home)
            .join(".cache")
            .join("cecli")
            .join(format!("runtime-{uid}"));

        if ensure_private_dir(&private, uid) {
            env::set_var("XDG_RUNTIME_DIR", &private);
        }
    }
}

/// Choose WebKitGTK's rendering path for this session.
///
/// Policies, in precedence order:
/// - `CECLI_SOFTWARE_WEBKIT`: full software rendering on any Linux host.
/// - `CECLI_HARDWARE_WEBKIT`: leave the GPU path alone.
/// - WSL: disable the DMA-BUF renderer and use software GL, avoiding both
///   WSLg startup crashes under `FORCE_SHM` and Mesa's D3D12 `/dev/dxg`
///   watchdog path. Note that `WEBKIT_DISABLE_DMABUF_RENDERER=1` on WebKitGTK
///   2.44+ has a known upstream crash if accelerated compositing is entered
///   (e.g. `document.startViewTransition()`, WebKit bug 324730); users who
///   prefer `FORCE_SHM` can export `WEBKIT_DISABLE_DMABUF_RENDERER=0` and
///   `WEBKIT_DMABUF_RENDERER_FORCE_SHM=1`.
/// - Native Linux: the shared-memory transport (`WEBKIT_DMABUF_RENDERER_FORCE_SHM=1`
///   on WebKitGTK 2.44+, or `WEBKIT_DISABLE_DMABUF_RENDERER=1` on older
///   releases) when the proprietary NVIDIA module is loaded or a Wayland
///   session runs through XWayland, unless `WEBKIT_DISABLE_DMABUF_RENDERER` is
///   already enabled.
///
/// Variables the user already exported are never overwritten.
#[cfg(target_os = "linux")]
fn configure_webkit() {
    if env_flag("CECLI_SOFTWARE_WEBKIT") {
        set_software_webkit(is_wsl());
        return;
    }

    if env_flag("CECLI_HARDWARE_WEBKIT") {
        return;
    }

    if is_wsl() {
        set_env_if_unset("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
        set_env_if_unset("LIBGL_ALWAYS_SOFTWARE", "1");
        set_env_if_unset("GALLIUM_DRIVER", "llvmpipe");
        return;
    }

    let policy = LinuxRenderPolicy::detect();

    if policy.use_shared_memory() {
        set_shared_memory_webkit();
    }

    if policy.disable_nvidia_explicit_sync() {
        set_env_if_unset("__NV_DISABLE_EXPLICIT_SYNC", "1");
    }
}

/// Full software rendering: no GPU compositing at all.
#[cfg(target_os = "linux")]
fn set_software_webkit(enable_x11: bool) {
    set_env_if_unset("WEBKIT_DISABLE_COMPOSITING_MODE", "1");
    set_env_if_unset("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
    set_env_if_unset("LIBGL_ALWAYS_SOFTWARE", "1");
    set_env_if_unset("GALLIUM_DRIVER", "llvmpipe");

    if enable_x11 {
        set_env_if_unset("GDK_BACKEND", "x11");
    }
}

/// First WebKitGTK release that understands `WEBKIT_DMABUF_RENDERER_FORCE_SHM`.
#[cfg(target_os = "linux")]
const FORCE_SHM_MIN_VERSION: (u32, u32) = (2, 44);

/// Keep accelerated compositing on native Linux 2.44+ via shared memory, or
/// disable the DMA-BUF renderer on older releases that ignore `FORCE_SHM`.
#[cfg(target_os = "linux")]
fn set_shared_memory_webkit() {
    set_shared_memory_webkit_for(webkit_version());
}

#[cfg(target_os = "linux")]
fn set_shared_memory_webkit_for(version: (u32, u32)) {
    if webkit_dmabuf_renderer_disabled() {
        return;
    }

    if version >= FORCE_SHM_MIN_VERSION {
        set_env_if_unset("WEBKIT_DMABUF_RENDERER_FORCE_SHM", "1");
    } else {
        set_env_if_unset("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
    }
}

#[cfg(target_os = "linux")]
fn webkit_version() -> (u32, u32) {
    unsafe {
        (
            webkit2gtk::ffi::webkit_get_major_version(),
            webkit2gtk::ffi::webkit_get_minor_version(),
        )
    }
}

/// Match WebKitGTK's check (`disableDMABuf && strcmp(disableDMABuf, "0")`).
#[cfg(target_os = "linux")]
fn webkit_dmabuf_renderer_disabled() -> bool {
    env::var_os("WEBKIT_DISABLE_DMABUF_RENDERER").is_some_and(|value| value != "0")
}

/// Which mitigations a native Linux session needs.
#[cfg(target_os = "linux")]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct LinuxRenderPolicy {
    nvidia: bool,
    wayland: bool,
    x11_backend: bool,
}

#[cfg(target_os = "linux")]
impl LinuxRenderPolicy {
    fn detect() -> Self {
        Self::new(nvidia_loaded(), is_wayland_session(), forces_x11_backend())
    }

    fn new(nvidia: bool, wayland: bool, x11_backend: bool) -> Self {
        Self {
            nvidia,
            wayland,
            x11_backend,
        }
    }

    /// The DMA-BUF renderer is unreliable on NVIDIA and on rootless XWayland.
    fn use_shared_memory(self) -> bool {
        self.nvidia || (self.wayland && self.x11_backend)
    }

    /// NVIDIA's explicit sync breaks under strict Wayland compositors.
    fn disable_nvidia_explicit_sync(self) -> bool {
        self.nvidia && self.wayland && !self.x11_backend
    }
}

#[cfg(target_os = "linux")]
fn nvidia_loaded() -> bool {
    Path::new("/sys/module/nvidia").is_dir()
}

#[cfg(target_os = "linux")]
fn is_wayland_session() -> bool {
    env::var_os("WAYLAND_DISPLAY").is_some_and(|value| !value.is_empty())
        || env::var("XDG_SESSION_TYPE").is_ok_and(|value| value.eq_ignore_ascii_case("wayland"))
}

/// True when GDK resolves to X11, that is, a Wayland session via XWayland.
#[cfg(target_os = "linux")]
fn forces_x11_backend() -> bool {
    env::var("GDK_BACKEND")
        .ok()
        .and_then(|value| {
            value
                .split(',')
                .map(str::trim)
                .find(|entry| !entry.is_empty() && *entry != "*")
                .map(str::to_ascii_lowercase)
        })
        .is_some_and(|first| first == "x11")
}

/// Set `name` only when the user has not already supplied a value.
#[cfg(target_os = "linux")]
fn set_env_if_unset(name: &str, value: &str) {
    if env::var_os(name).is_none() {
        env::set_var(name, value);
    }
}

/// Resolve the workspace from the env override, first non-flag argument, or a
/// default that is never the install directory.
fn resolve_workspace() -> PathBuf {
    let candidate = env::var_os("CECLI_DESKTOP_WORKSPACE")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            env::args()
                .skip(1)
                .find(|arg| !arg.starts_with('-'))
                .map(PathBuf::from)
        })
        .or_else(|| {
            let cwd = env::current_dir().ok()?;
            if let Some(root) = dev_workspace_root(&cwd) {
                return Some(root);
            }
            if is_install_dir(&cwd) {
                return default_workspace_root();
            }
            Some(cwd)
        })
        .unwrap_or_else(|| PathBuf::from("."));

    std::fs::canonicalize(&candidate).unwrap_or(candidate)
}

/// True when `path` is the directory holding the desktop executable.
fn is_install_dir(path: &Path) -> bool {
    let Ok(exe) = env::current_exe() else {
        return false;
    };
    let exe = std::fs::canonicalize(&exe).unwrap_or(exe);
    let Some(exe_dir) = exe.parent() else {
        return false;
    };
    let target = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    target == exe_dir
}

/// Home directory used when the process starts inside the install folder.
fn default_workspace_root() -> Option<PathBuf> {
    for name in ["USERPROFILE", "HOME"] {
        if let Some(value) = env::var_os(name) {
            if value.is_empty() {
                continue;
            }
            let path = PathBuf::from(value);
            if path.is_dir() {
                return Some(path);
            }
        }
    }

    env::current_dir().ok()
}

/// In development Tauri runs the binary from `src-tauri`; prefer the repo root.
fn dev_workspace_root(cwd: &Path) -> Option<PathBuf> {
    if !cfg!(debug_assertions) {
        return None;
    }

    let manifest = Path::new(env!("CARGO_MANIFEST_DIR"));
    if !cwd.starts_with(manifest) {
        return None;
    }

    manifest.parent()?.parent().map(Path::to_path_buf)
}

/// Use CECLI_DESKTOP_PORT when set, otherwise reserve an ephemeral loopback port.
fn resolve_port() -> io::Result<u16> {
    if let Ok(value) = env::var("CECLI_DESKTOP_PORT") {
        let value = value.trim();
        if !value.is_empty() {
            return value.parse::<u16>().map_err(|err| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("invalid CECLI_DESKTOP_PORT {value:?}: {err}"),
                )
            });
        }
    }

    let listener = std::net::TcpListener::bind(("127.0.0.1", 0))?;
    let port = listener.local_addr()?.port();
    drop(listener);

    Ok(port)
}

/// The bridge script runs under a uv-managed Python in release builds.
///
/// Release bundles ship only `uv`; `server.py` and the UI are resources.
/// Development keeps using the system Python and the source tree.
enum Bridge {
    Managed { uv: PathBuf, script: PathBuf },
    Script(PathBuf),
}

fn cecli_binary_name() -> &'static str {
    if cfg!(windows) {
        "cecli.exe"
    } else {
        "cecli"
    }
}

fn uv_binary_name() -> &'static str {
    if cfg!(windows) {
        "uv.exe"
    } else {
        "uv"
    }
}

/// uv release that understands every flag the runtime provisioning passes.
///
/// `uv venv --managed-python` landed in 0.5.0; older releases reject the call.
const MIN_UV_VERSION: (u64, u64, u64) = (0, 5, 0);

/// Resolve uv, preferring a qualifying bundled copy and falling back to the
/// system one in packaged builds.
///
/// `CECLI_DESKTOP_UV` wins when it names an existing file so a developer can
/// pin an exact release.
fn resolve_uv() -> Option<PathBuf> {
    if let Some(value) = env::var_os("CECLI_DESKTOP_UV").filter(|value| !value.is_empty()) {
        let path = PathBuf::from(value);

        if path.is_file() {
            return Some(path);
        }
    }

    let bundled = bundled_uv();

    if let Some(path) = bundled.as_ref() {
        if supports_commands(path) {
            return Some(path.clone());
        }
    }

    // Development follows the checkout: a system uv must not silently switch
    // npm run dev to a released cecli.
    if cfg!(debug_assertions) {
        return bundled;
    }

    if let Some(path) = system_uv() {
        if supports_commands(&path) {
            return Some(path);
        }
    }

    bundled
}

/// True when the uv at `path` reports at least [`MIN_UV_VERSION`].
fn supports_commands(uv: &Path) -> bool {
    uv_version(uv).is_some_and(|version| version >= MIN_UV_VERSION)
}

/// uv shipped with the app: next to the executable or in the resource bundle.
fn bundled_uv() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    // Debug builds follow the checkout; a uv left in target/ by a bundled build
    // must not silently switch npm run dev to a released cecli.
    if !cfg!(debug_assertions) {
        if let Some(dir) = current_exe_dir() {
            candidates.push(dir.join(uv_binary_name()));
        }

        if let Some(dir) = resource_dir() {
            candidates.push(dir.join(uv_binary_name()));
            candidates.push(dir.join("_up_").join(uv_binary_name()));
        }
    }

    candidates.into_iter().find(|path| path.is_file())
}

/// uv installed on the machine, used when the bundle is missing or too old.
fn system_uv() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Some(path) = env::var_os("PATH") {
        candidates.extend(env::split_paths(&path).map(|dir| dir.join(uv_binary_name())));
    }

    if let Some(home) = env::var_os("HOME").or_else(|| env::var_os("USERPROFILE")) {
        candidates.push(
            PathBuf::from(home)
                .join(".local")
                .join("bin")
                .join(uv_binary_name()),
        );
    }

    candidates.into_iter().find(|path| path.is_file())
}

/// Version reported by `uv --version`, if the binary runs at all.
fn uv_version(uv: &Path) -> Option<(u64, u64, u64)> {
    let mut command = Command::new(uv);
    command
        .arg("--version")
        .stdin(Stdio::null())
        .stderr(Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000);
    }

    let output = command.output().ok()?;

    parse_uv_version(&String::from_utf8_lossy(&output.stdout))
}

/// Parse the `uv 0.5.11 (hash date)` banner into a comparable triple.
fn parse_uv_version(banner: &str) -> Option<(u64, u64, u64)> {
    let token = banner.split_whitespace().find_map(|word| {
        word.find(|ch: char| ch.is_ascii_digit())
            .map(|start| &word[start..])
    })?;

    let mut parts = token.split('.').map(|part| {
        let digits: String = part.chars().take_while(char::is_ascii_digit).collect();
        digits.parse::<u64>().ok()
    });

    let major = parts.next()??;
    let minor = parts.next()??;
    let patch = parts.next().flatten().unwrap_or(0);

    Some((major, minor, patch))
}

/// The bundled server.py that a uv-managed runtime executes.
fn bundled_server() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Some(value) = env::var_os("CECLI_DESKTOP_SERVER").filter(|value| !value.is_empty()) {
        let path = PathBuf::from(value);

        if path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("py"))
        {
            candidates.push(path);
        }
    }

    if let Some(dir) = resource_dir() {
        candidates.push(dir.join("server.py"));
        candidates.push(dir.join("_up_").join("server.py"));
    }

    candidates.into_iter().find(|path| path.is_file())
}

/// Find the bridge: a resolved uv plus server.py, then the development script.
fn locate_bridge() -> io::Result<Bridge> {
    if let (Some(uv), Some(script)) = (resolve_uv(), bundled_server()) {
        return Ok(Bridge::Managed { uv, script });
    }

    let mut scripts: Vec<PathBuf> = Vec::new();

    if let Some(value) = env::var_os("CECLI_DESKTOP_SERVER") {
        if !value.is_empty() {
            let path = PathBuf::from(value);

            if path
                .extension()
                .is_some_and(|ext| ext.eq_ignore_ascii_case("py"))
            {
                scripts.insert(0, path);
            }
        }
    }

    if let Some(dev_root) = Path::new(env!("CARGO_MANIFEST_DIR")).parent() {
        scripts.push(dev_root.join("server.py"));
    }

    if let Some(dir) = resource_dir() {
        scripts.push(dir.join("server.py"));
        scripts.push(dir.join("_up_").join("server.py"));
    }

    if let Some(found) = scripts.iter().find(|path| path.is_file()) {
        return Ok(Bridge::Script(found.clone()));
    }

    let tried = scripts
        .iter()
        .map(|path| path.display().to_string())
        .collect::<Vec<_>>()
        .join(", ");

    Err(io::Error::new(
        io::ErrorKind::NotFound,
        format!("cecli desktop bridge not found; tried: {tried}"),
    ))
}

fn current_exe_dir() -> Option<PathBuf> {
    let exe = env::current_exe().ok()?;
    exe.parent().map(Path::to_path_buf)
}

/// Launch the bridge, honoring CECLI_PYTHON only for the Python fallback.
fn spawn_bridge(bridge: &Bridge, workspace: &Path, port: u16) -> io::Result<Child> {
    match bridge {
        Bridge::Managed { uv, script } => spawn_bridge_managed(uv, script, workspace, port),
        Bridge::Script(script) => spawn_bridge_script(script, workspace, port),
    }
}

/// Run the bundled server.py against a uv-managed cecli runtime.
fn spawn_bridge_managed(
    uv: &Path,
    script: &Path,
    workspace: &Path,
    port: u16,
) -> io::Result<Child> {
    let runtime = ensure_runtime(uv)?;
    let mut command = Command::new(&runtime.python);

    if let Some(exe_dir) = current_exe_dir() {
        prepend_to_path(&mut command, &exe_dir);
    }

    if let Some(bin_dir) = runtime.python.parent() {
        prepend_to_path(&mut command, bin_dir);
    }

    command.arg(script);

    if let Some(static_root) = bundled_static_root() {
        command.arg("--static-root").arg(static_root);
    }

    configure_bridge(&mut command, workspace, port, Some(&runtime.cecli));
    let mut child = command.spawn()?;
    attach_log_pump(&mut child);
    Ok(child)
}

fn spawn_bridge_script(script: &Path, workspace: &Path, port: u16) -> io::Result<Child> {
    let mut last_error = None;

    for python in python_candidates(script) {
        let mut command = Command::new(&python);
        command.arg(script);

        if let Some(exe_dir) = current_exe_dir() {
            prepend_to_path(&mut command, &exe_dir);
        }

        if let Some(bin_dir) = Path::new(&python).parent() {
            prepend_to_path(&mut command, bin_dir);
        }

        configure_bridge(&mut command, workspace, port, None);

        match command.spawn() {
            Ok(mut child) => {
                attach_log_pump(&mut child);
                return Ok(child);
            }
            Err(err) => last_error = Some(err),
        }
    }

    Err(last_error.unwrap_or_else(|| {
        io::Error::new(io::ErrorKind::NotFound, "no Python interpreter available")
    }))
}

/// Shared bridge arguments, stdio, agent path and process-group handling.
fn configure_bridge(command: &mut Command, workspace: &Path, port: u16, cecli: Option<&Path>) {
    command
        .arg("--desktop-bridge")
        .arg("--host")
        .arg("127.0.0.1")
        .arg("--port")
        .arg(port.to_string())
        .arg("--workspace")
        .arg(workspace)
        // The AppImage AppRun exports PYTHONHOME/PYTHONPATH for its own layout.
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .env("PYTHONIOENCODING", "utf-8")
        .env("CECLI_DESKTOP_PARENT_PID", std::process::id().to_string())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(bridge_stderr());

    // Tell the bridge where the app lives so a shortcut launch that lands in
    // the install folder never opens it as a workspace.
    if let Some(exe_dir) = current_exe_dir() {
        command.arg("--desktop-bridge-install-root").arg(exe_dir);
    }

    let cecli = cecli
        .map(|path| path.display().to_string())
        .or_else(cecli_override)
        .or_else(bundled_cecli);

    if let Some(cecli) = cecli {
        command.arg("--cecli").arg(cecli);
    }

    // A dedicated process group lets terminate() signal the whole tree. No
    // pre_exec hook here: it forces fork() instead of posix_spawn(), and the
    // fork happens after GTK, WebKit and the bridge-host thread have started,
    // where a held lock can strand the child before exec.
    #[cfg(unix)]
    command.process_group(0);

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: the bridge must not flash a console window.
        command.creation_flags(0x0800_0000);
    }
}

/// Prefer the `cecli` shipped next to the app over whatever is on PATH.
fn bundled_cecli() -> Option<String> {
    let name = cecli_binary_name();
    let current_exe = env::current_exe().ok();
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Some(dir) = current_exe_dir() {
        candidates.push(dir.join(name));
    }

    if let Some(dir) = resource_dir() {
        candidates.push(dir.join(name));
        candidates.push(dir.join("_up_").join(name));
    }

    candidates
        .into_iter()
        .find(|path| path.is_file() && Some(path.as_path()) != current_exe.as_deref())
        .map(|path| path.display().to_string())
}

/// Point the bridge at the bundled UI when the binary does not embed it.
fn bundled_static_root() -> Option<PathBuf> {
    let dir = resource_dir()?;
    let candidates = [dir.clone(), dir.join("_up_")];

    candidates
        .into_iter()
        .find(|path| path.join("static").join("index.html").is_file())
}

/// Bundle directory, cached during setup so spawn helpers need no AppHandle.
fn resource_dir() -> Option<PathBuf> {
    RESOURCE_DIR.get().cloned().flatten()
}

/// First launch of the uv build downloads CPython and the cecli wheel set.
fn bridge_timeout(bridge: &Bridge) -> Duration {
    if matches!(bridge, Bridge::Managed { .. }) {
        Duration::from_secs(900)
    } else {
        Duration::from_secs(30)
    }
}

struct ManagedRuntime {
    python: PathBuf,
    cecli: PathBuf,
}

/// Provision (once per runtime spec) and return the uv-managed interpreter.
fn ensure_runtime(uv: &Path) -> io::Result<ManagedRuntime> {
    let root = runtime_root()?;
    let spec = runtime_spec();
    let env_dir = root.join(sanitize(&spec));
    let python = venv_python(&env_dir);
    let cecli = venv_cecli(&env_dir);
    let marker = env_dir.join(".cecli-ready");

    let ready = marker.is_file()
        && python.is_file()
        && cecli.is_file()
        && std::fs::read_to_string(&marker).is_ok_and(|value| value.trim() == spec);

    if !ready {
        provision_runtime_with_fallback(uv, &root, &env_dir, &python, &spec)?;
    }

    Ok(ManagedRuntime { python, cecli })
}

fn provision_runtime(
    uv: &Path,
    root: &Path,
    env_dir: &Path,
    python: &Path,
    spec: &str,
) -> io::Result<()> {
    eprintln!("provisioning cecli runtime {spec}; first launch needs network access");

    let _ = std::fs::remove_dir_all(env_dir);
    std::fs::create_dir_all(root)?;

    let mut venv = Command::new(uv);
    venv.arg("venv")
        .arg("--python")
        .arg("3.12")
        // Require uv's own CPython so the runtime survives a system Python change.
        .arg("--managed-python")
        // --native-tls: the managed CPython download must trust the OS store too.
        .arg("--native-tls")
        .arg("--no-progress")
        .arg(env_dir);
    prepare_uv(&mut venv, root);
    run_uv(&mut venv, "create the Python environment")?;

    let mut install = Command::new(uv);
    install
        .arg("pip")
        .arg("install")
        // --native-tls: trust the OS store so corporate TLS interception does not fail.
        .arg("--native-tls")
        .arg("--python")
        .arg(python)
        .arg("--no-progress")
        .arg(spec);
    prepare_uv(&mut install, root);
    run_uv(&mut install, "install cecli")?;

    std::fs::write(env_dir.join(".cecli-ready"), spec)
}

/// Provision with the selected uv, retrying once with the system one.
///
/// A bundle can be older than the flags we pass, and a truncated or mismatched
/// uv fails in a way that looks like a broken runtime.
fn provision_runtime_with_fallback(
    uv: &Path,
    root: &Path,
    env_dir: &Path,
    python: &Path,
    spec: &str,
) -> io::Result<()> {
    let error = match provision_runtime(uv, root, env_dir, python, spec) {
        Ok(()) => return Ok(()),
        Err(error) => error,
    };

    let Some(system) = system_uv().filter(|candidate| candidate.as_path() != uv) else {
        return Err(error);
    };

    if !supports_commands(&system) {
        return Err(error);
    }

    log_startup(&format!(
        "uv at {} failed ({error}); retrying with {}",
        uv.display(),
        system.display()
    ));

    provision_runtime(&system, root, env_dir, python, spec)
}

/// Keep uv's CPython inside the runtime so deleting it is a complete uninstall.
fn prepare_uv(command: &mut Command, root: &Path) {
    command
        .env("UV_PYTHON_INSTALL_DIR", root.join("python"))
        // Corporate TLS interception is only trusted via the platform store.
        // UV_NATIVE_TLS is the pre-0.10 spelling of UV_SYSTEM_CERTS.
        .env("UV_SYSTEM_CERTS", "1")
        .env("UV_NATIVE_TLS", "1")
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::inherit());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: do not flash a console while provisioning.
        command.creation_flags(0x0800_0000);
    }
}

fn run_uv(command: &mut Command, action: &str) -> io::Result<()> {
    let status = command.status()?;

    if !status.success() {
        return Err(io::Error::other(format!(
            "uv failed to {action} ({status})"
        )));
    }

    Ok(())
}

fn runtime_root() -> io::Result<PathBuf> {
    if let Some(value) = env::var_os("CECLI_DESKTOP_RUNTIME").filter(|value| !value.is_empty()) {
        return Ok(PathBuf::from(value));
    }

    let base = APP_DATA_DIR
        .get()
        .cloned()
        .flatten()
        .or_else(current_exe_dir)
        .ok_or_else(|| io::Error::other("could not resolve a writable runtime directory"))?;

    Ok(base.join("runtime"))
}

fn runtime_spec() -> String {
    env::var("CECLI_DESKTOP_RUNTIME_SPEC")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .or_else(|| option_env!("CECLI_RUNTIME_SPEC").map(str::to_string))
        .unwrap_or_else(|| "cecli-dev".to_string())
}

/// Expose the runtime's console scripts (`app-harness`, `browser-harness`) to child processes.
pub(crate) fn prepend_to_path(command: &mut Command, directory: &Path) {
    let mut entries = vec![directory.to_path_buf()];

    if let Some(existing) = env::var_os("PATH") {
        entries.extend(env::split_paths(&existing));
    }

    if let Ok(joined) = env::join_paths(entries) {
        command.env("PATH", joined);
    }
}

fn venv_python(env_dir: &Path) -> PathBuf {
    if cfg!(windows) {
        env_dir.join("Scripts").join("python.exe")
    } else {
        env_dir.join("bin").join("python")
    }
}

fn venv_cecli(env_dir: &Path) -> PathBuf {
    if cfg!(windows) {
        env_dir.join("Scripts").join("cecli.exe")
    } else {
        env_dir.join("bin").join("cecli")
    }
}

/// Create or validate a directory only the current user can access.
///
/// A symlink or a foreign-owned directory is rejected so a shared /tmp cannot
/// redirect the runtime elsewhere.
#[cfg(target_os = "linux")]
fn ensure_private_dir(path: &Path, uid: u32) -> bool {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};

    if std::fs::symlink_metadata(path).is_ok_and(|meta| meta.file_type().is_symlink()) {
        return false;
    }

    if std::fs::create_dir_all(path).is_err() {
        return false;
    }

    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return false;
    };

    if !meta.is_dir() || meta.uid() != uid {
        return false;
    }

    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700)).is_ok()
}

fn sanitize(value: &str) -> String {
    value
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '-' | '_') {
                ch
            } else {
                '_'
            }
        })
        .collect()
}

fn python_candidates(script: &Path) -> Vec<String> {
    if let Ok(value) = env::var("CECLI_PYTHON") {
        let value = value.trim();
        if !value.is_empty() {
            return vec![value.to_string()];
        }
    }

    let mut candidates = Vec::new();
    if let Some(root) = script.parent() {
        let runtime = if cfg!(windows) {
            root.join(".runtime")
                .join("venv")
                .join("Scripts")
                .join("python.exe")
        } else {
            root.join(".runtime")
                .join("venv")
                .join("bin")
                .join("python")
        };
        if runtime.is_file() {
            candidates.push(runtime.display().to_string());
        }
    }

    if cfg!(windows) {
        candidates.extend(["python".to_string(), "python3".to_string()]);
    } else {
        candidates.push("python3".to_string());
    }

    candidates
}

fn cecli_override() -> Option<String> {
    env::var("CECLI_DESKTOP_CECLI")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

/// Poll the loopback socket until the bridge listens or the timeout expires.
fn wait_for_bridge(child: &mut Child, port: u16, timeout: Duration) -> io::Result<()> {
    let deadline = Instant::now() + timeout;
    let address = SocketAddr::from(([127, 0, 0, 1], port));

    while Instant::now() < deadline {
        if let Some(status) = child.try_wait()? {
            return Err(io::Error::other(format!(
                "cecli desktop bridge exited early with status {status}"
            )));
        }

        if TcpStream::connect_timeout(&address, Duration::from_millis(500)).is_ok() {
            return Ok(());
        }

        thread::sleep(Duration::from_millis(200));
    }

    Err(io::Error::new(
        io::ErrorKind::TimedOut,
        format!("timed out waiting for the bridge on 127.0.0.1:{port}"),
    ))
}

/// Create the main window pointing at the Python-served UI.
fn build_window(
    app: &AppHandle,
    port: u16,
    shutdown: Arc<AtomicBool>,
) -> Result<(), Box<dyn std::error::Error>> {
    if let Some(overlay) = app.try_state::<OverlayState>() {
        if let Ok(mut guard) = overlay.0.lock() {
            guard.port = Some(port);
        }
    }

    let url = format!("http://127.0.0.1:{port}/").parse()?;

    let theme = initial_theme();

    let mut builder = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        // A blank-looking title avoids WM fallback to the app identifier.
        .title(" ")
        .inner_size(1180.0, 840.0)
        .zoom_hotkeys_enabled(true)
        .min_inner_size(720.0, 520.0)
        .background_color(webview_background(&theme))
        // Voice capture is normally done by the Python bridge, but allow the
        // webview microphone so a future client-side recorder works too.
        .on_permission_request(|_webview, kind| match kind {
            PermissionKind::Microphone => PermissionResponse::Allow,
            _ => PermissionResponse::Default,
        });

    let window_icon = app
        .default_window_icon()
        .cloned()
        .or_else(|| tauri::image::Image::from_bytes(WINDOW_ICON_PNG).ok());

    if let Some(icon) = window_icon {
        builder = builder.icon(icon)?;
    }

    #[cfg(target_os = "macos")]
    {
        builder = builder.title_bar_style(tauri::TitleBarStyle::Transparent);
    }

    let window = builder.build()?;

    #[cfg(target_os = "linux")]
    {
        use webkit2gtk::{SettingsExt, WebViewExt};

        // WebKitGTK disables media streams by default, which makes
        // navigator.mediaDevices.getUserMedia fail even after the permission
        // request is allowed. Enable capture on the underlying GTK webview.
        window.with_webview(|webview| {
            let view = webview.inner();
            if let Some(settings) = view.settings() {
                settings.set_enable_media_stream(true);
                settings.set_enable_webrtc(true);
            }
        })?;
    }
    let main_app = app.clone();
    window.on_window_event(move |event| {
        if matches!(event, tauri::WindowEvent::CloseRequested { .. }) {
            if let Some(overlay_win) = main_app.get_webview_window(OVERLAY_WINDOW_LABEL) {
                let _ = overlay_win.destroy();
            }
        }
    });

    set_window_theme(&window, &theme);
    spawn_theme_watcher(window.clone(), theme.clone(), shutdown);

    Ok(())
}

/// Track the persisted theme so the chrome follows in-app toggles.
///
/// `initial` is resolved on the GTK main thread: `initial_theme()` may read
/// `gtk::Settings`, which is not safe from a worker thread.
fn spawn_theme_watcher<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    initial: String,
    shutdown: Arc<AtomicBool>,
) {
    let mut stamp = theme_file_stamp();

    thread::spawn(move || {
        let mut current = initial;

        loop {
            thread::sleep(Duration::from_millis(750));

            if shutdown.load(Ordering::SeqCst) {
                break;
            }

            let next_stamp = theme_file_stamp();
            if next_stamp.is_none() || next_stamp == stamp {
                continue;
            }

            stamp = next_stamp;

            let Some(next) = stored_theme() else {
                continue;
            };

            if next == current {
                continue;
            }

            current = next.clone();
            let target = window.clone();
            if window
                .run_on_main_thread(move || set_window_theme(&target, &next))
                .is_err()
            {
                break;
            }
        }
    });
}

fn set_window_theme<R: tauri::Runtime>(window: &tauri::WebviewWindow<R>, theme: &str) {
    let dark = is_dark_theme(theme);
    let native_theme = if dark {
        tauri::Theme::Dark
    } else {
        tauri::Theme::Light
    };

    let _ = window.set_theme(Some(native_theme));
    set_native_titlebar(window, dark);
}

/// Tint the Windows 11 caption and border to match the app backdrop.
#[cfg(windows)]
fn set_native_titlebar<R: tauri::Runtime>(window: &tauri::WebviewWindow<R>, dark: bool) {
    use windows::Win32::Graphics::Dwm::{
        DwmSetWindowAttribute, DWMWA_BORDER_COLOR, DWMWA_CAPTION_COLOR, DWMWA_TEXT_COLOR,
    };

    let Ok(hwnd) = window.hwnd() else {
        return;
    };

    // COLORREF is 0x00BBGGRR, not RGB.
    let (caption, text, border): (u32, u32, u32) = if dark {
        (0x00463430, 0x00f5d0c6, 0x00594541)
    } else {
        (0x00f5f1ef, 0x00694f4c, 0x00dad0cc)
    };
    let size = std::mem::size_of::<u32>() as u32;

    unsafe {
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_CAPTION_COLOR,
            &caption as *const u32 as *const core::ffi::c_void,
            size,
        );
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_TEXT_COLOR,
            &text as *const u32 as *const core::ffi::c_void,
            size,
        );
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_BORDER_COLOR,
            &border as *const u32 as *const core::ffi::c_void,
            size,
        );
    }
}

#[cfg(not(windows))]
fn set_native_titlebar<R: tauri::Runtime>(_window: &tauri::WebviewWindow<R>, _dark: bool) {}

#[tauri::command]
async fn set_overlay_mode(
    app: tauri::AppHandle,
    state: tauri::State<'_, OverlayState>,
    enabled: bool,
    width: Option<f64>,
    height: Option<f64>,
) -> Result<bool, String> {
    if enabled {
        let target_width = width
            .unwrap_or(DEFAULT_OVERLAY_WIDTH)
            .clamp(MIN_OVERLAY_WIDTH, MAX_OVERLAY_WIDTH);
        let target_height = height
            .unwrap_or(DEFAULT_OVERLAY_HEIGHT)
            .clamp(MIN_OVERLAY_HEIGHT, MAX_OVERLAY_HEIGHT);
        show_overlay(&app, &state, target_width, target_height)?;
        return Ok(true);
    }

    hide_overlay(&app, &state);
    Ok(false)
}

#[tauri::command]
fn start_overlay_drag(window: tauri::WebviewWindow) -> Result<(), String> {
    window.start_dragging().map_err(|err| err.to_string())
}

fn default_overlay_logical_position<R: tauri::Runtime>(
    window: &tauri::WebviewWindow<R>,
    logical_width: f64,
) -> Option<(f64, f64)> {
    let monitor = window.current_monitor().ok()??;
    let scale = monitor.scale_factor();
    let work_area = monitor.work_area();
    let area_x = work_area.position.x as f64 / scale;
    let area_y = work_area.position.y as f64 / scale;
    let area_w = work_area.size.width as f64 / scale;
    let x = area_x + ((area_w - logical_width) / 2.0).max(0.0);
    let y = area_y + 18.0;
    Some((x, y))
}

fn lock_overlay_state(
    state: &Mutex<OverlayWindowState>,
) -> Result<std::sync::MutexGuard<'_, OverlayWindowState>, String> {
    state.lock().map_err(|err| err.to_string())
}

fn show_overlay(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, OverlayState>,
    target_width: f64,
    target_height: f64,
) -> Result<(), String> {
    let (port, saved_position, was_active) = {
        let overlay = lock_overlay_state(&state.0)?;
        (overlay.port, overlay.overlay_position, overlay.active)
    };

    let main_win = app.get_webview_window("main");
    let default_logical_pos = main_win
        .as_ref()
        .and_then(|win| default_overlay_logical_position(win, target_width));

    if let Some(existing) = app.get_webview_window(OVERLAY_WINDOW_LABEL) {
        let _ = existing.set_size(tauri::Size::Logical(tauri::LogicalSize::new(
            target_width,
            target_height,
        )));
        if !was_active {
            if let Some(pos) = saved_position {
                let _ = existing.set_position(tauri::Position::Physical(pos));
            } else if let Some((x, y)) = default_logical_pos {
                let _ = existing
                    .set_position(tauri::Position::Logical(tauri::LogicalPosition::new(x, y)));
            }
        }
        if !was_active {
            let _ = existing.set_always_on_top(true);
            let _ = existing.show();
            let _ = existing.set_focus();
        }
    } else {
        create_overlay_window(
            app,
            port,
            saved_position,
            default_logical_pos,
            target_width,
            target_height,
        )?;
    }

    if let Some(win) = main_win {
        let _ = win.hide();
    }

    if let Ok(mut overlay) = lock_overlay_state(&state.0) {
        overlay.active = true;
    }

    Ok(())
}

fn create_overlay_window(
    app: &tauri::AppHandle,
    port: Option<u16>,
    saved_position: Option<tauri::PhysicalPosition<i32>>,
    default_logical_pos: Option<(f64, f64)>,
    target_width: f64,
    target_height: f64,
) -> Result<(), String> {
    let port = port.ok_or_else(|| "Bridge port is not initialized".to_string())?;
    let url = format!("http://127.0.0.1:{port}/?overlay=1")
        .parse()
        .map_err(|err| format!("Invalid overlay URL: {err}"))?;

    let mut builder =
        WebviewWindowBuilder::new(app, OVERLAY_WINDOW_LABEL, WebviewUrl::External(url))
            .title("cecli")
            .decorations(false)
            .transparent(true)
            .always_on_top(true)
            .skip_taskbar(true)
            .shadow(false)
            .inner_size(target_width, target_height);

    if let Some((x, y)) = default_logical_pos {
        builder = builder.position(x, y);
    }

    let overlay_win = builder.build().map_err(|err| err.to_string())?;

    if let Some(pos) = saved_position {
        let _ = overlay_win.set_position(tauri::Position::Physical(pos));
    }

    let restore_app = tauri::AppHandle::clone(app);
    overlay_win.on_window_event(move |event| {
        if let tauri::WindowEvent::CloseRequested { api, .. } = event {
            api.prevent_close();
            if let Some(win) = restore_app.get_webview_window(OVERLAY_WINDOW_LABEL) {
                if let Some(overlay_state) = restore_app.try_state::<OverlayState>() {
                    if let Ok(mut guard) = lock_overlay_state(&overlay_state.0) {
                        guard.overlay_position = win.outer_position().ok();
                        guard.active = false;
                    }
                }
                let _ = win.hide();
            }
            restore_main_window(&restore_app);
        }
    });

    Ok(())
}

fn hide_overlay(app: &tauri::AppHandle, state: &tauri::State<'_, OverlayState>) {
    if let Some(overlay_win) = app.get_webview_window(OVERLAY_WINDOW_LABEL) {
        if let Ok(mut overlay) = lock_overlay_state(&state.0) {
            overlay.overlay_position = overlay_win.outer_position().ok();
            overlay.active = false;
        }
        let _ = overlay_win.hide();
    } else if let Ok(mut overlay) = lock_overlay_state(&state.0) {
        overlay.active = false;
    }

    restore_main_window(app);
}

fn restore_main_window(app: &tauri::AppHandle) {
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.show();
        let _ = main_win.unminimize();
        let _ = main_win.set_focus();
    }
}

/// Ask the bridge to stop, then force it down after a short grace period.
fn terminate(child: &mut Child) {
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }

    request_termination(child);
    let deadline = Instant::now() + Duration::from_secs(6);

    while Instant::now() < deadline {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => thread::sleep(Duration::from_millis(100)),
            Err(_) => break,
        }
    }

    force_kill(child);
}

#[cfg(unix)]
fn request_termination(child: &mut Child) {
    let pid = child.id() as i32;
    let group_sent = unsafe { libc::kill(-pid, libc::SIGTERM) } == 0;
    let child_sent = group_sent || unsafe { libc::kill(pid, libc::SIGTERM) } == 0;

    if !child_sent {
        force_kill(child);
    }
}

#[cfg(not(unix))]
fn request_termination(child: &mut Child) {
    force_kill(child);
}

fn force_kill(child: &mut Child) {
    #[cfg(unix)]
    unsafe {
        libc::kill(-(child.id() as i32), libc::SIGKILL);
    }

    #[cfg(windows)]
    kill_process_tree(child.id());

    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(windows)]
fn kill_process_tree(pid: u32) {
    let _ = Command::new("taskkill")
        .args(["/F", "/T", "/PID", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

/// Append a startup diagnostic to stderr and to the desktop log.
///
/// Menu and desktop-entry launches have no terminal, so the log is the only
/// record of why a window never appeared.
fn log_startup(message: &str) {
    let line = format!("[{}] {message}", unix_seconds());
    eprintln!("{line}");

    let Some(mut file) = startup_log_file() else {
        return;
    };

    let _ = writeln!(file, "{line}");
}

/// Log a fatal startup error, tell the user, then exit.
fn fail_startup(error: &(dyn std::error::Error + 'static)) -> ! {
    let location = startup_log_path()
        .map(|path| path.display().to_string())
        .unwrap_or_else(|| "<unavailable>".to_string());

    log_startup(&format!("desktop failed to start: {error}"));
    log_startup(&format!("diagnostics: {location}"));
    show_startup_error(&format!(
        "cecli could not start.\n\n{error}\n\nDetails: {location}"
    ));

    std::process::exit(1);
}

const MAX_DESKTOP_LOG_BYTES: u64 = 8 * 1024 * 1024;
/// Startup log inside the app data directory, with a home fallback for failures
/// that happen before Tauri resolves its paths.
fn startup_log_path() -> Option<PathBuf> {
    if let Some(dir) = APP_DATA_DIR.get().cloned().flatten() {
        return Some(dir.join("logs").join("desktop.log"));
    }

    let home = env::var_os("HOME").or_else(|| env::var_os("USERPROFILE"))?;

    Some(
        PathBuf::from(home)
            .join(".cecli")
            .join("desktop-startup.log"),
    )
}

/// Open the startup log for appending, creating its directory on demand.
fn startup_log_file() -> Option<std::fs::File> {
    let path = startup_log_path()?;

    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }

    if std::fs::metadata(&path).is_ok_and(|meta| meta.len() > MAX_DESKTOP_LOG_BYTES) {
        let _ = std::fs::OpenOptions::new()
            .write(true)
            .truncate(true)
            .open(&path);
    }

    std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .ok()
}

/// Where the bridge child writes stderr.
///
/// Release builds append to the startup log so a menu launch keeps the Python
/// traceback; development keeps the terminal.
fn bridge_stderr() -> Stdio {
    if cfg!(debug_assertions) {
        return Stdio::inherit();
    }

    Stdio::piped()
}

fn attach_log_pump(child: &mut Child) {
    let Some(stderr) = child.stderr.take() else {
        return;
    };

    let _ = thread::Builder::new()
        .name("cecli-desktop-log".to_string())
        .spawn(move || pump_log(stderr));
}

fn pump_log(stderr: ChildStderr) {
    let mut reader = BufReader::new(stderr);
    let mut file = startup_log_file();
    let mut written = startup_log_path()
        .and_then(|path| std::fs::metadata(path).ok())
        .map(|meta| meta.len())
        .unwrap_or(0);
    let mut line = String::new();

    loop {
        line.clear();

        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }

        if let Some(log) = file.as_mut() {
            let _ = log.write_all(line.as_bytes());
            let _ = log.flush();
        }

        written = written.saturating_add(line.len() as u64);

        if written > MAX_DESKTOP_LOG_BYTES {
            file.take();
            file = startup_log_file();
            written = 0;
        }
    }
}

fn unix_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0)
}

/// Block the user with a native dialog; silent exits read as crashes.
#[cfg(target_os = "linux")]
#[allow(deprecated)]
fn show_startup_error(message: &str) {
    use gtk::prelude::*;

    if gtk::init().is_err() {
        return;
    }

    let dialog = gtk::MessageDialog::new(
        None::<&gtk::Window>,
        gtk::DialogFlags::MODAL,
        gtk::MessageType::Error,
        gtk::ButtonsType::Close,
        message,
    );

    dialog.set_title("cecli");
    dialog.run();
    dialog.close();
}

/// Other targets keep the log-only path; the shell has no portable dialog.
#[cfg(not(target_os = "linux"))]
fn show_startup_error(_message: &str) {}

/// Match the first paint to the persisted theme, then to the system scheme.
fn initial_theme() -> String {
    if let Some(stored) = stored_theme() {
        return stored;
    }

    if system_prefers_dark() {
        return DARK_THEME.to_string();
    }

    LIGHT_THEME.to_string()
}

/// Path of the desktop config that stores the persisted theme.
fn theme_config_path() -> Option<PathBuf> {
    let home = env::var_os("HOME").or_else(|| env::var_os("USERPROFILE"))?;

    Some(
        env::var_os("CECLI_DESKTOP_FOLDERS_FILE")
            .filter(|value| !value.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(home).join(".cecli").join("desktop.yml")),
    )
}

/// Cheap change signal so the watcher skips reads while the file is untouched.
fn theme_file_stamp() -> Option<(std::time::SystemTime, u64)> {
    let metadata = std::fs::metadata(theme_config_path()?).ok()?;
    Some((metadata.modified().ok()?, metadata.len()))
}

/// Read `theme:` from the desktop config so the window opens in the right palette.
fn stored_theme() -> Option<String> {
    let text = std::fs::read_to_string(theme_config_path()?).ok()?;
    text.lines().find_map(|line| {
        let (key, value) = line.split_once(':')?;
        if key.trim() != "theme" {
            return None;
        }

        let value = value.trim().trim_matches(|ch| ch == '"' || ch == '\'');
        matches!(value, DARK_THEME | LIGHT_THEME).then(|| value.to_string())
    })
}

fn is_dark_theme(theme: &str) -> bool {
    theme.eq_ignore_ascii_case(DARK_THEME)
}

fn webview_background(theme: &str) -> tauri::webview::Color {
    if is_dark_theme(theme) {
        tauri::webview::Color(0x30, 0x34, 0x46, 0xff)
    } else {
        tauri::webview::Color(0xef, 0xf1, 0xf5, 0xff)
    }
}

#[cfg(target_os = "linux")]
fn system_prefers_dark() -> bool {
    use gtk::prelude::*;

    let Some(settings) = gtk::Settings::default() else {
        return false;
    };

    settings.is_gtk_application_prefer_dark_theme()
        || settings
            .gtk_theme_name()
            .is_some_and(|name| name.to_lowercase().contains("dark"))
}

#[cfg(not(target_os = "linux"))]
fn system_prefers_dark() -> bool {
    false
}

/// True when the process is running inside WSL, where WSLg's DMA-BUF path may
/// need the shared-memory renderer.
#[cfg(target_os = "linux")]
fn is_wsl() -> bool {
    if env::var_os("WSL_DISTRO_NAME").is_some() || env::var_os("WSL_INTEROP").is_some() {
        return true;
    }

    std::fs::read_to_string("/proc/sys/kernel/osrelease")
        .map(|release| {
            let release = release.to_ascii_lowercase();
            release.contains("microsoft") || release.contains("wsl")
        })
        .unwrap_or(false)
}

/// Parse a boolean-style environment flag.
#[cfg(target_os = "linux")]
fn env_flag(name: &str) -> bool {
    env::var(name)
        .map(|value| {
            matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::OsString;

    #[test]
    fn prepend_to_path_puts_runtime_bin_first() {
        let mut command = Command::new("python");
        prepend_to_path(&mut command, Path::new("/runtime/bin"));

        let path = command
            .get_envs()
            .find_map(|(key, value)| (key == "PATH").then_some(value))
            .flatten()
            .expect("PATH should be set");

        let first = std::env::split_paths(path).next().expect("PATH entry");

        assert_eq!(first, Path::new("/runtime/bin"));
    }

    #[test]
    fn configure_bridge_sets_utf8_stdio_encoding() {
        let mut command = Command::new("python");
        configure_bridge(&mut command, Path::new("/workspace"), 8000, None);

        let encoding = command
            .get_envs()
            .find_map(|(key, value)| (key == "PYTHONIOENCODING").then_some(value))
            .flatten()
            .expect("PYTHONIOENCODING should be set");

        assert_eq!(encoding, "utf-8");
    }

    #[test]
    fn parse_uv_version_reads_the_banner() {
        assert_eq!(
            parse_uv_version("uv 0.5.11 (f7a1b2c 2024-11-20)"),
            Some((0, 5, 11))
        );
        assert_eq!(parse_uv_version("uv0.10.2"), Some((0, 10, 2)));
        assert_eq!(parse_uv_version("uv 1.2"), Some((1, 2, 0)));
        assert_eq!(parse_uv_version("uv 0.5.0-rc1"), Some((0, 5, 0)));
        assert_eq!(parse_uv_version("no version here"), None);
    }

    #[test]
    fn locate_bridge_uses_the_resolved_uv() {
        let dir = std::env::temp_dir().join(format!("cecli-locate-{}", std::process::id()));
        let uv = dir.join("uv");
        let server = dir.join("server.py");
        std::fs::create_dir_all(&dir).expect("create temp dir");
        std::fs::write(&server, "").expect("write server.py");
        std::fs::write(&uv, "").expect("write uv");

        let _env_lock = ENV_LOCK.lock().expect("env lock");
        let _uv_env = EnvVarGuard::capture("CECLI_DESKTOP_UV");
        let _server_env = EnvVarGuard::capture("CECLI_DESKTOP_SERVER");
        env::set_var("CECLI_DESKTOP_UV", &uv);
        env::set_var("CECLI_DESKTOP_SERVER", &server);

        let bridge = locate_bridge().expect("locate bridge");

        match bridge {
            Bridge::Managed {
                uv: resolved,
                script,
            } => {
                assert_eq!(resolved, uv);
                assert_eq!(script, server);
            }
            Bridge::Script(script) => panic!("expected a managed bridge, found {script:?}"),
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn minimum_uv_version_compares_semantically() {
        assert!((0, 5, 0) >= MIN_UV_VERSION);
        assert!((0, 10, 1) >= MIN_UV_VERSION);
        assert!((1, 0, 0) >= MIN_UV_VERSION);
        assert!((0, 4, 9) < MIN_UV_VERSION);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn nvidia_machines_use_the_shared_memory_renderer() {
        let policy = LinuxRenderPolicy::new(true, false, false);

        assert!(policy.use_shared_memory());
        assert!(!policy.disable_nvidia_explicit_sync());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn xwayland_sessions_use_the_shared_memory_renderer() {
        let policy = LinuxRenderPolicy::new(false, true, true);

        assert!(policy.use_shared_memory());
        assert!(!policy.disable_nvidia_explicit_sync());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn native_wayland_nvidia_disables_explicit_sync() {
        let policy = LinuxRenderPolicy::new(true, true, false);

        assert!(policy.use_shared_memory());
        assert!(policy.disable_nvidia_explicit_sync());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn ordinary_x11_sessions_keep_the_dma_buf_renderer() {
        let policy = LinuxRenderPolicy::new(false, false, false);

        assert!(!policy.use_shared_memory());
        assert!(!policy.disable_nvidia_explicit_sync());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn modern_webkit_uses_shared_memory_transport() {
        let _env_lock = ENV_LOCK.lock().expect("env lock");
        let _force_shm = EnvVarGuard::capture("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        let _disable_dmabuf = EnvVarGuard::capture("WEBKIT_DISABLE_DMABUF_RENDERER");
        env::remove_var("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        env::remove_var("WEBKIT_DISABLE_DMABUF_RENDERER");

        set_shared_memory_webkit_for((2, 44));

        assert_eq!(
            env::var("WEBKIT_DMABUF_RENDERER_FORCE_SHM").as_deref(),
            Ok("1")
        );
        assert!(env::var_os("WEBKIT_DISABLE_DMABUF_RENDERER").is_none());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn older_webkit_disables_dma_buf_renderer() {
        let _env_lock = ENV_LOCK.lock().expect("env lock");
        let _force_shm = EnvVarGuard::capture("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        let _disable_dmabuf = EnvVarGuard::capture("WEBKIT_DISABLE_DMABUF_RENDERER");
        env::remove_var("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        env::remove_var("WEBKIT_DISABLE_DMABUF_RENDERER");

        set_shared_memory_webkit_for((2, 42));

        assert_eq!(
            env::var("WEBKIT_DISABLE_DMABUF_RENDERER").as_deref(),
            Ok("1")
        );
        assert!(env::var_os("WEBKIT_DMABUF_RENDERER_FORCE_SHM").is_none());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn existing_disable_flag_stops_shared_memory_override() {
        let _env_lock = ENV_LOCK.lock().expect("env lock");
        let _force_shm = EnvVarGuard::capture("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        let _disable_dmabuf = EnvVarGuard::capture("WEBKIT_DISABLE_DMABUF_RENDERER");
        env::remove_var("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        env::set_var("WEBKIT_DISABLE_DMABUF_RENDERER", "1");

        set_shared_memory_webkit_for((2, 44));

        assert_eq!(
            env::var("WEBKIT_DISABLE_DMABUF_RENDERER").as_deref(),
            Ok("1")
        );
        assert!(env::var_os("WEBKIT_DMABUF_RENDERER_FORCE_SHM").is_none());

        env::set_var("WEBKIT_DISABLE_DMABUF_RENDERER", "0");

        set_shared_memory_webkit_for((2, 44));

        assert_eq!(
            env::var("WEBKIT_DMABUF_RENDERER_FORCE_SHM").as_deref(),
            Ok("1")
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn software_webkit_disables_dmabuf_and_compositing() {
        let _env_lock = ENV_LOCK.lock().expect("env lock");
        let _force_shm = EnvVarGuard::capture("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        let _disable_dmabuf = EnvVarGuard::capture("WEBKIT_DISABLE_DMABUF_RENDERER");
        let _disable_comp = EnvVarGuard::capture("WEBKIT_DISABLE_COMPOSITING_MODE");
        let _libgl = EnvVarGuard::capture("LIBGL_ALWAYS_SOFTWARE");
        let _gallium = EnvVarGuard::capture("GALLIUM_DRIVER");
        env::remove_var("WEBKIT_DMABUF_RENDERER_FORCE_SHM");
        env::remove_var("WEBKIT_DISABLE_DMABUF_RENDERER");
        env::remove_var("WEBKIT_DISABLE_COMPOSITING_MODE");
        env::remove_var("LIBGL_ALWAYS_SOFTWARE");
        env::remove_var("GALLIUM_DRIVER");

        set_software_webkit(false);

        assert_eq!(
            env::var("WEBKIT_DISABLE_DMABUF_RENDERER").as_deref(),
            Ok("1")
        );
        assert_eq!(
            env::var("WEBKIT_DISABLE_COMPOSITING_MODE").as_deref(),
            Ok("1")
        );
        assert_eq!(env::var("LIBGL_ALWAYS_SOFTWARE").as_deref(), Ok("1"));
        assert_eq!(env::var("GALLIUM_DRIVER").as_deref(), Ok("llvmpipe"));
        assert!(env::var_os("WEBKIT_DMABUF_RENDERER_FORCE_SHM").is_none());
    }

    /// Serialize tests that mutate process-wide environment variables.
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Restore an environment variable when a test finishes, even on panic.
    struct EnvVarGuard {
        key: &'static str,
        previous: Option<OsString>,
    }

    impl EnvVarGuard {
        fn capture(key: &'static str) -> Self {
            Self {
                key,
                previous: env::var_os(key),
            }
        }
    }

    impl Drop for EnvVarGuard {
        fn drop(&mut self) {
            match &self.previous {
                Some(value) => env::set_var(self.key, value),
                None => env::remove_var(self.key),
            }
        }
    }
}
