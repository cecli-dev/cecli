use super::*;
use crate::protocol::ElementRecord;
use std::ffi::OsString;
use std::sync::atomic::AtomicU32;

static ENV_LOCK: Mutex<()> = Mutex::new(());

struct BridgeEnv {
    path: PathBuf,
    previous: Option<OsString>,
    _lock: MutexGuard<'static, ()>,
}

impl BridgeEnv {
    fn new(tag: &str) -> Self {
        let lock = ENV_LOCK.lock().unwrap_or_else(|error| error.into_inner());
        let path = temp_path(tag);
        let previous = std::env::var_os("CECLI_BRIDGE_FILE");
        std::env::set_var("CECLI_BRIDGE_FILE", &path);

        Self {
            path,
            previous,
            _lock: lock,
        }
    }
}

impl Drop for BridgeEnv {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        match self.previous.take() {
            Some(value) => std::env::set_var("CECLI_BRIDGE_FILE", value),
            None => std::env::remove_var("CECLI_BRIDGE_FILE"),
        }
    }
}

struct EnvVar {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvVar {
    fn set(key: &'static str, value: &str) -> Self {
        let previous = std::env::var_os(key);
        std::env::set_var(key, value);
        Self { key, previous }
    }
}

impl Drop for EnvVar {
    fn drop(&mut self) {
        match self.previous.take() {
            Some(value) => std::env::set_var(self.key, value),
            None => std::env::remove_var(self.key),
        }
    }
}

struct TestServer {
    handle: Option<ServerHandle>,
    port: u16,
    file: BridgeFile,
    shutdown: Arc<AtomicBool>,
}

impl TestServer {
    fn start(backend: Arc<dyn Backend>) -> Self {
        let shutdown = Arc::new(AtomicBool::new(false));
        let handle = serve(backend, Arc::clone(&shutdown)).expect("serve");
        let file = read_bridge_file().expect("bridge file");
        let port = handle.port;

        Self {
            handle: Some(handle),
            port,
            file,
            shutdown,
        }
    }

    fn token(&self) -> &str {
        &self.file.token
    }

    fn send(
        &self,
        method: &str,
        path: &str,
        token: Option<&str>,
        body: Option<&str>,
    ) -> (u16, String, Vec<u8>) {
        send_request(self.port, method, path, token, body)
    }
}

impl Drop for TestServer {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        wake_listener(self.port);
        if let Some(handle) = self.handle.take() {
            handle.join();
        }
    }
}

fn temp_path(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);

    std::env::temp_dir().join(format!(
        "cecli-bridge-test-{}-{}-{}.json",
        std::process::id(),
        tag,
        nanos
    ))
}

fn send_request(
    port: u16,
    method: &str,
    path: &str,
    token: Option<&str>,
    body: Option<&str>,
) -> (u16, String, Vec<u8>) {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .expect("read timeout");

    let mut request =
        format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n");
    if let Some(token) = token {
        request.push_str(&format!("X-Cecli-Token: {token}\r\n"));
    }

    let payload = body.map(|value| value.as_bytes()).unwrap_or(&[]);
    if body.is_some() {
        request.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            payload.len()
        ));
    }
    request.push_str("\r\n");

    stream.write_all(request.as_bytes()).expect("write head");
    if !payload.is_empty() {
        stream.write_all(payload).expect("write body");
    }

    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).expect("read response");

    let head_end = find_head_end(&raw).expect("response head");
    let head = std::str::from_utf8(&raw[..head_end - 4])
        .expect("utf8 head")
        .to_string();
    let status = head
        .split_whitespace()
        .nth(1)
        .expect("status")
        .parse::<u16>()
        .expect("status number");

    (status, head, raw[head_end..].to_vec())
}

fn decode(body: &[u8]) -> Envelope {
    serde_json::from_slice(body).expect("envelope")
}

#[test]
fn http_round_trip_covers_every_endpoint() {
    let env = BridgeEnv::new("roundtrip");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();
    assert_eq!(server.handle.as_ref().unwrap().bridge_file, env.path);

    let (status, head, body) = server.send("GET", STATE_PATH, Some(&token), None);
    assert_eq!(status, 200);
    assert!(head.contains("Connection: close"));
    let state = decode(&body);
    assert!(state.ok);
    assert_eq!(state.action, "state");
    assert_eq!(state.health, Health::Ready);
    assert_eq!(state.data["platform"], "fake");

    let (status, _, body) = server.send("GET", WINDOWS_PATH, Some(&token), None);
    assert_eq!(status, 200);
    let windows = decode(&body);
    assert!(windows.ok);
    assert_eq!(windows.action, "windows");
    assert_eq!(windows.data[0]["title"], "Fake Window");

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\"}"),
    );
    assert_eq!(status, 200);
    let snapshot = decode(&body);
    assert!(snapshot.ok);
    assert_eq!(snapshot.action, "snapshot");
    assert!(snapshot.data["elements"][0]["runtime_id"]
        .as_str()
        .unwrap_or_default()
        .starts_with("fake:"));

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Fake Window\",\"action\":\"invoke\",\"target\":{\"name\":\"Save\"}}",
        ),
    );
    assert_eq!(status, 200);
    let action = decode(&body);
    assert!(action.ok);
    assert_eq!(action.action, "action");
    assert_eq!(action.data["delivered"], true);

    let (status, head, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\"}"),
    );
    assert_eq!(status, 200);
    assert!(head.contains("Content-Type: image/png"));
    assert!(body.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]));
    assert_eq!(&body[12..16], b"IHDR");

    let (status, _, body) = server.send("GET", DOCTOR_PATH, Some(&token), None);
    assert_eq!(status, 200);
    let doctor = decode(&body);
    assert!(doctor.ok);
    assert_eq!(doctor.action, "doctor");
    assert_eq!(doctor.data["backend"], "fake");

    let (status, _, body) = server.send("POST", SHUTDOWN_PATH, Some(&token), Some("{}"));
    assert_eq!(status, 200);
    let shutdown = decode(&body);
    assert!(shutdown.ok);
    assert_eq!(shutdown.action, "shutdown");
    assert_eq!(shutdown.data["stopping"], true);
}

