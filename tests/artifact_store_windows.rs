#![cfg(windows)]

//! Native Windows qualification for the private artifact store.
//!
//! These tests exercise the same public contract as `artifact_store.rs` plus
//! the Windows-specific security properties: private DACL, reparse/ADS
//! rejection, read-only publication and an interprocess byte-range lock.

#[path = "../src/artifacts.rs"]
mod artifacts;

use std::ffi::c_void;
use std::fs;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::{AsRawHandle, RawHandle};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use artifacts::{
    ArtifactError, ArtifactStore, Clock, ManualClock, Owner, RetireReason, StoreConfig,
    TOMBSTONE_MS, VerifiedScope,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const JOB: &str = "11111111111111111111111111111111-44444444444444444444444444444444";
const T0: u64 = 1_800_000_000_000;

static ROOT_SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct TestRoot {
    path: PathBuf,
}

impl TestRoot {
    fn new(label: &str) -> Self {
        let sequence = ROOT_SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-windows-artifacts-{}-{}-{}-{}",
            std::process::id(),
            label,
            sequence,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&path).unwrap();
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn store_path(&self) -> PathBuf {
        self.path
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
    }

    fn artifact_dir(&self, artifact_id: &str) -> PathBuf {
        self.store_path().join(artifact_id)
    }
}

impl Drop for TestRoot {
    fn drop(&mut self) {
        clear_readonly(&self.path);
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn clear_readonly(path: &Path) {
    let Ok(metadata) = fs::symlink_metadata(path) else {
        return;
    };
    if metadata.file_attributes() & 0x400 != 0 {
        return;
    }
    if metadata.is_dir() {
        if let Ok(entries) = fs::read_dir(path) {
            for entry in entries.flatten() {
                clear_readonly(&entry.path());
            }
        }
    }
    if metadata.file_attributes() & 1 != 0 || metadata.is_dir() {
        let mut permissions = metadata.permissions();
        permissions.set_readonly(false);
        let _ = fs::set_permissions(path, permissions);
        if metadata.is_dir() {
            // Directories may have been marked read-only by an earlier pass.
            let mut permissions = fs::metadata(path).unwrap().permissions();
            permissions.set_readonly(false);
            let _ = fs::set_permissions(path, permissions);
        }
    }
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

fn target() -> Value {
    json!({"instance_id": INSTANCE, "project_id": PROJECT})
}

fn open_args(artifact_id: &str) -> Value {
    json!({
        "target": target(),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
    })
}

fn read_args(artifact_id: &str, lease_id: &str, offset: u64, limit: u64) -> Value {
    json!({
        "target": target(),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
        "offset_bytes": offset,
        "limit_bytes": limit,
    })
}

fn renew_args(artifact_id: &str, lease_id: &str) -> Value {
    json!({
        "target": target(),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
    })
}

fn release_args(artifact_id: &str, lease_id: &str) -> Value {
    json!({
        "target": target(),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
    })
}

fn sha_hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn expect_code<T>(result: Result<T, ArtifactError>, expected: &str) {
    match result {
        Ok(_) => panic!("expected {expected}, got Ok"),
        Err(error) => assert_eq!(error.code(), expected, "{}", error.message()),
    }
}

fn store(root: &TestRoot, clock: Arc<ManualClock>) -> ArtifactStore {
    ArtifactStore::open_with_clock(root.path(), scope(), clock).unwrap()
}

fn commit(store: &ArtifactStore, bytes: &[u8]) -> Value {
    store.commit(&owner(), binary_format(), bytes).unwrap()
}

fn read_hex(
    store: &ArtifactStore,
    artifact_id: &str,
    lease: &str,
    offset: u64,
    limit: u64,
) -> Value {
    store
        .dispatch(
            "read_artifact",
            &read_args(artifact_id, lease, offset, limit),
        )
        .unwrap()
}

fn decode(hex: &str) -> Vec<u8> {
    assert_eq!(hex.len() % 2, 0);
    hex.as_bytes()
        .chunks(2)
        .map(|pair| {
            let digit = |byte: u8| match byte {
                b'0'..=b'9' => byte - b'0',
                b'a'..=b'f' => byte - b'a' + 10,
                _ => panic!("non-lowercase hex"),
            };
            (digit(pair[0]) << 4) | digit(pair[1])
        })
        .collect()
}

#[test]
fn commit_read_renew_release_and_ranges() {
    let root = TestRoot::new("ranges");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let bytes: Vec<u8> = (0..10_003usize)
        .map(|index| {
            if index % 251 == 0 {
                0
            } else if index % 257 == 0 {
                255
            } else {
                (index.wrapping_mul(37) & 0xff) as u8
            }
        })
        .collect();
    let artifact = commit(&store, &bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    assert_eq!(artifact["byte_count"], 10_003);
    assert_eq!(artifact["sha256"], sha_hex(&bytes));

    let opened = store
        .dispatch("open_artifact", &open_args(artifact_id))
        .unwrap();
    let lease = opened["lease_id"].as_str().unwrap();
    assert_eq!(opened["lease_expires_unix_ms"], T0 + 300_000);
    assert_eq!(read_hex(&store, artifact_id, lease, 0, 1)["data_hex"], "00");
    let odd = read_hex(&store, artifact_id, lease, 1, 997);
    assert_eq!(decode(odd["data_hex"].as_str().unwrap()), bytes[1..998]);
    assert_eq!(odd["eof"], false);

    let tail_offset = 10_003 - 17;
    let tail = read_hex(&store, artifact_id, lease, tail_offset as u64, 65_536);
    assert_eq!(
        decode(tail["data_hex"].as_str().unwrap()),
        bytes[tail_offset..]
    );
    assert_eq!(tail["eof"], true);
    assert_eq!(tail["total_bytes"], 10_003);

    let empty = read_hex(&store, artifact_id, lease, 10_003, 1);
    assert_eq!(empty["data_hex"], "");
    assert_eq!(empty["eof"], true);
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, lease, 10_004, 1)),
        "range",
    );

    clock.advance(60_000);
    let renewed = store
        .dispatch("renew_artifact", &renew_args(artifact_id, lease))
        .unwrap();
    assert_eq!(renewed["lease_expires_unix_ms"], T0 + 360_000);
    assert_eq!(
        store
            .dispatch("release_artifact", &release_args(artifact_id, lease))
            .unwrap()["released"],
        true
    );
    assert_eq!(
        store
            .dispatch("release_artifact", &release_args(artifact_id, lease))
            .unwrap()["released"],
        true
    );
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, lease, 0, 1)),
        "unavailable",
    );
}

