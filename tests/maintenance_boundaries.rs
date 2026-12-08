#![cfg(unix)]

//! Independent maintenance-boundary regressions for the real artifact store.
//!
//! These tests drive the compiled collector or inject a `ManualClock` into the
//! same maintenance code. The Lua writers run in a disposable host fixture.
//! Any child process is owned by the test and bounded; no REAPER is launched.

#[path = "../src/artifacts.rs"]
mod artifacts;

use std::fs;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use artifacts::{
    ArtifactStore, MaintenanceEvidence, ManualClock, Owner, TOMBSTONE_MS, VerifiedScope,
};
use serde_json::{Value, json};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const DEAD_INSTANCE: &str = "44444444444444444444444444444444";
const DEAD_SESSION: &str = "55555555555555555555555555555555";
const PINNED_INSTANCE: &str = "66666666666666666666666666666666";
const PINNED_SESSION: &str = "77777777777777777777777777777777";
const LIVE_INSTANCE: &str = "88888888888888888888888888888888";
const LIVE_SESSION: &str = "99999999999999999999999999999999";
const T0: u64 = 1_800_000_000_000;
const DAY: u64 = TOMBSTONE_MS;
const JOURNAL: &str = "artifact-maintenance-v1.json";

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Root(PathBuf);

impl Root {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-maintenance-boundaries-{}-{label}-{sequence}-{}",
            std::process::id(),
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

    fn instances(&self) -> PathBuf {
        self.0.join("instances")
    }

    fn instance(&self, instance: &str) -> PathBuf {
        self.instances().join(instance)
    }