#[test]
fn a_repeated_screenshot_is_served_from_cache_with_a_note() {
    let _env = BridgeEnv::new("screenshot-cache");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();
    let request = Some("{\"window\":\"Fake Window\"}");

    let (status, head, first) = server.send("POST", SCREENSHOT_PATH, Some(&token), request);
    assert_eq!(status, 200);
    assert!(first.starts_with(&[0x89, b'P', b'N', b'G']));
    assert!(!head.contains(NOTES_HEADER));

    let (status, head, second) = server.send("POST", SCREENSHOT_PATH, Some(&token), request);
    assert_eq!(status, 200);
    assert_eq!(first, second);
    assert!(head.contains(NOTES_HEADER), "expected a cache note: {head}");
    assert!(head.to_lowercase().contains("cache"));
}

#[test]
fn accepts_a_body_sent_after_the_headers() {
    let _env = BridgeEnv::new("split-body");
    let server = TestServer::start(Arc::new(RefBackend));
    let token = server.token().to_string();
    let body = "{\"window\":\"Ref\"}";

    let mut stream = TcpStream::connect(("127.0.0.1", server.port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .expect("read timeout");

    let head = format!(
        "POST {SNAPSHOT_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\nX-Cecli-Token: {token}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    stream.write_all(head.as_bytes()).expect("write head");
    stream.flush().expect("flush head");
    std::thread::sleep(Duration::from_millis(120));
    stream.write_all(body.as_bytes()).expect("write body");

    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).expect("read response");
    let text = String::from_utf8_lossy(&raw).to_string();

    assert!(text.starts_with("HTTP/1.1 200"), "{text}");
    assert!(
        text.contains("\"ok\":true") || text.contains("\"ok\": true"),
        "{text}"
    );
}

#[test]
fn rejects_missing_and_wrong_tokens() {
    let _env = BridgeEnv::new("auth");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));

    let (status, _, body) = server.send("GET", STATE_PATH, None, None);
    assert_eq!(status, 401);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::UNAUTHORIZED
    );

    let (status, _, body) = server.send("GET", STATE_PATH, Some("deadbeef"), None);
    assert_eq!(status, 401);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::UNAUTHORIZED
    );
}

#[test]
fn unknown_route_and_wrong_method_are_reported() {
    let _env = BridgeEnv::new("routes");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send("GET", "/api/app/nope", Some(&token), None);
    assert_eq!(status, 404);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::NOT_FOUND
    );

    let (status, head, body) = server.send("GET", ACTION_PATH, Some(&token), None);
    assert_eq!(status, 405);
    assert!(head.contains("Allow: POST"));
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::INVALID_REQUEST
    );
}

#[test]
fn malformed_json_is_a_bad_request() {
    let _env = BridgeEnv::new("json");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send("POST", SNAPSHOT_PATH, Some(&token), Some("{oops"));
    assert_eq!(status, 400);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::INVALID_REQUEST
    );
}

#[test]
fn bridge_file_is_atomic_private_and_stale_files_are_cleared() {
    let env = BridgeEnv::new("file");
    let file = BridgeFile {
        version: "0.1.0".to_string(),
        platform: "test".to_string(),
        host: "127.0.0.1".to_string(),
        port: 1,
        token: "a".repeat(64),
        pid: std::process::id(),
        mode: "bridge".to_string(),
        started_at: "2026-11-19T00:00:00Z".to_string(),
    };

    write_bridge_file(&file).expect("write");
    let loaded = read_bridge_file().expect("read");
    assert_eq!(loaded.port, 1);
    assert_eq!(loaded.token, file.token);
    assert_eq!(loaded.started_at, file.started_at);

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&env.path)
            .expect("metadata")
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(mode, 0o600);
    }

    assert!(reuse_or_clear().is_none(), "port 1 is unreachable");
    assert!(read_bridge_file().is_none(), "stale file must be removed");
}

#[test]
fn action_timeout_returns_uncertain_not_an_error() {
    let _env = BridgeEnv::new("action-timeout");
    let _timeout = EnvVar::set("CECLI_APP_TIMEOUT_MS", "100");
    let server = TestServer::start(Arc::new(SlowBackend::new(Duration::from_millis(400))));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"Slow\",\"action\":\"invoke\"}"),
    );

    assert_eq!(status, 200);
    let envelope = decode(&body);
    assert!(envelope.ok);
    assert_eq!(envelope.data["delivered"], true);
    assert_eq!(envelope.data["verified"], false);
    assert_eq!(envelope.data["uncertain"], true);
}

#[test]
fn snapshot_timeout_returns_a_timeout_error() {
    let _env = BridgeEnv::new("snapshot-timeout");
    let _timeout = EnvVar::set("CECLI_APP_TIMEOUT_MS", "100");
    let server = TestServer::start(Arc::new(SlowBackend::new(Duration::from_millis(400))));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Slow\"}"),
    );

    assert_eq!(status, 200);
    let envelope = decode(&body);
    assert!(!envelope.ok);
    assert_eq!(envelope.error.expect("error").kind, error_kind::TIMEOUT);
}

