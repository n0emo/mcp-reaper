#![cfg(unix)]

//! Contract tests for the Lua producer -> Rust secure-store commit boundary.
//!
//! The bridge writes a private `payload` plus `staged.json` with this exact
//! shape. ART-01's `ArtifactStore::commit_staged` must verify and publish it,
//! and the generalized read route must then return the same bytes.

#[path = "../src/artifacts.rs"]
mod artifacts;

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use artifacts::{ArtifactStore, ManualClock, Owner, VerifiedScope};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const JOB: &str = "11111111111111111111111111111111-44444444444444444444444444444444";
const ARTIFACT: &str = "art1_44444444444444444444444444444444";
const T0: u64 = 1_800_000_000_000;

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Root(PathBuf);

impl Root {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-artifact-bridge-{}-{}-{}-{}",
            std::process::id(),
            label,
            sequence,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        Self(path)
    }

    fn store(&self) -> ArtifactStore {
        ArtifactStore::open_with_clock(
            &self.0,
            VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap(),
            Arc::new(ManualClock::new(T0)),
        )
        .unwrap()
    }

    fn staging(&self, artifact: &str) -> PathBuf {
        self.0
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
            .join(artifact)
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

fn stage(root: &Root, artifact: &str, payload: &[u8], expected: Option<String>) -> PathBuf {
    let directory = root.staging(artifact);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload_path = directory.join("payload");
    fs::write(&payload_path, payload).unwrap();
    fs::set_permissions(&payload_path, fs::Permissions::from_mode(0o600)).unwrap();
    let mut staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": artifact,
        "owner": {
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "job_id": JOB,
        },
        "created_unix_ms": T0,
        "reserved_bytes": payload.len(),
        "byte_count": payload.len(),
        "format": {"kind": "binary", "media_type": "application/octet-stream"},
        "source_sha256": sha256(payload),
        "source_path": "/private/source/is/never/read/from/a/record",
    });
    if let Some(expected) = expected {
        staged["expected_sha256"] = json!(expected);
    }
    let staged_path = directory.join("staged.json");
    fs::write(&staged_path, staged.to_string()).unwrap();
    fs::set_permissions(&staged_path, fs::Permissions::from_mode(0o600)).unwrap();
    directory
}

fn open_and_read(store: &ArtifactStore, artifact: &str, expected: &[u8]) {
    let opened = store.open_artifact(SESSION, artifact).unwrap();
    let lease = opened["lease_id"].as_str().unwrap();
    let mut offset = 0_u64;
    let mut bytes = Vec::new();
    while offset < expected.len() as u64 {
        let limit = 3_u64.min(expected.len() as u64 - offset);
        let row = store
            .read_artifact(SESSION, artifact, lease, offset, limit as u32)
            .unwrap();
        let hex = row["data_hex"].as_str().unwrap();
        let decoded: Vec<u8> = (0..hex.len())
            .step_by(2)
            .map(|index| u8::from_str_radix(&hex[index..index + 2], 16).unwrap())
            .collect();
        assert_eq!(decoded.len() as u64, limit);
        bytes.extend(decoded);
        offset += limit;
        assert_eq!(row["eof"], offset == expected.len() as u64);
    }
    assert_eq!(bytes, expected);
    store.release_artifact(SESSION, artifact, lease).unwrap();
}

#[test]
fn lua_staging_manifest_commits_and_reads_exactly() {
    let root = Root::new("commit");
    let store = root.store();
    let payload = b"\0\xffproducer bytes";
    let digest = sha256(payload);
    let directory = stage(&root, ARTIFACT, payload, Some(digest.clone()));
    let artifact = store.commit_staged(&owner(), ARTIFACT).unwrap();
    assert_eq!(artifact["artifact_id"], ARTIFACT);
    assert_eq!(artifact["sha256"], digest);
    assert_eq!(artifact["byte_count"], payload.len());
    assert!(!directory.join("staged.json").exists());
    assert!(directory.join("record.json").is_file());
    open_and_read(&store, ARTIFACT, payload);
    // Commit and read are idempotent across a lost final response.
    let again = store.commit_staged(&owner(), ARTIFACT).unwrap();
    assert_eq!(again["artifact_id"], ARTIFACT);
}

#[test]
fn producer_digest_mismatch_is_source_changed_and_never_ready() {
    let root = Root::new("mismatch");
    let store = root.store();
    let directory = stage(&root, ARTIFACT, b"actual bytes", Some("a".repeat(64)));
    let error = store.commit_staged(&owner(), ARTIFACT).unwrap_err();
    assert_eq!(error.code(), "source_changed");
    assert!(!directory.join("record.json").exists());
}

#[test]
fn empty_and_multibyte_payloads_commit_without_a_record_path() {
    for (index, payload) in [b"".as_slice(), "\0\u{ff}".as_bytes(), &[0u8; 16]]
        .iter()
        .enumerate()
    {
        let artifact = format!("art1_{:032x}", index + 1);
        let root = Root::new("payload");
        let store = root.store();
        stage(&root, &artifact, payload, None);
        let committed = store.commit_staged(&owner(), &artifact).unwrap();
        assert_eq!(committed["byte_count"], payload.len());
        open_and_read(&store, &artifact, payload);
    }
}