#[test]
fn zero_byte_artifact_has_empty_eof_read() {
    let root = TestRoot::new("zero");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let artifact = commit(&store, b"");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let opened = store.open_artifact(SESSION, artifact_id).unwrap();
    let lease = opened["lease_id"].as_str().unwrap();
    let empty = read_hex(&store, artifact_id, lease, 0, 65_536);
    assert_eq!(empty["data_hex"], "");
    assert_eq!(empty["eof"], true);
    assert_eq!(empty["total_bytes"], 0);
    expect_code(
        store.read_artifact(SESSION, artifact_id, lease, 1, 1),
        "range",
    );
}

#[test]
fn publication_is_immutable_and_content_is_verified() {
    let root = TestRoot::new("immutable");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let artifact = commit(&store, b"immutable payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let payload = root.artifact_dir(artifact_id).join("payload");

    let opened = store.open_artifact(SESSION, artifact_id).unwrap();
    let lease = opened["lease_id"].as_str().unwrap();
    assert_eq!(read_hex(&store, artifact_id, lease, 0, 1)["data_hex"], "69");
    let before = fs::metadata(&payload).unwrap();
    let mut writer = fs::OpenOptions::new().write(true).open(&payload).unwrap();
    use std::io::Write;
    let changed = b"modified! payload";
    assert_eq!(changed.len() as u64, before.file_size());
    writer.write_all(changed).unwrap();
    writer.set_modified(before.modified().unwrap()).unwrap();

    // An open writer prevents a stable view even before the final flush.
    expect_code(
        store.read_artifact(SESSION, artifact_id, lease, 0, 1),
        "unavailable",
    );
    drop(writer);
    let after = fs::metadata(&payload).unwrap();
    assert_eq!(after.file_size(), before.file_size());
    assert_eq!(after.last_write_time(), before.last_write_time());
    assert_eq!(after.creation_time(), before.creation_time());
    assert_eq!(after.file_attributes(), before.file_attributes());
    expect_code(
        store.read_artifact(SESSION, artifact_id, lease, 0, 1),
        "corrupt",
    );
}

#[test]
fn committed_artifact_rechecks_the_expected_record_digest() {
    let root = TestRoot::new("forged-digest");
    let store = store(&root, Arc::new(ManualClock::new(T0)));
    let artifact = commit(&store, b"untouched payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    assert_eq!(
        store.committed_artifact(&owner(), artifact_id).unwrap(),
        artifact
    );
    let path = root.artifact_dir(artifact_id).join("record.json");
    let mut record: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    record["artifact"]["sha256"] = json!("0".repeat(64));
    fs::write(&path, serde_json::to_vec(&record).unwrap()).unwrap();
    expect_code(store.committed_artifact(&owner(), artifact_id), "corrupt");
}

#[test]
fn alternate_data_streams_are_rejected() {
    let root = TestRoot::new("ads");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let artifact = commit(&store, b"stream payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let payload = root.artifact_dir(artifact_id).join("payload");
    let mut permissions = fs::metadata(&payload).unwrap().permissions();
    permissions.set_readonly(false);
    fs::set_permissions(&payload, permissions).unwrap();

    let stream = PathBuf::from(format!("{}:hidden", payload.display()));
    fs::write(&stream, b"hidden").unwrap();
    expect_code(store.open_artifact(SESSION, artifact_id), "path_denied");
}

#[test]
fn reparse_payload_is_rejected_and_external_sentinel_is_untouched() {
    let root = TestRoot::new("reparse");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let artifact = commit(&store, b"linked payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let payload = root.artifact_dir(artifact_id).join("payload");
    let sentinel = root.path().join("external-sentinel");
    fs::write(&sentinel, b"outside bytes").unwrap();

    let mut permissions = fs::metadata(&payload).unwrap().permissions();
    permissions.set_readonly(false);
    fs::set_permissions(&payload, permissions).unwrap();
    fs::remove_file(&payload).unwrap();

    #[cfg(windows)]
    {
        if std::os::windows::fs::symlink_file(&sentinel, &payload).is_err() {
            eprintln!("skipping reparse probe: symlink privilege is not available");
            return;
        }
    }

    expect_code(store.open_artifact(SESSION, artifact_id), "path_denied");
    assert_eq!(fs::read(&sentinel).unwrap(), b"outside bytes");

    // A null lease must not leak the payload either.
    let opened = store.dispatch("open_artifact", &open_args(artifact_id));
    assert!(opened.is_err());
    assert_eq!(fs::read(&sentinel).unwrap(), b"outside bytes");
}

#[test]
fn directory_junction_is_rejected_and_never_followed() {
    let root = TestRoot::new("junction");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let external = root.path().join("external-directory");
    fs::create_dir(&external).unwrap();
    fs::write(external.join("payload"), b"forged").unwrap();
    fs::write(external.join("record.json"), b"{}").unwrap();

    let artifact_id = "art1_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    let link = root.store_path().join(artifact_id);
    let status = std::process::Command::new("cmd")
        .args([
            "/C",
            "mklink",
            "/J",
            link.to_str().unwrap(),
            external.to_str().unwrap(),
        ])
        .status()
        .unwrap();
    if !status.success() {
        eprintln!("skipping junction probe: mklink /J is unavailable");
        return;
    }

    let error = store.open_artifact(SESSION, artifact_id).unwrap_err();
    assert!(
        matches!(error.code(), "corrupt" | "path_denied"),
        "{error:?}"
    );
    let report = store.sweep().unwrap();
    assert!(
        report.quarantined.iter().any(|entry| entry == artifact_id),
        "{report:?}"
    );
    assert_eq!(fs::read(external.join("payload")).unwrap(), b"forged");
    assert_eq!(fs::read(external.join("record.json")).unwrap(), b"{}");
}

#[test]
fn bootstrap_never_opens_or_creates_beneath_an_intermediate_junction() {
    let root = TestRoot::new("bootstrap");
    let outside = root.path().join("outside");
    fs::create_dir(&outside).unwrap();
    fs::create_dir(outside.join("existing")).unwrap();
    fs::write(outside.join("existing").join("sentinel"), b"keep").unwrap();
    let junction = root.path().join("junction");
    let status = Command::new("cmd")
        .args(["/d", "/c", "mklink", "/J"])
        .arg(&junction)
        .arg(&outside)
        .status()
        .unwrap();
    assert!(status.success(), "native junction creation failed");

    let clock = Arc::new(ManualClock::new(T0));
    for path in [
        junction.join("existing"),
        junction.join("missing").join("bridge"),
    ] {
        expect_code(
            ArtifactStore::open_with_clock(&path, scope(), clock.clone()),
            "path_denied",
        );
    }
    assert!(!outside.join("missing").exists());
    assert!(!outside.join("existing").join("instances").exists());
    assert_eq!(
        fs::read(outside.join("existing").join("sentinel")).unwrap(),
        b"keep"
    );
    fs::remove_dir(&junction).unwrap();

    // Creation of actual missing components still works under the same API.
    ArtifactStore::open_with_clock(&root.path().join("new").join("bridge"), scope(), clock)
        .unwrap();
}

#[test]
fn unknown_artifact_entries_pin_cleanup_until_removed() {
    let root = TestRoot::new("unknown-pin");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"pinned bytes");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let directory = root.artifact_dir(artifact_id);
    fs::write(directory.join("unexpected"), b"not part of the contract").unwrap();
    clock.advance(3_600_001);
    let report = store.sweep().unwrap();
    assert!(report.deferred >= 1, "{report:?}");
    assert!(directory.exists());
    fs::remove_file(directory.join("unexpected")).unwrap();
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 1, "{report:?}");
}

#[test]
fn parent_directory_swap_and_junction_cannot_redirect_artifact_operations() {
    let root = TestRoot::new("parent-race");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let external = root.path().join("outside-target");
    fs::create_dir(&external).unwrap();
    fs::write(external.join("sentinel"), b"outside sentinel").unwrap();

    let artifact = commit(&store, b"race payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let artifact_dir = root.artifact_dir(artifact_id);
    let displaced = root.path().join("displaced-artifact");
    fs::rename(&artifact_dir, &displaced).unwrap();
    let junction = std::process::Command::new("cmd")
        .args([
            "/C",
            "mklink",
            "/J",
            artifact_dir.to_str().unwrap(),
            external.to_str().unwrap(),
        ])
        .status()
        .unwrap();
    if !junction.success() {
        eprintln!("skipping parent swap probe: mklink /J is unavailable");
        return;
    }

    // Every operation resolves the artifact directory relative to the held
    // store-root handle and must reject the junction before reading or
    // creating anything beneath it.
    expect_code(store.open_artifact(SESSION, artifact_id), "path_denied");
    assert!(
        store
            .retire_artifact(artifact_id, RetireReason::Lost)
            .is_ok()
    );
    let _ = store.commit_staged(&owner(), artifact_id);
    let report = store.sweep().unwrap();
    assert!(
        report.quarantined.iter().any(|entry| entry == artifact_id),
        "{report:?}"
    );

    assert_eq!(
        fs::read(external.join("sentinel")).unwrap(),
        b"outside sentinel"
    );
    let mut outside_entries: Vec<_> = fs::read_dir(&external)
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    outside_entries.sort();
    assert_eq!(outside_entries, vec![std::ffi::OsString::from("sentinel")]);

    fs::remove_dir(&artifact_dir).unwrap();
    fs::rename(&displaced, &artifact_dir).unwrap();
}

#[test]
fn private_acl_is_protected_and_restricted_to_the_user_and_system() {
    let root = TestRoot::new("acl");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let artifact = commit(&store, b"acl payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let store_root = root.store_path();
    let artifact_dir = root.artifact_dir(artifact_id);

    for path in [
        store_root.clone(),
        artifact_dir.clone(),
        artifact_dir.join("record.json"),
        artifact_dir.join("payload"),
        store_root.join("instance.lock"),
    ] {
        assert_private_acl(&path);
    }
}

#[test]
fn a_broad_existing_store_directory_is_rejected_without_rewriting_acl_or_payload() {
    let root = TestRoot::new("broad-acl");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"preserve bytes");
    let id = artifact["artifact_id"].as_str().unwrap();
    let directory = root.store_path();
    set_dacl(
        &directory,
        &format!(
            "D:P(A;OICI;FA;;;{})(A;OICI;FA;;;SY)(A;OICI;FA;;;WD)",
            user_sid_string()
        ),
    );
    let dacl = dacl_bytes(&directory);
    let payload = root.artifact_dir(id).join("payload");
    let payload_dacl = dacl_bytes(&payload);
    expect_code(
        ArtifactStore::open_with_clock(root.path(), scope(), clock),
        "path_denied",
    );
    expect_code(store.sweep_metadata(), "path_denied");
    assert_eq!(dacl_bytes(&directory), dacl);
    assert_eq!(dacl_bytes(&payload), payload_dacl);
    assert_eq!(fs::read(payload).unwrap(), b"preserve bytes");
}

#[test]
fn foreign_callback_grant_is_rejected_without_mutating_the_acl_or_payload() {
    let root = TestRoot::new("callback-ace");
    let store = store(&root, Arc::new(ManualClock::new(T0)));
    let artifact = commit(&store, b"preserve callback payload");
    let id = artifact["artifact_id"].as_str().unwrap();
    let payload = root.artifact_dir(id).join("payload");
    set_dacl(
        &payload,
        &format!(
            "D:P(A;;FA;;;{})(A;;FA;;;SY)(XA;;FW;;;WD;(@User.Department == \"Test\"))",
            user_sid_string()
        ),
    );
    let dacl = dacl_bytes(&payload);
    expect_code(store.committed_artifact(&owner(), id), "path_denied");
    assert_eq!(dacl_bytes(&payload), dacl);
    assert_eq!(fs::read(&payload).unwrap(), b"preserve callback payload");
}

#[test]
fn unsafe_existing_instance_is_pinned_before_creating_store_or_maintenance_controls() {
    let root = TestRoot::new("instance-acl");
    let instances = root.path().join("instances");
    artifacts::windows_metadata::prepare_bridge_directory(&instances).unwrap();
    assert_private_acl(&instances);
    let instance = instances.join(INSTANCE);
    fs::create_dir(&instance).unwrap();
    fs::write(instance.join("sentinel"), b"keep original bytes").unwrap();
    let registry = instances.join(format!("{INSTANCE}.json"));
    let manifest = serde_json::to_vec(&json!({"instance_id": INSTANCE})).unwrap();
    fs::write(&registry, &manifest).unwrap();
    set_dacl(
        &instance,
        &format!(
            "D:P(A;OICI;FA;;;{})(A;OICI;FA;;;SY)(A;OICI;FA;;;WD)",
            user_sid_string()
        ),
    );
    let acl = dacl_bytes(&instance);
    let clock = Arc::new(ManualClock::new(T0 + TOMBSTONE_MS + 1));
    expect_code(
        ArtifactStore::open_with_clock(root.path(), scope(), clock.clone()),
        "path_denied",
    );

    let report = artifacts::maintain_with_clock(root.path(), &dead_evidence(), clock).unwrap();
    assert!(report.pending_reasons.contains_key(INSTANCE), "{report:?}");
    assert_eq!(report.metadata_removed, 0);
    assert_eq!(dacl_bytes(&instance), acl);
    assert_eq!(
        fs::read(instance.join("sentinel")).unwrap(),
        b"keep original bytes"
    );
    assert_eq!(fs::read_dir(&instance).unwrap().count(), 1);
    assert_eq!(fs::read(&registry).unwrap(), manifest);
    assert_eq!(fs::read_dir(&instances).unwrap().count(), 2);
}

#[test]
fn quotas_producers_and_leases_are_enforced() {
    let root = TestRoot::new("quota");
    let clock = Arc::new(ManualClock::new(T0));
    let mut config = StoreConfig::default();
    config.max_artifacts = 1;
    config.instance_capacity_bytes = 16;
    config.max_payload_bytes = 16;
    let store = ArtifactStore::open_with(root.path(), scope(), config, clock.clone()).unwrap();
    let _ = commit(&store, b"12345678");
    expect_code(store.commit(&owner(), binary_format(), b"x"), "quota");

    // A second reservation is rejected while the first staging slot is open.
    let producer_root = TestRoot::new("producer-quota");
    let mut producer_config = StoreConfig::default();
    producer_config.max_active_producers = 1;
    producer_config.max_artifacts = 2;
    let producer_store = ArtifactStore::open_with(
        producer_root.path(),
        scope(),
        producer_config,
        clock.clone(),
    )
    .unwrap();
    let mut staging = producer_store.begin_staging(&owner(), 4).unwrap();
    staging.append(b"abcd").unwrap();
    expect_code(producer_store.begin_staging(&owner(), 1), "quota");
    staging.abort().unwrap();

    let root2 = TestRoot::new("lease-quota");
    let mut config = StoreConfig::default();
    config.max_leases_per_artifact = 1;
    let store2 = ArtifactStore::open_with(root2.path(), scope(), config, clock).unwrap();
    let artifact = commit(&store2, b"lease");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    store2.open_artifact(SESSION, artifact_id).unwrap();
    expect_code(store2.open_artifact(SESSION, artifact_id), "quota");
}

#[test]
fn staging_commit_abort_and_commit_staged() {
    let root = TestRoot::new("staging");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock);
    let mut staging = store.begin_staging(&owner(), 5).unwrap();
    let staged_id = staging.artifact_id().to_owned();
    staging.append(b"hello").unwrap();
    let artifact = staging.finish(binary_format()).unwrap();
    assert_eq!(artifact["artifact_id"], staged_id);
    let opened = store.open_artifact(SESSION, &staged_id).unwrap();
    assert_eq!(opened["artifact"]["byte_count"], 5);

    let mut aborted = store.begin_staging(&owner(), 3).unwrap();
    let aborted_id = aborted.artifact_id().to_owned();
    aborted.append(b"abc").unwrap();
    aborted.abort().unwrap();
    assert!(!root.artifact_dir(&aborted_id).exists());

    // A Lua-style staging directory (no record.json) is committed by
    // commit_staged and becomes readable through the normal API.
    let staged_id = "art1_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let directory = root.artifact_dir(staged_id);
    fs::create_dir(&directory).unwrap();
    let payload = b"lua staged payload";
    fs::write(directory.join("payload"), payload).unwrap();
    fs::write(
        directory.join("staged.json"),
        serde_json::to_vec(&json!({
            "version": 1,
            "state": "staging",
            "artifact_id": staged_id,
            "owner": owner().to_value(),
            "created_unix_ms": T0,
            "reserved_bytes": payload.len(),
            "byte_count": payload.len(),
            "format": binary_format(),
            "expected_sha256": sha_hex(payload),
            "durability": "file_synced",
        }))
        .unwrap(),
    )
    .unwrap();
    let committed = store.commit_staged(&owner(), staged_id).unwrap();
    assert_eq!(committed["sha256"], sha_hex(payload));
    let opened = store.open_artifact(SESSION, staged_id).unwrap();
    assert_eq!(opened["artifact"]["byte_count"], payload.len());
}

#[test]
fn staged_and_reserved_manifests_are_each_validated_before_commit() {
    let root = TestRoot::new("producer-manifests");
    let store = store(&root, Arc::new(ManualClock::new(T0)));
    let payload = b"producer payload";
    for (index, case) in [
        "conflicting-digests",
        "non-string-stage",
        "non-string-reservation",
        "wrong-reservation-id",
        "bad-reservation-owner",
        "bad-reservation-format",
        "optional-null-and-omitted",
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("art1_{index:032x}");
        let directory = root.artifact_dir(&id);
        fs::create_dir(&directory).unwrap();
        fs::write(directory.join("payload"), payload).unwrap();
        let mut staged = json!({
            "version": 1, "state": "staging", "artifact_id": id, "owner": owner().to_value(),
            "created_unix_ms": T0, "reserved_bytes": payload.len(), "byte_count": payload.len(),
            "format": binary_format(), "expected_sha256": sha_hex(payload),
        });
        let mut reservation = staged.clone();
        reservation.as_object_mut().unwrap().remove("byte_count");
        reservation["expected_bytes"] = json!(payload.len());
        match case {
            "conflicting-digests" => reservation["expected_sha256"] = json!("0".repeat(64)),
            "non-string-stage" => staged["expected_sha256"] = json!(7),
            "non-string-reservation" => reservation["expected_sha256"] = json!({}),
            "wrong-reservation-id" => {
                reservation["artifact_id"] = json!(format!("art1_{}", "a".repeat(32)))
            }
            "bad-reservation-owner" => reservation["owner"] = json!({"instance_id": INSTANCE}),
            "bad-reservation-format" => reservation["format"] = json!("binary"),
            "optional-null-and-omitted" => {
                staged["expected_sha256"] = Value::Null;
                reservation
                    .as_object_mut()
                    .unwrap()
                    .remove("expected_sha256");
            }
            _ => unreachable!(),
        }
        let staged_bytes = serde_json::to_vec(&staged).unwrap();
        let reserved_bytes = serde_json::to_vec(&reservation).unwrap();
        fs::write(directory.join("staged.json"), &staged_bytes).unwrap();
        fs::write(directory.join("reservation.json"), &reserved_bytes).unwrap();
        let result = store.commit_staged(&owner(), &id);
        if case == "optional-null-and-omitted" {
            assert_eq!(result.unwrap()["sha256"], sha_hex(payload));
        } else {
            let error = result.unwrap_err();
            assert_eq!(error.code(), "corrupt", "{case}: {error}");
            assert!(error.keeps_staging(), "{case}: {error}");
            assert!(!directory.join("record.json").exists(), "{case}");
            assert_eq!(
                fs::read(directory.join("payload")).unwrap(),
                payload,
                "{case}"
            );
            assert_eq!(
                fs::read(directory.join("staged.json")).unwrap(),
                staged_bytes,
                "{case}"
            );
            assert_eq!(
                fs::read(directory.join("reservation.json")).unwrap(),
                reserved_bytes,
                "{case}"
            );
        }
    }
}

#[test]
fn sweep_retires_after_retention_and_removes_tombstone() {
    let root = TestRoot::new("retention");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"retention payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    clock.advance(3_600_001);
    let sweep = store.sweep_metadata().unwrap();
    assert_eq!(sweep.retired, 1);
    let record: Value = serde_json::from_slice(
        &fs::read(root.artifact_dir(artifact_id).join("record.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(record["state"], "retired");
    clock.advance(TOMBSTONE_MS + 1);
    let sweep = store.sweep_metadata().unwrap();
    assert_eq!(sweep.removed, 1);
    assert!(!root.artifact_dir(artifact_id).exists());
}

#[test]
fn maintain_uses_terminal_evidence_and_never_age_alone() {
    let root = TestRoot::new("maintenance");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"maintenance payload");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();

    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock.clone(),
    )
    .unwrap();
    assert_eq!(report.artifacts_retired, 0);
    assert!(root.artifact_dir(artifact_id).exists());

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_artifacts.insert(
        (INSTANCE.to_owned(), artifact_id.to_owned()),
        artifacts::MaintenanceOwnerEvidence {
            owner: owner(),
            reason: RetireReason::Cancelled,
        },
    );
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert_eq!(report.artifacts_retired, 1);
    let record: Value = serde_json::from_slice(
        &fs::read(root.artifact_dir(artifact_id).join("record.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(record["state"], "retired");
    assert_eq!(record["reason"], "cancelled");

    // A retired artifact keeps its tombstone and is not removed by age alone.
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        Arc::new(ManualClock::new(T0 + 60_000)),
    )
    .unwrap();
    assert_eq!(report.tombstones_removed, 0);
}

#[test]
fn confirmed_dead_instance_is_removed_only_after_the_tombstone_window() {
    let root = TestRoot::new("dead-instance");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    drop(store);

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(INSTANCE.to_owned());
    evidence
        .dead_instance_unix_ms
        .insert(INSTANCE.to_owned(), T0);
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(first.instances >= 1);
    let instances = root.path().join("instances");
    assert!(instances.join(INSTANCE).is_dir());
    assert!(
        instances
            .join(format!("{INSTANCE}.maintenance-dead.json"))
            .is_file()
    );

    clock.advance(TOMBSTONE_MS + 1);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!instances.join(INSTANCE).exists());
    assert!(
        !instances
            .join(format!("{INSTANCE}.maintenance-dead.json"))
            .exists()
    );
}

#[test]
fn instance_lock_is_exclusive_across_processes() {
    let root = TestRoot::new("lock");
    let clock = Arc::new(ManualClock::new(T0));
    let _store = store(&root, clock);
    let lock_path = root.store_path().join("instance.lock");
    let first = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .share_mode(0x1 | 0x2 | 0x4)
        .open(&lock_path)
        .unwrap();
    assert!(lock_file_hold(&first));

    let output = std::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "lock_holder_child", "--nocapture"])
        .env("MCP_REAPER_LOCK_CHILD", "1")
        .env("MCP_REAPER_LOCK_CHILD_PATH", &lock_path)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "lock child unexpectedly acquired the held range: {}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    unlock_file(&first);
    let second = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .share_mode(0x1 | 0x2 | 0x4)
        .open(&lock_path)
        .unwrap();
    assert!(lock_file_hold(&second));
    unlock_file(&second);
}

#[test]
fn lock_holder_child() {
    let Some(path) = std::env::var_os("MCP_REAPER_LOCK_CHILD_PATH") else {
        return;
    };
    let file = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .share_mode(0x1 | 0x2 | 0x4)
        .open(PathBuf::from(path))
        .unwrap();
    assert!(
        !lock_file_try(&file),
        "child acquired a range already locked by the parent"
    );
}

fn run_store_child(root: &TestRoot, operation: &str, values: &[(&str, &str)]) {
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "store_operation_child", "--nocapture"])
        .env("MCP_REAPER_ARTIFACT_CHILD_ROOT", root.path())
        .env("MCP_REAPER_ARTIFACT_CHILD_OPERATION", operation)
        .envs(values.iter().copied())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            assert!(
                status.success(),
                "child operation {operation} failed: {status}"
            );
            return;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!("child operation {operation} blocked");
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn dead_evidence() -> artifacts::MaintenanceEvidence {
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(INSTANCE.to_owned());
    evidence
        .dead_instance_unix_ms
        .insert(INSTANCE.to_owned(), T0);
    evidence
}