    fn registry(&self, instance: &str) -> PathBuf {
        self.instances().join(format!("{instance}.json"))
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn private_directory(path: &Path) {
    fs::create_dir_all(path).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

fn private_file(path: &Path, bytes: impl AsRef<[u8]>) {
    if let Some(parent) = path.parent() {
        private_directory(parent);
    }
    fs::write(path, bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
}

fn write_json(path: &Path, value: &Value) {
    private_file(path, serde_json::to_vec(value).unwrap());
}

fn job_id(instance: &str, suffix: char) -> String {
    format!("{instance}-{}", suffix.to_string().repeat(32))
}

fn owner(instance: &str, session: &str, project: &str, job_id: &str) -> Value {
    json!({
        "instance_id": instance,
        "session_id": session,
        "project_id": project,
        "job_id": job_id,
    })
}

fn write_registry(root: &Root, instance: &str, session: &str) {
    private_directory(&root.instances());
    write_json(
        &root.registry(instance),
        &json!({
            "version": 1,
            "instance_id": instance,
            "session_id": session,
            "process_id": "4242",
            "process_start": "fixture-start",
            "process_start_kind": "posix-ps-start",
            "heartbeat_unix_ms": T0,
        }),
    );
}

fn write_retired_proof(root: &Root, instance: &str, session: &str, retired: u64) {
    let directory = root.instance(instance).join("retired-generations-v1");
    private_directory(&directory);
    write_json(
        &directory.join(format!("{session}.json")),
        &json!({
            "version": 1,
            "instance_id": instance,
            "session_id": session,
            "process_id": "4242",
            "process_start": "fixture-start",
            "process_start_kind": "posix-ps-start",
            "retired_unix_ms": retired,
            "writes_stopped": true,
            "reason": "bridge_replaced",
        }),
    );
}

fn write_request(root: &Root, instance: &str, session: &str, request_id: &str, job_id: &str) {
    let directory = root.instance(instance).join("artifact-requests-v1");
    private_directory(&directory);
    write_json(
        &directory.join(format!("{request_id}.json")),
        &json!({
            "version": 1,
            "request_id": request_id,
            "instance_id": instance,
            "session_id": session,
            "project_id": PROJECT,
            "created_unix_ms": T0.saturating_sub(2 * DAY),
            "state": "job",
            "job_id": job_id,
            "canonical": "fixture",
        }),
    );
}

fn write_raw_job(
    root: &Root,
    instance: &str,
    session: &str,
    job_id: &str,
    state: &str,
    updated: u64,
) {
    let directory = root.instance(instance).join("jobs");
    private_directory(&directory);
    write_json(
        &directory.join(format!("{job_id}.json")),
        &json!({
            "job_id": job_id,
            "instance_id": instance,
            "session_id": session,
            "project_id": PROJECT,
            "state": state,
            "updated_unix_ms": updated,
            "created_unix_ms": updated,
            "log": "",
            "log_truncated": false,
            "wire_version": 1,
        }),
    );
}

fn write_worker(root: &Root, instance: &str, session: &str, job_id: &str, unknown: bool) {
    let directory = root
        .instance(instance)
        .join("artifact-workers-v1")
        .join(job_id);
    private_directory(&directory);
    for name in [
        "worker.sh",
        "worker.ps1",
        "worker.pid",
        "worker.pid.part",
        "worker.exit.part",
        "worker.log",
        "worker.log.err",
        "ready.json",
        "sealed.json",
        "progress.json",
        "cancel.json",
        "finished.json",
        "error.json",
        "input.part",
        "waveform.part",
        ".waveform.part.tmp",
        "block-000000.part",
        "block-000000.pcm",
    ] {
        private_file(&directory.join(name), b"fixture\n");
    }
    private_file(&directory.join(".worker.lock"), b"");
    private_file(&directory.join("worker.exit"), b"0\n");
    write_json(
        &directory.join("request.json"),
        &json!({
            "protocol": 1, "event": "capture", "owner": owner(instance, session, PROJECT, job_id),
        }),
    );
    if unknown {
        private_file(&directory.join("mystery.bin"), b"unknown worker file\n");
    }
}

fn write_staging_artifact(root: &Root, instance: &str, session: &str, job_id: &str, suffix: char) {
    let artifact_id = format!("art1_{}", suffix.to_string().repeat(32));
    let directory = root
        .instance(instance)
        .join("artifacts-v1")
        .join(&artifact_id);
    private_directory(&directory);
    write_json(
        &directory.join("staged.json"),
        &json!({
            "version": 1,
            "state": "staging",
            "artifact_id": artifact_id,
            "owner": owner(instance, session, PROJECT, job_id),
            "created_unix_ms": T0,
            "reserved_bytes": 7,
            "byte_count": 7,
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
            "expected_sha256": null,
            "source_sha256": null,
            "source_path": null,
        }),
    );
    private_file(&directory.join("payload"), b"pending\n");
}

fn write_large_journal(root: &Root, instance: &str, jobs: &[String], observed: u64) {
    let directory = root.instance(instance);
    private_directory(&directory);
    let mut first_observed = serde_json::Map::new();
    for job_id in jobs {
        first_observed.insert(format!("job:{job_id}"), json!(observed));
    }
    // Calibrate by the serialized byte count, not a hard-coded entry count.
    // The production normal bound is the real 1 MiB constant; a 2 MiB fixture
    // is deliberately above it and below the 16 MiB legacy recovery bound.
    let target_bytes = 2 * 1024 * 1024;
    let mut index = 0u64;
    loop {
        first_observed.insert(format!("pin:{index:06}"), json!(observed));
        index += 1;
        if index % 1_000 == 0 {
            let bytes = serde_json::to_vec(
                &json!({"version": 1, "first_observed": first_observed.clone()}),
            )
            .unwrap();
            if bytes.len() >= target_bytes {
                break;
            }
        }
    }
    let bytes =
        serde_json::to_vec(&json!({"version": 1, "first_observed": first_observed})).unwrap();
    assert!(
        bytes.len() > 1_048_576 + 512 * 1024,
        "test journal must exceed the normal read bound with margin: {} bytes",
        bytes.len()
    );
    private_file(&directory.join(JOURNAL), &bytes);
}

fn current_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
}

fn dead_identity_kind() -> &'static str {
    if cfg!(target_os = "linux") {
        "linux-proc-start"
    } else {
        "posix-ps-start"
    }
}

fn write_registry_with_identity(
    root: &Root,
    instance: &str,
    session: &str,
    pid: u32,
    kind: &str,
    start: &str,
) {
    private_directory(&root.instances());
    write_json(
        &root.registry(instance),
        &json!({
            "version": 1,
            "instance_id": instance,
            "session_id": session,
            "process_id": pid.to_string(),
            "process_start": start,
            "process_start_kind": kind,
            "heartbeat_unix_ms": T0,
        }),
    );
}

fn write_registry_identity(root: &Root, instance: &str, session: &str) {
    write_registry_with_identity(
        root,
        instance,
        session,
        70000,
        dead_identity_kind(),
        "fixture-start",
    );
}

fn current_process_identity() -> Option<(&'static str, String)> {
    let pid = std::process::id();
    #[cfg(target_os = "linux")]
    {
        let stat = fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let rest = stat.rsplit_once(')')?.1.trim_start();
        let started = rest.split_whitespace().nth(19)?.to_owned();
        Some(("linux-proc-start", started))
    }
    #[cfg(not(target_os = "linux"))]
    {
        let output = Command::new("ps")
            .args(["-p", &pid.to_string(), "-o", "lstart="])
            .env("LC_ALL", "C")
            .env("TZ", "UTC")
            .output()
            .ok()?;
        let started = String::from_utf8_lossy(&output.stdout).trim().to_owned();
        (!started.is_empty()).then_some(("posix-ps-start", started))
    }
}

fn tombstone_path(root: &Root, instance: &str) -> PathBuf {
    root.instances()
        .join(format!("{instance}.maintenance-dead.json"))
}

fn run_compiled_maintenance(root: &Root) {
    let output = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(root.path())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("compiled MCP startup maintenance must run");
    assert!(
        output.status.success(),
        "compiled MCP startup maintenance failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

fn lua_binary() -> Option<PathBuf> {
    std::env::var_os("LUA")
        .map(PathBuf::from)
        .into_iter()
        .chain(["lua5.5", "lua5.4", "lua5.3", "lua"].map(PathBuf::from))
        .find(|lua| {
            Command::new(lua)
                .arg("-v")
                .output()
                .is_ok_and(|out| out.status.success())
        })
}

fn emit_lua_journals(lua: &Path, root: &Root, workspace: &Root, mode: &str, time_ms: u64) {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"));
    let output = Command::new(lua)
        .arg(repo.join("tests/fixtures/heartbeat-maintenance/journals.lua"))
        .arg(repo)
        .arg(root.path())
        .arg(workspace.path())
        .args([
            DEAD_INSTANCE,
            DEAD_SESSION,
            PROJECT,
            &(time_ms / 1000).to_string(),
            mode,
        ])
        .stdin(Stdio::null())
        .output()
        .expect("run the shipped Lua writer fixture");
    assert!(
        output.status.success(),
        "{mode}: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

fn age_death_tombstone(root: &Root, now: u64) {
    write_json(
        &tombstone_path(root, DEAD_INSTANCE),
        &json!({
            "version": 1, "instance_id": DEAD_INSTANCE, "first_observed_unix_ms": now - 3 * DAY,
        }),
    );
}

fn mutate_json(path: &Path, change: impl FnOnce(&mut Value)) -> Vec<u8> {
    let mut value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    change(&mut value);
    write_json(path, &value);
    fs::read(path).unwrap()
}

fn contents(paths: &[&Path]) -> Vec<Vec<u8>> {
    paths.iter().map(|path| fs::read(path).unwrap()).collect()
}

struct TestChild(Child);

impl Drop for TestChild {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn wait_owned(child: &mut TestChild, budget: Duration) {
    let deadline = Instant::now() + budget;
    loop {
        if let Some(status) = child.0.try_wait().unwrap() {
            assert!(status.success(), "generated launcher failed: {status}");
            return;
        }
        assert!(
            Instant::now() < deadline,
            "generated launcher exceeded its fixture budget"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

struct ModeGuard {
    path: PathBuf,
    mode: u32,
    active: bool,
}

impl ModeGuard {
    fn new(path: &Path, mode: u32) -> Self {
        let previous = fs::metadata(path).unwrap().permissions().mode() & 0o777;
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
        Self {
            path: path.to_path_buf(),
            mode: previous,
            active: true,
        }
    }

    fn restore(&mut self) {
        if self.active {
            fs::set_permissions(&self.path, fs::Permissions::from_mode(self.mode)).unwrap();
            self.active = false;
        }
    }
}

impl Drop for ModeGuard {
    fn drop(&mut self) {
        self.restore();
    }
}

struct ImmutableGuard {
    path: PathBuf,
    active: bool,
}

impl ImmutableGuard {
    fn new(path: &Path) -> Self {
        #[cfg(target_os = "macos")]
        {
            use std::ffi::CString;
            let name = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
            if unsafe { libc::chflags(name.as_ptr(), libc::UF_IMMUTABLE) } == 0 {
                return Self {
                    path: path.to_path_buf(),
                    active: true,
                };
            }
        }
        Self {
            path: path.to_path_buf(),
            active: false,
        }
    }

    fn restore(&mut self) {
        if self.active {
            #[cfg(target_os = "macos")]
            {
                use std::ffi::CString;
                let name = CString::new(self.path.as_os_str().as_encoded_bytes()).unwrap();
                let _ = unsafe { libc::chflags(name.as_ptr(), 0) };
            }
            self.active = false;
        }
    }
}

impl Drop for ImmutableGuard {
    fn drop(&mut self) {
        self.restore();
    }
}

#[test]
fn oversized_legacy_journal_compacts_and_terminal_metadata_gc_continues() {
    let root = Root::new("oversized-journal");
    let instance = root.instance(INSTANCE);
    private_directory(&instance);
    let request_id = "a".repeat(32);
    let request_job = job_id(INSTANCE, 'b');
    let raw_job = job_id(INSTANCE, 'c');
    write_request(&root, INSTANCE, SESSION, &request_id, &request_job);
    write_raw_job(
        &root,
        INSTANCE,
        SESSION,
        &raw_job,
        "completed",
        T0.saturating_sub(2 * DAY),
    );
    // Unrecognized names are not terminal metadata and must stay pinned.
    write_json(
        &root
            .instance(INSTANCE)
            .join("artifact-requests-v1/unknown.json"),
        &json!({"unknown": true}),
    );
    write_json(
        &root.instance(INSTANCE).join("jobs/unknown.json"),
        &json!({"unknown": true}),
    );
    write_large_journal(
        &root,
        INSTANCE,
        &[request_job.clone(), raw_job.clone()],
        T0.saturating_sub(2 * DAY),
    );

    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = MaintenanceEvidence::default();
    for job in [&request_job, &raw_job] {
        evidence.terminal_job_owners.insert(
            Owner::new(INSTANCE, SESSION, PROJECT, job).unwrap(),
            Some(T0.saturating_sub(2 * DAY)),
        );
    }

    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone())
        .expect("oversized legacy journal must not abort maintenance");
    assert!(
        !root
            .instance(INSTANCE)
            .join("artifact-requests-v1")
            .join(format!("{request_id}.json"))
            .exists(),
        "terminal request was pinned forever by the oversized journal: {report:?}"
    );
    assert!(
        !root
            .instance(INSTANCE)
            .join("jobs")
            .join(format!("{raw_job}.json"))
            .exists(),
        "terminal raw job was pinned forever by the oversized journal: {report:?}"
    );
    assert!(
        root.instance(INSTANCE)
            .join("artifact-requests-v1/unknown.json")
            .exists(),
        "unknown request metadata was removed"
    );
    assert!(
        root.instance(INSTANCE).join("jobs/unknown.json").exists(),
        "unknown raw job metadata was removed"
    );
    let journal = root.instance(INSTANCE).join(JOURNAL);
    if journal.is_file() {
        assert!(
            fs::metadata(&journal).unwrap().len() <= 1_048_576,
            "maintenance journal was not compacted below its bounded read limit: {} bytes",
            fs::metadata(&journal).unwrap().len()
        );
    }
    assert!(
        report.metadata_removed >= 2,
        "maintenance did not record terminal metadata removal: {report:?}"
    );

    // A subsequent pass must keep working instead of returning to the old
    // 24-hour pin or failing on the same large journal.
    clock.advance(60_000);
    let second = artifacts::maintain_with_clock(root.path(), &evidence, clock)
        .expect("compacted journal must remain readable");
    assert!(
        !second
            .pending
            .iter()
            .any(|id| id == &format!("job:{request_job}")),
        "compacted journal reintroduced a terminal job pin: {second:?}"
    );
    assert!(
        root.instance(INSTANCE)
            .join("artifact-requests-v1/unknown.json")
            .exists()
    );
    assert!(root.instance(INSTANCE).join("jobs/unknown.json").exists());
}

#[test]
fn retired_generation_proof_reclaims_workers_requests_and_running_jobs_after_24h() {
    let root = Root::new("dead-generation");
    let dead_worker = job_id(DEAD_INSTANCE, 'a');
    let pinned_worker = job_id(DEAD_INSTANCE, 'b');
    let live_worker = job_id(LIVE_INSTANCE, 'c');
    let dead_request = "c".repeat(32);
    let pinned_request = "d".repeat(32);
    let live_request = "e".repeat(32);

    private_directory(&root.instance(DEAD_INSTANCE));
    private_directory(&root.instance(LIVE_INSTANCE));
    write_retired_proof(&root, DEAD_INSTANCE, DEAD_SESSION, T0);
    write_worker(&root, DEAD_INSTANCE, DEAD_SESSION, &dead_worker, false);
    write_worker(&root, DEAD_INSTANCE, DEAD_SESSION, &pinned_worker, true);
    write_worker(&root, LIVE_INSTANCE, LIVE_SESSION, &live_worker, false);
    write_request(
        &root,
        DEAD_INSTANCE,
        DEAD_SESSION,
        &dead_request,
        &dead_worker,
    );
    write_request(
        &root,
        DEAD_INSTANCE,
        DEAD_SESSION,
        &pinned_request,
        &pinned_worker,
    );
    write_request(
        &root,
        LIVE_INSTANCE,
        LIVE_SESSION,
        &live_request,
        &live_worker,
    );
    write_raw_job(
        &root,
        DEAD_INSTANCE,
        DEAD_SESSION,
        &dead_worker,
        "running",
        T0.saturating_sub(2 * DAY),
    );
    write_raw_job(
        &root,
        DEAD_INSTANCE,
        DEAD_SESSION,
        &pinned_worker,
        "running",
        T0.saturating_sub(2 * DAY),
    );
    write_raw_job(
        &root,
        LIVE_INSTANCE,
        LIVE_SESSION,
        &live_worker,
        "running",
        T0,
    );
    write_staging_artifact(&root, LIVE_INSTANCE, LIVE_SESSION, &live_worker, 'f');

    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = MaintenanceEvidence::default();
    evidence
        .dead_generations
        .insert((DEAD_INSTANCE.to_owned(), DEAD_SESSION.to_owned()));
    evidence
        .dead_generation_unix_ms
        .insert((DEAD_INSTANCE.to_owned(), DEAD_SESSION.to_owned()), T0);

    let before = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    for path in [
        root.instance(DEAD_INSTANCE)
            .join("artifact-workers-v1")
            .join(&dead_worker),
        root.instance(DEAD_INSTANCE)
            .join("artifact-workers-v1")
            .join(&pinned_worker),
        root.instance(LIVE_INSTANCE)
            .join("artifact-workers-v1")
            .join(&live_worker),
    ] {
        assert!(
            path.is_dir(),
            "worker was removed before the 24h boundary: {path:?} {before:?}"
        );
    }
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("artifact-requests-v1")
            .join(format!("{dead_request}.json"))
            .exists()
    );
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("jobs")
            .join(format!("{dead_worker}.json"))
            .exists()
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("artifacts-v1")
            .read_dir()
            .unwrap()
            .next()
            .is_some()
    );
    assert_eq!(before.workers_cleaned, 0, "{before:?}");

    clock.advance(DAY);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !root
            .instance(DEAD_INSTANCE)
            .join("artifact-workers-v1")
            .join(&dead_worker)
            .exists(),
        "retired-generation proof did not reclaim the exact-known worker: {after:?}"
    );
    assert!(
        !root
            .instance(DEAD_INSTANCE)
            .join("artifact-requests-v1")
            .join(format!("{dead_request}.json"))
            .exists(),
        "retired-generation proof did not reclaim the terminal request: {after:?}"
    );
    assert!(
        !root
            .instance(DEAD_INSTANCE)
            .join("jobs")
            .join(format!("{dead_worker}.json"))
            .exists(),
        "retired-generation proof did not reclaim the old running raw job: {after:?}"
    );
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("artifact-workers-v1")
            .join(&pinned_worker)
            .join("mystery.bin")
            .exists(),
        "unknown worker file was removed"
    );
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("artifact-requests-v1")
            .join(format!("{pinned_request}.json"))
            .exists(),
        "request for the pinned worker was removed"
    );
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("jobs")
            .join(format!("{pinned_worker}.json"))
            .exists(),
        "running raw job for the pinned worker was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("artifact-workers-v1")
            .join(&live_worker)
            .is_dir(),
        "live generation worker was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("artifact-requests-v1")
            .join(format!("{live_request}.json"))
            .exists(),
        "live generation request was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("jobs")
            .join(format!("{live_worker}.json"))
            .exists(),
        "live generation job was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("artifacts-v1")
            .read_dir()
            .unwrap()
            .next()
            .is_some(),
        "live generation pending staging was removed"
    );
}

#[test]
fn dead_empty_instance_registry_and_retired_proof_gc_is_bounded_and_unknowns_pin() {
    let root = Root::new("empty-instance");
    for (instance, session) in [
        (DEAD_INSTANCE, DEAD_SESSION),
        (PINNED_INSTANCE, PINNED_SESSION),
        (LIVE_INSTANCE, LIVE_SESSION),
    ] {
        private_directory(&root.instance(instance));
        write_registry(&root, instance, session);
        write_retired_proof(&root, instance, session, T0);
    }
    private_file(
        &root.instance(PINNED_INSTANCE).join("foreign.bin"),
        b"unknown instance entry\n",
    );
    private_file(
        &root
            .instance(PINNED_INSTANCE)
            .join("retired-generations-v1/foreign.bin"),
        b"unknown proof entry\n",
    );

    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = MaintenanceEvidence::default();
    for (instance, session) in [
        (DEAD_INSTANCE, DEAD_SESSION),
        (PINNED_INSTANCE, PINNED_SESSION),
    ] {
        evidence.dead_instances.insert(instance.to_owned());
        evidence
            .dead_instance_unix_ms
            .insert(instance.to_owned(), T0);
        evidence
            .dead_generations
            .insert((instance.to_owned(), session.to_owned()));
        evidence
            .dead_generation_unix_ms
            .insert((instance.to_owned(), session.to_owned()), T0);
    }

    let before = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(root.instance(DEAD_INSTANCE).is_dir(), "{before:?}");
    assert!(root.registry(DEAD_INSTANCE).is_file(), "{before:?}");
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("retired-generations-v1")
            .join(format!("{DEAD_SESSION}.json"))
            .is_file(),
        "{before:?}"
    );

    clock.advance(DAY);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !root.instance(DEAD_INSTANCE).exists(),
        "dead empty instance was not reclaimed: {after:?}"
    );
    assert!(
        !root.registry(DEAD_INSTANCE).exists(),
        "dead instance registry was not reclaimed: {after:?}"
    );
    assert!(
        !root
            .instance(DEAD_INSTANCE)
            .join("retired-generations-v1")
            .join(format!("{DEAD_SESSION}.json"))
            .exists(),
        "retired generation proof was not reclaimed with the empty instance: {after:?}"
    );

    assert!(
        root.instance(PINNED_INSTANCE).join("foreign.bin").is_file(),
        "unknown instance file was removed"
    );
    assert!(
        root.instance(PINNED_INSTANCE)
            .join("retired-generations-v1/foreign.bin")
            .is_file(),
        "unknown retired-generation file was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE).is_dir() && root.registry(LIVE_INSTANCE).is_file(),
        "live instance or registry was removed"
    );
    assert!(
        root.instance(LIVE_INSTANCE)
            .join("retired-generations-v1")
            .join(format!("{LIVE_SESSION}.json"))
            .is_file(),
        "live retired-generation proof was removed"
    );
}

fn seed_pinned_old_jobs(
    root: &Root,
    instance: &str,
    count: usize,
    observed: u64,
) -> Vec<(String, Vec<u8>)> {
    let jobs = root.instance(instance).join("jobs");
    private_directory(&jobs);
    let mut first_observed = serde_json::Map::new();
    let mut seeded = Vec::with_capacity(count);
    for index in 1..=count {
        let job = format!("{instance}-{:032x}", index);
        let bytes = b"private unreadable job journal\n".to_vec();
        private_file(&jobs.join(format!("{job}.json")), &bytes);
        first_observed.insert(format!("job:{job}"), json!(observed));
        seeded.push((job, bytes));
    }
    write_json(
        &root.instance(instance).join(JOURNAL),
        &json!({"version": 1, "first_observed": first_observed}),
    );
    seeded
}

fn assert_journal_bounded(root: &Root, instance: &str) {
    let path = root.instance(instance).join(JOURNAL);
    let bytes = fs::read(&path).unwrap();
    assert!(
        bytes.len() <= 1_048_576,
        "maintenance journal exceeded its bounded byte contract: {} bytes",
        bytes.len()
    );
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    let entries = value
        .get("first_observed")
        .and_then(Value::as_object)
        .unwrap();
    assert!(
        entries.len() <= 4_096,
        "maintenance journal exceeded its bounded entry contract: {} entries",
        entries.len()
    );
}

#[test]
fn cap_pinned_old_deadlines_cannot_starve_a_new_eligible_job() {
    let root = Root::new("cap-starvation");
    let instance = root.instance(INSTANCE);
    private_directory(&instance);
    let old = seed_pinned_old_jobs(&root, INSTANCE, 4_096, T0.saturating_sub(7 * DAY));
    let new_job = format!("{INSTANCE}-{}", "f".repeat(32));
    write_json(
        &instance.join("jobs").join(format!("{new_job}.json")),
        &json!({
            "job_id": new_job,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "updated_unix_ms": T0,
            "created_unix_ms": T0,
            "log": "",
            "log_truncated": false,
            "wire_version": 1,
        }),
    );

    let clock = Arc::new(ManualClock::new(T0));
    let evidence = MaintenanceEvidence::default();
    let before = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        instance
            .join("jobs")
            .join(format!("{new_job}.json"))
            .exists(),
        "new eligible job was removed before its 24h deadline: {before:?}"
    );
    for (job, bytes) in &old {
        assert_eq!(
            fs::read(instance.join("jobs").join(format!("{job}.json"))).unwrap(),
            *bytes,
            "old pinned job bytes changed before the deadline: {job}"
        );
    }
    assert_journal_bounded(&root, INSTANCE);