#[test]
fn a_timed_out_call_reopens_the_gate_for_later_requests() {
    let _env = BridgeEnv::new("gate-reopen");
    let _timeout = EnvVar::set("CECLI_APP_TIMEOUT_MS", "100");
    let server = TestServer::start(Arc::new(SlowBackend::new(Duration::from_millis(400))));
    let token = server.token().to_string();

    // The first snapshot holds the gate for longer than the budget.
    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Slow\"}"),
    );
    assert_eq!(status, 200);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::TIMEOUT
    );

    // A later request must not inherit the wedge: it runs on the fresh gate.
    let started = Instant::now();
    let (status, _, body) = server.send("GET", WINDOWS_PATH, Some(&token), None);
    assert_eq!(status, 200);
    assert!(decode(&body).ok);
    assert!(
        started.elapsed() < Duration::from_millis(400),
        "the later request waited on the wedged call"
    );
}

#[test]
fn responses_reuse_one_health_sample_per_second() {
    let _env = BridgeEnv::new("health-cache");
    let backend = Arc::new(SlowBackend::new(Duration::ZERO));
    let counter = backend.health_counter();
    let server = TestServer::start(backend.clone());
    let token = server.token().to_string();

    for _ in 0..3 {
        let (status, _, body) = server.send("GET", WINDOWS_PATH, Some(&token), None);
        assert_eq!(status, 200);
        assert!(decode(&body).ok);
    }

    assert_eq!(
        counter.load(Ordering::SeqCst),
        1,
        "the sample should be reused inside the cache window"
    );
}

#[test]
fn actions_resolve_targets_against_the_latest_snapshot() {
    let _env = BridgeEnv::new("resolve");
    let server = TestServer::start(Arc::new(RefBackend));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\"}"),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Text Editor\"}}",
        ),
    );
    let resolved = decode(&body);
    assert!(resolved.ok, "resolved by name: {:?}", resolved.error);
    assert_eq!(resolved.data["delivered"], true);

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Missing\"}}"),
    );
    let absent = decode(&body);
    assert!(!absent.ok);
    assert_eq!(
        absent.error.expect("error").kind,
        error_kind::TARGET_NOT_FOUND
    );

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"id\":9999}}"),
    );
    let stale = decode(&body);
    assert!(!stale.ok);
    assert_eq!(stale.error.expect("error").kind, error_kind::STALE_TARGET);
}

#[test]
fn mismatched_path_is_stale_while_a_matching_path_succeeds() {
    let _env = BridgeEnv::new("identity");
    let server = TestServer::start(Arc::new(RefBackend));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\"}"),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Text Editor\",\"path\":\"Edit[Text Editor]\"}}",
        ),
    );
    let matching = decode(&body);
    assert!(matching.ok, "matching path: {:?}", matching.error);
    assert_eq!(matching.data["delivered"], true);

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Text Editor\",\"path\":\"Edit[Gone]\"}}",
        ),
    );
    let mismatched = decode(&body);
    assert!(!mismatched.ok, "a stale path must not re-match by name");
    let error = mismatched.error.expect("error");
    assert_eq!(error.kind, error_kind::STALE_TARGET);
    let details = error.details.expect("identity details");
    assert!(details
        .last_observed
        .as_deref()
        .is_some_and(|value| value.contains("Text Editor")));

    let (_, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Text Editor\",\"runtime_id\":\"fake:9\"}}",
        ),
    );
    let stale_runtime = decode(&body);
    assert!(!stale_runtime.ok);
    assert_eq!(
        stale_runtime.error.expect("error").kind,
        error_kind::STALE_TARGET
    );
}

/// Returns a truncated tree on the first snapshot and the full tree after.
#[derive(Default)]
struct TruncatingBackend {
    snapshots: std::sync::atomic::AtomicUsize,
}

impl Backend for TruncatingBackend {
    fn name(&self) -> &'static str {
        "truncating"
    }

    fn platform(&self) -> &'static str {
        "test"
    }

    fn capabilities(&self) -> Vec<String> {
        vec!["snapshot".to_string(), "action".to_string()]
    }

    fn health(&self) -> Health {
        Health::Ready
    }

    fn doctor(&self) -> crate::protocol::DoctorReport {
        crate::protocol::DoctorReport {
            platform: self.platform().to_string(),
            backend: self.name().to_string(),
            health: Health::Ready,
            ..Default::default()
        }
    }

    fn windows(&self) -> Result<Vec<crate::protocol::WindowInfo>, ErrorInfo> {
        Ok(Vec::new())
    }

    fn snapshot(
        &self,
        _request: &SnapshotRequest,
    ) -> Result<crate::protocol::Snapshot, ErrorInfo> {
        let root = ElementRecord {
            id: 0,
            control_type: "Window".to_string(),
            name: Some("Ref".to_string()),
            runtime_id: "root:0".to_string(),
            ..Default::default()
        };
        let deep = ElementRecord {
            id: 1,
            parent: Some(0),
            depth: 1,
            control_type: "Button".to_string(),
            name: Some("Deep".to_string()),
            runtime_id: "deep:1".to_string(),
            ..Default::default()
        };
        let truncated = self.snapshots.fetch_add(1, Ordering::SeqCst) == 0;
        let elements = if truncated {
            vec![root]
        } else {
            vec![root, deep]
        };

        Ok(crate::protocol::Snapshot {
            total_elements: elements.len() as u32,
            elements,
            ..Default::default()
        })
    }

    fn action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        match request
            .target
            .as_ref()
            .and_then(|target| target.runtime_id.as_deref())
        {
            Some("deep:1") => Ok(ActionResult::delivered(request.action.clone())),
            _ => Err(ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                "target lacks a resolved runtime id",
            )),
        }
    }

    fn screenshot(&self, _request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo> {
        Err(ErrorInfo::new(error_kind::UNSUPPORTED, "no screenshots"))
    }
}