#[test]
fn store_operation_child() {
    let Some(path) = std::env::var_os("MCP_REAPER_ARTIFACT_CHILD_ROOT") else {
        return;
    };
    let root = PathBuf::from(path);
    let operation = std::env::var("MCP_REAPER_ARTIFACT_CHILD_OPERATION").unwrap();
    match operation.as_str() {
        "renew" => {
            let clock = Arc::new(ManualClock::new(T0 + 250_000));
            let store = ArtifactStore::open_with_clock(&root, scope(), clock).unwrap();
            let id = std::env::var("MCP_REAPER_ARTIFACT_CHILD_ID").unwrap();
            let lease = std::env::var("MCP_REAPER_ARTIFACT_CHILD_LEASE").unwrap();
            let renewed = store.renew_artifact(SESSION, &id, &lease).unwrap();
            assert_eq!(renewed["lease_expires_unix_ms"], T0 + 550_000);
        }
        "advance-watermark" => {
            let clock = Arc::new(ManualClock::new(T0 + 100_000));
            let store = ArtifactStore::open_with_clock(&root, scope(), clock).unwrap();
            store.sweep_metadata().unwrap();
        }
        "maintain-contended" => {
            let clock = Arc::new(ManualClock::new(T0 + TOMBSTONE_MS + 1));
            let report = artifacts::maintain_with_clock(&root, &dead_evidence(), clock).unwrap();
            let reason = &report.pending_reasons[INSTANCE];
            assert!(reason.contains("lock is busy"), "{reason}");
            assert_eq!(report.metadata_removed, 0);
        }
        _ => panic!("unknown child operation {operation}"),
    }
}

