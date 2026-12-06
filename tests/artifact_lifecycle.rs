#![cfg(unix)]

//! Production Lua producer -> public Rust store -> compiled MCP projection.
//!
//! These tests load the shipped `bridge/mcp_reaper_artifacts.lua` through
//! `tests/fixtures/artifact-lifecycle/produce.lua` and then use the real
//! `ArtifactStore` or the compiled `mcp-reaper` binary. No handcrafted
//! `staged.json` fixture and no native REAPER process is used.
//!
//! The Lua fixture writes private reservation/staging files, job-local binary
//! writers, deferred finishes, aborts and digest-mismatch manifests. The Rust
//! side owns the authoritative job journal and checks public projection.

#[path = "../src/artifacts.rs"]
mod artifacts;
#[path = "../src/process_identity.rs"]
mod process_identity;

use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use artifacts::{ArtifactStore, ManualClock, Owner, RetireReason, VerifiedScope};
use process_identity::{ProcessState, probe};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const JOB: &str = "11111111111111111111111111111111-44444444444444444444444444444444";
const T0: u64 = 1_800_000_000_000;
const LUA_FIXTURE: &str = "tests/fixtures/artifact-lifecycle/produce.lua";

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Root(PathBuf);

impl Root {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-artifact-lifecycle-{}-{}-{}-{}",
            std::process::id(),
            label,
            sequence,
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        Self(path)
    }

    fn path(&self) -> &Path {
        &self.0
    }

    fn artifact_directory(&self, artifact_id: &str) -> PathBuf {
        self.0
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
            .join(artifact_id)
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn sha256(bytes: &[u8]) -> String {
    let mut digest = Sha256::new();
    digest.update(bytes);
    format!("{:x}", digest.finalize())
}

fn owner() -> Owner {
    Owner::new(INSTANCE, SESSION, PROJECT, JOB).unwrap()
}

fn scope() -> VerifiedScope {
    VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap()
}

fn binary_format() -> Value {
    json!({"kind": "binary", "media_type": "application/octet-stream"})
}

fn lua_binary() -> Option<PathBuf> {
    if let Some(value) = std::env::var_os("LUA") {
        let path = PathBuf::from(value);
        if Command::new(&path)
            .arg("-v")
            .output()
            .is_ok_and(|out| out.status.success())
        {
            return Some(path);
        }
    }
    for candidate in ["lua5.5", "lua5.4", "lua5.3", "lua"] {
        if Command::new(candidate)
            .arg("-v")
            .output()
            .is_ok_and(|out| out.status.success())
        {
            return Some(PathBuf::from(candidate));
        }
    }
    None
}

fn run_lua(root: &Root, mode: &str, extra: &[(&str, String)]) -> Value {
    let Some(lua) = lua_binary() else {
        panic!("the artifact lifecycle tests require a Lua interpreter on PATH or in LUA");
    };
    let result_path = root.path().join(format!("result-{mode}.json"));
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join(LUA_FIXTURE);
    let mut command = Command::new(lua);
    command
        .arg(fixture)
        .args(["--root", root.path().to_str().unwrap()])
        .args(["--mode", mode])
        .args(["--result", result_path.to_str().unwrap()])
        .args([
            "--instance",
            INSTANCE,
            "--session",
            SESSION,
            "--project",
            PROJECT,
        ])
        .args(["--job", JOB]);
    for (name, value) in extra {
        command.arg(format!("--{name}")).arg(value);
    }
    let output = command.output().unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success(),
        "Lua producer {mode} failed: {stderr}\n{}",
        fs::read_to_string(&result_path).unwrap_or_default()
    );
    let value: Value = serde_json::from_slice(&fs::read(&result_path).unwrap()).unwrap();
    assert_ne!(value["ok"], false, "Lua producer {mode} reported {value}");
    value
}

struct OwnedProducer {
    child: Child,
    stdin: Option<ChildStdin>,
    result: Value,
    manifest: Value,
}

impl OwnedProducer {
    fn assert_alive(&self) {
        assert_eq!(
            probe(&self.manifest),
            ProcessState::Alive,
            "the retained Lua owner is no longer alive: {}",
            self.manifest
        );
    }
}

impl Drop for OwnedProducer {
    fn drop(&mut self) {
        if let Some(mut stdin) = self.stdin.take() {
            let _ = stdin.write_all(b"release\n");
        }
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) if Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(10));
                }
                _ => {
                    let _ = self.child.kill();
                    let _ = self.child.wait();
                    return;
                }
            }
        }
    }
}