    clock.advance(DAY);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !instance
            .join("jobs")
            .join(format!("{new_job}.json"))
            .exists(),
        "pinned old deadlines starved the new eligible job past 24h: {after:?}"
    );
    assert!(
        after.metadata_removed >= 1,
        "new eligible job cleanup was not recorded: {after:?}"
    );
    for (job, bytes) in &old {
        assert_eq!(
            fs::read(instance.join("jobs").join(format!("{job}.json"))).unwrap(),
            *bytes,
            "old pinned job bytes changed after cleanup: {job}"
        );
    }
    assert_journal_bounded(&root, INSTANCE);
}

#[test]
fn compiled_collector_manifest_only_orphan_uses_external_first_seen() {
    let root = Root::new("compiled-manifest-orphan");
    write_registry_identity(&root, DEAD_INSTANCE, DEAD_SESSION);
    // Empty stale registrations are deliberately skipped. This fixture needs
    // a fresh registration whose process identity can be disproved.
    let path = root.registry(DEAD_INSTANCE);
    let mut manifest: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    manifest["heartbeat_unix_ms"] = json!(current_unix_ms());
    write_json(&path, &manifest);
    let malformed = "a".repeat(32);
    let foreign = "b".repeat(32);
    private_directory(&root.instances());
    private_file(&root.registry(&malformed), b"{not valid registry json");
    write_json(
        &root.registry(&foreign),
        &json!({"version": 1, "instance_id": "not-the-file-name"}),
    );
    let live = current_process_identity();
    if let Some((kind, start)) = live.as_ref() {
        write_registry_with_identity(
            &root,
            LIVE_INSTANCE,
            LIVE_SESSION,
            std::process::id(),
            kind,
            start,
        );
    }
    private_file(
        &root.instances().join("foreign.bin"),
        b"unknown instance file\n",
    );

    run_compiled_maintenance(&root);
    assert!(
        root.registry(DEAD_INSTANCE).is_file(),
        "compiled first sweep removed a manifest-only dead registry before 24h"
    );
    let tombstone = tombstone_path(&root, DEAD_INSTANCE);
    assert!(
        tombstone.is_file(),
        "compiled first sweep did not persist external death evidence"
    );
    assert_eq!(
        fs::metadata(&tombstone).unwrap().permissions().mode() & 0o777,
        0o600,
        "external death evidence is not private"
    );
    assert!(root.registry(&malformed).is_file());
    assert!(root.registry(&foreign).is_file());
    if live.is_some() {
        assert!(
            root.registry(LIVE_INSTANCE).is_file(),
            "live registry was removed"
        );
    }
    assert!(root.instances().join("foreign.bin").is_file());

    let mut evidence = MaintenanceEvidence::default();
    evidence.dead_instances.insert(DEAD_INSTANCE.to_owned());
    let clock = Arc::new(ManualClock::new(
        current_unix_ms().saturating_add(DAY).saturating_add(60_000),
    ));
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !root.registry(DEAD_INSTANCE).exists(),
        "manifest-only registry survived the external 24h observation: {report:?}"
    );
    assert!(
        !tombstone.exists(),
        "external death evidence survived successful cleanup: {report:?}"
    );
    assert!(
        root.registry(&malformed).is_file(),
        "malformed registry was removed"
    );
    assert!(
        root.registry(&foreign).is_file(),
        "foreign registry was removed"
    );
    if live.is_some() {
        assert!(
            root.registry(LIVE_INSTANCE).is_file(),
            "live registry was removed"
        );
    }
    assert!(
        root.instances().join("foreign.bin").is_file(),
        "unknown instance file was removed"
    );
}