#[test]
fn batch_runs_operations_in_order_and_keeps_going() {
    let _env = BridgeEnv::new("batch");
    let server = TestServer::start(Arc::new(RefBackend));
    let token = server.token().to_string();
    let body = r#"{"operations":[
        {"op":"snapshot","window":"Ref"},
        {"op":"action","window":"Ref","action":"invoke","target":{"name":"Text Editor"}},
        {"op":"action","window":"Ref","action":"invoke","target":{"name":"Missing"}},
        {"op":"bogus"}
    ]}"#;

    let (status, _, bytes) = server.send("POST", BATCH_PATH, Some(&token), Some(body));
    assert_eq!(status, 200);

    let envelope = decode(&bytes);
    assert!(envelope.ok, "{:?}", envelope.error);
    let results = envelope.data["results"].as_array().expect("results");

    assert_eq!(results.len(), 4);
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[0]["action"], "snapshot");
    assert_eq!(results[1]["ok"], true);
    assert_eq!(results[1]["data"]["delivered"], true);
    assert_eq!(results[2]["ok"], false);
    assert_eq!(results[2]["error"]["type"], error_kind::TARGET_NOT_FOUND);
    assert_eq!(results[3]["ok"], false);
    assert_eq!(results[3]["error"]["type"], error_kind::INVALID_REQUEST);
}

#[test]
fn action_refreshes_after_a_truncated_snapshot() {
    let _env = BridgeEnv::new("refresh");
    let server = TestServer::start(Arc::new(TruncatingBackend::default()));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\"}"),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"Ref\",\"action\":\"invoke\",\"target\":{\"name\":\"Deep\"}}"),
    );
    assert_eq!(status, 200);
    let envelope = decode(&body);
    assert!(envelope.ok, "retried after refresh: {:?}", envelope.error);
    assert_eq!(envelope.data["delivered"], true);
    assert_eq!(envelope.data["verified"], true);
}

#[test]
fn dialogs_endpoint_returns_only_dialog_windows() {
    let _env = BridgeEnv::new("dialogs");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send("GET", DIALOGS_PATH, Some(&token), None);
    assert_eq!(status, 200);

    let envelope = decode(&body);
    assert!(envelope.ok);
    assert_eq!(envelope.action, "dialogs");
    let dialogs = envelope.data["dialogs"].as_array().expect("dialogs array");
    assert_eq!(dialogs.len(), 1);
    assert_eq!(
        dialogs[0]["title"],
        crate::backend::fake::HIDDEN_WINDOW_TITLE
    );
    assert_eq!(dialogs[0]["dialog"], true);

    let (status, _, body) = server.send("GET", WINDOWS_PATH, Some(&token), None);
    assert_eq!(status, 200);
    assert_eq!(
        decode(&body).data.as_array().expect("window array").len(),
        3
    );
}

#[test]
fn help_lists_endpoints_actions_and_selectors() {
    let _env = BridgeEnv::new("help");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send("GET", HELP_PATH, Some(&token), None);

    assert_eq!(status, 200);

    let envelope = decode(&body);

    assert!(envelope.ok);
    assert_eq!(envelope.action, "help");
    assert_eq!(envelope.data["backend"], "fake");
    assert!(envelope.data["endpoints"].get("snapshot").is_some());
    assert!(envelope.data["actions"].get("invoke").is_some());
    assert!(envelope.data["selectors"].get("path").is_some());
    assert!(envelope.data["endpoints"].get("find").is_some());
    assert!(envelope.data["endpoints"].get("dialogs").is_some());
    assert!(envelope.data["actions"].get("drag").is_some());
    assert!(envelope.data["actions"].get("select").is_some());
    assert!(envelope.data["actions"].get("scroll_into_view").is_some());
    assert!(envelope.data["actions"].get("cell_at").is_some());
    let matrix = envelope.data["capabilities_matrix"]
        .as_object()
        .expect("capability matrix");
    for feature in [
        "windows",
        "snapshot",
        "find",
        "cell_at",
        "screenshot",
        "keys",
        "scroll",
        "set_value",
        "activate",
    ] {
        let entry = matrix
            .get(feature)
            .unwrap_or_else(|| panic!("missing matrix entry '{feature}'"));
        assert!(matches!(
            entry["status"].as_str(),
            Some("supported" | "partial" | "unsupported" | "unknown")
        ));
        assert!(entry["note"].as_str().is_some_and(|note| !note.is_empty()));
    }
    assert_eq!(matrix["screenshot"]["status"], "supported");
}

#[test]
fn find_endpoint_requires_post_and_reports_unsupported_for_fake() {
    let _env = BridgeEnv::new("find");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, head, _body) = server.send("GET", FIND_PATH, Some(&token), None);
    assert_eq!(status, 405);
    assert!(head.contains("Allow: POST"));

    let (status, _, body) = server.send(
        "POST",
        FIND_PATH,
        Some(&token),
        Some(r#"{"window":"Fake Window","match":{"roles":["Push Button"]}}"#),
    );
    assert_eq!(status, 200);

    let envelope = decode(&body);
    assert!(!envelope.ok);
    assert_eq!(envelope.action, "find");
    assert_eq!(envelope.error.expect("error").kind, error_kind::UNSUPPORTED);
    assert!(envelope
        .data
        .as_object()
        .map(|object| object.is_empty())
        .unwrap_or(false));
}

#[test]
fn find_is_available_in_batch_requests() {
    let _env = BridgeEnv::new("find-batch");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();
    let body = r#"{"operations":[{"op":"find","window":"Fake Window","match":{}}]}"#;

    let (status, _, bytes) = server.send("POST", BATCH_PATH, Some(&token), Some(body));
    assert_eq!(status, 200);

    let envelope = decode(&bytes);
    assert!(envelope.ok, "{:?}", envelope.error);
    let results = envelope.data["results"].as_array().expect("results");
    assert_eq!(results.len(), 1);
    assert_eq!(results[0]["action"], "find");
    assert_eq!(results[0]["error"]["type"], error_kind::UNSUPPORTED);
}

