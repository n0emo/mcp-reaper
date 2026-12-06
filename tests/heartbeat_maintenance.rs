#![cfg(unix)]

//! Production heartbeat -> process identity -> compiled MCP startup maintenance.
//!
//! The heartbeat is written by the shipped Lua runtime store in a child process
//! started with umask 022. The child exits normally, then the real Rust process
//! identity probe must accept the manifest format as Dead. The compiled MCP
//! server's startup maintenance must retire a real ready artifact and clean a
//! worker directory populated with the exact production analysis launcher files
//! while pinning an unknown worker file.

#[path = "../src/artifacts.rs"]
mod artifacts;
#[path = "../src/process_identity.rs"]
mod process_identity;

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use artifacts::{ArtifactStore, Owner, RetireReason, VerifiedScope};
use process_identity::{ProcessState, probe};
use serde_json::{Value, json};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const READY_JOB: &str = "11111111111111111111111111111111-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const CLEANED_JOB: &str = "11111111111111111111111111111111-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const PINNED_JOB: &str = "11111111111111111111111111111111-cccccccccccccccccccccccccccccccc";
const LUA_FIXTURE: &str = "tests/fixtures/heartbeat-maintenance/heartbeat.lua";

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Root(PathBuf);

impl Root {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-heartbeat-maintenance-{}-{}-{}-{}",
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

    fn manifest(&self) -> PathBuf {
        self.0.join("instances").join(format!("{INSTANCE}.json"))
    }

    fn instance_dir(&self) -> PathBuf {
        self.0.join("instances").join(INSTANCE)
    }

    fn worker_dir(&self, job_id: &str) -> PathBuf {
        self.instance_dir().join("artifact-workers-v1").join(job_id)
    }