#[test]
fn dead_cleanup_failure_preserves_evidence_then_retries() {
    let root = Root::new("dead-retry");
    write_registry_identity(&root, DEAD_INSTANCE, DEAD_SESSION);
    private_directory(&root.instance(DEAD_INSTANCE));
    private_file(
        &root
            .instance(DEAD_INSTANCE)
            .join("artifact-maintenance-v1.json.legacy"),
        b"known control file\n",
    );
    let pinned = PINNED_INSTANCE;
    write_registry_identity(&root, pinned, PINNED_SESSION);
    private_directory(&root.instance(pinned));
    private_file(
        &root.instance(pinned).join("unknown.bin"),
        b"unknown instance entry\n",
    );

    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = MaintenanceEvidence::default();
    evidence.dead_instances.insert(DEAD_INSTANCE.to_owned());
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(root.registry(DEAD_INSTANCE).is_file(), "{first:?}");
    assert!(tombstone_path(&root, DEAD_INSTANCE).is_file(), "{first:?}");

    let legacy = root
        .instance(DEAD_INSTANCE)
        .join("artifact-maintenance-v1.json.legacy");
    let mut immutable = ImmutableGuard::new(&legacy);
    let mut mode = if immutable.active {
        None
    } else {
        Some(ModeGuard::new(&root.instance(DEAD_INSTANCE), 0o500))
    };
    let mut aged = evidence.clone();
    aged.dead_instance_unix_ms
        .insert(DEAD_INSTANCE.to_owned(), T0);
    clock.advance(DAY);
    let failed = artifacts::maintain_with_clock(root.path(), &aged, clock.clone()).unwrap();
    assert!(
        root.registry(DEAD_INSTANCE).is_file(),
        "failed cleanup removed the production registry/death evidence: {failed:?}"
    );
    assert!(
        tombstone_path(&root, DEAD_INSTANCE).is_file(),
        "failed cleanup removed the external death tombstone: {failed:?}"
    );
    assert!(
        root.instance(DEAD_INSTANCE)
            .join("artifact-maintenance-v1.json.legacy")
            .is_file(),
        "failed cleanup removed the known control file: {failed:?}"
    );
    if let Some(mode) = mode.as_mut() {
        mode.restore();
    }
    immutable.restore();

    let retried = artifacts::maintain_with_clock(root.path(), &aged, clock).unwrap();
    assert!(
        !root.instance(DEAD_INSTANCE).exists(),
        "retry did not remove the settled dead tree: {retried:?}"
    );
    assert!(
        !root.registry(DEAD_INSTANCE).exists(),
        "retry did not remove the dead registry: {retried:?}"
    );
    assert!(
        !tombstone_path(&root, DEAD_INSTANCE).exists(),
        "retry did not remove the external death evidence: {retried:?}"
    );

    // A second dead tree with an unknown entry must remain pinned, including
    // its registry and external evidence.
    let mut unknown_evidence = MaintenanceEvidence::default();
    unknown_evidence.dead_instances.insert(pinned.to_owned());
    unknown_evidence
        .dead_instance_unix_ms
        .insert(pinned.to_owned(), T0);
    let pinned_report = artifacts::maintain_with_clock(
        root.path(),
        &unknown_evidence,
        Arc::new(ManualClock::new(T0 + DAY)),
    )
    .unwrap();
    assert!(root.instance(pinned).is_dir(), "{pinned_report:?}");
    assert!(root.registry(pinned).is_file(), "{pinned_report:?}");
    assert!(
        root.instance(pinned).join("unknown.bin").is_file(),
        "{pinned_report:?}"
    );
}