#[test]
fn started_at_is_rfc3339_utc() {
    assert_eq!(format_rfc3339(1_795_046_400), "2026-11-19T00:00:00Z");
    assert_eq!(format_rfc3339(1_709_210_096), "2024-02-29T12:34:56Z");
}

struct SlowBackend {
    delay: Duration,
    health_calls: Arc<AtomicU32>,
}

impl SlowBackend {
    fn new(delay: Duration) -> Self {
        Self {
            delay,
            health_calls: Arc::new(AtomicU32::new(0)),
        }
    }

    fn health_counter(&self) -> Arc<AtomicU32> {
        Arc::clone(&self.health_calls)
    }
}

impl Backend for SlowBackend {
    fn name(&self) -> &'static str {
        "slow"
    }

    fn platform(&self) -> &'static str {
        "test"
    }

    fn capabilities(&self) -> Vec<String> {
        vec!["snapshot".to_string(), "action".to_string()]
    }

    fn health(&self) -> Health {
        self.health_calls.fetch_add(1, Ordering::SeqCst);
        Health::Ready
    }

    fn doctor(&self) -> crate::protocol::DoctorReport {
        crate::protocol::DoctorReport {
            platform: self.platform().to_string(),
            backend: self.name().to_string(),
            health: Health::Ready,
            ..Default::default()
        }
    }

    fn windows(&self) -> Result<Vec<crate::protocol::WindowInfo>, ErrorInfo> {
        Ok(Vec::new())
    }

    fn snapshot(
        &self,
        _request: &SnapshotRequest,
    ) -> Result<crate::protocol::Snapshot, ErrorInfo> {
        thread::sleep(self.delay);
        Ok(crate::protocol::Snapshot::default())
    }

    fn action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        thread::sleep(self.delay);
        Ok(ActionResult::delivered(request.action.clone()))
    }

    fn screenshot(&self, _request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo> {
        Ok(vec![0x89, b'P', b'N', b'G'])
    }
}

struct RefBackend;

impl Backend for RefBackend {
    fn name(&self) -> &'static str {
        "ref"
    }

    fn platform(&self) -> &'static str {
        "test"
    }

    fn capabilities(&self) -> Vec<String> {
        vec!["snapshot".to_string(), "action".to_string()]
    }

    fn health(&self) -> Health {
        Health::Ready
    }

    fn doctor(&self) -> crate::protocol::DoctorReport {
        crate::protocol::DoctorReport {
            platform: self.platform().to_string(),
            backend: self.name().to_string(),
            health: Health::Ready,
            ..Default::default()
        }
    }

    fn windows(&self) -> Result<Vec<crate::protocol::WindowInfo>, ErrorInfo> {
        Ok(Vec::new())
    }

    fn snapshot(
        &self,
        _request: &SnapshotRequest,
    ) -> Result<crate::protocol::Snapshot, ErrorInfo> {
        Ok(crate::protocol::Snapshot {
            elements: vec![ElementRecord {
                id: 0,
                parent: None,
                depth: 0,
                runtime_id: "fake:0".to_string(),
                control_type: "Edit".to_string(),
                name: Some("Text Editor".to_string()),
                automation_id: Some("edit".to_string()),
                enabled: true,
                ..Default::default()
            }],
            total_elements: 1,
            ..Default::default()
        })
    }

    fn action(&self, request: &ActionRequest) -> Result<ActionResult, ErrorInfo> {
        match request
            .target
            .as_ref()
            .and_then(|target| target.runtime_id.as_deref())
        {
            Some("fake:0") => Ok(ActionResult::delivered(request.action.clone())),
            _ => Err(ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                "target lacks a resolved runtime id",
            )),
        }
    }

    fn screenshot(&self, _request: &ScreenshotRequest) -> Result<Vec<u8>, ErrorInfo> {
        Err(ErrorInfo::new(error_kind::UNSUPPORTED, "no screenshots"))
    }
}
#[test]
fn snapshot_notes_name_each_truncation_cause() {
    let by_elements = Snapshot {
        truncated: true,
        truncated_by: Some("max_elements".to_string()),
        elements: vec![ElementRecord::default(); 3],
        ..Default::default()
    };
    assert_eq!(
        snapshot_notes(&by_elements),
        vec!["snapshot cut by max_elements (kept 3)".to_string()]
    );

    let by_children = Snapshot {
        truncated: true,
        children_cut: 7,
        ..Default::default()
    };
    assert_eq!(
        snapshot_notes(&by_children),
        vec!["snapshot cut by max_children (7 children dropped)".to_string()]
    );

    let both = Snapshot {
        truncated: true,
        truncated_by: Some("max_children".to_string()),
        children_cut: 7,
        ..Default::default()
    };
    assert_eq!(snapshot_notes(&both).len(), 1);
    assert!(snapshot_notes(&Snapshot::default()).is_empty());
}