#[test]
fn one_process_cannot_prune_another_processes_renewed_lease() {
    let root = TestRoot::new("renew-cross-process");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"still leased");
    let id = artifact["artifact_id"].as_str().unwrap();
    let opened = store.open_artifact(SESSION, id).unwrap();
    let lease = opened["lease_id"].as_str().unwrap();
    assert_eq!(opened["lease_expires_unix_ms"], T0 + 300_000);
    run_store_child(
        &root,
        "renew",
        &[
            ("MCP_REAPER_ARTIFACT_CHILD_ID", id),
            ("MCP_REAPER_ARTIFACT_CHILD_LEASE", lease),
        ],
    );

    clock.advance(310_000);
    store.open_artifact(SESSION, id).unwrap(); // Opening prunes expired leases.
    let result = read_hex(&store, id, lease, 0, 100);
    assert_eq!(
        decode(result["data_hex"].as_str().unwrap()),
        b"still leased"
    );
}

#[test]
fn rolled_back_process_uses_the_newer_shared_watermark() {
    let root = TestRoot::new("clock-cross-process");
    let clock = Arc::new(ManualClock::new(T0));
    let store = store(&root, clock.clone());
    let artifact = commit(&store, b"shared watermark");
    let id = artifact["artifact_id"].as_str().unwrap();
    run_store_child(&root, "advance-watermark", &[]);

    clock.set_unix(T0 - 5_000);
    clock.advance_monotonic(10);
    let opened = store.open_artifact(SESSION, id).unwrap();
    assert_eq!(opened["lease_expires_unix_ms"], T0 + 400_000);
    let watermark: Value =
        serde_json::from_slice(&fs::read(root.store_path().join("clock.json")).unwrap()).unwrap();
    assert_eq!(watermark["watermark_unix_ms"], T0 + 100_000);
}

