#![cfg(unix)]

//! Regression coverage for maintenance scheduling outside a request.
//!
//! The store portions use the real `ArtifactStore` with `ManualClock`. The
//! server portions spawn the compiled binary, keep stdin open, and send no
//! requests, so they fail if maintenance only runs once at startup or only
//! after a tools/call.

use std::fs;
use std::io::{BufRead, BufReader, Write};
#[cfg(target_os = "linux")]
use std::os::fd::AsRawFd;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use artifacts::{
    ArtifactStore, ManualClock, Owner, RETENTION_MS, RetireReason, TOMBSTONE_MS, VerifiedScope,
};
use serde_json::{Value, json};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const JOB: &str = "11111111111111111111111111111111-44444444444444444444444444444444";
const MAINTENANCE_INTERVAL_ENV: &str = "MCP_REAPER_TEST_MAINTENANCE_INTERVAL_MS";
const TEST_INTERVAL_MS: u64 = 150;
// Allow for process startup and a loaded host while staying below the 10s
// interval used by the startup-only test.
const TEST_DEADLINE_MS: u64 = 3_000;

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct TestRoot {
    path: PathBuf,
}

impl TestRoot {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-maintenance-schedule-{}-{label}-{sequence}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn artifact_directory(&self, artifact_id: &str) -> PathBuf {
        self.path
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
            .join(artifact_id)
    }