fn start_lua_keepalive(root: &Root, mode: &str, extra: &[(&str, String)]) -> OwnedProducer {
    let Some(lua) = lua_binary() else {
        panic!("the artifact lifecycle tests require a Lua interpreter on PATH or in LUA");
    };
    let result_path = root.path().join(format!("keepalive-{mode}.json"));
    let _ = fs::remove_file(&result_path);
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join(LUA_FIXTURE);
    let mut command = Command::new(lua);
    command
        .arg(fixture)
        .args(["--root", root.path().to_str().unwrap()])
        .args(["--mode", mode])
        .args(["--result", result_path.to_str().unwrap()])
        .args([
            "--instance",
            INSTANCE,
            "--session",
            SESSION,
            "--project",
            PROJECT,
        ])
        .args(["--job", JOB, "--keepalive", "1"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    for (name, value) in extra {
        command.arg(format!("--{name}")).arg(value);
    }
    let mut child = command.spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    while !result_path.is_file() {
        if let Ok(Some(status)) = child.try_wait() {
            let mut stderr = String::new();
            if let Some(mut source) = child.stderr.take() {
                let _ = source.read_to_string(&mut stderr);
            }
            panic!("Lua producer {mode} exited before its result: {status}: {stderr}");
        }
        assert!(
            Instant::now() < deadline,
            "Lua producer {mode} did not emit a result"
        );
        thread::sleep(Duration::from_millis(10));
    }
    let result: Value = serde_json::from_slice(&fs::read(&result_path).unwrap()).unwrap();
    assert_ne!(result["ok"], false, "Lua producer {mode} reported {result}");
    let manifest: Value = serde_json::from_slice(
        &fs::read(
            root.path()
                .join("instances")
                .join(format!("{INSTANCE}.json")),
        )
        .unwrap(),
    )
    .unwrap();
    let producer = OwnedProducer {
        child,
        stdin: None,
        result,
        manifest,
    };
    producer.assert_alive();
    // Move the stdin handle into the owner so projection keeps the process alive.
    let mut producer = producer;
    producer.stdin = producer.child.stdin.take();
    producer
}

fn staged_path(root: &Root, result: &Value) -> PathBuf {
    let artifact = result["artifact_id"].as_str().expect("artifact id");
    root.artifact_directory(artifact)
}

fn run_journal_writer(root: &Root, record: &Value) -> Value {
    let Some(lua) = lua_binary() else {
        panic!("the artifact lifecycle tests require a Lua interpreter on PATH or in LUA");
    };
    let mut record = record.clone();
    if record.get("created_unix_ms").is_none() {
        record["created_unix_ms"] = json!(
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_millis() as u64
        );
    }
    let nonce = SEQUENCE.fetch_add(1, Ordering::SeqCst);
    let template = root.path().join(format!(
        "journal-template-{}-{nonce}.json",
        std::process::id()
    ));
    fs::write(&template, serde_json::to_vec(&record).unwrap()).unwrap();
    let result_path = root.path().join(format!(
        "journal-writer-{}-{nonce}.json",
        std::process::id()
    ));
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures/artifact-lifecycle/write_job.lua");
    let mut command = Command::new(lua);
    command
        .arg(fixture)
        .arg(root.path())
        .arg(INSTANCE)
        .arg(SESSION)
        .arg(&template)
        .arg(&result_path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    // Only the production journal writer child gets umask 022. The test process
    // never chmods or creates the authoritative journal itself.
    unsafe {
        command.pre_exec(|| {
            libc::umask(0o022);
            Ok(())
        });
    }
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "production journal writer failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: Value = serde_json::from_slice(&fs::read(&result_path).unwrap()).unwrap();
    assert_ne!(
        result["ok"], false,
        "production journal writer reported {result}"
    );
    result
}

fn write_journal(root: &Root, record: &Value) -> (PathBuf, Vec<u8>) {
    let result = run_journal_writer(root, record);
    assert_eq!(
        result["written"], true,
        "production store.write_job rejected {result}"
    );
    let path = journal_path(root.path());
    assert!(
        path.is_file(),
        "production store.write_job did not create {path:?}"
    );
    let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
    assert_eq!(
        mode, 0o600,
        "production store.write_job journal was not private: {mode:o}"
    );
    let bytes = fs::read(&path).unwrap();
    (path, bytes)
}

fn create_terminal_worker(root: &Root, job_id: &str) {
    let workers = root
        .path()
        .join("instances")
        .join(INSTANCE)
        .join("artifact-workers-v1");
    fs::create_dir_all(&workers).unwrap();
    fs::set_permissions(&workers, fs::Permissions::from_mode(0o700)).unwrap();
    let directory = workers.join(job_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let request = serde_json::to_vec(&json!({
        "protocol": 1,
        "event": "capture",
        "owner": {
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "job_id": job_id,
        },
        "mode": "artifact",
        "encoding": "interleaved_f64le",
        "frames": 1,
        "sample_rate_hz": 8000,
        "channels": 1,
        "bins": 1,
        "source": {"origin": "project_seconds", "track_guid": "{11111111-2222-3333-4444-555555555555}"},
        "start_seconds": 0.0,
        "revision": "maintenance-fixture",
    })).unwrap();
    for (name, bytes) in [
        ("worker.sh", b"#!/bin/sh\n".as_slice()),
        ("worker.log", b"worker log\n".as_slice()),
        ("worker.exit", b"0\n".as_slice()),
        ("request.json", request.as_slice()),
        ("finished.json", b"{}".as_slice()),
        (".worker.lock", b"".as_slice()),
    ] {
        let path = directory.join(name);
        fs::write(&path, bytes).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    }
}

fn reject_journal(root: &Root, record: &Value) {
    let result = run_journal_writer(root, record);
    assert_eq!(
        result["written"], false,
        "production store.write_job accepted an oversized journal: {result}"
    );
    assert!(
        !journal_path(root.path()).exists(),
        "oversized production journal was published"
    );
}

#[test]
fn production_lua_binary_staging_commits_through_the_public_store() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("commit");
    let result = run_lua(&root, "binary_job_complete", &[("bytes", "8".into())]);
    assert_eq!(result["directory_exists"], true, "{result}");
    assert!(
        result["staged"].is_object(),
        "Lua finish did not publish staged.json"
    );
    let artifact_id = result["artifact_id"].as_str().unwrap().to_owned();
    let directory = staged_path(&root, &result);
    assert!(directory.join("staged.json").is_file());

    let store = ArtifactStore::open(root.path(), scope()).unwrap();
    let artifact = store.commit_staged(&owner(), &artifact_id).unwrap();
    let payload = b"AAAAAAAA";
    assert_eq!(artifact["artifact_id"], artifact_id);
    assert_eq!(artifact["byte_count"], payload.len());
    assert_eq!(artifact["sha256"], sha256(payload));
    assert!(directory.join("record.json").is_file());
    assert!(!directory.join("staged.json").exists());
    assert!(!directory.join("reservation.json").exists());
    assert!(!directory.join("payload.part").exists());

    // A failed job discards its own unpublished directory.
    let failed = run_lua(&root, "binary_job_failed", &[("bytes", "8".into())]);
    assert_eq!(failed["directory_exists"], false, "{failed}");
    assert!(failed["files"].as_array().unwrap().is_empty(), "{failed}");
}

#[test]
fn production_lua_reservation_is_durable_and_visible_to_the_store() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("reservation");
    let artifact_id = format!("art1_{}", "a".repeat(32));
    let result = run_lua(
        &root,
        "begin",
        &[("bytes", "4096".into()), ("artifact", artifact_id.clone())],
    );
    let reservation = result["reservation"]
        .as_object()
        .expect("begin_sink did not publish a durable reservation.json");
    assert_eq!(reservation["version"], 1, "{result}");
    assert_eq!(reservation["artifact_id"], artifact_id);
    assert_eq!(reservation["reserved_bytes"], 4096);
    assert_eq!(reservation["owner"]["instance_id"], INSTANCE);
    assert_eq!(reservation["owner"]["session_id"], SESSION);
    assert_eq!(reservation["owner"]["project_id"], PROJECT);
    assert_eq!(reservation["owner"]["job_id"], JOB);
    assert!(
        matches!(
            reservation["state"].as_str(),
            Some("reserving" | "reserved" | "staging")
        ),
        "unexpected durable reservation state: {reservation:?}"
    );
    assert!(
        result["files"]
            .as_array()
            .unwrap()
            .iter()
            .any(|name| name == "reservation.json")
    );
    assert!(
        result["files"]
            .as_array()
            .unwrap()
            .iter()
            .any(|name| name == "payload.part")
    );
    let directory = staged_path(&root, &result);
    assert_eq!(
        fs::metadata(&directory).unwrap().permissions().mode() & 0o777,
        0o700
    );
    assert_eq!(
        fs::metadata(directory.join("reservation.json"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600
    );

    // The public store must charge the production reservation, not ignore it as
    // an unknown directory. With 63 ready artifacts, the reservation is the
    // 64th artifact and one more begin must fail closed as quota.
    let store = ArtifactStore::open(root.path(), scope()).unwrap();
    for _ in 0..63 {
        store.commit(&owner(), binary_format(), b"x").unwrap();
    }
    // Extract the typed error without `expect_err`, which would impose a Debug
    // bound on the production StagingWriter for no integration reason.
    let quota = match store.begin_staging(&owner(), 1) {
        Ok(_) => panic!("the production reservation was not charged by public admission"),
        Err(error) => error,
    };
    assert_eq!(quota.code(), "quota", "{}", quota.message());

    // Explicit terminal evidence removes the reservation-only directory.
    assert!(
        store
            .cleanup_staging(&owner(), &artifact_id, RetireReason::Cancelled)
            .unwrap()
    );
    assert!(!directory.exists());

    let aborted = run_lua(
        &root,
        "abort",
        &[
            ("bytes", "4".into()),
            ("artifact", format!("art1_{}", "b".repeat(32))),
        ],
    );
    assert_eq!(aborted["directory_exists"], false, "{aborted}");
    assert_eq!(aborted["reservation_exists"], false, "{aborted}");
}

#[test]
fn deferred_finished_writers_remain_charged_until_commit_or_abort() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("deferred");
    let result = run_lua(&root, "deferred64", &[("count", "64".into())]);
    assert_eq!(result["count"], 64, "{result}");
    assert_eq!(result["dirs_before_final"], 64, "{result}");
    assert_eq!(
        result["final_ok"], false,
        "64 deferred finished writers did not consume the artifact reservation quota: {result}"
    );
    assert!(
        result["final_error"]
            .as_str()
            .unwrap_or_default()
            .contains("quota"),
        "deferred quota failure was not typed quota: {result}"
    );
}

#[test]
fn sixty_four_aborts_do_not_exhaust_artifact_capacity() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("abort64");
    let result = run_lua(&root, "abort64", &[("count", "64".into())]);
    assert_eq!(
        result["final_ok"], true,
        "aborts exhausted capacity: {result}"
    );
    assert_eq!(
        result["dirs_before_final"], 0,
        "aborts left owned directories: {result}"
    );
    assert_eq!(
        result["remaining"], 0,
        "aborted staging directories were not removed: {result}"
    );
}

#[test]
fn sixty_four_retired_tombstones_do_not_exhaust_store_capacity() {
    let root = Root::new("tombstones");
    let clock = Arc::new(ManualClock::new(T0));
    let store = ArtifactStore::open_with_clock(root.path(), scope(), clock).unwrap();
    let mut retired = Vec::new();
    for _ in 0..64 {
        let artifact = store.commit(&owner(), binary_format(), b"x").unwrap();
        retired.push(artifact["artifact_id"].as_str().unwrap().to_owned());
    }
    for artifact_id in retired {
        store
            .retire_artifact(&artifact_id, RetireReason::Expired)
            .unwrap();
    }
    let mut staging = store
        .begin_staging(&owner(), 1)
        .expect("64 retired tombstones consumed the live artifact capacity");
    staging.append(b"y").unwrap();
    let artifact = staging.finish(binary_format()).unwrap();
    assert_eq!(artifact["byte_count"], 1);
}

// ---------------------------------------------------------------------------
// Compiled MCP synthetic bridge

fn tool_call(id: usize, name: &str, arguments: &Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {
        "name": name, "arguments": arguments
    }})
}