#[test]
fn compiled_edit_collection_requires_the_lua_pairs_own_window_and_exact_owner() {
    let Some(lua) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let now = current_unix_ms();
    let workspace = Root::new("edit-workspace");
    for mode in [
        "fresh",
        "case-mismatch",
        "owner-mismatch",
        "outcome-only",
        "future",
        "unresolved",
        "interrupted",
        "aged",
    ] {
        let root = Root::new(mode);
        let created = if mode == "fresh" { now } else { now - 2 * DAY };
        emit_lua_journals(&lua, &root, &workspace, "edit", created);
        age_death_tombstone(&root, now);
        let instance = root.instance(DEAD_INSTANCE);
        let edits = instance.join("edit-requests");
        let started = edits.join("edit-mixed.started.json");
        let outcome = edits.join("edit-mixed.outcome.json");
        let fence = edits.join("edit-mixed.retiring.json");
        match mode {
            "case-mismatch" => {
                mutate_json(&outcome, |value| value["request_id"] = json!("mixed"));
            }
            "owner-mismatch" => {
                mutate_json(&outcome, |value| value["session_id"] = json!(LIVE_SESSION));
            }
            "outcome-only" => fs::remove_file(&started).unwrap(),
            "future" => {
                mutate_json(&outcome, |value| {
                    value["journal_updated_unix_ms"] = json!(now + DAY)
                });
            }
            "unresolved" => {
                mutate_json(&outcome, |value| value["state"] = json!("unknown"));
            }
            "interrupted" => {
                fs::rename(&outcome, &fence).unwrap();
                fs::remove_file(&started).unwrap();
            }
            _ => {}
        }
        let paths: Vec<&Path> = [&started, &outcome, &fence]
            .into_iter()
            .filter(|path| path.exists())
            .map(PathBuf::as_path)
            .collect();
        let before = contents(&paths);
        run_compiled_maintenance(&root);
        if matches!(mode, "aged" | "interrupted") {
            assert!(!instance.exists(), "{mode}: settled edit tree survived");
            assert!(!tombstone_path(&root, DEAD_INSTANCE).exists());
        } else {
            assert_eq!(
                contents(&paths),
                before,
                "{mode}: collector changed evidence"
            );
            assert!(tombstone_path(&root, DEAD_INSTANCE).is_file());
        }
    }
}