struct BlockingClock {
    entered: std::sync::mpsc::Sender<()>,
    resume: std::sync::Mutex<std::sync::mpsc::Receiver<()>>,
}

impl Clock for BlockingClock {
    fn now_unix_ms(&self) -> u64 {
        self.entered.send(()).unwrap();
        let _ = self
            .resume
            .lock()
            .unwrap()
            .recv_timeout(Duration::from_secs(15));
        T0 + TOMBSTONE_MS + 1
    }

    fn now_monotonic_ms(&self) -> u64 {
        TOMBSTONE_MS + 1
    }
}

#[test]
fn production_maintenance_defers_dead_cleanup_while_a_store_operation_holds_the_lock() {
    let root = TestRoot::new("maintain-contention");
    let clock = Arc::new(ManualClock::new(T0));
    drop(store(&root, clock.clone()));
    let evidence = dead_evidence();
    artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();

    let (entered_tx, entered_rx) = std::sync::mpsc::channel();
    let (resume_tx, resume_rx) = std::sync::mpsc::channel();
    let blocking = Arc::new(BlockingClock {
        entered: entered_tx,
        resume: std::sync::Mutex::new(resume_rx),
    });
    let producer = ArtifactStore::open_with_clock(root.path(), self::scope(), blocking).unwrap();
    std::thread::scope(|scope| {
        let operation = scope.spawn(|| producer.sweep_metadata().unwrap());
        entered_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        run_store_child(&root, "maintain-contended", &[]);
        assert!(root.store_path().join("instance.lock").exists());
        resume_tx.send(()).unwrap();
        operation.join().unwrap();
    });
    drop(producer);

    clock.advance(TOMBSTONE_MS + 1);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!root.store_path().exists());
}