#[test]
fn capability_matrix_reports_platform_specific_support() {
    let linux = capability_matrix(
        "linux-atspi",
        "linux",
        &["windows", "snapshot", "action", "find"]
            .iter()
            .map(|value| (*value).to_string())
            .collect::<Vec<String>>(),
    );

    assert_eq!(linux["windows"]["status"], "supported");
    assert_eq!(linux["snapshot"]["status"], "supported");
    assert_eq!(linux["find"]["status"], "supported");
    assert_eq!(linux["cell_at"]["status"], "partial");
    assert_eq!(linux["screenshot"]["status"], "partial");
    assert_eq!(linux["keys"]["status"], "unsupported");
    assert_eq!(linux["scroll"]["status"], "unsupported");
    assert_eq!(linux["set_value"]["status"], "supported");
    assert_eq!(linux["activate"]["status"], "unsupported");

    let linux_display = capability_matrix(
        "linux-atspi",
        "linux",
        &[
            "windows",
            "snapshot",
            "action",
            "find",
            "xtest",
            "screenshot",
        ]
        .iter()
        .map(|value| (*value).to_string())
        .collect::<Vec<String>>(),
    );

    assert_eq!(linux_display["keys"]["status"], "supported");
    assert_eq!(linux_display["scroll"]["status"], "supported");
    assert_eq!(linux_display["activate"]["status"], "supported");
    assert_eq!(linux_display["screenshot"]["status"], "supported");

    let fake = capability_matrix(
        "fake",
        "fake",
        &["windows", "snapshot", "action", "screenshot"]
            .iter()
            .map(|value| (*value).to_string())
            .collect::<Vec<String>>(),
    );

    assert_eq!(fake["screenshot"]["status"], "supported");
    assert_eq!(fake["cell_at"]["status"], "unsupported");
    assert_eq!(fake["keys"]["status"], "supported");
    assert_eq!(fake["scroll"]["status"], "supported");
    assert_eq!(fake["set_value"]["status"], "supported");
    assert_eq!(fake["activate"]["status"], "supported");
}
#[test]
fn unresolved_selector_reports_near_miss_details() {
    let _env = BridgeEnv::new("diagnosis");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\"}"),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Fake Window\",\"action\":\"invoke\",\"target\":{\"name\":\"Text\"}}",
        ),
    );
    assert_eq!(status, 200);

    let envelope = decode(&body);
    assert!(!envelope.ok);
    let details = envelope
        .error
        .expect("error")
        .details
        .expect("diagnosis details");
    assert!(details
        .candidates
        .iter()
        .any(|candidate| candidate.contains("Text Editor")));
    assert!(details
        .scope
        .as_deref()
        .is_some_and(|scope| scope.contains("elements")));
    assert!(details.last_observed.is_some());
}

#[test]
fn launch_then_close_round_trips_through_the_fake_backend() {
    let _env = BridgeEnv::new("launch-close");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        LAUNCH_PATH,
        Some(&token),
        Some("{\"app\":\"notepad.exe\",\"args\":[\"notes.txt\"]}"),
    );
    assert_eq!(status, 200);
    let launched = decode(&body);
    assert!(launched.ok);
    assert_eq!(launched.action, "launch");
    assert_eq!(launched.data["app"], "notepad.exe");
    assert!(launched.data["pid"].as_u64().is_some());
    assert_eq!(launched.data["window"]["title"], "notes.txt");

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"notes.txt\",\"action\":\"close\"}"),
    );
    assert_eq!(status, 200);
    let closed = decode(&body);
    assert!(closed.ok);
    assert_eq!(closed.data["delivered"], true);
    assert_eq!(closed.data["verified"], true);

    let (status, _, body) = server.send("GET", WINDOWS_PATH, Some(&token), None);
    assert_eq!(status, 200);
    let windows = decode(&body);
    assert!(!windows
        .data
        .as_array()
        .expect("window list")
        .iter()
        .any(|window| window["title"] == "notes.txt"));
}

#[test]
fn launch_rejects_an_empty_app() {
    let _env = BridgeEnv::new("launch-empty");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, body) =
        server.send("POST", LAUNCH_PATH, Some(&token), Some("{\"app\":\"   \"}"));

    assert_eq!(status, 400);
    let envelope = decode(&body);
    assert!(!envelope.ok);
    assert_eq!(
        envelope.error.expect("error").kind,
        error_kind::INVALID_REQUEST
    );
}

#[test]
fn chords_become_sendkeys_before_dispatch() {
    let _env = BridgeEnv::new("chords");
    let backend = Arc::new(crate::backend::fake::FakeBackend::ready());
    let server = TestServer::start(Arc::clone(&backend) as Arc<dyn Backend>);
    let token = server.token().to_string();

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some(
            "{\"window\":\"Fake Window\",\"action\":\"keys\",\"args\":{\"chord\":\"Ctrl+S\"}}",
        ),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);
    assert_eq!(backend.state().last_keys.as_deref(), Some("^s"));

    let (status, _, body) = server.send(
        "POST",
        ACTION_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\",\"action\":\"keys\",\"args\":{\"chords\":[\"Ctrl+A\",\"Delete\"]}}"),
    );
    assert_eq!(status, 200);
    assert!(decode(&body).ok);
    assert_eq!(backend.state().last_keys.as_deref(), Some("^a{DELETE}"));
}

#[test]
fn keys_chord_conflicts_and_bad_chords_are_invalid_requests() {
    let _env = BridgeEnv::new("chord-errors");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    for payload in [
        "{\"window\":\"Fake Window\",\"action\":\"keys\",\"args\":{\"keys\":\"^s\",\"chord\":\"Ctrl+S\"}}",
        "{\"window\":\"Fake Window\",\"action\":\"keys\",\"args\":{\"chord\":\"Ctrl+Nope\"}}",
        "{\"window\":\"Fake Window\",\"action\":\"keys\",\"args\":{\"chord\":\"Ctrl\"}}",
    ] {
        let (status, _, body) = server.send("POST", ACTION_PATH, Some(&token), Some(payload));
        assert_eq!(status, 200, "payload {payload}");
        let envelope = decode(&body);
        assert!(!envelope.ok, "payload {payload}");
        assert_eq!(
            envelope.error.expect("error").kind,
            error_kind::INVALID_REQUEST,
            "payload {payload}"
        );
    }
}

#[test]
fn full_screen_screenshots_are_png_and_exclude_targets() {
    let _env = BridgeEnv::new("full-screen");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, head, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"full_screen\":true}"),
    );
    assert_eq!(status, 200);
    assert!(head.contains("Content-Type: image/png"));
    assert!(body.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]));
    assert_eq!(png_size(&body), (64, 48));

    let (status, _, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"full_screen\":true,\"target\":{\"name\":\"Save\"}}"),
    );
    assert_eq!(status, 400);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::INVALID_REQUEST
    );
}