fn run_server(spool: &Path, requests: &[Value]) -> Vec<Value> {
    let mut server = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(spool)
        .args(["--timeout-ms", "3000"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = server.stdin.take().unwrap();
    let output = thread::scope(|scope| {
        scope.spawn(move || {
            for request in requests {
                writeln!(input, "{request}").unwrap();
            }
        });
        server.wait_with_output().unwrap()
    });
    assert!(
        output.status.success(),
        "server failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn reply_to_request(spool: &Path, expected: &str, body: &str) {
    let started = Instant::now();
    loop {
        if let Ok(files) = fs::read_dir(spool) {
            for file in files {
                let path = file.unwrap().path();
                if path.extension().is_some_and(|ext| ext == "req") {
                    let claimed = path.with_extension("run");
                    fs::rename(&path, &claimed).unwrap();
                    assert_eq!(fs::read_to_string(&claimed).unwrap(), expected);
                    fs::write(path.with_extension("reply"), format!("ok\n{body}")).unwrap();
                    fs::rename(path.with_extension("reply"), path.with_extension("res")).unwrap();
                    let _ = fs::remove_file(claimed);
                    return;
                }
            }
        }
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "missing bridge request: {expected:?}"
        );
        thread::sleep(Duration::from_millis(5));
    }
}

fn project_reply() -> String {
    json!({
        "instance_id": INSTANCE,
        "session_id": SESSION,
        "projects": [{
            "project_id": PROJECT,
            "index": 0,
            "active": true,
            "name": "fixture.rpp",
            "path": "",
            "revision": "project-revision"
        }]
    })
    .to_string()
}

fn journal_path(spool: &Path) -> PathBuf {
    spool
        .join("instances")
        .join(INSTANCE)
        .join("jobs")
        .join(format!("{JOB}.json"))
}

fn journal(state: &str, values: &Value, marker: Option<Value>) -> Value {
    let mut record = json!({
        "job_id": JOB,
        "instance_id": INSTANCE,
        "session_id": SESSION,
        "project_id": PROJECT,
        "state": state,
        "log": "",
        "log_truncated": false,
        "wire_version": 1,
        "values": values,
    });
    if let Some(marker) = marker {
        record["artifact_producer"] = marker;
    }
    record
}

fn projection_path(spool: &Path) -> PathBuf {
    spool
        .join("instances")
        .join(INSTANCE)
        .join("jobs")
        .join(format!("{JOB}.mcp-artifact.json"))
}

fn read_projection(spool: &Path, state: &str) -> Value {
    let projection: Value =
        serde_json::from_slice(&fs::read(projection_path(spool)).unwrap()).unwrap();
    assert_eq!(projection["version"], 1, "{projection}");
    assert_eq!(projection["job_id"], JOB, "{projection}");
    assert_eq!(projection["instance_id"], INSTANCE, "{projection}");
    assert_eq!(projection["session_id"], SESSION, "{projection}");
    assert_eq!(projection["project_id"], PROJECT, "{projection}");
    assert_eq!(projection["state"], state, "{projection}");
    projection
}

fn binary_marker(kind: &str, artifact_id: &str) -> Value {
    json!({
        "version": 1,
        "kind": kind,
        "artifact_ids": [artifact_id],
        "owner": {
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "job_id": JOB,
        }
    })
}

fn staged_artifact_user_value(artifact_id: &str) -> Value {
    json!([{
        "type": "table",
        "id": "1",
        "entries": [{
            "key": {"type": "string", "value": "staged_artifact"},
            "value": {
                "type": "table",
                "id": "2",
                "entries": [
                    {"key": {"type": "string", "value": "artifact_id"},
                     "value": {"type": "string", "value": artifact_id}},
                    {"key": {"type": "string", "value": "user_owned"},
                     "value": {"type": "string", "value": "round-trip"}}
                ]
            }
        }]
    }])
}

fn run_get_job(spool: &Path, response: &Value, wants_projects: bool) -> Value {
    let destination = spool.join("instances").join(INSTANCE);
    let response = response.clone();
    let worker = thread::spawn({
        let destination = destination.clone();
        move || {
            reply_to_request(
                &destination,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool": "get_job", "arguments": {"job_id": JOB}})
                ),
                &json!({"job": response}).to_string(),
            );
            if wants_projects {
                reply_to_request(
                    &destination,
                    "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
                    &project_reply(),
                );
            }
        }
    });
    let replies = run_server(spool, &[tool_call(1, "get_job", &json!({"job_id": JOB}))]);
    worker.join().unwrap();
    replies.into_iter().next().unwrap()["result"].clone()
}

fn assert_success_job(result: &Value) -> &Value {
    assert!(result.get("isError").is_none(), "{result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "completed", "{job}");
    assert!(job.get("artifact_error").is_none(), "{job}");
    job
}

#[test]
fn compiled_mcp_commits_marked_binary_from_production_staging() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    for kind in ["binary", "export"] {
        let root = Root::new("mcp-marker");
        let producer = start_lua_keepalive(&root, "binary_job_complete", &[("bytes", "8".into())]);
        let staged = producer.result.clone();
        let artifact_id = staged["artifact_id"].as_str().unwrap().to_owned();
        let directory = staged_path(&root, &staged);
        let user_values = staged_artifact_user_value(&format!("art1_{}", "f".repeat(32)));
        let record = journal(
            "completed",
            &user_values,
            Some(binary_marker(kind, &artifact_id)),
        );
        let (journal_file, raw_journal) = write_journal(&root, &record);
        // The journal is authoritative, not the bridge response state.
        let response = journal("running", &user_values, None);

        let result = run_get_job(root.path(), &response, true);
        let job = assert_success_job(&result);
        assert!(
            job.get("artifact_producer").is_none(),
            "the private producer marker leaked into the public job: {job}"
        );
        assert_eq!(
            job["values"], user_values,
            "arbitrary user return data was rewritten by artifact projection"
        );
        let artifact = &job["artifact"];
        assert_eq!(artifact["artifact_id"], artifact_id, "{job}");
        assert_eq!(artifact["byte_count"], 8, "{job}");
        assert_eq!(artifact["sha256"], sha256(b"AAAAAAAA"), "{job}");
        assert!(directory.join("record.json").is_file());
        assert!(!directory.join("staged.json").exists());

        let projection = read_projection(root.path(), "completed");
        assert_eq!(
            projection["artifact"]["artifact_id"], artifact_id,
            "{projection}"
        );
        assert_eq!(projection["artifact"]["byte_count"], 8, "{projection}");
        assert_eq!(
            projection["artifact"]["sha256"],
            sha256(b"AAAAAAAA"),
            "{projection}"
        );
        assert!(projection.get("artifacts").is_none(), "{projection}");
        assert!(projection.get("artifact_error").is_none(), "{projection}");
        assert_eq!(
            fs::read(&journal_file).unwrap(),
            raw_journal,
            "core rewrote the original Lua job journal instead of using the sidecar"
        );

        // A fresh MCP process must read the durable sidecar and return the same
        // committed artifact without needing a second commit.
        producer.assert_alive();
        let replay = run_get_job(root.path(), &response, true);
        let replay_job = assert_success_job(&replay);
        assert_eq!(
            replay_job["artifact"]["artifact_id"], artifact_id,
            "{replay}"
        );
        assert_eq!(
            replay_job["artifact"]["sha256"],
            sha256(b"AAAAAAAA"),
            "{replay}"
        );
        assert_eq!(
            fs::read(&journal_file).unwrap(),
            raw_journal,
            "replay changed the original Lua job journal"
        );
        assert!(directory.join("record.json").is_file());
        assert!(!directory.join("staged.json").exists());
    }
}

#[test]
fn compiled_mcp_preserves_unmarked_staged_artifact_user_data() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("mcp-unmarked");
    let producer = start_lua_keepalive(&root, "binary_job_complete", &[("bytes", "8".into())]);
    let staged = producer.result.clone();
    let artifact_id = staged["artifact_id"].as_str().unwrap().to_owned();
    let directory = staged_path(&root, &staged);
    let mut values = staged_artifact_user_value(&artifact_id);
    // A complete-looking private marker inside ordinary user data must not
    // authorize projection. Only the authoritative journal may carry it.
    values.as_array_mut().unwrap().push(json!({
        "type": "table",
        "id": "9",
        "entries": [{
            "key": {"type": "string", "value": "artifact_producer"},
            "value": {
                "type": "table",
                "id": "10",
                "entries": [
                    {"key": {"type": "string", "value": "version"},
                     "value": {"type": "integer", "value": "1"}},
                    {"key": {"type": "string", "value": "kind"},
                     "value": {"type": "string", "value": "binary"}},
                    {"key": {"type": "string", "value": "artifact_ids"},
                     "value": {"type": "string", "value": artifact_id}}
                ]
            }
        }]
    }));
    let record = journal("completed", &values, None);
    let (journal_file, raw_journal) = write_journal(&root, &record);
    let response = journal("completed", &values, None);

    let result = run_get_job(root.path(), &response, false);
    assert!(result.get("isError").is_none(), "{result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "completed", "{job}");
    assert!(job.get("artifact_error").is_none(), "{job}");
    assert_eq!(
        job["values"], values,
        "an unmarked user staged_artifact/artifact_producer value was projected"
    );
    assert!(job.get("artifact").is_none(), "{job}");
    assert!(
        directory.join("staged.json").is_file(),
        "unmarked staging was committed"
    );
    assert!(!directory.join("record.json").exists());
    assert_eq!(
        fs::read(&journal_file).unwrap(),
        raw_journal,
        "unmarked projection rewrote the original Lua job journal"
    );
}

#[test]
fn compiled_mcp_digest_failure_is_terminal_and_cleans_staging() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("mcp-digest");
    let artifact_id = format!("art1_{}", "c".repeat(32));
    let producer = start_lua_keepalive(
        &root,
        "digest_mismatch",
        &[("bytes", "8".into()), ("artifact", artifact_id.clone())],
    );
    let staged = producer.result.clone();
    let directory = staged_path(&root, &staged);
    assert!(directory.join("staged.json").is_file());
    let user_values = json!([]);
    let record = journal(
        "completed",
        &user_values,
        Some(binary_marker("binary", &artifact_id)),
    );
    let (journal_file, raw_journal) = write_journal(&root, &record);
    let response = journal("completed", &user_values, None);

    let result = run_get_job(root.path(), &response, true);
    assert!(result.get("isError").is_none(), "{result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "failed", "{job}");
    assert_eq!(job["artifact_error"]["code"], "source_changed", "{job}");
    assert!(job.get("artifact").is_none(), "{job}");
    assert!(
        !directory.exists(),
        "digest failure left terminal staging for a repeated commit"
    );
    let projection = read_projection(root.path(), "failed");
    assert_eq!(projection["artifact_error"]["code"], "source_changed");
    assert!(projection["artifact_error"]["message"].is_string());
    assert!(projection.get("artifact").is_none(), "{projection}");
    assert!(projection.get("artifacts").is_none(), "{projection}");
    assert_eq!(
        fs::read(&journal_file).unwrap(),
        raw_journal,
        "core rewrote the original Lua job journal after a digest failure"
    );

    producer.assert_alive();
    let replay = run_get_job(root.path(), &response, true);
    assert!(replay.get("isError").is_none(), "{replay}");
    let replay_job = &replay["structuredContent"]["job"];
    assert_eq!(replay_job["state"], "failed", "{replay}");
    assert_eq!(
        replay_job["artifact_error"]["code"], "source_changed",
        "{replay}"
    );
    assert!(
        !directory.exists(),
        "replay recreated or leaked terminal staging"
    );
    assert_eq!(
        fs::read(&journal_file).unwrap(),
        raw_journal,
        "replay changed the original Lua job journal"
    );
}

#[test]
fn compiled_mcp_terminal_jobs_clean_marked_staging() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    for (state, code) in [
        ("failed", "unavailable"),
        ("cancelled", "cancelled"),
        ("lost", "worker_lost"),
        ("expired", "deadline"),
    ] {
        let root = Root::new("mcp-terminal");
        let producer = start_lua_keepalive(&root, "binary_job_complete", &[("bytes", "8".into())]);
        let staged = producer.result.clone();
        let artifact_id = staged["artifact_id"].as_str().unwrap().to_owned();
        let directory = staged_path(&root, &staged);
        let values = json!([]);
        let record = journal(state, &values, Some(binary_marker("binary", &artifact_id)));
        let (journal_file, raw_journal) = write_journal(&root, &record);
        // A stale completed bridge response must not override terminal journal evidence.
        let response = journal("completed", &values, None);

        let result = run_get_job(root.path(), &response, true);
        assert!(result.get("isError").is_none(), "{state}: {result}");
        let job = &result["structuredContent"]["job"];
        assert_eq!(job["state"], "failed", "{state}: {job}");
        assert_eq!(job["artifact_error"]["code"], code, "{state}: {job}");
        assert!(
            !directory.exists(),
            "{state}: terminal staging directory was not cleaned"
        );

        let projection = read_projection(root.path(), "failed");
        assert_eq!(
            projection["artifact_error"]["code"], code,
            "{state}: {projection}"
        );
        assert!(
            projection["artifact_error"]["message"].is_string(),
            "{state}"
        );
        assert!(
            projection.get("artifact").is_none(),
            "{state}: {projection}"
        );
        assert!(
            projection.get("artifacts").is_none(),
            "{state}: {projection}"
        );

        assert_eq!(
            fs::read(&journal_file).unwrap(),
            raw_journal,
            "{state}: core rewrote the original terminal Lua job journal"
        );
        let unchanged: Value = serde_json::from_slice(&raw_journal).unwrap();
        assert_eq!(
            unchanged["state"], state,
            "{state}: raw journal state changed"
        );
        assert!(
            unchanged.get("artifact_error").is_none(),
            "{state}: core wrote artifact_error into the raw Lua journal"
        );

        producer.assert_alive();
        let replay = run_get_job(root.path(), &response, true);
        assert!(replay.get("isError").is_none(), "{state}: {replay}");
        let replay_job = &replay["structuredContent"]["job"];
        assert_eq!(replay_job["state"], "failed", "{state}: {replay}");
        assert_eq!(
            replay_job["artifact_error"]["code"], code,
            "{state}: {replay}"
        );
        assert!(
            !directory.exists(),
            "{state}: replay leaked terminal staging"
        );
        assert_eq!(
            read_projection(root.path(), "failed"),
            projection,
            "{state}: replay changed the durable sidecar"
        );
        assert_eq!(
            fs::read(&journal_file).unwrap(),
            raw_journal,
            "{state}: replay changed the original Lua job journal"
        );
    }
}