// ---------------------------------------------------------------------------
// Minimal Win32 helpers for the security assertions above.
// ---------------------------------------------------------------------------

type Handle = RawHandle;
type Dword = u32;
type Bool = i32;
const TOKEN_QUERY: Dword = 0x0008;
const TOKEN_USER_INFORMATION_CLASS: Dword = 1;
const SE_FILE_OBJECT: Dword = 1;
const OWNER_SECURITY_INFORMATION: Dword = 0x0001;
const DACL_SECURITY_INFORMATION: Dword = 0x0004;
const SE_DACL_PROTECTED: u16 = 0x1000;
const ACL_SIZE_INFORMATION_CLASS: Dword = 2;
const ACCESS_ALLOWED_ACE_TYPE: u8 = 0;
const INHERITED_ACE: u8 = 0x10;
const WIN_LOCAL_SYSTEM_SID: Dword = 22;
const LOCKFILE_FAIL_IMMEDIATELY: Dword = 0x1;
const LOCKFILE_EXCLUSIVE_LOCK: Dword = 0x2;

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: Dword,
    offset_high: Dword,
    event: Handle,
}

#[repr(C)]
struct SidAndAttributes {
    sid: *mut c_void,
    attributes: Dword,
}

#[repr(C)]
struct TokenUser {
    user: SidAndAttributes,
}