#[test]
fn compiled_native_collection_joins_lua_cleanup_and_retained_callback_proof() {
    let Some(lua) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let now = current_unix_ms();
    let workspace = Root::new("native-workspace");
    let script_id = job_id(DEAD_INSTANCE, 'a');
    for mode in [
        "fresh",
        "new-callback",
        "foreign-callback",
        "native-pending",
        "native-active",
        "unsafe-mix",
        "interrupted",
        "native-large",
        "aged",
    ] {
        let root = Root::new(mode);
        let fixture_mode = if mode.starts_with("native-") {
            mode
        } else {
            "native"
        };
        let created = if mode == "fresh" { now } else { now - 2 * DAY };
        emit_lua_journals(&lua, &root, &workspace, fixture_mode, created);
        age_death_tombstone(&root, now);
        let instance = root.instance(DEAD_INSTANCE);
        let script = instance.join(format!("native-scripts/{script_id}.json"));
        let wrapper = instance.join(format!("native-scripts/{script_id}.lua"));
        let callback = instance.join(format!("callback-observations/{script_id}.json"));
        let foreign = instance.join("callback-observations/unclaimed.bin");
        if mode == "native-large" {
            let size = fs::metadata(&callback).unwrap().len();
            assert!((64 * 1024 + 1..=128 * 1024).contains(&size));
        }
        match mode {
            "new-callback" => {
                mutate_json(&callback, |value| {
                    value["events"][1]["unix_ms"] = json!(now)
                });
            }
            "foreign-callback" => {
                mutate_json(&callback, |value| value["project_id"] = json!(LIVE_SESSION));
            }
            "unsafe-mix" => private_file(&foreign, b"unknown companion"),
            // The collector unlinks callback evidence before its settled
            // journal. Resume after an interruption in that window.
            "interrupted" => fs::remove_file(&callback).unwrap(),
            _ => {}
        }
        let paths: Vec<&Path> = [&script, &wrapper, &callback, &foreign]
            .into_iter()
            .filter(|path| path.exists())
            .map(PathBuf::as_path)
            .collect();
        let before = contents(&paths);
        run_compiled_maintenance(&root);
        if matches!(mode, "aged" | "interrupted" | "native-large") {
            assert!(!instance.exists(), "{mode}: settled native tree survived");
        } else {
            assert_eq!(
                contents(&paths),
                before,
                "{mode}: collector changed evidence"
            );
            assert!(tombstone_path(&root, DEAD_INSTANCE).is_file());
        }
        if mode == "unsafe-mix" {
            fs::remove_file(&foreign).unwrap();
            run_compiled_maintenance(&root);
            assert!(!instance.exists(), "safe native retry did not collect");
        }
    }
}