#[test]
fn production_writer_legal_large_journal_is_projected_and_maintained() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("mcp-large-journal");
    let producer = start_lua_keepalive(&root, "binary_job_complete", &[("bytes", "8".into())]);
    let staged = producer.result.clone();
    let artifact_id = staged["artifact_id"].as_str().unwrap().to_owned();
    let directory = staged_path(&root, &staged);
    let large_wire_value = "V".repeat(128 * 1024);
    let large_log = "L".repeat(16 * 1024);
    let values = json!([{
        "type": "table",
        "id": "1",
        "entries": [{
            "key": {"type": "string", "value": "opaque_large"},
            "value": {"type": "string", "value": large_wire_value}
        }]
    }]);
    let mut record = journal(
        "completed",
        &values,
        Some(binary_marker("binary", &artifact_id)),
    );
    record["log"] = json!(large_log);
    let (journal_file, raw_journal) = write_journal(&root, &record);
    assert!(
        raw_journal.len() > 16 * 1024,
        "large journal did not exceed the old 16 KiB maintenance bound: {}",
        raw_journal.len()
    );
    assert!(
        raw_journal.len() < 2 * 1024 * 1024,
        "legal journal unexpectedly exceeded 2 MiB"
    );
    create_terminal_worker(&root, JOB);

    let mut response = journal("completed", &values, None);
    response["log"] = json!(large_log);
    let result = run_get_job(root.path(), &response, true);
    let job = assert_success_job(&result);
    assert_eq!(job["artifact"]["artifact_id"], artifact_id, "{job}");
    assert_eq!(job["values"], values, "128 KiB wire value changed");
    assert_eq!(job["log"], large_log, "16 KiB log changed");
    assert_eq!(
        fs::read(&journal_file).unwrap(),
        raw_journal,
        "projection rewrote the large production journal"
    );
    assert!(
        !root
            .path()
            .join("instances")
            .join(INSTANCE)
            .join("artifact-workers-v1")
            .join(JOB)
            .exists(),
        "maintenance did not read the legal large terminal journal"
    );

    let projection = read_projection(root.path(), "completed");
    assert_eq!(projection["artifact"]["artifact_id"], artifact_id);
    producer.assert_alive();
    let replay = run_get_job(root.path(), &response, true);
    let replay_job = assert_success_job(&replay);
    assert_eq!(
        replay_job["artifact"]["artifact_id"], artifact_id,
        "{replay}"
    );
    assert_eq!(replay_job["values"], values);
    assert_eq!(replay_job["log"], large_log);
    assert_eq!(
        fs::read(&journal_file).unwrap(),
        raw_journal,
        "replay rewrote the large production journal"
    );
    assert_eq!(read_projection(root.path(), "completed"), projection);
    assert!(directory.join("record.json").is_file());
    assert!(!directory.join("staged.json").exists());
}

#[test]
fn production_writer_rejects_a_journal_over_two_mebibytes() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("mcp-oversized-journal");
    run_lua(&root, "heartbeat", &[]);
    let mut record = journal("completed", &json!([]), None);
    record["log"] = json!("X".repeat(2 * 1024 * 1024 + 1024));
    reject_journal(&root, &record);
}