    fn artifact_dir(&self, artifact_id: &str) -> PathBuf {
        self.instance_dir().join("artifacts-v1").join(artifact_id)
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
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

fn private_directory(path: &Path) {
    fs::create_dir_all(path).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

fn private_file(path: &Path, bytes: &[u8]) {
    fs::write(path, bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
}

fn write_heartbeat(root: &Root) -> (u32, Value) {
    let lua = lua_binary().expect("the heartbeat maintenance test requires Lua");
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join(LUA_FIXTURE);
    let mut command = Command::new(lua);
    command
        .arg(fixture)
        .arg(root.path())
        .arg(INSTANCE)
        .arg(SESSION)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Only the child gets umask 022. The test process and its other children
    // keep their normal umask.
    unsafe {
        command.pre_exec(|| {
            libc::umask(0o022);
            Ok(())
        });
    }
    let child = command.spawn().unwrap();
    let pid = child.id();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "heartbeat Lua child failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let manifest: Value = serde_json::from_slice(&fs::read(root.manifest()).unwrap()).unwrap();
    (pid, manifest)
}

fn create_worker(root: &Root, job_id: &str, unknown: bool) {
    let workers = root.instance_dir().join("artifact-workers-v1");
    private_directory(&workers);
    let directory = root.worker_dir(job_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let pcm = Path::new(env!("CARGO_MANIFEST_DIR"));
    let launcher = fs::read_to_string(pcm.join("bridge/mcp_reaper_analysis_worker.lua")).unwrap();
    assert!(
        launcher.contains("worker.sh") && launcher.contains("worker.exit.part"),
        "production analysis launcher layout changed; update the maintenance fixture"
    );
    for (name, bytes) in [
        ("worker.sh", b"#!/bin/sh\nexec \"$worker\" artifact-worker --bridge-dir \"$bridge\" --job-id \"$job\" >\"$dir/worker.log\" 2>&1 &\n".as_slice()),
        ("worker.log", b"worker stdout\n".as_slice()),
        ("worker.pid", b"4242\n".as_slice()),
        ("worker.pid.part", b"4242\n".as_slice()),
        ("worker.exit", b"0\n".as_slice()),
        ("worker.exit.part", b"0\n".as_slice()),
        ("ready.json", b"{}".as_slice()),
        ("sealed.json", b"{}".as_slice()),
        ("progress.json", b"{}".as_slice()),
        ("cancel.json", b"{}".as_slice()),
        ("finished.json", b"{}".as_slice()),
        ("error.json", b"{}".as_slice()),
        ("input.part", b"".as_slice()),
        ("waveform.part", b"".as_slice()),
        (".waveform.part.tmp", b"".as_slice()),
        ("block-000000.part", b"".as_slice()),
        ("block-000000.pcm", b"".as_slice()),
        (".worker.lock", b"".as_slice()),
    ] {
        private_file(&directory.join(name), bytes);
    }
    let owner = Owner::new(INSTANCE, SESSION, PROJECT, job_id).unwrap();
    private_file(
        &directory.join("request.json"),
        &serde_json::to_vec(&json!({"protocol": 1, "event": "capture", "owner": owner.to_value()}))
            .unwrap(),
    );
    private_file(
        &directory.join(format!("progress.json.{SESSION}.tmp")),
        b"{}",
    );
    if unknown {
        private_file(&directory.join("mystery.bin"), b"unknown worker file");
    }
}

fn run_startup_maintenance(root: &Root) {
    let output = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(root.path())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "compiled MCP startup maintenance failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn production_heartbeat_is_private_dead_and_drives_startup_maintenance() {
    if lua_binary().is_none() {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    }
    let root = Root::new("startup");
    let (pid, manifest) = write_heartbeat(&root);
    let manifest_path = root.manifest();

    // The child ran with umask 022; the production writer itself must finalize
    // 0600 without any chmod in this test.
    let mode = fs::metadata(&manifest_path).unwrap().permissions().mode() & 0o777;
    assert_eq!(
        mode, 0o600,
        "production heartbeat was not private: {mode:o}"
    );
    assert_eq!(manifest["instance_id"], INSTANCE);
    assert_eq!(manifest["session_id"], SESSION);
    assert_eq!(manifest["process_id"], pid.to_string());
    assert!(
        matches!(
            manifest["process_start_kind"].as_str(),
            Some("linux-proc-start" | "posix-ps-start")
        ),
        "unexpected identity kind: {manifest}"
    );
    assert!(
        manifest["process_start"]
            .as_str()
            .is_some_and(|value| !value.is_empty() && value.len() <= 256),
        "production heartbeat lacks an accepted process start field: {manifest}"
    );
    assert_eq!(
        probe(&manifest),
        ProcessState::Dead,
        "Rust process identity did not accept the exited production child: {manifest}"
    );

    // A valid ready artifact committed through the real store.
    let scope = VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap();
    let owner = Owner::new(INSTANCE, SESSION, PROJECT, READY_JOB).unwrap();
    let store = ArtifactStore::open(root.path(), scope).unwrap();
    let ready = store
        .commit(
            &owner,
            json!({"kind": "binary", "media_type": "application/octet-stream"}),
            b"ready",
        )
        .unwrap();
    let artifact_id = ready["artifact_id"].as_str().unwrap().to_owned();
    let artifact_dir = root.artifact_dir(&artifact_id);
    assert!(artifact_dir.join("record.json").is_file());

    create_worker(&root, CLEANED_JOB, false);
    create_worker(&root, PINNED_JOB, true);

    run_startup_maintenance(&root);

    // The dead generation retires the ready artifact into a durable tombstone.
    let record: Value =
        serde_json::from_slice(&fs::read(artifact_dir.join("record.json")).unwrap()).unwrap();
    assert_eq!(record["state"], "retired", "{record}");
    assert_eq!(record["artifact_id"], artifact_id, "{record}");
    assert_eq!(record["reason"], RetireReason::Lost.as_str(), "{record}");
    assert!(!artifact_dir.join("payload").exists(), "{record}");
    assert!(
        ArtifactStore::open(
            root.path(),
            VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap()
        )
        .unwrap()
        .open_artifact(SESSION, &artifact_id)
        .is_err(),
        "retired ready artifact remained readable"
    );

    // Exact production launcher names and free worker lock authorize cleanup.
    assert!(
        !root.worker_dir(CLEANED_JOB).exists(),
        "startup maintenance left an exactly-known terminal worker directory"
    );
    // Unknown files pin the directory rather than broadly deleting the tree.
    let pinned = root.worker_dir(PINNED_JOB);
    assert!(pinned.is_dir(), "unknown worker directory was deleted");
    assert!(
        pinned.join("mystery.bin").is_file(),
        "unknown worker file was removed"
    );

    // The heartbeat itself remains the production-written private file.
    assert_eq!(
        fs::metadata(manifest_path).unwrap().permissions().mode() & 0o777,
        0o600
    );
}