#[test]
fn compiled_worker_and_artifact_cleanup_preserves_all_contested_bytes_then_retries() {
    let Some(lua) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let now = current_unix_ms();
    let root = Root::new("worker-and-artifact");
    let workspace = Root::new("worker-outside");
    emit_lua_journals(&lua, &root, &workspace, "worker-retry", now);
    let job = job_id(DEAD_INSTANCE, 'c');
    let owner = Owner::new(DEAD_INSTANCE, DEAD_SESSION, PROJECT, &job).unwrap();
    let instance = root.instance(DEAD_INSTANCE);
    let worker = instance.join("artifact-workers-v1").join(&job);
    let worker_log = worker.join("worker.log");
    let receipt = worker.join("worker-cleanup.json");
    let worker_lock = worker.join(".worker.lock");
    let unknown = worker.join("zzz-unclaimed");
    let executable = worker.join("worker.exec");
    private_file(&worker_lock, b"");
    private_file(&unknown, b"unknown worker bytes");
    private_file(&executable, b"private executable snapshot");
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o500)).unwrap();
    let _frozen_snapshot = ImmutableGuard::new(&executable);
    let outside = workspace.path().join("sentinel");
    private_file(&outside, b"keep outside bytes");

    let store = ArtifactStore::open(
        root.path(),
        VerifiedScope::new(DEAD_INSTANCE, DEAD_SESSION, PROJECT).unwrap(),
    )
    .unwrap();
    let artifact = store
        .commit(
            &owner,
            json!({"kind": "binary", "media_type": "application/octet-stream"}),
            b"ready",
        )
        .unwrap();
    let id = artifact["artifact_id"].as_str().unwrap();
    store.open_artifact(DEAD_SESSION, id).unwrap();
    let artifact = instance.join("artifacts-v1").join(id);
    let payload = artifact.join("payload");
    let record = artifact.join("record.json");
    let substituted = artifact.join("payload.part");
    symlink(&outside, &substituted).unwrap();
    let preserved = [
        worker_log.as_path(),
        receipt.as_path(),
        payload.as_path(),
        record.as_path(),
        executable.as_path(),
        outside.as_path(),
    ];
    let before = contents(&preserved);
    run_compiled_maintenance(&root);
    assert_eq!(contents(&preserved), before);
    assert_eq!(fs::read(&unknown).unwrap(), b"unknown worker bytes");
    assert!(substituted.is_symlink());
    fs::remove_file(&unknown).unwrap();
    let worker_link = worker.join("waveform.part");
    symlink(&outside, &worker_link).unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(
        contents(&preserved),
        before,
        "linked worker file did not pin the directory"
    );
    assert!(worker_link.is_symlink());
    fs::remove_file(worker_link).unwrap();

    let held = fs::File::open(&worker_lock).unwrap();
    assert_eq!(
        unsafe { libc::flock(held.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    run_compiled_maintenance(&root);
    assert_eq!(
        contents(&preserved),
        before,
        "held lock did not pin the worker"
    );
    drop(held);

    let mut immutable = ImmutableGuard::new(&worker_log);
    let mut mode = (!immutable.active).then(|| ModeGuard::new(&worker, 0o500));
    run_compiled_maintenance(&root);
    assert_eq!(
        contents(&preserved),
        before,
        "unlink failure changed the inventoried bytes"
    );
    if let Some(mode) = mode.as_mut() {
        mode.restore();
    }
    immutable.restore();

    // Resume using the exact Lua-authored receipt after the original request
    // and exit records were removed in an interrupted successful retry.
    fs::remove_file(worker.join("request.json")).unwrap();
    fs::remove_file(worker.join("worker.exit")).unwrap();
    fs::remove_file(substituted).unwrap();
    run_compiled_maintenance(&root);
    assert!(!worker.exists());
    assert!(!payload.exists());
    let retirement: Value = serde_json::from_slice(&fs::read(record).unwrap()).unwrap();
    assert_eq!(retirement["state"], "retired");
    assert_eq!(fs::read(outside).unwrap(), b"keep outside bytes");
}

#[test]
fn compiled_render_collection_checks_real_v2_proof_and_preflights_every_private_child() {
    let Some(lua) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let now = current_unix_ms();
    let root = Root::new("render");
    let workspace = Root::new("render-workspace");
    let project = workspace.path().join("project/input.rpp");
    let resource = workspace.path().join("resources/Effects/sentinel");
    let configuration = workspace.path().join("reaper.ini");
    let executable = workspace.path().join("reaper");
    private_file(&project, b"outside project");
    private_file(&resource, b"outside profile resource");
    private_file(&configuration, b"fixture ini");
    private_file(
        &executable,
        br#"#!/bin/sh
for attempt in $(seq 1 200); do
    if [ -f "$RENDER_TEST_LOCK" ]; then exit 19; fi
    sleep 0.02
done
exit 20
"#,
    );
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();

    let prepared = Root::new("render-prepared");
    emit_lua_journals(&lua, &prepared, &workspace, "render-prepared", now);
    age_death_tombstone(&prepared, now);
    run_compiled_maintenance(&prepared);
    assert!(
        !prepared.instance(DEAD_INSTANCE).exists(),
        "explicit pre-launch owner was not reclaimed"
    );

    emit_lua_journals(&lua, &root, &workspace, "render", now);
    age_death_tombstone(&root, now);
    let instance = root.instance(DEAD_INSTANCE);
    let token = "mcp-render-ABCDEF12ABCDEF12ABCDEF1234567890";
    let owner = instance.join(format!("render-workers-v1/{token}.json"));
    let launcher = instance.join(format!("{token}.sh"));
    let status = instance.join(format!("{token}.done"));
    let lock = instance.join(format!("{token}.lock"));
    let status_temp = instance.join(format!("{token}.done.tmp"));
    let lock_temp = instance.join(format!("{token}.lock.tmp"));
    let owner_bytes = fs::read(&owner).unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(
        fs::read(&owner).unwrap(),
        owner_bytes,
        "launch without proof was reclaimed"
    );

    let mut launcher_process = TestChild(
        Command::new("/bin/sh")
            .arg(&launcher)
            .env("RENDER_TEST_LOCK", &lock)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );
    wait_owned(&mut launcher_process, Duration::from_secs(8));
    let actual_status = fs::read(&status).unwrap();
    let actual_lock = fs::read(&lock).unwrap();
    assert!(
        actual_status.ends_with(b"\nexit_code=19\nsha256=\n"),
        "unexpected test-owned render status: {}",
        String::from_utf8_lossy(&actual_status)
    );

    let held = fs::File::open(&lock).unwrap();
    assert_eq!(
        unsafe { libc::flock(held.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    run_compiled_maintenance(&root);
    assert_eq!(
        fs::read(&owner).unwrap(),
        owner_bytes,
        "held render lock was reclaimed"
    );
    drop(held);

    let mut child = TestChild(Command::new("/bin/sleep").arg("15").spawn().unwrap());
    let pid = child.0.id().to_string();
    let ps = Command::new("/bin/ps")
        .args(["-p", &pid, "-o", "lstart="])
        .env("LC_ALL", "C")
        .env("TZ", "UTC")
        .output()
        .unwrap();
    assert!(ps.status.success());
    let (binding, _) = std::str::from_utf8(&actual_lock)
        .unwrap()
        .split_once("\npid=")
        .unwrap();
    let start = std::str::from_utf8(&ps.stdout).unwrap().trim_end();
    fs::write(
        &lock,
        format!("{binding}\npid={pid}\nstart={start}\nkind=posix-ps-start\n"),
    )
    .unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(
        fs::read(&owner).unwrap(),
        owner_bytes,
        "live child was reclaimed"
    );
    assert!(child.0.try_wait().unwrap().is_none());
    child.0.kill().unwrap();
    child.0.wait().unwrap();
    fs::write(&lock, &actual_lock).unwrap();

    fs::write(&status, b"0\nunexpected status\n").unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(fs::read(&status).unwrap(), b"0\nunexpected status\n");
    assert_eq!(fs::read(&owner).unwrap(), owner_bytes);
    fs::remove_file(&status).unwrap();
    fs::remove_file(&status_temp).unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(
        fs::read(&lock).unwrap(),
        actual_lock,
        "child death alone lost launcher evidence"
    );
    assert_eq!(fs::read(&owner).unwrap(), owner_bytes);
    let false_receipt = instance.join(format!("render-workers-v1/{token}.retiring.json"));
    fs::rename(&owner, &false_receipt).unwrap();
    run_compiled_maintenance(&root);
    assert_eq!(
        fs::read(&false_receipt).unwrap(),
        owner_bytes,
        "a receipt filename alone authorized cleanup"
    );
    fs::rename(&false_receipt, &owner).unwrap();
    private_file(&status, &actual_status);
    fs::hard_link(&status, &status_temp).unwrap();

    let profile = instance.join(format!("{token}.profile"));
    let known = profile.join("reaper.ini");
    let unknown = profile.join("unknown-child.bin");
    private_file(&known, b"private profile ini");
    private_file(&unknown, b"unknown profile child");
    symlink(resource.parent().unwrap(), profile.join("Effects")).unwrap();
    let output = workspace.path().join("results/output.wav");
    let snapshot = workspace.path().join(format!("project/.{token}.rpp"));
    let stage = workspace
        .path()
        .join(format!("results/.{token}/output.wav"));
    private_file(&output, b"user output");
    private_file(&stage, b"outside stage");
    let external = [
        project.as_path(),
        resource.as_path(),
        output.as_path(),
        snapshot.as_path(),
        stage.as_path(),
    ];
    let external_bytes = contents(&external);
    let private = [
        owner.as_path(),
        launcher.as_path(),
        status.as_path(),
        lock_temp.as_path(),
        known.as_path(),
        unknown.as_path(),
    ];
    let private_bytes = contents(&private);
    run_compiled_maintenance(&root);
    assert_eq!(
        contents(&private),
        private_bytes,
        "partial unlink before unknown profile entry"
    );
    fs::remove_file(&unknown).unwrap();
    run_compiled_maintenance(&root);
    assert!(
        !instance.exists(),
        "positively settled production render residue was not recollected"
    );
    assert_eq!(contents(&external), external_bytes);
}