#[test]
fn full_screen_screenshots_include_metadata_when_requested() {
    let _env = BridgeEnv::new("full-screen-metadata");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, head, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"full_screen\":true,\"include_metadata\":true}"),
    );
    assert_eq!(status, 200);
    assert!(head.contains("Content-Type: application/json"));
    let envelope = decode(&body);
    let data = envelope.data;
    assert!(!data.is_null());
    assert!(!data["png_base64"].as_str().unwrap_or_default().is_empty());
    assert_eq!(data["metadata"]["origin_x"], 0);
    assert_eq!(data["metadata"]["origin_y"], 0);
    assert_eq!(data["metadata"]["scale"], 1.0);
}

#[test]
fn full_screen_screenshots_bypass_the_cache_when_metadata_is_requested() {
    let _env = BridgeEnv::new("full-screen-metadata-cache");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();
    let body = Some("{\"full_screen\":true,\"include_metadata\":true}");

    for _ in 0..2 {
        let (status, _, body) = server.send("POST", SCREENSHOT_PATH, Some(&token), body);
        assert_eq!(status, 200);
        assert!(!decode(&body).data.is_null());
    }
}

#[test]
fn element_screenshots_are_cropped_to_the_element_bounds() {
    let _env = BridgeEnv::new("element-shot");
    let server = TestServer::start(Arc::new(crate::backend::fake::FakeBackend::ready()));
    let token = server.token().to_string();

    let (status, _, _) = server.send(
        "POST",
        SNAPSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\"}"),
    );
    assert_eq!(status, 200);

    let (status, head, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"Fake Window\",\"target\":{\"name\":\"Save\"}}"),
    );
    assert_eq!(status, 200);
    assert!(head.contains("Content-Type: image/png"));
    assert_eq!(png_size(&body), (80, 28));

    let (status, _, body) = server.send(
        "POST",
        SCREENSHOT_PATH,
        Some(&token),
        Some("{\"window\":\"\",\"full_screen\":false}"),
    );
    assert_eq!(status, 400);
    assert_eq!(
        decode(&body).error.expect("error").kind,
        error_kind::INVALID_REQUEST
    );
}

#[test]
fn control_lease_manager_acquires_renews_releases_and_expires() {
    let mut manager = ControlLeaseManager::default();
    assert!(!manager.status().active);

    let acquired = manager
        .acquire(&ControlLeaseRequest {
            op: "acquire".to_string(),
            owner: Some("alice".to_string()),
            task_id: Some("task-1".to_string()),
            ttl_ms: Some(5_000),
            ..Default::default()
        })
        .unwrap();
    assert!(acquired.active);
    let lease_id = acquired.lease_id.clone().expect("lease id");
    assert_eq!(lease_id.len(), 32);
    assert_eq!(acquired.owner.as_deref(), Some("alice"));
    assert_eq!(acquired.task_id.as_deref(), Some("task-1"));
    assert!(acquired.expires_in_ms.unwrap() > 0);

    let busy = manager
        .acquire(&ControlLeaseRequest {
            op: "acquire".to_string(),
            ..Default::default()
        })
        .unwrap_err();
    assert_eq!(busy.kind, error_kind::CONTROL_BUSY);

    let wrong = manager
        .renew(&ControlLeaseRequest {
            op: "renew".to_string(),
            lease_id: Some("wrong".to_string()),
            ..Default::default()
        })
        .unwrap_err();
    assert_eq!(wrong.kind, error_kind::CONTROL_LEASE_REQUIRED);

    let renewed = manager
        .renew(&ControlLeaseRequest {
            op: "renew".to_string(),
            lease_id: Some(lease_id.clone()),
            ttl_ms: Some(10_000),
            ..Default::default()
        })
        .unwrap();
    assert!(renewed.active);
    assert!(renewed.expires_in_ms.unwrap() > 5_000);

    manager.validate(Some(&lease_id)).unwrap();
    assert_eq!(
        manager.validate(None).unwrap_err().kind,
        error_kind::CONTROL_LEASE_REQUIRED
    );

    let released = manager
        .release(&ControlLeaseRequest {
            op: "release".to_string(),
            lease_id: Some(lease_id.clone()),
            ..Default::default()
        })
        .unwrap();
    assert!(!released.active);
    assert!(released.lease_id.is_none());
    assert!(!manager.status().active);
    assert_eq!(
        manager.validate(Some(&lease_id)).unwrap_err().kind,
        error_kind::CONTROL_LEASE_REQUIRED
    );

    let expiring = manager
        .acquire(&ControlLeaseRequest {
            op: "acquire".to_string(),
            ttl_ms: Some(1),
            ..Default::default()
        })
        .unwrap();
    assert!(expiring.active);
    thread::sleep(Duration::from_millis(10));

    let status = manager.status();
    assert!(!status.active);
    assert!(status.lease_id.is_none());
    assert_eq!(
        manager
            .validate(expiring.lease_id.as_deref())
            .unwrap_err()
            .kind,
        error_kind::CONTROL_LEASE_REQUIRED
    );

    let default_ttl = manager
        .acquire(&ControlLeaseRequest {
            op: "acquire".to_string(),
            ..Default::default()
        })
        .unwrap();
    let default_remaining = default_ttl.expires_in_ms.expect("remaining");
    assert!(default_remaining > 55_000 && default_remaining <= 60_000);
}