#[repr(C)]
struct AclSizeInformation {
    ace_count: Dword,
    acl_bytes_in_use: Dword,
    acl_bytes_free: Dword,
}

#[repr(C)]
struct AccessAllowedAce {
    ace_type: u8,
    ace_flags: u8,
    ace_size: u16,
    mask: Dword,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetCurrentProcess() -> Handle;
    fn CloseHandle(handle: Handle) -> Bool;
    fn GetNamedSecurityInfoW(
        name: *const u16,
        object_type: Dword,
        info: Dword,
        owner: *mut *mut c_void,
        group: *mut *mut c_void,
        dacl: *mut *mut c_void,
        sacl: *mut *mut c_void,
        descriptor: *mut *mut c_void,
    ) -> Dword;
    fn GetSecurityDescriptorControl(
        descriptor: *mut c_void,
        control: *mut u16,
        revision: *mut Dword,
    ) -> Bool;
    fn LocalFree(memory: *mut c_void) -> *mut c_void;
    fn LockFileEx(
        file: Handle,
        flags: Dword,
        reserved: Dword,
        low: Dword,
        high: Dword,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn UnlockFileEx(
        file: Handle,
        reserved: Dword,
        low: Dword,
        high: Dword,
        overlapped: *mut Overlapped,
    ) -> Bool;
}

#[link(name = "advapi32")]
unsafe extern "system" {
    fn OpenProcessToken(process: Handle, access: Dword, token: *mut Handle) -> Bool;
    fn GetTokenInformation(
        token: Handle,
        class: Dword,
        info: *mut c_void,
        length: Dword,
        returned: *mut Dword,
    ) -> Bool;
    fn GetAclInformation(acl: *mut c_void, info: *mut c_void, size: Dword, class: Dword) -> Bool;
    fn GetAce(acl: *mut c_void, index: Dword, ace: *mut *mut c_void) -> Bool;
    fn GetLengthSid(sid: *mut c_void) -> Dword;
    fn EqualSid(left: *mut c_void, right: *mut c_void) -> Bool;
    fn CreateWellKnownSid(
        kind: Dword,
        domain: *mut c_void,
        sid: *mut c_void,
        size: *mut Dword,
    ) -> Bool;
    fn ConvertSidToStringSidW(sid: *const c_void, text: *mut *mut u16) -> Bool;
    fn ConvertStringSecurityDescriptorToSecurityDescriptorW(
        text: *const u16,
        revision: Dword,
        descriptor: *mut *mut c_void,
        size: *mut Dword,
    ) -> Bool;
    fn GetSecurityDescriptorDacl(
        descriptor: *mut c_void,
        present: *mut Bool,
        dacl: *mut *mut c_void,
        defaulted: *mut Bool,
    ) -> Bool;
    fn SetNamedSecurityInfoW(
        name: *const u16,
        object_type: Dword,
        info: Dword,
        owner: *mut c_void,
        group: *mut c_void,
        dacl: *mut c_void,
        sacl: *mut c_void,
    ) -> Dword;
}

fn wide(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain(Some(0)).collect()
}

fn current_user_sid() -> Vec<u8> {
    unsafe {
        let mut token: Handle = std::ptr::null_mut();
        assert_ne!(
            OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token),
            0
        );
        let mut length = 0;
        GetTokenInformation(
            token,
            TOKEN_USER_INFORMATION_CLASS,
            std::ptr::null_mut(),
            0,
            &mut length,
        );
        let mut storage = vec![0u64; (length as usize).div_ceil(8)];
        let buffer = storage.as_mut_ptr().cast::<u8>();
        assert_ne!(
            GetTokenInformation(
                token,
                TOKEN_USER_INFORMATION_CLASS,
                buffer.cast(),
                length,
                &mut length,
            ),
            0
        );
        let user = &*buffer.cast::<TokenUser>();
        let sid_length = GetLengthSid(user.user.sid) as usize;
        let sid = std::slice::from_raw_parts(user.user.sid.cast::<u8>(), sid_length).to_vec();
        CloseHandle(token);
        sid
    }
}