    fn write_manifest(&self) {
        let instances = self.path.join("instances");
        fs::create_dir_all(&instances).unwrap();
        fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
        let heartbeat = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_millis() as u64;
        let path = instances.join(format!("{INSTANCE}.json"));
        fs::write(
            &path,
            json!({
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "heartbeat_unix_ms": heartbeat,
                "reaper_version": "fixture",
                "bridge_version": "fixture"
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    }
}

impl Drop for TestRoot {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
}

fn scope() -> VerifiedScope {
    VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap()
}

fn owner() -> Owner {
    Owner::new(INSTANCE, SESSION, PROJECT, JOB).unwrap()
}

fn binary_format() -> Value {
    json!({"kind": "binary", "media_type": "application/octet-stream"})
}

/// Seed through the production store with an injected creation timestamp.
/// `base_ms` is in the past relative to the server's real clock, so no test
/// waits for the real one-hour/24-hour durations.
fn seed_artifact(root: &TestRoot, base_ms: u64, retire: bool) -> String {
    let store =
        ArtifactStore::open_with_clock(root.path(), scope(), Arc::new(ManualClock::new(base_ms)))
            .unwrap();
    let artifact = store
        .commit(&owner(), binary_format(), b"maintenance schedule payload")
        .unwrap();
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    if retire {
        store
            .retire_artifact(&artifact_id, RetireReason::Expired)
            .unwrap();
    }
    artifact_id
}

fn readiness(root: &TestRoot, artifact_id: &str) -> Value {
    let bytes = fs::read(root.artifact_directory(artifact_id).join("record.json")).unwrap();
    serde_json::from_slice(&bytes).unwrap()
}

#[cfg(target_os = "linux")]
#[test]
fn first_discovery_and_shutdown_stay_bounded_during_stalled_process_probes() {
    let root = TestRoot::new("stalled-ps");
    root.write_manifest();
    let artifact = seed_artifact(&root, now_ms(), false);
    let registry = root.path().join("instances");
    let fake = root.path().join("ps");
    let trace = root.path().join("ps-invocations");
    fs::write(
        &fake,
        "#!/bin/sh\nprintf '%s %s\\n' \"$$\" \"$2\" >> \"$PS_TRACE\"\nexec /bin/sleep 30\n",
    )
    .unwrap();
    fs::set_permissions(&fake, fs::Permissions::from_mode(0o700)).unwrap();
    for index in 1..=36 {
        let id = if index == 36 {
            INSTANCE.to_owned()
        } else {
            format!("{index:032x}")
        };
        let manifest = registry.join(format!("{id}.json"));
        fs::write(&manifest, json!({
            "instance_id": id, "session_id": SESSION, "reaper_version": "fixture",
            "bridge_version": "fixture", "heartbeat_unix_ms": now_ms() + 60_000,
            "process_id": index.to_string(), "process_start": "fixture", "process_start_kind": "posix-ps-start",
        }).to_string()).unwrap();
        fs::set_permissions(&manifest, fs::Permissions::from_mode(0o600)).unwrap();
    }
    let mut child = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .args(["--bridge-dir", root.path().to_str().unwrap()])
        .env("PATH", root.path())
        .env("PS_TRACE", &trace)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let stdin = child.stdin.take();
    let mut server = IdleServer {
        stdout: BufReader::new(child.stdout.take().unwrap()),
        child,
        stdin,
    };
    let wait = std::time::Instant::now() + Duration::from_secs(1);
    while !trace.exists() {
        assert!(
            std::time::Instant::now() < wait,
            "retained owner was never probed"
        );
        thread::sleep(Duration::from_millis(2));
    }
    writeln!(server.stdin.as_mut().unwrap(),
        r#"{{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{{"name":"list_instances","arguments":{{}}}}}}"#).unwrap();
    let mut ready = libc::pollfd {
        fd: server.stdout.get_ref().as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    assert_eq!(
        unsafe { libc::poll(&mut ready, 1, 500) },
        1,
        "first discovery stalled"
    );
    let mut line = String::new();
    server.stdout.read_line(&mut line).unwrap();
    let reply: Value = serde_json::from_str(&line).unwrap();
    assert_eq!(reply["result"]["structuredContent"]["instances"], json!([]));
    drop(server.stdin.take());
    let wait = std::time::Instant::now() + Duration::from_secs(1);
    while server.child.try_wait().unwrap().is_none() {
        assert!(
            std::time::Instant::now() < wait,
            "stdio shutdown waited for stalled ps"
        );
        thread::sleep(Duration::from_millis(2));
    }
    let probes = fs::read_to_string(trace).unwrap();
    let (pid, requested) = probes.trim_end().split_once(' ').unwrap();
    assert_eq!(
        requested, "36",
        "empty future-dated registrations were probed: {probes}"
    );
    assert!(
        !Path::new("/proc").join(pid).exists(),
        "stalled probe was not reaped"
    );
    assert_eq!(readiness(&root, &artifact)["state"], "ready");
}

struct IdleServer {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<std::process::ChildStdout>,
}

impl IdleServer {
    fn spawn_raw(root: &TestRoot, interval_ms: u64, use_cli: bool) -> Self {
        let mut command = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"));
        command
            .arg("--bridge-dir")
            .arg(root.path())
            .args(["--timeout-ms", "100"]);
        if use_cli {
            command
                .arg("--maintenance-interval-ms")
                .arg(interval_ms.to_string());
        } else {
            command.env(MAINTENANCE_INTERVAL_ENV, interval_ms.to_string());
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let stdin = child.stdin.take();
        let stdout = BufReader::new(child.stdout.take().unwrap());
        Self {
            child,
            stdin,
            stdout,
        }
    }

    fn spawn(root: &TestRoot, interval_ms: u64) -> Self {
        // The compiled server must expose one deterministic test interval hook.
        // Accept a hidden CLI flag or the environment variable so the core
        // owner can provide either without changing this integration test.
        let mut cli = Self::spawn_raw(root, interval_ms, true);
        thread::sleep(Duration::from_millis(50));
        if cli.child.try_wait().unwrap().is_none() {
            return cli;
        }
        let mut environment = Self::spawn_raw(root, interval_ms, false);
        thread::sleep(Duration::from_millis(50));
        assert!(
            environment.child.try_wait().unwrap().is_none(),
            "server rejected both --maintenance-interval-ms and {MAINTENANCE_INTERVAL_ENV}"
        );
        environment
    }

    fn request(&mut self, request: &Value) -> Value {
        let stdin = self.stdin.as_mut().expect("idle server stdin");
        writeln!(stdin, "{request}").unwrap();
        stdin.flush().unwrap();
        let mut line = String::new();
        self.stdout.read_line(&mut line).unwrap();
        assert!(!line.is_empty(), "server closed without a response");
        serde_json::from_str(&line).unwrap()
    }

    fn assert_running(&mut self) {
        assert!(
            self.child.try_wait().unwrap().is_none(),
            "server exited during the idle maintenance window"
        );
    }
}

impl Drop for IdleServer {
    fn drop(&mut self) {
        drop(self.stdin.take());
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[test]
fn retention_and_tombstone_boundaries_use_the_injected_store_clock() {
    let root = TestRoot::new("store-clock");
    let clock = Arc::new(ManualClock::new(1_800_000_000_000));
    let store = ArtifactStore::open_with_clock(root.path(), scope(), clock.clone()).unwrap();
    let artifact = store
        .commit(&owner(), binary_format(), b"retention boundary")
        .unwrap();
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let directory = root.artifact_directory(&artifact_id);
    let created = 1_800_000_000_000;

    clock.set(created + RETENTION_MS - 1);
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 0, "ready artifact retired before one hour");
    assert!(directory.join("payload").exists());

    clock.set(created + RETENTION_MS);
    let report = store.sweep().unwrap();
    assert_eq!(
        report.retired, 1,
        "ready artifact was not retired at one hour"
    );
    assert!(!directory.join("payload").exists());
    let retired = readiness(&root, &artifact_id);
    assert_eq!(retired["state"], "retired");
    let retired_unix_ms = retired["retired_unix_ms"].as_u64().unwrap();
    assert_eq!(retired_unix_ms, created + RETENTION_MS);

    clock.set(retired_unix_ms + TOMBSTONE_MS - 1);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "tombstone removed before 24 hours");
    assert!(directory.exists());

    clock.set(retired_unix_ms + TOMBSTONE_MS);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 1, "tombstone was not removed at 24 hours");
    assert!(!directory.exists());
}

#[test]
fn idle_server_maintains_without_requests_and_cleans_post_start_expiry() {
    let root = TestRoot::new("idle");
    root.write_manifest();
    let mut server = IdleServer::spawn(&root, TEST_INTERVAL_MS);

    // Let startup maintenance and at least two idle ticks complete. Artifacts
    // created only after this point cannot be reclaimed by a startup-only bug.
    thread::sleep(Duration::from_millis(TEST_INTERVAL_MS * 3));
    server.assert_running();

    let now = now_ms();
    let expired = seed_artifact(&root, now - RETENTION_MS - 5_000, false);
    let tombstone = seed_artifact(&root, now - TOMBSTONE_MS - 5_000, true);
    let tombstone_directory = root.artifact_directory(&tombstone);
    assert!(tombstone_directory.exists(), "tombstone fixture missing");

    // Keep stdin open and send no requests. A timer that only runs after input
    // cannot satisfy this assertion.
    let deadline = std::time::Instant::now() + Duration::from_millis(TEST_DEADLINE_MS);
    while std::time::Instant::now() < deadline {
        let retired = readiness(&root, &expired)["state"] == "retired";
        let payload_removed = !root.artifact_directory(&expired).join("payload").exists();
        if retired && payload_removed && !tombstone_directory.exists() {
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }

    server.assert_running();
    assert_eq!(
        readiness(&root, &expired)["state"],
        "retired",
        "idle server did not retire an artifact that expired after startup (test hook `{MAINTENANCE_INTERVAL_ENV}`)"
    );
    assert!(
        !root.artifact_directory(&expired).join("payload").exists(),
        "retired artifact payload was not removed"
    );
    assert!(
        !tombstone_directory.exists(),
        "idle server did not remove an aged tombstone after startup"
    );
}

#[test]
fn startup_maintenance_retires_expiry_before_any_request() {
    let root = TestRoot::new("startup");
    root.write_manifest();
    let now = now_ms();
    let expired = seed_artifact(&root, now - RETENTION_MS - 5_000, false);
    let tombstone = seed_artifact(&root, now - TOMBSTONE_MS - 5_000, true);
    let tombstone_directory = root.artifact_directory(&tombstone);

    // A long interval ensures only startup maintenance can satisfy this test.
    let mut server = IdleServer::spawn(&root, 10_000);
    let deadline = std::time::Instant::now() + Duration::from_millis(TEST_DEADLINE_MS);
    while std::time::Instant::now() < deadline {
        let ready = root.artifact_directory(&expired).join("record.json");
        let retired = fs::read(&ready)
            .ok()
            .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
            .is_some_and(|value| value["state"] == "retired");
        if retired && !tombstone_directory.exists() {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }

    server.assert_running();
    assert_eq!(
        readiness(&root, &expired)["state"],
        "retired",
        "startup maintenance did not expire a ready artifact before any request"
    );
    assert!(
        !tombstone_directory.exists(),
        "startup maintenance did not remove an aged tombstone"
    );
}

#[test]
fn artifact_admission_maintains_expiry_before_opening_a_lease() {
    let root = TestRoot::new("admission");
    root.write_manifest();
    // Long enough that the idle timer cannot mask the admission path.
    let mut server = IdleServer::spawn(&root, 10_000);
    thread::sleep(Duration::from_millis(200));

    let artifact_id = seed_artifact(&root, now_ms() - RETENTION_MS - 5_000, false);
    // Existing-lease calls targeting a different instance must not run a
    // global sweep. The expired record is a witness until admission below.
    for operation in ["read_artifact", "renew_artifact", "release_artifact"] {
        let mut arguments = json!({
            "target": {"instance_id": "f".repeat(32), "project_id": PROJECT},
            "expected_session_id": SESSION,
            "artifact_id": artifact_id,
            "lease_id": format!("lease1_{}", "5".repeat(32))
        });
        if operation == "read_artifact" {
            arguments["offset_bytes"] = json!(0);
            arguments["limit_bytes"] = json!(16);
        }
        let response = server.request(&json!({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": operation, "arguments": arguments}
        }));
        assert_eq!(
            response["result"]["structuredContent"]["error"]["code"],
            "unavailable"
        );
        assert_eq!(
            readiness(&root, &artifact_id)["state"],
            "ready",
            "{operation}"
        );
    }
    let request = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "open_artifact",
            "arguments": {
                "target": {"instance_id": INSTANCE, "project_id": PROJECT},
                "expected_session_id": SESSION,
                "artifact_id": artifact_id
            }
        }
    });
    // A live monotonic window is established on the first metadata sweep. A
    // second admission is still before any unrelated request and proves the
    // admission boundary itself runs maintenance again.
    let _ = server.request(&request);
    thread::sleep(Duration::from_millis(25));
    let response = server.request(&request);

    assert_eq!(
        readiness(&root, &artifact_id)["state"],
        "retired",
        "artifact admission did not run maintenance before opening the expired artifact"
    );
    assert_eq!(
        response["result"]["isError"], true,
        "expired artifact was admitted before maintenance: {response}"
    );
    assert_eq!(
        response["result"]["structuredContent"]["error"]["code"],
        "unavailable"
    );
}