#[test]
fn control_lease_gates_whole_screen_actions_against_the_fake() {
    let _env = BridgeEnv::new("control-lease");
    let backend = Arc::new(crate::backend::fake::FakeBackend::ready());
    let server = TestServer::start(Arc::clone(&backend) as Arc<dyn Backend>);
    let token = server.token().to_string();

    let unleased = json!({"action":"click","point":{"x":10,"y":20}}).to_string();
    let (status, _, body) =
        server.send("POST", SCREEN_ACTION_PATH, Some(&token), Some(&unleased));
    assert_eq!(status, 200);
    let envelope = decode(&body);
    assert!(!envelope.ok);
    assert_eq!(
        envelope.error.expect("error").kind,
        error_kind::CONTROL_LEASE_REQUIRED
    );

    let acquire = json!({
        "op":"acquire",
        "owner":"python",
        "task_id":"task-1",
        "ttl_ms":5000
    })
    .to_string();
    let (status, _, body) =
        server.send("POST", CONTROL_LEASE_PATH, Some(&token), Some(&acquire));
    assert_eq!(status, 200);
    let envelope = decode(&body);
    assert!(envelope.ok);
    assert_eq!(envelope.action, "control_lease");
    assert_eq!(envelope.data["active"], true);
    assert_eq!(envelope.data["owner"], "python");
    assert_eq!(envelope.data["task_id"], "task-1");
    let lease_id = envelope.data["lease_id"]
        .as_str()
        .expect("lease_id")
        .to_string();
    assert_eq!(lease_id.len(), 32);
    assert!(envelope.data["expires_in_ms"].as_u64().unwrap() > 0);

    let status_body = json!({"op":"status"}).to_string();
    let (_, _, body) =
        server.send("POST", CONTROL_LEASE_PATH, Some(&token), Some(&status_body));
    let status_envelope = decode(&body);
    assert!(status_envelope.ok);
    assert_eq!(status_envelope.data["active"], true);
    assert_eq!(status_envelope.data["lease_id"], lease_id.as_str());

    let second_acquire = json!({"op":"acquire"}).to_string();
    let (_, _, body) = server.send(
        "POST",
        CONTROL_LEASE_PATH,
        Some(&token),
        Some(&second_acquire),
    );
    let busy = decode(&body);
    assert!(!busy.ok);
    assert_eq!(busy.error.expect("error").kind, error_kind::CONTROL_BUSY);

    let renew_body = json!({"op":"renew","lease_id":lease_id,"ttl_ms":6000}).to_string();
    let (_, _, body) = server.send("POST", CONTROL_LEASE_PATH, Some(&token), Some(&renew_body));
    let renewed = decode(&body);
    assert!(renewed.ok);
    assert_eq!(renewed.data["active"], true);
    assert!(renewed.data["expires_in_ms"].as_u64().unwrap() > 5_000);

    let actions = vec![
        json!({"action":"click","point":{"x":10,"y":20},"lease_id":lease_id}),
        json!({
            "action":"drag",
            "point":{"x":1,"y":2},
            "to_point":{"x":3,"y":4},
            "lease_id":lease_id
        }),
        json!({
            "action":"scroll",
            "direction":"up",
            "amount":5,
            "point":{"x":7,"y":8},
            "lease_id":lease_id
        }),
        json!({"action":"keys","chord":"Ctrl+S","lease_id":lease_id}),
        json!({"action":"type_text","text":"hello","lease_id":lease_id}),
    ];
    for action in actions {
        let payload = action.to_string();
        let (status, _, body) =
            server.send("POST", SCREEN_ACTION_PATH, Some(&token), Some(&payload));
        assert_eq!(status, 200);
        let envelope = decode(&body);
        assert!(envelope.ok, "screen action failed: {:?}", envelope.error);
        assert_eq!(envelope.action, "screen_action");
        assert_eq!(envelope.data["delivered"], true);
        assert_eq!(envelope.data["verified"], false);
    }

    {
        let state = backend.state();
        assert_eq!(
            state.screen_actions,
            vec!["click", "drag", "scroll", "keys", "type_text"]
        );
        assert_eq!(
            state.screen_point.map(|point| (point.x, point.y)),
            Some((7, 8))
        );
        assert_eq!(state.screen_drags.len(), 1);
        assert_eq!(
            (
                state.screen_drags[0].0.x,
                state.screen_drags[0].0.y,
                state.screen_drags[0].1.x,
                state.screen_drags[0].1.y
            ),
            (1, 2, 3, 4)
        );
        assert_eq!(
            state
                .scrolls
                .last()
                .map(|(direction, amount)| (direction.as_str(), *amount)),
            Some(("up", 5))
        );
        assert_eq!(state.last_keys.as_deref(), Some("^s"));
        assert_eq!(state.screen_text.as_deref(), Some("hello"));
    }

    let release_body = json!({"op":"release","lease_id":lease_id}).to_string();
    let (_, _, body) = server.send(
        "POST",
        CONTROL_LEASE_PATH,
        Some(&token),
        Some(&release_body),
    );
    let released = decode(&body);
    assert!(released.ok);
    assert_eq!(released.data["active"], false);
    assert!(released.data.get("lease_id").is_none());

    let after_release = json!({
        "action":"click",
        "point":{"x":10,"y":20},
        "lease_id":lease_id
    })
    .to_string();
    let (_, _, body) = server.send(
        "POST",
        SCREEN_ACTION_PATH,
        Some(&token),
        Some(&after_release),
    );
    let rejected = decode(&body);
    assert!(!rejected.ok);
    assert_eq!(
        rejected.error.expect("error").kind,
        error_kind::CONTROL_LEASE_REQUIRED
    );

    let (_, _, body) =
        server.send("POST", CONTROL_LEASE_PATH, Some(&token), Some(&status_body));
    assert!(!decode(&body).data["active"].as_bool().unwrap());
}

fn png_size(bytes: &[u8]) -> (u32, u32) {
    assert!(bytes.len() >= 24, "png too short");
    let width = u32::from_be_bytes(bytes[16..20].try_into().expect("width"));
    let height = u32::from_be_bytes(bytes[20..24].try_into().expect("height"));

    (width, height)
}