fn system_sid() -> Vec<u8> {
    let mut storage = [0u64; 9];
    let buffer = storage.as_mut_ptr().cast::<u8>();
    let mut length = (storage.len() * 8) as Dword;
    let ok = unsafe {
        CreateWellKnownSid(
            WIN_LOCAL_SYSTEM_SID,
            std::ptr::null_mut(),
            buffer.cast(),
            &mut length,
        )
    };
    assert_ne!(ok, 0);
    unsafe { std::slice::from_raw_parts(buffer, length as usize) }.to_vec()
}

fn user_sid_string() -> String {
    let user = current_user_sid();
    unsafe {
        let mut text = std::ptr::null_mut();
        assert_ne!(ConvertSidToStringSidW(user.as_ptr().cast(), &mut text), 0);
        let length = (0..).find(|index| *text.add(*index) == 0).unwrap();
        let value = String::from_utf16(std::slice::from_raw_parts(text, length)).unwrap();
        LocalFree(text.cast());
        value
    }
}

fn set_dacl(path: &Path, sddl: &str) {
    let sddl: Vec<u16> = sddl.encode_utf16().chain(Some(0)).collect();
    unsafe {
        let mut descriptor = std::ptr::null_mut();
        assert_ne!(
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl.as_ptr(),
                1,
                &mut descriptor,
                std::ptr::null_mut(),
            ),
            0,
            "{}",
            std::io::Error::last_os_error(),
        );
        let mut present = 0;
        let mut defaulted = 0;
        let mut dacl = std::ptr::null_mut();
        assert_ne!(
            GetSecurityDescriptorDacl(descriptor, &mut present, &mut dacl, &mut defaulted),
            0
        );
        assert_ne!(present, 0);
        let status = SetNamedSecurityInfoW(
            wide(path).as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | 0x8000_0000,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            dacl,
            std::ptr::null_mut(),
        );
        LocalFree(descriptor);
        assert_eq!(status, 0);
    }
}

fn dacl_bytes(path: &Path) -> Vec<u8> {
    unsafe {
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut descriptor = std::ptr::null_mut();
        assert_eq!(
            GetNamedSecurityInfoW(
                wide(path).as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut dacl,
                std::ptr::null_mut(),
                &mut descriptor,
            ),
            0,
        );
        assert!(!dacl.is_null());
        let length = *dacl.cast::<u16>().add(1) as usize;
        let bytes = std::slice::from_raw_parts(dacl.cast::<u8>(), length).to_vec();
        LocalFree(descriptor);
        bytes
    }
}

fn assert_private_acl(path: &Path) {
    let user = current_user_sid();
    let system = system_sid();
    let name = wide(path);
    unsafe {
        let mut owner: *mut c_void = std::ptr::null_mut();
        let mut group: *mut c_void = std::ptr::null_mut();
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut sacl: *mut c_void = std::ptr::null_mut();
        let mut descriptor: *mut c_void = std::ptr::null_mut();
        let status = GetNamedSecurityInfoW(
            name.as_ptr(),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            &mut owner,
            &mut group,
            &mut dacl,
            &mut sacl,
            &mut descriptor,
        );
        assert_eq!(status, 0, "GetNamedSecurityInfoW failed for {path:?}");
        let mut control = 0u16;
        let mut revision = 0u32;
        assert_ne!(
            GetSecurityDescriptorControl(descriptor, &mut control, &mut revision),
            0
        );
        assert_ne!(
            control & SE_DACL_PROTECTED,
            0,
            "ACL is not protected for {path:?}"
        );
        assert!(
            !owner.is_null() && EqualSid(owner, user.as_ptr().cast_mut().cast()) != 0,
            "owner is not the current user for {path:?}"
        );
        assert!(!dacl.is_null(), "missing DACL for {path:?}");
        let mut info = AclSizeInformation {
            ace_count: 0,
            acl_bytes_in_use: 0,
            acl_bytes_free: 0,
        };
        assert_ne!(
            GetAclInformation(
                dacl,
                (&mut info as *mut AclSizeInformation).cast(),
                std::mem::size_of::<AclSizeInformation>() as Dword,
                ACL_SIZE_INFORMATION_CLASS,
            ),
            0
        );
        for index in 0..info.ace_count {
            let mut ace: *mut c_void = std::ptr::null_mut();
            assert_ne!(GetAce(dacl, index, &mut ace), 0);
            let header = &*(ace.cast::<AccessAllowedAce>());
            if header.ace_type == ACCESS_ALLOWED_ACE_TYPE {
                assert_eq!(
                    header.ace_flags & INHERITED_ACE,
                    0,
                    "inherited allow ACE for {path:?}"
                );
                let sid = ace.cast::<u8>().add(8).cast::<c_void>();
                let is_user = EqualSid(sid, user.as_ptr().cast_mut().cast()) != 0;
                let is_system = EqualSid(sid, system.as_ptr().cast_mut().cast()) != 0;
                assert!(
                    is_user || is_system,
                    "private ACL grants an unexpected principal for {path:?}"
                );
            }
        }
        LocalFree(descriptor);
    }
}

fn lock_file_try(file: &std::fs::File) -> bool {
    let mut overlapped = Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: std::ptr::null_mut(),
    };
    (unsafe {
        LockFileEx(
            file.as_raw_handle(),
            LOCKFILE_FAIL_IMMEDIATELY | LOCKFILE_EXCLUSIVE_LOCK,
            0,
            u32::MAX,
            u32::MAX,
            &mut overlapped,
        )
    }) != 0
}

fn lock_file_hold(file: &std::fs::File) -> bool {
    let mut overlapped = Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: std::ptr::null_mut(),
    };
    (unsafe {
        LockFileEx(
            file.as_raw_handle(),
            LOCKFILE_EXCLUSIVE_LOCK,
            0,
            u32::MAX,
            u32::MAX,
            &mut overlapped,
        )
    }) != 0
}

fn unlock_file(file: &std::fs::File) {
    let mut overlapped = Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: std::ptr::null_mut(),
    };
    let _ = unsafe { UnlockFileEx(file.as_raw_handle(), 0, u32::MAX, u32::MAX, &mut overlapped) };
}
