#![cfg(unix)]

use std::collections::BTreeMap;
use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Barrier};
use std::time::Duration;

use artifacts::{
    ArtifactError, ArtifactStore, LOCAL_OPERATIONS, MAX_PAYLOAD_BYTES, ManualClock, Owner,
    RetireReason, StoreConfig, SweepReport, TOMBSTONE_MS, VerifiedScope,
};
use jsonschema::{Registry, Validator};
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
            "mcp-reaper-artifacts-{}-{}-{}-{}",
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
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn artifact_dir(&self, artifact_id: &str) -> PathBuf {
        self.path
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
            .join(artifact_id)
    }

    fn store_path(&self) -> PathBuf {
        self.path
            .join("instances")
            .join(INSTANCE)
            .join("artifacts-v1")
    }

    fn sentinel(&self, bytes: &[u8]) -> PathBuf {
        let path = self.path.join("external-sentinel");
        fs::write(&path, bytes).unwrap();
        path
    }
}

impl Drop for TestRoot {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

struct AdvancingClock {
    utc: AtomicU64,
    mono: AtomicU64,
    step: u64,
}

impl AdvancingClock {
    fn new(utc: u64) -> Self {
        Self {
            utc: AtomicU64::new(utc),
            mono: AtomicU64::new(0),
            step: 1,
        }
    }

    fn set_utc(&self, utc: u64) {
        self.utc.store(utc, Ordering::SeqCst);
    }
}

impl artifacts::Clock for AdvancingClock {
    fn now_unix_ms(&self) -> u64 {
        self.utc.load(Ordering::SeqCst)
    }

    fn now_monotonic_ms(&self) -> u64 {
        self.mono.fetch_add(self.step, Ordering::SeqCst) + self.step
    }
}

fn scope(session: &str, project: &str) -> VerifiedScope {
    VerifiedScope::new(INSTANCE, session, project).unwrap()
}

fn owner() -> Owner {
    Owner::new(INSTANCE, SESSION, PROJECT, JOB).unwrap()
}

fn owner_for(project: &str) -> Owner {
    Owner::new(
        INSTANCE,
        SESSION,
        project,
        &format!("{INSTANCE}-55555555555555555555555555555555"),
    )
    .unwrap()
}

fn binary_format() -> Value {
    json!({"kind": "binary", "media_type": "application/octet-stream"})
}

fn target(project: &str) -> Value {
    json!({"instance_id": INSTANCE, "project_id": project})
}

fn open_args(artifact_id: &str) -> Value {
    json!({
        "target": target(PROJECT),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
    })
}

fn renew_args(artifact_id: &str, lease_id: &str) -> Value {
    json!({
        "target": target(PROJECT),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
    })
}

fn read_args(artifact_id: &str, lease_id: &str, offset: u64, limit: u64) -> Value {
    json!({
        "target": target(PROJECT),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
        "offset_bytes": offset,
        "limit_bytes": limit,
    })
}

fn release_args(artifact_id: &str, lease_id: &str) -> Value {
    json!({
        "target": target(PROJECT),
        "expected_session_id": SESSION,
        "artifact_id": artifact_id,
        "lease_id": lease_id,
    })
}

fn pattern_bytes(length: usize) -> Vec<u8> {
    (0..length)
        .map(|index| {
            if index % 251 == 0 {
                0
            } else if index % 257 == 0 {
                255
            } else {
                (index.wrapping_mul(37) & 0xff) as u8
            }
        })
        .collect()
}

fn sha_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    format!("{:x}", hasher.finalize())
}

fn code(error: &ArtifactError) -> &str {
    error.code()
}

fn expect_code<T>(result: Result<T, ArtifactError>, expected: &str) {
    match result {
        Ok(_) => panic!("expected {expected}, got Ok"),
        Err(error) => assert_eq!(code(&error), expected, "{}", error.message()),
    }
}

fn default_store(root: &TestRoot, clock: Arc<ManualClock>) -> ArtifactStore {
    ArtifactStore::open_with_clock(root.path(), scope(SESSION, PROJECT), clock).unwrap()
}

fn commit(store: &ArtifactStore, bytes: &[u8]) -> Value {
    store.commit(&owner(), binary_format(), bytes).unwrap()
}

fn open_lease(store: &ArtifactStore, artifact_id: &str) -> (String, u64) {
    let opened = store
        .dispatch("open_artifact", &open_args(artifact_id))
        .unwrap();
    (
        opened["lease_id"].as_str().unwrap().to_owned(),
        opened["lease_expires_unix_ms"].as_u64().unwrap(),
    )
}

fn write_private_json(path: &Path, value: &Value) {
    fs::write(path, serde_json::to_vec(value).unwrap()).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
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
fn zero_nul_ff_odd_ranges_and_exact_eof() {
    let root = TestRoot::new("ranges");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);
    let bytes = pattern_bytes(10_003);
    let artifact = commit(&store, &bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    assert_eq!(artifact["byte_count"], 10_003);
    assert_eq!(artifact["sha256"], sha_hex(&bytes));
    let (lease, expires) = open_lease(&store, artifact_id);
    assert_eq!(expires, T0 + 300_000);

    assert_eq!(
        read_hex(&store, artifact_id, &lease, 0, 1)["data_hex"],
        "00"
    );
    assert_eq!(
        read_hex(&store, artifact_id, &lease, 1, 2)["data_hex"],
        format!("{:02x}{:02x}", bytes[1], bytes[2])
    );
    let odd = read_hex(&store, artifact_id, &lease, 1, 997);
    let odd_bytes = decode(odd["data_hex"].as_str().unwrap());
    assert_eq!(odd_bytes, bytes[1..998]);
    assert_eq!(odd["eof"], false);

    let tail_offset = 10_003 - 17;
    let tail = read_hex(&store, artifact_id, &lease, tail_offset as u64, 65_536);
    assert_eq!(
        decode(tail["data_hex"].as_str().unwrap()),
        bytes[tail_offset..]
    );
    assert_eq!(tail["eof"], true);
    assert_eq!(tail["total_bytes"], 10_003);

    let empty = read_hex(&store, artifact_id, &lease, 10_003, 1);
    assert_eq!(empty["data_hex"], "");
    assert_eq!(empty["eof"], true);
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 10_004, 1),
        "range",
    );
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, &lease, 10_004, 1)),
        "range",
    );
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, &lease, 0, 65_537)),
        "limit",
    );
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 0, 65_537),
        "limit",
    );
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 0, 0),
        "invalid_request",
    );

    let mut assembled = Vec::new();
    let mut offset = 0;
    while offset < bytes.len() {
        let chunk = read_hex(&store, artifact_id, &lease, offset as u64, 997);
        let part = decode(chunk["data_hex"].as_str().unwrap());
        assert!(!part.is_empty());
        assembled.extend_from_slice(&part);
        offset += part.len();
    }
    assert_eq!(assembled, bytes);
    assert_eq!(sha_hex(&assembled), artifact["sha256"].as_str().unwrap());
    assert_eq!(LOCAL_OPERATIONS.len(), 4);
}

#[test]
fn zero_byte_artifact_has_empty_eof_read() {
    let root = TestRoot::new("zero");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);
    let artifact = commit(&store, &[]);
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    assert_eq!(artifact["byte_count"], 0);
    assert_eq!(artifact["sha256"], sha_hex(&[]));
    let (lease, _) = open_lease(&store, artifact_id);
    let read = read_hex(&store, artifact_id, &lease, 0, 65_536);
    assert_eq!(read["data_hex"], "");
    assert_eq!(read["total_bytes"], 0);
    assert_eq!(read["eof"], true);
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 1, 1),
        "range",
    );
}

#[test]
fn scope_session_foreign_project_and_traversal_are_rejected_without_paths() {
    let root = TestRoot::new("scope");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"scope");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();

    let wrong_session = "99999999999999999999999999999999";
    expect_code(
        store.dispatch(
            "open_artifact",
            &json!({
                "target": target(PROJECT),
                "expected_session_id": wrong_session,
                "artifact_id": artifact_id,
            }),
        ),
        "unavailable",
    );
    expect_code(
        store.dispatch(
            "open_artifact",
            &json!({
                "target": target("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
                "expected_session_id": SESSION,
                "artifact_id": artifact_id,
            }),
        ),
        "unavailable",
    );
    expect_code(
        store.dispatch(
            "open_artifact",
            &json!({
                "target": target(PROJECT),
                "expected_session_id": SESSION,
                "artifact_id": "../payload",
            }),
        ),
        "invalid_request",
    );

    let foreign_project = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let foreign =
        ArtifactStore::open_with_clock(root.path(), scope(SESSION, foreign_project), clock.clone())
            .unwrap();
    expect_code(
        foreign.dispatch(
            "open_artifact",
            &json!({
                "target": target(foreign_project),
                "expected_session_id": SESSION,
                "artifact_id": artifact_id,
            }),
        ),
        "unavailable",
    );

    let other_instance = ArtifactStore::open_with_clock(
        &root.path().join("other-instance-root"),
        VerifiedScope::new("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", SESSION, PROJECT).unwrap(),
        clock,
    )
    .unwrap();
    expect_code(
        other_instance.dispatch(
            "open_artifact",
            &json!({
                "target": json!({"instance_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "project_id": PROJECT}),
                "expected_session_id": SESSION,
                "artifact_id": artifact_id,
            }),
        ),
        "unavailable",
    );

    // Neither denied reads nor cleanup may expose a private path or mutate the
    // sentinel outside the store.
    let sentinel_bytes = b"outside-store-sentinel-bytes";
    let sentinel = root.sentinel(sentinel_bytes);
    let error = store
        .dispatch("open_artifact", &open_args("../external-sentinel"))
        .unwrap_err();
    assert!(!error.message().contains(sentinel.to_str().unwrap()));
    assert!(!error.message().contains(root.path().to_str().unwrap()));
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);
    store.sweep().unwrap();
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);
}

#[test]
fn leases_expire_renew_after_retention_and_recent_release_cache_is_bounded() {
    let root = TestRoot::new("leases");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"lease-bytes");
    let artifact_id = artifact["artifact_id"].as_str().unwrap();

    let (lease, expires) = open_lease(&store, artifact_id);
    assert_eq!(expires, T0 + 300_000);
    clock.advance(299_999);
    assert_eq!(
        read_hex(&store, artifact_id, &lease, 0, 1)["data_hex"],
        "6c"
    );
    clock.advance(2);
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 0, 1),
        "unavailable",
    );
    expect_code(
        store.renew_artifact(SESSION, artifact_id, &lease),
        "unavailable",
    );

    // A still-valid lease may renew after the one-hour publication deadline,
    // up to the 24-hour hard cap.
    clock.set(T0 + 59 * 60_000);
    let (late_lease, _) = open_lease(&store, artifact_id);
    clock.set(T0 + 61 * 60_000);
    let renewed = store
        .dispatch("renew_artifact", &renew_args(artifact_id, &late_lease))
        .unwrap();
    assert_eq!(renewed["lease_id"], late_lease);
    assert_eq!(
        renewed["lease_expires_unix_ms"],
        (T0 + 61 * 60_000 + 300_000).min(T0 + 24 * 3_600_000)
    );
    assert_eq!(
        read_hex(&store, artifact_id, &late_lease, 0, 1)["data_hex"],
        "6c"
    );

    clock.set(T0 + 24 * 3_600_000);
    expect_code(
        store.renew_artifact(SESSION, artifact_id, &late_lease),
        "unavailable",
    );
    expect_code(
        store.dispatch("open_artifact", &open_args(artifact_id)),
        "unavailable",
    );

    // Keep the FIFO cache to 16 released leases.
    clock.set(T0 + 1_000);
    let mut leases = Vec::new();
    for _ in 0..17 {
        let (lease, _) = open_lease(&store, artifact_id);
        assert_eq!(
            store
                .dispatch("release_artifact", &release_args(artifact_id, &lease))
                .unwrap()["released"],
            true
        );
        leases.push(lease);
    }
    expect_code(
        store.dispatch("release_artifact", &release_args(artifact_id, &leases[0])),
        "unavailable",
    );
    assert_eq!(
        store
            .dispatch("release_artifact", &release_args(artifact_id, &leases[1]),)
            .unwrap()["released"],
        true
    );
    // Repeating the newest release remains idempotent.
    assert_eq!(
        store
            .dispatch(
                "release_artifact",
                &release_args(artifact_id, leases.last().unwrap()),
            )
            .unwrap()["released"],
        true
    );
}

#[test]
fn retention_waits_for_last_lease_and_tombstone_is_removed_after_24h() {
    let root = TestRoot::new("retention");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let bytes = b"retained";
    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap();

    clock.set(T0 + 3_600_000);
    expect_code(
        store.dispatch("open_artifact", &open_args(artifact_id)),
        "unavailable",
    );

    clock.set(T0 + 59 * 60_000);
    let (lease, _) = open_lease(&store, artifact_id);
    clock.set(T0 + 61 * 60_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 0, "{report:?}");
    assert_eq!(
        read_hex(&store, artifact_id, &lease, 0, 1)["data_hex"],
        "72"
    );

    clock.set(T0 + 66 * 60_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 1, "{report:?}");
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, &lease, 0, 1)),
        "unavailable",
    );
    expect_code(
        store.dispatch("open_artifact", &open_args(artifact_id)),
        "unavailable",
    );

    clock.set(T0 + 66 * 60_000 + 86_400_000);
    let report = store.sweep().unwrap();
    assert!(report.removed >= 1, "{report:?}");
    assert!(!root.artifact_dir(artifact_id).exists());
}

#[test]
fn quota_producer_and_artifact_reservations_release_on_every_terminal_path() {
    let root = TestRoot::new("quota");
    let clock = Arc::new(ManualClock::new(T0));
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 12,
        max_artifacts: 3,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock.clone())
            .unwrap();
    let owner = owner();

    expect_code(store.begin_staging(&owner, 11), "limit");
    let first = store.begin_staging(&owner, 6).unwrap();
    let second = store.begin_staging(&owner, 6).unwrap();
    expect_code(store.begin_staging(&owner, 1), "quota");
    first.abort().unwrap();
    let replacement = store.begin_staging(&owner, 6).unwrap();
    expect_code(store.begin_staging(&owner, 1), "quota");
    replacement.abort().unwrap();
    second.abort().unwrap();
    let third = store.begin_staging(&owner, 6).unwrap();
    third.abort().unwrap();

    let first = store.commit(&owner, binary_format(), b"abc").unwrap();
    let _second = store.commit(&owner, binary_format(), b"de").unwrap();
    let third = store.commit(&owner, binary_format(), b"f").unwrap();
    expect_code(store.begin_staging(&owner, 0), "quota");

    // Full default payload limits are enforced without allocating.
    let default_root = TestRoot::new("quota-default");
    let default_store =
        ArtifactStore::open_with_clock(default_root.path(), scope(SESSION, PROJECT), clock.clone())
            .unwrap();
    expect_code(
        default_store.begin_staging(&owner, MAX_PAYLOAD_BYTES + 1),
        "limit",
    );
    // Retiring all three makes room for admission again.
    for artifact in [&first, &_second, &third] {
        store
            .retire_artifact(
                artifact["artifact_id"].as_str().unwrap(),
                RetireReason::Cancelled,
            )
            .unwrap();
    }
    for artifact in [&first, &_second, &third] {
        expect_code(
            store.dispatch(
                "open_artifact",
                &open_args(artifact["artifact_id"].as_str().unwrap()),
            ),
            "unavailable",
        );
    }
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 0, "{report:?}");
    let replacement = store.begin_staging(&owner, 6).unwrap();
    replacement.abort().unwrap();
}

#[test]
fn lost_staging_crash_points_never_publish_partial_artifacts() {
    let root = TestRoot::new("recovery");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());

    let mut lost = store.begin_staging(&owner(), 8).unwrap();
    let lost_id = lost.artifact_id().to_owned();
    lost.append(b"lost").unwrap();
    let lost_path = root.artifact_dir(&lost_id);
    // Simulate process death: the writer is forgotten without finish/abort.
    std::mem::forget(lost);
    expect_code(
        store.dispatch("open_artifact", &open_args(&lost_id)),
        "unavailable",
    );
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(lost_path.exists());

    clock.advance(86_400_000 + 1);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == &lost_id));
    assert!(lost_path.exists());
    expect_code(
        store.dispatch("open_artifact", &open_args(&lost_id)),
        "unavailable",
    );
    assert!(
        store
            .cleanup_staging(&owner(), &lost_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(!lost_path.exists());

    // Crash after payload.part was renamed to payload but before the ready
    // manifest was published.
    let mut renamed = store.begin_staging(&owner(), 4).unwrap();
    let renamed_id = renamed.artifact_id().to_owned();
    renamed.append(b"data").unwrap();
    let renamed_dir = root.artifact_dir(&renamed_id);
    fs::rename(
        renamed_dir.join("payload.part"),
        renamed_dir.join("payload"),
    )
    .unwrap();
    std::mem::forget(renamed);
    clock.advance(86_400_000 + 1);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == &renamed_id));
    assert!(root.artifact_dir(&renamed_id).exists());
    assert!(
        store
            .cleanup_staging(&owner(), &renamed_id, RetireReason::Lost)
            .unwrap()
    );
    assert!(!root.artifact_dir(&renamed_id).exists());
    expect_code(
        store.dispatch("open_artifact", &open_args(&renamed_id)),
        "unavailable",
    );

    // A failed journal replacement (simulated as a directory at the atomic
    // temp name) must never leave a readable ready record.
    let mut failing = store.begin_staging(&owner(), 4).unwrap();
    let failing_id = failing.artifact_id().to_owned();
    failing.append(b"fail").unwrap();
    let failing_dir = root.artifact_dir(&failing_id);
    fs::create_dir(failing_dir.join("record.json.tmp")).unwrap();
    expect_code(failing.finish(binary_format()), "io");
    assert!(!failing_dir.join("payload").exists());
    assert_eq!(fs::read(failing_dir.join("payload.part")).unwrap(), b"fail");
    assert_eq!(
        read_internal_json(&failing_dir.join("record.json"))["state"],
        "staging"
    );
    expect_code(
        store.dispatch("open_artifact", &open_args(&failing_id)),
        "unavailable",
    );
    fs::remove_dir(failing_dir.join("record.json.tmp")).unwrap();
    assert!(
        store
            .cleanup_staging(&owner(), &failing_id, RetireReason::Failed)
            .unwrap()
    );
}

#[test]
fn integrity_failures_retire_and_malformed_records_are_quarantined() {
    let root = TestRoot::new("integrity");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let bytes = b"integrity-payload";
    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let payload = root.artifact_dir(&artifact_id).join("payload");
    let mut changed = bytes.to_vec();
    changed[0] ^= 0xff;
    fs::write(&payload, changed).unwrap();
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "corrupt",
    );
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "unavailable",
    );
    assert!(!payload.exists());

    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let payload = root.artifact_dir(&artifact_id).join("payload");
    fs::OpenOptions::new()
        .write(true)
        .open(&payload)
        .unwrap()
        .set_len(2)
        .unwrap();
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "corrupt",
    );

    // A malformed journal is never followed and is left for diagnosis.
    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let directory = root.artifact_dir(&artifact_id);
    fs::write(directory.join("record.json"), b"{not-json").unwrap();
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "corrupt",
    );
    let report = store.sweep().unwrap();
    assert!(
        report.quarantined.iter().any(|entry| entry == &artifact_id),
        "{report:?}"
    );
    assert!(directory.exists());
}

#[test]
fn symlinks_hardlinks_directory_substitution_and_cleanup_preserve_external_sentinel() {
    let root = TestRoot::new("security");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let sentinel_bytes = b"external sentinel: must stay byte-for-byte intact";
    let sentinel = root.sentinel(sentinel_bytes);
    let sentinel_hash = sha_hex(sentinel_bytes);

    let store_root = root.store_path();
    assert_eq!(fs::metadata(&store_root).unwrap().mode() & 0o077, 0);

    let artifact = commit(&store, b"private bytes");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let directory = root.artifact_dir(&artifact_id);
    let payload = directory.join("payload");
    assert_eq!(fs::metadata(&directory).unwrap().mode() & 0o077, 0);
    assert_eq!(fs::metadata(&payload).unwrap().mode() & 0o077, 0);
    assert_eq!(
        fs::metadata(directory.join("record.json")).unwrap().mode() & 0o077,
        0
    );

    fs::remove_file(&payload).unwrap();
    symlink(&sentinel, &payload).unwrap();
    let error = store
        .dispatch("open_artifact", &open_args(&artifact_id))
        .unwrap_err();
    assert!(matches!(code(&error), "corrupt" | "path_denied"), "{error}");
    assert_eq!(sha_hex(&fs::read(&sentinel).unwrap()), sentinel_hash);

    store.sweep().unwrap();
    clock.advance(86_400_000 + 1);
    store.sweep().unwrap();
    assert_eq!(sha_hex(&fs::read(&sentinel).unwrap()), sentinel_hash);

    let artifact = commit(&store, b"hardlink target");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let payload = root.artifact_dir(&artifact_id).join("payload");
    fs::remove_file(&payload).unwrap();
    fs::hard_link(&sentinel, &payload).unwrap();
    let error = store
        .dispatch("open_artifact", &open_args(&artifact_id))
        .unwrap_err();
    assert!(matches!(code(&error), "corrupt" | "path_denied"), "{error}");
    assert_eq!(sha_hex(&fs::read(&sentinel).unwrap()), sentinel_hash);
    store.sweep().unwrap();
    clock.advance(86_400_000 + 1);
    store.sweep().unwrap();
    assert_eq!(sha_hex(&fs::read(&sentinel).unwrap()), sentinel_hash);
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);

    // A directory-name substitution with a symlink is rejected before any
    // record or payload below the link is read.
    let fake = root.path().join("fake-artifact");
    fs::create_dir(&fake).unwrap();
    fs::write(fake.join("payload"), b"forged").unwrap();
    fs::write(fake.join("record.json"), b"{}").unwrap();
    let substitution_id = "art1_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    symlink(&fake, root.store_path().join(substitution_id)).unwrap();
    expect_code(
        store.dispatch("open_artifact", &open_args(substitution_id)),
        "corrupt",
    );
    assert_eq!(fs::read(fake.join("payload")).unwrap(), b"forged");
    assert_eq!(sha_hex(&fs::read(&sentinel).unwrap()), sentinel_hash);
}

#[test]
fn two_clients_race_reads_renews_releases_and_pinned_reads_finish() {
    let root = TestRoot::new("race");
    let clock = Arc::new(ManualClock::new(T0));
    let store = Arc::new(default_store(&root, clock));
    let bytes = Arc::new(pattern_bytes(20_003));
    let artifact = commit(&store, &bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let (lease, _) = open_lease(&store, &artifact_id);

    let barrier = Arc::new(Barrier::new(9));
    let successes = Arc::new(AtomicUsize::new(0));
    let mut readers = Vec::new();
    for thread in 0..8u64 {
        let store = store.clone();
        let artifact_id = artifact_id.clone();
        let lease = lease.clone();
        let barrier = barrier.clone();
        let successes = successes.clone();
        let bytes = bytes.clone();
        readers.push(std::thread::spawn(move || {
            barrier.wait();
            for index in 0..200u64 {
                let offset = (thread * 977 + index * 37) % bytes.len() as u64;
                let limit = 1 + ((thread + index) % 127);
                match store.dispatch(
                    "read_artifact",
                    &read_args(&artifact_id, &lease, offset, limit),
                ) {
                    Ok(result) => {
                        let data = decode(result["data_hex"].as_str().unwrap());
                        let expected = &bytes
                            [offset as usize..(offset as usize + data.len()).min(bytes.len())];
                        assert_eq!(data, expected);
                        successes.fetch_add(1, Ordering::SeqCst);
                    }
                    Err(error) => {
                        assert_eq!(code(&error), "unavailable");
                    }
                }
                if index % 37 == 0 {
                    let _ = store.dispatch("renew_artifact", &renew_args(&artifact_id, &lease));
                }
            }
        }));
    }
    let releaser = {
        let store = store.clone();
        let artifact_id = artifact_id.clone();
        let lease = lease.clone();
        let barrier = barrier.clone();
        std::thread::spawn(move || {
            barrier.wait();
            std::thread::sleep(Duration::from_millis(25));
            store
                .dispatch("release_artifact", &release_args(&artifact_id, &lease))
                .unwrap()
        })
    };
    for reader in readers {
        reader.join().unwrap();
    }
    let released = releaser.join().unwrap();
    assert_eq!(released["released"], true);
    assert!(successes.load(Ordering::SeqCst) > 0);
    // Releasing again is idempotent while the lease token is still cached.
    assert_eq!(
        store
            .dispatch("release_artifact", &release_args(&artifact_id, &lease))
            .unwrap()["released"],
        true
    );
}

#[test]
fn project_session_and_generation_invalidation_retire_owned_artifacts() {
    let root = TestRoot::new("invalidate");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"project");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let report = store
        .invalidate_project(PROJECT, RetireReason::ProjectClosed)
        .unwrap();
    assert_eq!(report.retired, 1, "{report:?}");
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "unavailable",
    );

    let artifact = commit(&store, b"session");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let report = store
        .invalidate_session(SESSION, RetireReason::Lost)
        .unwrap();
    assert_eq!(report.retired, 1, "{report:?}");
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "unavailable",
    );

    // A new bridge generation has a different session and cannot acquire an
    // old lease even if everything else matches.
    let old = commit(&store, b"old generation");
    let old_id = old["artifact_id"].as_str().unwrap().to_owned();
    let (old_lease, _) = open_lease(&store, &old_id);
    let new_session = "cccccccccccccccccccccccccccccccc";
    let new_store =
        ArtifactStore::open_with_clock(root.path(), scope(new_session, PROJECT), clock.clone())
            .unwrap();
    expect_code(
        new_store.dispatch(
            "read_artifact",
            &json!({
                "target": target(PROJECT),
                "expected_session_id": new_session,
                "artifact_id": old_id,
                "lease_id": old_lease,
                "offset_bytes": 0,
                "limit_bytes": 1,
            }),
        ),
        "unavailable",
    );
    // A new session alone never authorizes sweep deletion.
    let report = new_store.sweep().unwrap();
    assert_eq!(report.retired, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == &old_id));
    // Explicit generation-death evidence from the caller may retire it.
    let report = new_store
        .invalidate_session(SESSION, RetireReason::Lost)
        .unwrap();
    assert!(report.retired >= 1, "{report:?}");
}

#[test]
fn results_match_the_planned_artifact_operations_and_journal_schemas() {
    let root = TestRoot::new("schemas");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let bytes = b"\x00\xff\x10";
    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();

    let operations = validate_document("operations.schema.json");
    let artifact_schema = validate_document("artifact.schema.json");
    let journal = validate_document("journal.schema.json");
    let registry = {
        let mut registry = Registry::new();
        for (name, schema) in [
            ("operations.schema.json", operations.clone()),
            ("artifact.schema.json", artifact_schema.clone()),
            ("journal.schema.json", journal.clone()),
        ] {
            registry = registry
                .add(
                    format!("https://mcp-reaper.local/schemas/planned/artifacts/{name}"),
                    schema,
                )
                .unwrap();
        }
        registry.prepare().unwrap()
    };
    let compile = |name: &str, schema: &Value| {
        jsonschema::draft202012::options()
            .offline()
            .with_base_uri(format!(
                "https://mcp-reaper.local/schemas/planned/artifacts/{name}"
            ))
            .with_registry(&registry)
            .build(schema)
            .unwrap()
    };
    let operations_validator = compile("operations.schema.json", &operations);
    let artifact_validator = compile("artifact.schema.json", &artifact_schema);
    let journal_validator = compile("journal.schema.json", &journal);

    artifact_validator
        .validate(&artifact)
        .expect("artifact metadata must match the planned schema");

    let opened = store
        .dispatch_envelope("open_artifact", &open_args(&artifact_id))
        .unwrap();
    operations_validator.validate(&opened).unwrap();
    let lease = opened["result"]["lease_id"].as_str().unwrap().to_owned();

    let read = store
        .dispatch_envelope("read_artifact", &read_args(&artifact_id, &lease, 0, 65_536))
        .unwrap();
    operations_validator.validate(&read).unwrap();
    assert_eq!(read["result"]["data_hex"], "00ff10");

    let renewed = store
        .dispatch_envelope("renew_artifact", &renew_args(&artifact_id, &lease))
        .unwrap();
    operations_validator.validate(&renewed).unwrap();

    let released = store
        .dispatch_envelope("release_artifact", &release_args(&artifact_id, &lease))
        .unwrap();
    operations_validator.validate(&released).unwrap();

    let error = ArtifactError::new("unavailable", "Artifact or lease unavailable.");
    operations_validator
        .validate(&error.envelope("read_artifact"))
        .unwrap();

    let ready_journal = read_internal_json(&root.artifact_dir(&artifact_id).join("record.json"));
    journal_validator.validate(&ready_journal).unwrap();
    assert_eq!(ready_journal["state"], "ready");
    assert_eq!(ready_journal["leases"].as_array().unwrap().len(), 1);

    store
        .retire_artifact(&artifact_id, RetireReason::Expired)
        .unwrap();
    let retired_journal = read_internal_json(&root.artifact_dir(&artifact_id).join("record.json"));
    journal_validator.validate(&retired_journal).unwrap();
    assert_eq!(retired_journal["state"], "retired");
    assert_eq!(retired_journal["reason"], "expired");

    let staging = store.begin_staging(&owner(), 3).unwrap();
    let staging_id = staging.artifact_id().to_owned();
    let staging_journal = read_internal_json(&root.artifact_dir(&staging_id).join("record.json"));
    journal_validator.validate(&staging_journal).unwrap();
    assert_eq!(staging_journal["state"], "staging");
    staging.abort().unwrap();
}

#[test]
fn lua_staged_manifest_is_committed_idempotently_and_counts_for_quota() {
    let root = TestRoot::new("lua-staged");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 16,
        max_artifacts: 4,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock.clone())
            .unwrap();
    let artifact_id = "art1_abababababababababababababababab";
    let bytes = b"lua-staged";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = directory.join("payload");
    fs::write(&payload, bytes).unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    let staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": artifact_id,
        "owner": owner().to_value(),
        "created_unix_ms": now,
        "reserved_bytes": 10,
        "byte_count": bytes.len(),
        "format": binary_format(),
        "expected_sha256": sha_hex(bytes),
    });
    let staged_path = directory.join("staged.json");
    fs::write(&staged_path, serde_json::to_vec(&staged).unwrap()).unwrap();
    fs::set_permissions(&staged_path, fs::Permissions::from_mode(0o600)).unwrap();

    // A fresh producer stage is visible to quota accounting and is not swept
    // merely because its writer has not published its final manifest yet.
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(staged_path.exists());
    let held = store.begin_staging(&owner(), 6).unwrap();
    expect_code(store.begin_staging(&owner(), 1), "quota");
    held.abort().unwrap();

    // Positive evidence of an unsafe or missing payload remains terminal.
    let reject = |code| {
        let error = store.commit_staged(&owner(), artifact_id).unwrap_err();
        assert_eq!(error.code(), code);
        assert!(!error.keeps_staging());
        assert!(!directory.join("record.json").exists());
    };
    let original = root.path().join("original");
    fs::rename(&payload, &original).unwrap();
    reject("corrupt");
    symlink(&original, &payload).unwrap();
    reject("corrupt");
    fs::remove_file(&payload).unwrap();
    fs::hard_link(&original, &payload).unwrap();
    reject("path_denied");
    fs::remove_file(&payload).unwrap();
    fs::write(&payload, b"short").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    reject("corrupt");
    assert_eq!(fs::read(&original).unwrap(), bytes);
    fs::rename(&original, &payload).unwrap();

    let artifact = store.commit_staged(&owner(), artifact_id).unwrap();
    assert_eq!(artifact["byte_count"], bytes.len());
    assert_eq!(artifact["sha256"], sha_hex(bytes));
    assert!(!staged_path.exists());
    assert!(directory.join("record.json").exists());

    // A repeated commit recovers the committed record instead of publishing a
    // second artifact.
    let repeated = store.commit_staged(&owner(), artifact_id).unwrap();
    assert_eq!(repeated, artifact);

    let (lease, _) = open_lease(&store, artifact_id);
    assert_eq!(
        read_hex(&store, artifact_id, &lease, 0, 16)["data_hex"],
        "6c75612d737461676564"
    );

    // A digest mismatch is reported as source_changed and never becomes ready.
    let bad_id = "art1_cdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcd";
    let bad_dir = root.artifact_dir(bad_id);
    fs::create_dir(&bad_dir).unwrap();
    fs::set_permissions(&bad_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let bad_payload = bad_dir.join("payload");
    fs::write(&bad_payload, b"bad").unwrap();
    fs::set_permissions(&bad_payload, fs::Permissions::from_mode(0o600)).unwrap();
    let mut bad = staged.clone();
    bad["artifact_id"] = json!(bad_id);
    bad["reserved_bytes"] = json!(3);
    bad["byte_count"] = json!(3);
    bad["expected_sha256"] = json!(sha_hex(b"good"));
    let bad_staged = bad_dir.join("staged.json");
    fs::write(&bad_staged, serde_json::to_vec(&bad).unwrap()).unwrap();
    fs::set_permissions(&bad_staged, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(store.commit_staged(&owner(), bad_id), "source_changed");
    assert!(!bad_dir.join("record.json").exists());
    store
        .retire_artifact(bad_id, RetireReason::Cancelled)
        .unwrap();
    assert!(!bad_dir.exists());

    // An active producer directory without either manifest is left alone until
    // its age exceeds the staging deadline.
    let active_id = "art1_efefefefefefefefefefefefefefefef";
    let active_dir = root.artifact_dir(active_id);
    fs::create_dir(&active_dir).unwrap();
    fs::set_permissions(&active_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let part = active_dir.join("payload.part");
    fs::write(&part, b"partial").unwrap();
    fs::set_permissions(&part, fs::Permissions::from_mode(0o600)).unwrap();
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(active_dir.exists());
    clock.advance(60_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == active_id));
    assert!(active_dir.exists());
    assert!(
        store
            .cleanup_staging(&owner(), active_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(!active_dir.exists());
}

#[test]
fn durable_reservation_is_charged_and_locked_commit_rechecks_capacity_and_count() {
    let root = TestRoot::new("reservation");
    let clock = Arc::new(ManualClock::new(T0));
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 12,
        max_artifacts: 2,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock).unwrap();
    let owner = owner();
    let artifact_id = "art1_10101010101010101010101010101010";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let reservation = json!({
        "version": 1,
        "state": "reserving",
        "artifact_id": artifact_id,
        "owner": owner.to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 6,
        "expected_bytes": 6,
        "format": binary_format(),
        "job_id": owner.job_id,
        "producer_kind": "binary",
        "durability": "atomic_unsynced",
    });
    write_private_json(&directory.join("reservation.json"), &reservation);

    // The durable reservation is charged before any staged or ready record.
    let held = store.begin_staging(&owner, 6).unwrap();
    expect_code(store.begin_staging(&owner, 1), "quota");
    held.abort().unwrap();

    // Reservation-only commit is enough when the payload exists.
    let payload = directory.join("payload");
    fs::write(&payload, b"sixsix").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    let artifact = store.commit_staged(&owner, artifact_id).unwrap();
    assert_eq!(artifact["byte_count"], 6);
    assert!(!directory.join("reservation.json").exists());
    assert!(directory.join("record.json").exists());

    // A forged/durable reservation that would exceed the artifact count is
    // rejected under the locked commit, even though it was never admitted by
    // the Rust begin_staging path.
    let over_id = "art1_20202020202020202020202020202020";
    let over_dir = root.artifact_dir(over_id);
    fs::create_dir(&over_dir).unwrap();
    fs::set_permissions(&over_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let mut over = reservation.clone();
    over["artifact_id"] = json!(over_id);
    over["reserved_bytes"] = json!(10);
    over["expected_bytes"] = json!(10);
    write_private_json(&over_dir.join("reservation.json"), &over);
    let over_payload = over_dir.join("payload");
    fs::write(&over_payload, b"0123456789").unwrap();
    fs::set_permissions(&over_payload, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(store.commit_staged(&owner, over_id), "quota");
    assert!(!over_dir.join("record.json").exists());
    store
        .cleanup_staging(&owner, over_id, RetireReason::Failed)
        .unwrap();

    // Artifact-count recheck uses the same locked commit path.
    let count_root = TestRoot::new("reservation-count");
    let count_clock = Arc::new(ManualClock::new(T0));
    let count_config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 60,
        max_artifacts: 1,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let count_store = ArtifactStore::open_with(
        count_root.path(),
        scope(SESSION, PROJECT),
        count_config,
        count_clock,
    )
    .unwrap();
    count_store
        .commit(&owner, binary_format(), b"first")
        .unwrap();
    let count_id = "art1_50505050505050505050505050505050";
    let count_dir = count_root.artifact_dir(count_id);
    fs::create_dir(&count_dir).unwrap();
    fs::set_permissions(&count_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let mut count_reservation = reservation.clone();
    count_reservation["artifact_id"] = json!(count_id);
    count_reservation["reserved_bytes"] = json!(1);
    count_reservation["expected_bytes"] = json!(1);
    write_private_json(&count_dir.join("reservation.json"), &count_reservation);
    let count_payload = count_dir.join("payload");
    fs::write(&count_payload, b"x").unwrap();
    fs::set_permissions(&count_payload, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(count_store.commit_staged(&owner, count_id), "quota");
}

#[test]
fn reservation_owner_and_reservation_staged_disagreement_fail_closed() {
    let root = TestRoot::new("reservation-owner");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);
    let owner = owner();
    let artifact_id = "art1_30303030303030303030303030303030";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let wrong = Owner::new(
        INSTANCE,
        SESSION,
        PROJECT,
        &format!("{INSTANCE}-99999999999999999999999999999999"),
    )
    .unwrap();
    let reservation = json!({
        "version": 1,
        "state": "reserving",
        "artifact_id": artifact_id,
        "owner": wrong.to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 3,
        "expected_bytes": 3,
        "format": binary_format(),
    });
    write_private_json(&directory.join("reservation.json"), &reservation);
    let payload = directory.join("payload");
    fs::write(&payload, b"bad").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(store.commit_staged(&owner, artifact_id), "unavailable");

    // Correct owner reservation plus a staged owner that disagrees is corrupt.
    let mismatch_id = "art1_40404040404040404040404040404040";
    let mismatch_dir = root.artifact_dir(mismatch_id);
    fs::create_dir(&mismatch_dir).unwrap();
    fs::set_permissions(&mismatch_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let mut good = reservation.clone();
    good["artifact_id"] = json!(mismatch_id);
    good["owner"] = owner.to_value();
    write_private_json(&mismatch_dir.join("reservation.json"), &good);
    let staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": mismatch_id,
        "owner": wrong.to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 3,
        "byte_count": 3,
        "format": binary_format(),
    });
    write_private_json(&mismatch_dir.join("staged.json"), &staged);
    let payload = mismatch_dir.join("payload");
    fs::write(&payload, b"bad").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(store.commit_staged(&owner, mismatch_id), "corrupt");
}

#[test]
fn maintenance_requires_concrete_evidence_and_never_uses_age_or_session_alone() {
    let root = TestRoot::new("maintenance");
    let clock = Arc::new(ManualClock::new(T0));
    let live_store = default_store(&root, clock.clone());
    let live = commit(&live_store, b"live");
    let live_id = live["artifact_id"].as_str().unwrap().to_owned();

    let orphan_id = "art1_60606060606060606060606060606060";
    let orphan_dir = root.artifact_dir(orphan_id);
    fs::create_dir(&orphan_dir).unwrap();
    fs::set_permissions(&orphan_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let orphan_part = orphan_dir.join("payload.part");
    fs::write(&orphan_part, b"orphan").unwrap();
    fs::set_permissions(&orphan_part, fs::Permissions::from_mode(0o600)).unwrap();

    let terminal_id = "art1_70707070707070707070707070707070";
    let terminal_dir = root.artifact_dir(terminal_id);
    fs::create_dir(&terminal_dir).unwrap();
    fs::set_permissions(&terminal_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let terminal_part = terminal_dir.join("payload.part");
    fs::write(&terminal_part, b"terminal").unwrap();
    fs::set_permissions(&terminal_part, fs::Permissions::from_mode(0o600)).unwrap();

    // A different instance generation with a committed ready artifact.
    let dead_instance = "dededededededededededededededede";
    let dead_scope = VerifiedScope::new(dead_instance, SESSION, PROJECT).unwrap();
    let dead_store =
        ArtifactStore::open_with_clock(root.path(), dead_scope, clock.clone()).unwrap();
    let dead_owner = Owner::new(
        dead_instance,
        SESSION,
        PROJECT,
        &format!("{dead_instance}-74747474747474747474747474747474"),
    )
    .unwrap();
    let dead_ready = dead_store
        .commit(&dead_owner, binary_format(), b"dead")
        .unwrap();
    let dead_id = dead_ready["artifact_id"].as_str().unwrap().to_owned();

    let workers = root
        .path()
        .join("instances")
        .join(INSTANCE)
        .join("artifact-workers-v1");
    fs::create_dir(&workers).unwrap();
    fs::set_permissions(&workers, fs::Permissions::from_mode(0o700)).unwrap();
    let terminal_job = format!("{INSTANCE}-81818181818181818181818181818181");
    let terminal_worker = workers.join(&terminal_job);
    fs::create_dir(&terminal_worker).unwrap();
    fs::set_permissions(&terminal_worker, fs::Permissions::from_mode(0o700)).unwrap();
    for (name, bytes) in [
        ("finished.json", b"{}".as_slice()),
        (".worker.lock", b"".as_slice()),
        ("worker.sh", b"#!/bin/sh\n".as_slice()),
        ("worker.ps1", b"# ps1\n".as_slice()),
        ("worker.pid", b"123\n".as_slice()),
        ("worker.pid.part", b"123\n".as_slice()),
        ("worker.exit", b"0\n".as_slice()),
        ("worker.exit.part", b"0\n".as_slice()),
        ("worker.log", b"log\n".as_slice()),
        ("worker.log.err", b"err\n".as_slice()),
    ] {
        let path = terminal_worker.join(name);
        fs::write(&path, bytes).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    }
    let terminal_owner = Owner::new(INSTANCE, SESSION, PROJECT, &terminal_job).unwrap();
    write_private_json(
        &terminal_worker.join("request.json"),
        &json!({
            "protocol": 1, "event": "capture", "owner": terminal_owner.to_value(),
        }),
    );

    let held_job = format!("{INSTANCE}-82828282828282828282828282828282");
    let held_worker = workers.join(&held_job);
    fs::create_dir(&held_worker).unwrap();
    fs::set_permissions(&held_worker, fs::Permissions::from_mode(0o700)).unwrap();
    let held_lock_path = held_worker.join(".worker.lock");
    fs::write(&held_lock_path, b"").unwrap();
    fs::set_permissions(&held_lock_path, fs::Permissions::from_mode(0o600)).unwrap();
    let held_lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&held_lock_path)
        .unwrap();
    assert_eq!(
        unsafe { libc::flock(std::os::fd::AsRawFd::as_raw_fd(&held_lock), libc::LOCK_EX) },
        0
    );

    let unknown_job = format!("{INSTANCE}-83838383838383838383838383838383");
    let unknown_worker = workers.join(&unknown_job);
    fs::create_dir(&unknown_worker).unwrap();
    fs::set_permissions(&unknown_worker, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(unknown_worker.join("mystery.bin"), b"unknown").unwrap();

    // No evidence: nothing contested is deleted, including an old generation.
    let report =
        artifacts::maintain(root.path(), &artifacts::MaintenanceEvidence::default()).unwrap();
    assert!(report.pending.iter().any(|id| id == orphan_id));
    assert!(report.pending_reasons.contains_key(orphan_id));
    assert!(orphan_dir.exists());
    assert!(report.pending.iter().any(|id| id == &dead_id));
    let dead_dir = root
        .path()
        .join("instances")
        .join(dead_instance)
        .join("artifacts-v1")
        .join(&dead_id);
    assert!(dead_dir.is_dir());
    assert!(report.pending.iter().any(|id| id == &held_job));
    assert!(held_worker.exists());

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_artifacts.insert(
        (INSTANCE.to_owned(), terminal_id.to_owned()),
        artifacts::MaintenanceOwnerEvidence {
            owner: owner(),
            reason: RetireReason::Expired,
        },
    );
    evidence
        .dead_generations
        .insert((dead_instance.to_owned(), SESSION.to_owned()));
    evidence.terminal_job_owners.insert(terminal_owner, None);
    evidence.terminal_job_owners.insert(owner(), None);
    let report = artifacts::maintain(root.path(), &evidence).unwrap();
    assert!(!terminal_dir.exists(), "{report:?}");
    assert!(!terminal_worker.exists(), "{report:?}");
    assert!(orphan_dir.exists(), "{report:?}");
    assert!(held_worker.exists(), "{report:?}");
    assert!(unknown_worker.exists(), "{report:?}");
    assert!(!dead_dir.join("payload").exists());
    assert!(
        root.artifact_dir(&live_id).join("payload").exists(),
        "completed/terminal worker evidence must not retire a ready artifact"
    );
    assert!(report.staging_cleaned >= 1, "{report:?}");
    assert!(report.artifacts_retired >= 1, "{report:?}");
    assert!(report.workers_cleaned >= 1, "{report:?}");
    assert!(report.pending.iter().any(|id| id == orphan_id));
    assert!(report.pending.iter().any(|id| id == &held_job));
    assert!(report.pending_reasons.contains_key(&held_job));
    assert!(report.pending.iter().any(|id| id == &unknown_job));
    assert!(report.pending_reasons.contains_key(&unknown_job));

    unsafe {
        libc::flock(std::os::fd::AsRawFd::as_raw_fd(&held_lock), libc::LOCK_UN);
    }
}

#[test]
fn maintenance_performs_retention_and_tombstone_sweeps_with_injected_clock() {
    let root = TestRoot::new("maintenance-retention");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"retention");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let directory = root.artifact_dir(&artifact_id);
    assert!(directory.join("payload").exists());

    clock.advance(3_600_000);
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock.clone(),
    )
    .unwrap();
    assert!(report.scopes_swept >= 1, "{report:?}");
    assert!(report.retention_retired >= 1, "{report:?}");
    assert!(!directory.join("payload").exists());
    let record = read_internal_json(&directory.join("record.json"));
    assert_eq!(record["state"], "retired");

    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock,
    )
    .unwrap();
    assert!(report.tombstones_removed >= 1, "{report:?}");
    assert!(!directory.exists());
}

#[test]
fn artifact_atomic_temp_cleanup_is_strict_and_unknown_files_pin() {
    let root = TestRoot::new("artifact-temps");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);
    let artifact_id = "art1_90909090909090909090909090909090";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": artifact_id,
        "owner": owner().to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 1,
        "byte_count": 1,
        "format": binary_format(),
    });
    write_private_json(&directory.join("staged.json"), &staged);
    let temp_names = [
        format!("reservation.json.{}.tmp", "a".repeat(32)),
        format!("staged.json.{}.tmp", "b".repeat(32)),
        format!("record.json.{}.tmp", "c".repeat(32)),
    ];
    for name in &temp_names {
        write_private_json(&directory.join(name), &json!({"partial": true}));
    }
    assert!(
        store
            .cleanup_staging(&owner(), artifact_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(!directory.exists());

    let pinned_id = "art1_91919191919191919191919191919191";
    let pinned = root.artifact_dir(pinned_id);
    fs::create_dir(&pinned).unwrap();
    fs::set_permissions(&pinned, fs::Permissions::from_mode(0o700)).unwrap();
    let mut pinned_staged = staged.clone();
    pinned_staged["artifact_id"] = json!(pinned_id);
    write_private_json(&pinned.join("staged.json"), &pinned_staged);
    write_private_json(&pinned.join("foreign.bin"), &json!({"partial": true}));
    assert!(
        !store
            .cleanup_staging(&owner(), pinned_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(pinned.exists());
}

#[test]
fn maintenance_gc_removes_terminal_request_and_sidecar_only_after_24h() {
    let root = TestRoot::new("maintenance-metadata");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let requests = instance.join("artifact-requests-v1");
    let jobs = instance.join("jobs");
    for directory in [&requests, &jobs] {
        fs::create_dir_all(directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let request_id = "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1";
    let request_path = requests.join(format!("{request_id}.json"));
    write_private_json(
        &request_path,
        &json!({
            "version": 1,
            "request_id": request_id,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "created_unix_ms": now.saturating_sub(10 * 86_400_000),
            "state": "job",
            "job_id": JOB,
            "canonical": "fixture",
        }),
    );
    let sidecar_path = jobs.join(format!("{JOB}.mcp-artifact.json"));
    write_private_json(
        &sidecar_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "artifact": {
                "artifact_id": "art1_92929292929292929292929292929292"
            }
        }),
    );
    let unknown_request = requests.join("unknown.json");
    let unknown_job = jobs.join("unknown.json");
    write_private_json(&unknown_request, &json!({"unknown": true}));
    write_private_json(&unknown_job, &json!({"unknown": true}));
    let request_temp = requests.join(format!(
        "b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2.json.{}.tmp",
        SESSION
    ));
    write_private_json(&request_temp, &json!({"partial": true}));

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_job_owners.insert(owner(), None);
    evidence.dead_instances.insert(INSTANCE.to_owned());
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(request_path.exists());
    assert!(sidecar_path.exists());
    assert!(request_temp.exists());
    assert!(report.metadata_removed == 0, "{report:?}");

    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!request_path.exists(), "{report:?}");
    assert!(!sidecar_path.exists(), "{report:?}");
    assert!(!request_temp.exists(), "{report:?}");
    assert!(unknown_request.exists());
    assert!(unknown_job.exists());
    assert!(report.metadata_removed >= 3, "{report:?}");
}

#[test]
fn producer_durability_marker_is_validated_but_never_trusted_for_commit() {
    let root = TestRoot::new("durability-marker");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);

    for (suffix, state, durability) in [
        ("a1", "staging", Some("file_synced")),
        ("a2", "staging", Some("atomic_unsynced")),
        ("a3", "staging", None),
    ] {
        let artifact_id = format!("art1_{}", suffix.repeat(16));
        let directory = root.artifact_dir(&artifact_id);
        fs::create_dir(&directory).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
        let payload = directory.join("payload");
        fs::write(&payload, b"durable").unwrap();
        fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
        let mut manifest = json!({
            "version": 1,
            "state": state,
            "artifact_id": artifact_id,
            "owner": owner().to_value(),
            "created_unix_ms": T0,
            "reserved_bytes": 7,
            "byte_count": 7,
            "format": binary_format(),
        });
        if let Some(durability) = durability {
            manifest["durability"] = json!(durability);
        }
        write_private_json(&directory.join("staged.json"), &manifest);
        let artifact = store.commit_staged(&owner(), &artifact_id).unwrap();
        assert_eq!(artifact["byte_count"], 7);
        assert!(!directory.join("staged.json").exists());
        assert!(directory.join("record.json").exists());
    }

    let invalid_id = "art1_ffffffffffffffffffffffffffffffff";
    let invalid_dir = root.artifact_dir(invalid_id);
    fs::create_dir(&invalid_dir).unwrap();
    fs::set_permissions(&invalid_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = invalid_dir.join("payload");
    fs::write(&payload, b"invalid").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    write_private_json(
        &invalid_dir.join("staged.json"),
        &json!({
            "version": 1,
            "state": "staging",
            "artifact_id": invalid_id,
            "owner": owner().to_value(),
            "created_unix_ms": T0,
            "reserved_bytes": 7,
            "byte_count": 7,
            "format": binary_format(),
            "durability": "trusted_by_tag",
        }),
    );
    expect_code(store.commit_staged(&owner(), invalid_id), "corrupt");
    assert!(!invalid_dir.join("record.json").exists());
}

#[test]
fn raw_job_gc_waits_24h_after_terminal_and_skips_pending_staging() {
    let root = TestRoot::new("raw-job-gc");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let store = default_store(&root, clock.clone());
    let ready = commit(&store, b"ready");
    let ready_id = ready["artifact_id"].as_str().unwrap().to_owned();
    let jobs = root.path().join("instances").join(INSTANCE).join("jobs");
    fs::create_dir(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    let job_path = jobs.join(format!("{JOB}.json"));
    write_private_json(
        &job_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "updated_unix_ms": now,
            "artifact_producer": {
                "version": 1,
                "kind": "binary",
                "artifact_ids": [ready_id]
            }
        }),
    );
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_job_owners.insert(owner(), None);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(job_path.exists(), "{report:?}");

    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(!job_path.exists(), "{report:?}");

    // A different terminal job with a live staging artifact must retain its
    // raw journal even after the retention window.
    let pending_job = format!("{INSTANCE}-56565656565656565656565656565656");
    let pending_owner = Owner::new(INSTANCE, SESSION, PROJECT, &pending_job).unwrap();
    let pending_id = "art1_57575757575757575757575757575757";
    let pending_dir = root.artifact_dir(pending_id);
    fs::create_dir(&pending_dir).unwrap();
    fs::set_permissions(&pending_dir, fs::Permissions::from_mode(0o700)).unwrap();
    write_private_json(
        &pending_dir.join("staged.json"),
        &json!({
            "version": 1,
            "state": "staging",
            "artifact_id": pending_id,
            "owner": pending_owner.to_value(),
            "created_unix_ms": now,
            "reserved_bytes": 1,
            "byte_count": 1,
            "format": binary_format(),
        }),
    );
    let pending_path = jobs.join(format!("{pending_job}.json"));
    write_private_json(
        &pending_path,
        &json!({
            "version": 1,
            "job_id": pending_job,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "failed",
            "updated_unix_ms": now,
            "artifact_producer": {
                "version": 1,
                "kind": "binary",
                "artifact_ids": [pending_id]
            }
        }),
    );
    evidence
        .terminal_job_owners
        .insert(pending_owner.clone(), None);
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(pending_path.exists(), "{report:?}");
    assert!(pending_dir.exists(), "{report:?}");
    clock.advance(86_400_001);

    store
        .cleanup_staging(&pending_owner, pending_id, RetireReason::Failed)
        .unwrap();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!pending_path.exists(), "{report:?}");
}

#[test]
fn terminal_metadata_gc_is_bound_to_terminal_time_not_request_creation() {
    let root = TestRoot::new("gc-terminal-boundary");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let requests = instance.join("artifact-requests-v1");
    let jobs = instance.join("jobs");
    for directory in [&requests, &jobs] {
        fs::create_dir_all(directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let request_id = "c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3";
    let request_path = requests.join(format!("{request_id}.json"));
    // Created ten days ago, but the job only reached its terminal state now.
    write_private_json(
        &request_path,
        &json!({
            "version": 1,
            "request_id": request_id,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "created_unix_ms": now.saturating_sub(10 * 86_400_000),
            "state": "job",
            "job_id": JOB,
            "canonical": "fixture",
        }),
    );
    let job_path = jobs.join(format!("{JOB}.json"));
    write_private_json(
        &job_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "updated_unix_ms": now,
        }),
    );
    let sidecar_path = jobs.join(format!("{JOB}.mcp-artifact.json"));
    write_private_json(
        &sidecar_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "artifact": {"artifact_id": "art1_d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4"},
        }),
    );

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_job_owners.insert(owner(), Some(now));

    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert_eq!(report.metadata_removed, 0, "{report:?}");
    assert!(request_path.exists());

    clock.advance(86_400_000 - 1);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert_eq!(report.metadata_removed, 0, "{report:?}");
    assert!(request_path.exists(), "{report:?}");
    assert!(job_path.exists(), "{report:?}");
    assert!(sidecar_path.exists(), "{report:?}");

    clock.advance(2);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!request_path.exists(), "{report:?}");
    assert!(!job_path.exists(), "{report:?}");
    assert!(!sidecar_path.exists(), "{report:?}");
    assert!(report.metadata_removed >= 3, "{report:?}");
}

#[test]
fn modern_export_request_gc_requires_the_exact_settled_launch_even_after_confirmed_death() {
    let root = TestRoot::new("gc-modern-export");
    let clock = Arc::new(ManualClock::new(T0));
    let instance = root.path().join("instances").join(INSTANCE);
    let requests = instance.join("artifact-requests-v1");
    let jobs = instance.join("jobs");
    let artifacts = instance.join("artifacts-v1");
    for path in [&requests, &jobs, &artifacts] {
        fs::create_dir_all(path).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let mut keys = BTreeMap::new();
    for (index, case) in [
        "unbound",
        "matched",
        "contested-link",
        "proved-without-job",
        "unreadable-job",
        "inferred-lost",
        "pending-copy",
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("{index:032x}");
        let job_id = format!("{INSTANCE}-{index:032x}");
        let artifact_id = format!("art1_{index:032x}");
        let link = json!({
            "version": 1, "job_id": job_id, "request_id": id, "launch_id": "a".repeat(32),
            "canonical": "kind=render\nrevision=fixture", "source_kind": "render", "artifact_id": artifact_id,
        });
        let mut key = link.clone();
        key["instance_id"] = json!(INSTANCE);
        key["session_id"] = json!(SESSION);
        key["project_id"] = json!(PROJECT);
        key["state"] = json!("job");
        key["created_unix_ms"] = json!(T0 - 3 * TOMBSTONE_MS);
        let job_path = jobs.join(format!("{job_id}.json"));
        match case {
            "unbound" => {
                key.as_object_mut().unwrap().remove("job_id");
                key["state"] = json!("launching");
            }
            "proved-without-job" | "unreadable-job" => {
                key["terminal_unix_ms"] = json!(T0);
                key["terminal_state"] = json!("failed");
                if case == "unreadable-job" {
                    fs::write(&job_path, b"{corrupt Lua journal").unwrap();
                    fs::set_permissions(&job_path, fs::Permissions::from_mode(0o600)).unwrap();
                }
            }
            _ => {
                let mut record = json!({
                    "job_id": job_id, "instance_id": INSTANCE, "session_id": SESSION, "project_id": PROJECT,
                    "wire_version": 1, "created_unix_ms": T0, "updated_unix_ms": T0,
                    "state": "failed", "log": "", "log_truncated": false, "persistence_phase": "terminal",
                    "artifact_producer": {"version":1,"kind":"export","artifact_ids":[artifact_id]},
                    "artifact_export_request": link,
                });
                if case == "contested-link" {
                    record["artifact_export_request"]["launch_id"] = json!("b".repeat(32));
                } else if case == "inferred-lost" {
                    record["state"] = json!("lost");
                    record["persistence_phase"] = json!("terminal_inferred");
                } else if case == "pending-copy" {
                    let staging = artifacts.join(&artifact_id);
                    fs::create_dir(&staging).unwrap();
                    fs::set_permissions(&staging, fs::Permissions::from_mode(0o700)).unwrap();
                    write_private_json(
                        &staging.join(".render-copy-active"),
                        &json!({"writing": true}),
                    );
                }
                write_private_json(&job_path, &record);
            }
        }
        let path = requests.join(format!("{id}.json"));
        write_private_json(&path, &key);
        keys.insert(case, (path.clone(), fs::read(&path).unwrap(), job_path));
    }
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(INSTANCE.to_owned());
    evidence
        .dead_generations
        .insert((INSTANCE.to_owned(), SESSION.to_owned()));
    artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(TOMBSTONE_MS);
    artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    for (path, expected, _) in keys.values() {
        assert_eq!(&fs::read(path).unwrap(), expected);
    }
    assert!(
        keys["matched"].2.is_file(),
        "canonical job lost before the key window closed"
    );
    clock.advance(1000);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    for (case, (path, expected, _)) in keys {
        if matches!(case, "matched" | "proved-without-job") {
            assert!(!path.exists(), "settled {case} key did not expire");
        } else {
            assert_eq!(
                fs::read(path).unwrap(),
                expected,
                "contested {case} key changed"
            );
        }
    }
}

#[test]
fn raw_job_gc_pins_an_unlisted_staged_artifact_owned_by_the_job() {
    let root = TestRoot::new("gc-unlisted-stage");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let requests = instance.join("artifact-requests-v1");
    let jobs = instance.join("jobs");
    let artifacts_dir = instance.join("artifacts-v1");
    for directory in [&requests, &jobs, &artifacts_dir] {
        fs::create_dir_all(directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let artifact_id = "art1_e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5";
    let artifact_path = root.artifact_dir(artifact_id);
    fs::create_dir(&artifact_path).unwrap();
    fs::set_permissions(&artifact_path, fs::Permissions::from_mode(0o700)).unwrap();
    write_private_json(
        &artifact_path.join("staged.json"),
        &json!({
            "version": 1,
            "state": "staging",
            "artifact_id": artifact_id,
            "owner": owner().to_value(),
            "created_unix_ms": now,
            "reserved_bytes": 1,
            "byte_count": 1,
            "format": binary_format(),
        }),
    );
    let job_path = jobs.join(format!("{JOB}.json"));
    // A legacy terminal journal without an artifact_producer marker: the only
    // cross-reference to the staged artifact is the owner recorded in it.
    write_private_json(
        &job_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "updated_unix_ms": now,
        }),
    );
    let request_id = "f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6";
    let request_path = requests.join(format!("{request_id}.json"));
    write_private_json(
        &request_path,
        &json!({
            "version": 1,
            "request_id": request_id,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "created_unix_ms": now,
            "state": "job",
            "job_id": JOB,
        }),
    );
    let sidecar_path = jobs.join(format!("{JOB}.mcp-artifact.json"));
    write_private_json(
        &sidecar_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "artifact": {"artifact_id": artifact_id},
        }),
    );

    let mut evidence = artifacts::MaintenanceEvidence::default();
    // Worker-terminal evidence alone must not delete a staged artifact.
    evidence.terminal_job_owners.insert(owner(), Some(now));

    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(artifact_path.exists(), "{report:?}");
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(artifact_path.exists(), "{report:?}");
    assert!(job_path.exists(), "{report:?}");
    assert!(request_path.exists(), "{report:?}");
    assert!(sidecar_path.exists(), "{report:?}");

    // Once the terminal staging owner is explicitly cleaned, the retained
    // metadata becomes reclaimable in the same age window.
    let store = default_store(&root, clock.clone());
    assert!(
        store
            .cleanup_staging(&owner(), artifact_id, RetireReason::Failed)
            .unwrap()
    );
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!job_path.exists(), "{report:?}");
    assert!(!request_path.exists(), "{report:?}");
    assert!(!sidecar_path.exists(), "{report:?}");
}

#[test]
fn raw_job_gc_pins_unreadable_journal_and_never_treats_it_as_absent() {
    let root = TestRoot::new("gc-unreadable-job");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let requests = instance.join("artifact-requests-v1");
    let jobs = instance.join("jobs");
    for directory in [&requests, &jobs] {
        fs::create_dir_all(directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let job_path = jobs.join(format!("{JOB}.json"));
    fs::write(&job_path, b"{not-json").unwrap();
    fs::set_permissions(&job_path, fs::Permissions::from_mode(0o600)).unwrap();
    let request_id = "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7";
    let request_path = requests.join(format!("{request_id}.json"));
    write_private_json(
        &request_path,
        &json!({
            "version": 1,
            "request_id": request_id,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "created_unix_ms": now,
            "state": "job",
            "job_id": JOB,
        }),
    );
    let sidecar_path = jobs.join(format!("{JOB}.mcp-artifact.json"));
    write_private_json(
        &sidecar_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "artifact": {"artifact_id": "art1_b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8"},
        }),
    );

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_job_owners.insert(owner(), Some(now));
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert_eq!(report.metadata_removed, 0, "{report:?}");
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    // The malformed raw journal is pinned.  Its request/sidecar projections
    // must also stay pinned because the journal is not proof of absence.
    assert!(job_path.exists(), "{report:?}");
    assert!(request_path.exists(), "{report:?}");
    assert!(sidecar_path.exists(), "{report:?}");
    assert_eq!(report.metadata_removed, 0, "{report:?}");
}

#[test]
fn raw_job_gc_pins_while_an_artifact_record_is_unreadable() {
    let root = TestRoot::new("gc-unreadable-artifact");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let jobs = instance.join("jobs");
    fs::create_dir_all(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    let artifact_id = "art1_c9c9c9c9c9c9c9c9c9c9c9c9c9c9c9c9";
    let artifacts_dir = instance.join("artifacts-v1");
    fs::create_dir_all(&artifacts_dir).unwrap();
    fs::set_permissions(&artifacts_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let artifact_path = root.artifact_dir(artifact_id);
    fs::create_dir(&artifact_path).unwrap();
    fs::set_permissions(&artifact_path, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(artifact_path.join("record.json"), b"{not-json").unwrap();
    fs::set_permissions(
        artifact_path.join("record.json"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let job_path = jobs.join(format!("{JOB}.json"));
    write_private_json(
        &job_path,
        &json!({
            "version": 1,
            "job_id": JOB,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "updated_unix_ms": now,
        }),
    );

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.terminal_job_owners.insert(owner(), Some(now));
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(job_path.exists(), "{report:?}");
    assert!(artifact_path.exists(), "{report:?}");
    assert!(
        report.quarantined.iter().any(|id| id == artifact_id),
        "{report:?}"
    );

    // After the contested artifact is removed, the retained job can be
    // reclaimed because its own 24h terminal boundary already elapsed.
    fs::remove_dir_all(&artifact_path).unwrap();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!job_path.exists(), "{report:?}");
}

#[test]
fn single_maintain_pass_retires_expired_ready_and_aged_tombstone() {
    let root = TestRoot::new("advancing-single-pass");
    let now = T0 + 2 * 3_600_000;
    let instance = root.path().join("instances").join(INSTANCE);
    let artifacts_dir = instance.join("artifacts-v1");
    fs::create_dir_all(&artifacts_dir).unwrap();
    fs::set_permissions(&artifacts_dir, fs::Permissions::from_mode(0o700)).unwrap();

    let ready_id = "art1_dadadadadadadadadadadadadadadada";
    let ready_dir = root.artifact_dir(ready_id);
    fs::create_dir(&ready_dir).unwrap();
    fs::set_permissions(&ready_dir, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(ready_dir.join("payload"), b"x").unwrap();
    fs::set_permissions(ready_dir.join("payload"), fs::Permissions::from_mode(0o600)).unwrap();
    let artifact = json!({
        "version": 1,
        "artifact_id": ready_id,
        "owner": owner().to_value(),
        "created_unix_ms": T0,
        "expires_unix_ms": T0 + 3_600_000,
        "byte_count": 1,
        "sha256": sha_hex(b"x"),
        "format": binary_format(),
    });
    write_private_json(
        &ready_dir.join("record.json"),
        &json!({
            "version": 1,
            "state": "ready",
            "artifact": artifact,
            "leases": [],
        }),
    );

    let tombstone_id = "art1_ebebebebebebebebebebebebebebebeb";
    let tombstone_dir = root.artifact_dir(tombstone_id);
    fs::create_dir(&tombstone_dir).unwrap();
    fs::set_permissions(&tombstone_dir, fs::Permissions::from_mode(0o700)).unwrap();
    write_private_json(
        &tombstone_dir.join("record.json"),
        &json!({
            "version": 1,
            "state": "retired",
            "artifact_id": tombstone_id,
            "owner": owner().to_value(),
            "retired_unix_ms": now - 86_400_000,
            "reason": "expired",
        }),
    );

    // No store was opened first: the first maintenance pass itself creates the
    // monotonic windows and must retire/remove on that same pass.
    let clock = Arc::new(AdvancingClock::new(now));
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock,
    )
    .unwrap();
    assert!(report.retention_retired >= 1, "{report:?}");
    assert!(report.tombstones_removed >= 1, "{report:?}");
    assert_eq!(
        read_internal_json(&ready_dir.join("record.json"))["state"],
        "retired"
    );
    assert!(!ready_dir.join("payload").exists());
    assert!(!tombstone_dir.exists());
}

#[test]
fn first_maintenance_sweep_retires_utc_expired_record_with_advancing_monotonic() {
    let root = TestRoot::new("advancing-clock");
    let _ = default_store(&root, Arc::new(ManualClock::new(T0)));
    let artifact_id = "art1_a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = directory.join("payload");
    fs::write(&payload, b"x").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    let artifact = json!({
        "version": 1,
        "artifact_id": artifact_id,
        "owner": owner().to_value(),
        "created_unix_ms": T0,
        "expires_unix_ms": T0 + 3_600_000,
        "byte_count": 1,
        "sha256": sha_hex(b"x"),
        "format": binary_format(),
    });
    write_private_json(
        &directory.join("record.json"),
        &json!({
            "version": 1,
            "state": "ready",
            "artifact": artifact,
            "leases": [],
        }),
    );

    let clock = Arc::new(AdvancingClock::new(T0 + 7_200_000));
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock.clone(),
    )
    .unwrap();
    assert!(report.retention_retired >= 1, "{report:?}");
    let record = read_internal_json(&directory.join("record.json"));
    assert_eq!(record["state"], "retired");
    assert!(!directory.join("payload").exists());

    clock.set_utc(T0 + 7_200_000 + 86_400_001);
    let report = artifacts::maintain_with_clock(
        root.path(),
        &artifacts::MaintenanceEvidence::default(),
        clock,
    )
    .unwrap();
    assert!(report.tombstones_removed >= 1, "{report:?}");
    assert!(!directory.exists());
}

#[test]
fn global_verification_cache_survives_fresh_stores_and_detects_mutation() {
    let root = TestRoot::new("verify-cache");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let bytes = b"verification-cache-payload";
    let artifact = commit(&store, bytes);
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let baseline = artifacts::verification_hash_count_for_tests(&artifact_id);

    // The commit already verified and cached this exact file stamp.
    let (lease, _) = open_lease(&store, &artifact_id);
    assert_eq!(
        read_hex(&store, &artifact_id, &lease, 0, 6)["data_hex"],
        "766572696669"
    );
    let fresh = default_store(&root, clock.clone());
    let opened = fresh
        .dispatch("open_artifact", &open_args(&artifact_id))
        .unwrap();
    let fresh_lease = opened["lease_id"].as_str().unwrap();
    assert_eq!(
        read_hex(&fresh, &artifact_id, fresh_lease, 0, 6)["data_hex"],
        "766572696669"
    );
    assert_eq!(
        artifacts::verification_hash_count_for_tests(&artifact_id),
        baseline,
        "fresh Store objects must reuse the global verification cache"
    );

    let payload = root.artifact_dir(&artifact_id).join("payload");
    let mut mutated = bytes.to_vec();
    mutated[0] ^= 0xff;
    fs::write(&payload, mutated).unwrap();
    let mutated_store = default_store(&root, clock);
    expect_code(
        mutated_store.dispatch("open_artifact", &open_args(&artifact_id)),
        "corrupt",
    );
    assert_eq!(
        artifacts::verification_hash_count_for_tests(&artifact_id),
        baseline + 1,
        "a changed file stamp must force exactly one new full payload hash"
    );
}

#[test]
fn monotonic_live_expiry_ignores_wall_forward_and_backward_leaps() {
    let root = TestRoot::new("monotonic");
    let clock = Arc::new(ManualClock::new_with_monotonic(T0, 0));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"monotonic");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let (lease, expires_utc) = open_lease(&store, &artifact_id);
    assert_eq!(expires_utc, T0 + 300_000);

    // Wall jumps forward and back by days; live monotonic elapsed is still zero.
    clock.set_unix(T0 + 10 * 86_400_000);
    assert_eq!(
        read_hex(&store, &artifact_id, &lease, 0, 1)["data_hex"],
        "6d"
    );
    clock.set_unix(T0 - 10 * 86_400_000);
    assert_eq!(
        read_hex(&store, &artifact_id, &lease, 0, 1)["data_hex"],
        "6d"
    );

    clock.advance_monotonic(299_999);
    assert_eq!(
        read_hex(&store, &artifact_id, &lease, 0, 1)["data_hex"],
        "6d"
    );
    clock.advance_monotonic(2);
    expect_code(
        store.read_artifact(SESSION, &artifact_id, &lease, 0, 1),
        "unavailable",
    );
    expect_code(
        store.renew_artifact(SESSION, &artifact_id, &lease),
        "unavailable",
    );

    // A new lease remains admissible before the one-hour monotonic retention,
    // even while wall time is far in the past.
    let (second, _) = open_lease(&store, &artifact_id);
    assert_eq!(
        read_hex(&store, &artifact_id, &second, 0, 1)["data_hex"],
        "6d"
    );
    clock.set_unix(T0 + 5 * 86_400_000);
    clock.set_monotonic(3_600_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 1, "{report:?}");
    expect_code(
        store.dispatch("open_artifact", &open_args(&artifact_id)),
        "unavailable",
    );

    // Hard cap is monotonic too, independent of the wall clock.
    let hard = commit(&store, b"hardcap");
    let hard_id = hard["artifact_id"].as_str().unwrap().to_owned();
    let (hard_lease, _) = open_lease(&store, &hard_id);
    clock.set_unix(T0 - 100 * 86_400_000);
    clock.advance_monotonic(86_400_000);
    expect_code(
        store.renew_artifact(SESSION, &hard_id, &hard_lease),
        "unavailable",
    );
    expect_code(
        store.dispatch("open_artifact", &open_args(&hard_id)),
        "unavailable",
    );
}

#[test]
fn utc_watermark_prevents_wall_rollback_revival_across_fresh_stores_and_processes() {
    let root = TestRoot::new("utc-watermark");
    let clock = Arc::new(ManualClock::new_with_monotonic(T0, 1_000));
    let store = default_store(&root, clock.clone());
    let artifact = commit(&store, b"watermark");
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    let (lease, _) = open_lease(&store, &artifact_id);

    // Repeated fresh Store objects in the same generation share monotonic
    // state and can use the same lease.
    let second_store = default_store(&root, clock.clone());
    assert_eq!(
        read_hex(&second_store, &artifact_id, &lease, 0, 1)["data_hex"],
        "77"
    );

    // A forward wall leap is persisted, while monotonic live state keeps the
    // artifact and lease usable in this generation.
    clock.set_unix(T0 + 10 * 3_600_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.retired, 0, "{report:?}");
    assert_eq!(
        read_hex(&second_store, &artifact_id, &lease, 0, 1)["data_hex"],
        "77"
    );

    // A later wall rollback must not revive the artifact or lease in a new
    // process that has no monotonic history.
    clock.set_unix(T0 - 10 * 3_600_000);
    let binary = std::env::current_exe().unwrap();
    let result_path = root.path().join("rollback-result.json");
    let status = std::process::Command::new(binary)
        .args([
            "--exact",
            "child_wall_rollback_helper",
            "--ignored",
            "--nocapture",
        ])
        .env("ARTIFACT_CHILD_ROOT", root.path())
        .env("ARTIFACT_CHILD_RESULT", &result_path)
        .env("ARTIFACT_CHILD_ARTIFACT", &artifact_id)
        .env("ARTIFACT_CHILD_LEASE", &lease)
        .env("ARTIFACT_CHILD_UTC", (T0 - 10 * 3_600_000).to_string())
        .status()
        .unwrap();
    assert!(status.success());
    let result: Value = serde_json::from_slice(&fs::read(&result_path).unwrap()).unwrap();
    assert_eq!(result["commit"], "ok", "{result}");
    assert_eq!(result["read"], "unavailable", "{result}");
    assert_eq!(result["renew"], "unavailable", "{result}");
    assert_eq!(result["open"], "unavailable", "{result}");
    assert!(result["retired"].as_u64().unwrap() >= 1, "{result}");

    let after = default_store(&root, clock);
    expect_code(
        after.dispatch("open_artifact", &open_args(&artifact_id)),
        "unavailable",
    );
}

/// Child process used by the wall-rollback recovery test.
#[test]
#[ignore]
fn child_wall_rollback_helper() {
    let Some(root) = std::env::var_os("ARTIFACT_CHILD_ROOT") else {
        return;
    };
    let Some(result_path) = std::env::var_os("ARTIFACT_CHILD_RESULT") else {
        return;
    };
    let artifact_id = std::env::var("ARTIFACT_CHILD_ARTIFACT").unwrap();
    let lease = std::env::var("ARTIFACT_CHILD_LEASE").unwrap();
    let utc = std::env::var("ARTIFACT_CHILD_UTC")
        .unwrap()
        .parse::<u64>()
        .unwrap();
    let store = ArtifactStore::open_with_clock(
        PathBuf::from(root),
        scope(SESSION, PROJECT),
        Arc::new(ManualClock::new_with_monotonic(utc, 0)),
    )
    .unwrap();
    let commit = match store.commit_staged(&owner(), &artifact_id) {
        Ok(_) => "ok",
        Err(error) => error.code(),
    };
    let read = match store.read_artifact(SESSION, &artifact_id, &lease, 0, 1) {
        Ok(_) => "ok",
        Err(error) => error.code(),
    };
    let renew = match store.renew_artifact(SESSION, &artifact_id, &lease) {
        Ok(_) => "ok",
        Err(error) => error.code(),
    };
    let open = match store.dispatch("open_artifact", &open_args(&artifact_id)) {
        Ok(_) => "ok",
        Err(error) => error.code(),
    };
    let retired = store.sweep().unwrap().retired;
    fs::write(
        PathBuf::from(result_path),
        serde_json::to_vec(&json!({
            "commit": commit,
            "read": read,
            "renew": renew,
            "open": open,
            "retired": retired,
        }))
        .unwrap(),
    )
    .unwrap();
}

#[test]
fn ancient_journal_less_stage_is_pinned_until_explicit_terminal_cleanup() {
    let root = TestRoot::new("pinned-journal-less");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock.clone());
    let artifact_id = "art1_12121212121212121212121212121212";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let part = directory.join("payload.part");
    fs::write(&part, b"contested").unwrap();
    fs::set_permissions(&part, fs::Permissions::from_mode(0o600)).unwrap();

    clock.advance(10 * 365 * 86_400_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == artifact_id));
    assert!(directory.exists());
    expect_code(
        store.dispatch("open_artifact", &open_args(artifact_id)),
        "unavailable",
    );

    // retire_artifact is not evidence for a journal-less directory.
    store
        .retire_artifact(artifact_id, RetireReason::Failed)
        .unwrap();
    assert!(directory.exists());

    // Expired is valid authoritative terminal-job evidence, even though
    // elapsed age alone never deletes a stage.
    assert!(
        store
            .cleanup_staging(&owner(), artifact_id, RetireReason::Expired)
            .unwrap()
    );
    assert!(!directory.exists());
}

#[test]
fn ancient_owned_stage_keeps_quota_until_terminal_cleanup_and_never_commits() {
    let root = TestRoot::new("pinned-owned-stage");
    let clock = Arc::new(ManualClock::new(T0));
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 12,
        max_artifacts: 4,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock.clone())
            .unwrap();
    let artifact_id = "art1_34343434343434343434343434343434";
    let bytes = b"staged";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = directory.join("payload");
    fs::write(&payload, bytes).unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    let staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": artifact_id,
        "owner": owner().to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 6,
        "byte_count": 6,
        "format": binary_format(),
        "expected_sha256": sha_hex(bytes),
    });
    let staged_path = directory.join("staged.json");
    fs::write(&staged_path, serde_json::to_vec(&staged).unwrap()).unwrap();
    fs::set_permissions(&staged_path, fs::Permissions::from_mode(0o600)).unwrap();

    clock.advance(10 * 365 * 86_400_000);
    let report = store.sweep().unwrap();
    assert_eq!(report.removed, 0, "{report:?}");
    assert!(report.pending_cleanup.iter().any(|id| id == artifact_id));
    assert!(directory.exists());
    // The six reserved bytes remain charged.
    let held = store.begin_staging(&owner(), 6).unwrap();
    expect_code(store.begin_staging(&owner(), 1), "quota");
    held.abort().unwrap();

    // Terminal cancellation removes it; it can never become ready.
    assert!(
        store
            .cleanup_staging(&owner(), artifact_id, RetireReason::Cancelled)
            .unwrap()
    );
    assert!(!directory.exists());
    expect_code(store.commit_staged(&owner(), artifact_id), "unavailable");
    let freed = store.begin_staging(&owner(), 6).unwrap();
    freed.abort().unwrap();

    // A different stage past its UTC deadline is not published by commit.
    let late_id = "art1_56565656565656565656565656565656";
    let late_dir = root.artifact_dir(late_id);
    fs::create_dir(&late_dir).unwrap();
    fs::set_permissions(&late_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let late_payload = late_dir.join("payload");
    fs::write(&late_payload, b"late").unwrap();
    fs::set_permissions(&late_payload, fs::Permissions::from_mode(0o600)).unwrap();
    let mut late = staged.clone();
    late["artifact_id"] = json!(late_id);
    late["reserved_bytes"] = json!(4);
    late["byte_count"] = json!(4);
    late["expected_sha256"] = json!(sha_hex(b"late"));
    let late_staged = late_dir.join("staged.json");
    fs::write(&late_staged, serde_json::to_vec(&late).unwrap()).unwrap();
    fs::set_permissions(&late_staged, fs::Permissions::from_mode(0o600)).unwrap();
    expect_code(store.commit_staged(&owner(), late_id), "deadline");
    assert!(!late_dir.join("record.json").exists());
    assert!(
        store
            .cleanup_staging(&owner(), late_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(!late_dir.exists());
}

#[test]
fn sweep_and_commit_ignore_serialized_paths_and_preserve_external_files() {
    let root = TestRoot::new("serialized-paths");
    let clock = Arc::new(ManualClock::new(T0));
    let store = default_store(&root, clock);
    let sentinel_bytes = b"serialized paths must never be followed";
    let sentinel = root.sentinel(sentinel_bytes);
    let sentinel_text = sentinel.to_str().unwrap();

    let artifact_id = "art1_78787878787878787878787878787878";
    let directory = root.artifact_dir(artifact_id);
    fs::create_dir(&directory).unwrap();
    fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = directory.join("payload");
    fs::write(&payload, b"safe").unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o600)).unwrap();
    let staged = json!({
        "version": 1,
        "state": "staging",
        "artifact_id": artifact_id,
        "owner": owner().to_value(),
        "created_unix_ms": T0,
        "reserved_bytes": 4,
        "byte_count": 4,
        "format": binary_format(),
        "path": sentinel_text,
        "payload_path": sentinel_text,
        "source_path": sentinel_text,
    });
    let staged_path = directory.join("staged.json");
    fs::write(&staged_path, serde_json::to_vec(&staged).unwrap()).unwrap();
    fs::set_permissions(&staged_path, fs::Permissions::from_mode(0o600)).unwrap();
    let artifact = store.commit_staged(&owner(), artifact_id).unwrap();
    assert_eq!(artifact["sha256"], sha_hex(b"safe"));
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);

    // A malformed serialized record with path fields is quarantined, never
    // followed or removed.
    let malformed_id = "art1_9a9a9a9a9a9a9a9a9a9a9a9a9a9a9a9a";
    let malformed_dir = root.artifact_dir(malformed_id);
    fs::create_dir(&malformed_dir).unwrap();
    fs::set_permissions(&malformed_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let malformed = json!({
        "version": 1,
        "state": "ready",
        "path": sentinel_text,
        "payload_path": sentinel_text,
        "artifact": {
            "artifact_id": malformed_id,
            "owner": owner().to_value(),
            "payload": sentinel_text,
        }
    });
    let malformed_record = malformed_dir.join("record.json");
    fs::write(&malformed_record, serde_json::to_vec(&malformed).unwrap()).unwrap();
    fs::set_permissions(&malformed_record, fs::Permissions::from_mode(0o600)).unwrap();
    let report = store.sweep().unwrap();
    assert!(report.quarantined.iter().any(|id| id == malformed_id));
    assert!(malformed_dir.exists());
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);

    // Both routine and explicit cleanup pin a directory with a substituted
    // payload entry; removal can be retried after the conflict is resolved.
    let linked_id = "art1_bcbcbcbcbcbcbcbcbcbcbcbcbcbcbcbc";
    let linked_dir = root.artifact_dir(linked_id);
    fs::create_dir(&linked_dir).unwrap();
    fs::set_permissions(&linked_dir, fs::Permissions::from_mode(0o700)).unwrap();
    symlink(&sentinel, linked_dir.join("payload.part")).unwrap();
    let report = store.sweep().unwrap();
    assert!(report.pending_cleanup.iter().any(|id| id == linked_id));
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);
    assert!(
        !store
            .cleanup_staging(&owner(), linked_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(linked_dir.join("payload.part").is_symlink());
    fs::remove_file(linked_dir.join("payload.part")).unwrap();
    assert!(
        store
            .cleanup_staging(&owner(), linked_id, RetireReason::Failed)
            .unwrap()
    );
    assert!(!linked_dir.exists());
    assert_eq!(fs::read(&sentinel).unwrap(), sentinel_bytes);
}

#[test]
fn disk_full_append_leaves_no_ready_artifact() {
    let root = TestRoot::new("disk-full");
    let binary = std::env::current_exe().unwrap();
    let result_path = root.path().join("disk-full-result");
    // The child lowers `RLIMIT_FSIZE` to 512 bytes.  Capturing its stdio in
    // pipes keeps the libtest harness from writing its own report to an
    // inherited (and already large) log file under that limit.  The assertion
    // on success and the exact error code is unchanged.
    let output = std::process::Command::new(binary)
        .args([
            "--exact",
            "child_disk_full_helper",
            "--ignored",
            "--nocapture",
        ])
        .env("ARTIFACT_CHILD_ROOT", root.path())
        .env("ARTIFACT_CHILD_RESULT", &result_path)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "disk-full child failed: {} stderr={}",
        output.status,
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(fs::read_to_string(&result_path).unwrap(), "io");

    let store = default_store(&root, Arc::new(ManualClock::new(T0)));
    let report = store.sweep().unwrap();
    assert_eq!(report.inspected, 0, "{report:?}");
    // Only the private instance lock and clock watermark may remain.
    let entries: Vec<String> = fs::read_dir(root.store_path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        entries
            .iter()
            .all(|name| name == "instance.lock" || name == "clock.json"),
        "unexpected surviving entries: {entries:?}"
    );
}

/// Child process used by `disk_full_append_leaves_no_ready_artifact`.
#[test]
#[ignore]
fn child_disk_full_helper() {
    let Some(root) = std::env::var_os("ARTIFACT_CHILD_ROOT") else {
        return;
    };
    let Some(result_path) = std::env::var_os("ARTIFACT_CHILD_RESULT") else {
        return;
    };
    let limit = libc::rlimit {
        rlim_cur: 512,
        rlim_max: 512,
    };
    unsafe {
        libc::signal(libc::SIGXFSZ, libc::SIG_IGN);
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &limit), 0);
    }
    let store = ArtifactStore::open_with_clock(
        PathBuf::from(root),
        scope(SESSION, PROJECT),
        Arc::new(ManualClock::new(T0)),
    )
    .unwrap();
    let mut writer = store.begin_staging(&owner(), 4_096).unwrap();
    let outcome = match writer.append(&vec![7u8; 4_096]) {
        Ok(()) => "ok",
        Err(error) => error.code(),
    };
    fs::write(PathBuf::from(result_path), outcome).unwrap();
    drop(writer);
}

#[test]
fn cross_process_admission_serializes_the_last_available_reservation() {
    let root = TestRoot::new("cross-process");
    let clock = Arc::new(ManualClock::new(T0));
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 12,
        max_artifacts: 8,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock).unwrap();
    let held = store.begin_staging(&owner(), 6).unwrap();

    let binary = std::env::current_exe().unwrap();
    let mut children = Vec::new();
    for index in 0..2 {
        let result_path = root.path().join(format!("child-result-{index}"));
        let child = std::process::Command::new(&binary)
            .args([
                "--exact",
                "child_reserve_helper",
                "--ignored",
                "--nocapture",
            ])
            .env("ARTIFACT_CHILD_ROOT", root.path())
            .env("ARTIFACT_CHILD_RESULT", &result_path)
            .spawn()
            .unwrap();
        children.push((child, result_path));
    }
    // Wait until both children have attempted admission while the parent still
    // owns one producer slot.  Then release the children.
    for (_, result_path) in &children {
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while !result_path.exists() {
            assert!(std::time::Instant::now() < deadline, "child did not start");
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    for (_, result_path) in &children {
        fs::write(result_path.with_extension("release"), b"go").unwrap();
    }
    for (mut child, result_path) in children {
        assert!(child.wait().unwrap().success());
        let outcome = fs::read_to_string(&result_path).unwrap();
        assert!(
            outcome == "ok" || outcome == "quota",
            "unexpected child outcome {outcome}"
        );
    }
    held.abort().unwrap();
    let mut outcomes: Vec<String> = (0..2)
        .map(|index| fs::read_to_string(root.path().join(format!("child-result-{index}"))).unwrap())
        .collect();
    outcomes.sort();
    assert_eq!(outcomes, vec!["ok".to_owned(), "quota".to_owned()]);
}

/// Child process used by `cross_process_admission_serializes_the_last_available_reservation`.
/// It is ignored during normal test runs and is started with `--exact`.
#[test]
#[ignore]
fn child_reserve_helper() {
    let Some(root) = std::env::var_os("ARTIFACT_CHILD_ROOT") else {
        return;
    };
    let Some(result_path) = std::env::var_os("ARTIFACT_CHILD_RESULT") else {
        return;
    };
    let config = StoreConfig {
        max_payload_bytes: 10,
        instance_capacity_bytes: 12,
        max_artifacts: 8,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 10_000,
        lease_ms: 1_000,
        hard_lease_cap_ms: 20_000,
        tombstone_ms: 1_000,
        staging_ttl_ms: 10_000,
    };
    let store = ArtifactStore::open_with(
        PathBuf::from(root),
        scope(SESSION, PROJECT),
        config,
        Arc::new(ManualClock::new(T0)),
    )
    .unwrap();
    let outcome = match store.begin_staging(&owner(), 6) {
        Ok(writer) => {
            fs::write(PathBuf::from(&result_path), b"ok").unwrap();
            let release = PathBuf::from(&result_path).with_extension("release");
            let deadline = std::time::Instant::now() + Duration::from_secs(10);
            while !release.exists() {
                assert!(
                    std::time::Instant::now() < deadline,
                    "parent did not release the child"
                );
                std::thread::sleep(Duration::from_millis(10));
            }
            writer.abort().unwrap();
            return;
        }
        Err(error) => error.code().to_owned(),
    };
    fs::write(PathBuf::from(result_path), outcome).unwrap();
    let _ = fs::write(
        PathBuf::from(std::env::var_os("ARTIFACT_CHILD_RESULT").unwrap()).with_extension("release"),
        b"go",
    );
}

#[test]
fn recreated_empty_store_does_not_inherit_cached_clock_state() {
    let root = TestRoot::new("recreated-clock-root");
    let store = default_store(&root, Arc::new(ManualClock::new_with_monotonic(T0, 1_000)));
    commit(&store, b"old store");
    drop(store);

    // Keep the directory inode but clear the store to reproduce the cache
    // identity collision that occurs when Linux reuses a deleted inode.
    let directory = root.store_path();
    for entry in fs::read_dir(&directory).unwrap() {
        let entry = entry.unwrap();
        if entry.file_type().unwrap().is_dir() {
            fs::remove_dir_all(entry.path()).unwrap();
        } else {
            fs::remove_file(entry.path()).unwrap();
        }
    }

    let store = default_store(&root, Arc::new(ManualClock::new(T0)));
    let artifact = commit(&store, b"new store");
    let id = artifact["artifact_id"].as_str().unwrap();
    let record = read_internal_json(&root.artifact_dir(id).join("record.json"));
    assert_eq!(record["artifact"]["created_unix_ms"].as_u64(), Some(T0));
}

/// Deterministic seeding often opens several stores for one root with
/// independent injected clocks. A later seed may intentionally represent an
/// earlier wall time than a previous seed. Because the process-global UTC state
/// is keyed only by store root, the forward watermark from the first seed must
/// not clamp the second seed's independent monotonic timeline; otherwise an
/// artifact retired 24h in the past is recorded as retired only minutes ago and
/// its tombstone is retained forever. Production `SystemClock` has a single
/// process-wide monotonic origin, so real rollback protection is unaffected
/// (see `utc_watermark_prevents_wall_rollback_revival_across_fresh_stores_and_processes`).
#[test]
fn independent_injected_clock_sources_do_not_share_a_forward_watermark() {
    let root = TestRoot::new("clock-sources");
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let seed = |base: u64, retire: bool| -> String {
        let store = ArtifactStore::open_with_clock(
            root.path(),
            scope(SESSION, PROJECT),
            Arc::new(ManualClock::new(base)),
        )
        .unwrap();
        let artifact = store.commit(&owner(), binary_format(), b"payload").unwrap();
        let id = artifact["artifact_id"].as_str().unwrap().to_owned();
        if retire {
            store.retire_artifact(&id, RetireReason::Expired).unwrap();
        }
        id
    };
    let expired = seed(now - 3_600_000 - 5_000, false);
    let tombstone = seed(now - 86_400_000 - 5_000, true);

    let expired_record = read_internal_json(&root.artifact_dir(&expired).join("record.json"));
    assert_eq!(
        expired_record["artifact"]["created_unix_ms"].as_u64(),
        Some(now - 3_600_000 - 5_000)
    );
    let tombstone_record = read_internal_json(&root.artifact_dir(&tombstone).join("record.json"));
    let retired = tombstone_record["retired_unix_ms"].as_u64().unwrap();
    assert_eq!(retired, now - 86_400_000 - 5_000);
    assert!(now.saturating_sub(retired) > 86_400_000);
}

/// A wall-clock rollback on the *same* monotonic timeline (for example a
/// recovered process that reuses the cached monotonic state) must still be
/// clamped by the persisted forward watermark. Only a different monotonic
/// source clears the clamp.
#[test]
fn same_monotonic_timeline_rollback_still_uses_the_forward_watermark() {
    let root = TestRoot::new("clock-same-timeline");
    let first = Arc::new(ManualClock::new_with_monotonic(T0, 1_000));
    let store = default_store(&root, first.clone());
    let _artifact = commit(&store, b"watermark");
    // Observe and persist a forward wall sample while monotonic stays live.
    first.set_unix(T0 + 10 * 3_600_000);
    store.sweep().unwrap();

    // A fresh store on the same monotonic timeline but a rolled-back wall
    // clock must not be allowed to write timestamps behind the watermark.
    let rolled_back = ArtifactStore::open_with_clock(
        root.path(),
        scope(SESSION, PROJECT),
        Arc::new(ManualClock::new_with_monotonic(T0 - 10 * 3_600_000, 2_000)),
    )
    .unwrap();
    let second = rolled_back
        .commit(&owner(), binary_format(), b"second")
        .unwrap();
    let second_id = second["artifact_id"].as_str().unwrap();
    let record = read_internal_json(&root.artifact_dir(second_id).join("record.json"));
    let created = record["artifact"]["created_unix_ms"].as_u64().unwrap();
    assert!(
        created >= T0 + 10 * 3_600_000,
        "same-timeline rollback must be clamped to the persisted watermark, got {created}"
    );
}

#[test]
fn worker_cleanup_accepts_exact_waveform_temp_and_uses_request_owner_after_24h() {
    let root = TestRoot::new("worker-waveform-temp");
    let now = T0;
    let clock = Arc::new(ManualClock::new(now));
    let instance = root.path().join("instances").join(INSTANCE);
    let workers = instance.join("artifact-workers-v1");
    fs::create_dir_all(&workers).unwrap();
    fs::set_permissions(&workers, fs::Permissions::from_mode(0o700)).unwrap();
    let write_worker = |job: &str, unknown: bool| {
        let directory = workers.join(job);
        fs::create_dir(&directory).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
        for name in [
            ".worker.lock",
            "worker.sh",
            "worker.ps1",
            "worker.pid",
            "worker.pid.part",
            "worker.exit",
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
            let path = directory.join(name);
            if name == "worker.exit" {
                fs::write(&path, b"0\n").unwrap();
            } else if name == ".worker.lock" {
                fs::write(&path, b"").unwrap();
            } else {
                fs::write(&path, b"worker\n").unwrap();
            }
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        }
        // There is deliberately no raw job journal: the worker's own request
        // owner is the only validated session evidence.
        write_private_json(
            &directory.join("request.json"),
            &json!({
                "protocol": 1,
                "event": "capture",
                "owner": Owner::new(INSTANCE, SESSION, PROJECT, job).unwrap().to_value(),
                "mode": "artifact",
                "encoding": "interleaved_f64le",
                "frames": 1,
                "sample_rate_hz": 8_000,
                "channels": 1,
                "bins": 1,
                "source": {"kind": "fixture"},
                "start_seconds": 0.0,
                "revision": "fixture",
            }),
        );
        if unknown {
            let path = directory.join("mystery.bin");
            fs::write(&path, b"unknown\n").unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        }
    };
    write_worker(JOB, false);
    let pinned_job = format!("{INSTANCE}-99999999999999999999999999999999");
    write_worker(&pinned_job, true);

    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence
        .dead_generations
        .insert((INSTANCE.to_owned(), SESSION.to_owned()));
    evidence
        .dead_generation_unix_ms
        .insert((INSTANCE.to_owned(), SESSION.to_owned()), now);

    let before = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(workers.join(JOB).is_dir(), "{before:?}");
    assert_eq!(before.workers_cleaned, 0, "{before:?}");

    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !workers.join(JOB).exists(),
        "exact .waveform.part.tmp worker was not reclaimed: {after:?}"
    );
    assert!(
        workers.join(&pinned_job).join("mystery.bin").exists(),
        "unknown worker file was removed"
    );
}

#[test]
fn maintenance_journal_stays_bounded_with_thousands_of_terminal_jobs() {
    let root = TestRoot::new("journal-bounded");
    let clock = Arc::new(ManualClock::new(T0));
    let jobs = root.path().join("instances").join(INSTANCE).join("jobs");
    fs::create_dir_all(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    for index in 0..5_000u64 {
        let job = format!("{INSTANCE}-{index:032x}");
        write_private_json(
            &jobs.join(format!("{job}.json")),
            &json!({
                "job_id": job,
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "project_id": PROJECT,
                "state": "completed",
                "created_unix_ms": T0,
                "updated_unix_ms": T0,
                "log": "",
                "log_truncated": false,
                "wire_version": 1,
            }),
        );
    }
    let evidence = artifacts::MaintenanceEvidence::default();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert_eq!(report.metadata_removed, 0, "{report:?}");
    let journal = root
        .path()
        .join("instances")
        .join(INSTANCE)
        .join("artifact-maintenance-v1.json");
    assert!(journal.is_file(), "maintenance journal was not created");
    assert!(
        fs::metadata(&journal).unwrap().len() <= 1_048_576,
        "maintenance journal exceeded its normal bound: {} bytes",
        fs::metadata(&journal).unwrap().len()
    );

    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(report.metadata_removed > 0, "{report:?}");
    assert!(
        fs::metadata(&journal).unwrap().len() <= 1_048_576,
        "compacted journal regrew past its bound"
    );
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert_eq!(
        fs::read_dir(&jobs).unwrap().count(),
        0,
        "terminal jobs never drained: {report:?}"
    );
}

#[test]
fn direct_dispatch_offset_above_config_max_is_typed_range() {
    let root = TestRoot::new("offset-range");
    let clock = Arc::new(ManualClock::new(T0));
    let config = StoreConfig {
        max_payload_bytes: 16,
        instance_capacity_bytes: 64,
        max_artifacts: 4,
        max_active_producers: 2,
        max_leases_per_artifact: 4,
        max_read_bytes: 16,
        retention_ms: 3_600_000,
        lease_ms: 300_000,
        hard_lease_cap_ms: 86_400_000,
        tombstone_ms: 86_400_000,
        staging_ttl_ms: 86_400_000,
    };
    let store =
        ArtifactStore::open_with(root.path(), scope(SESSION, PROJECT), config, clock).unwrap();
    let bytes = vec![7u8; 16];
    let artifact = store.commit(&owner(), binary_format(), &bytes).unwrap();
    let artifact_id = artifact["artifact_id"].as_str().unwrap();
    let (lease, _) = open_lease(&store, artifact_id);

    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, &lease, 17, 1)),
        "range",
    );
    expect_code(
        store.read_artifact(SESSION, artifact_id, &lease, 17, 1),
        "range",
    );
    expect_code(
        store.dispatch("read_artifact", &read_args(artifact_id, &lease, 0, 17)),
        "limit",
    );
    // The exact end offset is a valid empty EOF read.
    assert_eq!(read_hex(&store, artifact_id, &lease, 16, 1)["data_hex"], "");
}

#[test]
fn job_gc_reads_large_valid_journal_and_pins_a_record_over_two_mib() {
    let root = TestRoot::new("large-jobs");
    let clock = Arc::new(ManualClock::new(T0));
    let jobs = root.path().join("instances").join(INSTANCE).join("jobs");
    fs::create_dir_all(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    let valid_job = format!("{INSTANCE}-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
    let huge_job = format!("{INSTANCE}-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
    for (job, log) in [
        (&valid_job, "x".repeat(128 * 1024)),
        (&huge_job, "y".repeat(2 * 1024 * 1024 + 1)),
    ] {
        write_private_json(
            &jobs.join(format!("{job}.json")),
            &json!({
                "job_id": job,
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "project_id": PROJECT,
                "state": "completed",
                "created_unix_ms": T0,
                "updated_unix_ms": T0,
                "log": log,
                "log_truncated": false,
                "wire_version": 1,
            }),
        );
    }
    let evidence = artifacts::MaintenanceEvidence::default();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert_eq!(report.metadata_removed, 0, "{report:?}");
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !jobs.join(format!("{valid_job}.json")).exists(),
        "128 KiB valid job was not read/reclaimed: {report:?}"
    );
    assert!(
        jobs.join(format!("{huge_job}.json")).exists(),
        "over-2 MiB job must stay pinned as unreadable"
    );
}

#[test]
fn confirmed_dead_settled_instance_registry_and_proof_are_removed_after_24h() {
    let root = TestRoot::new("dead-instance");
    let live_instance = "dddddddddddddddddddddddddddddddd";
    let dead_instance = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
    let instances = root.path().join("instances");
    fs::create_dir_all(&instances).unwrap();
    fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
    let write_registry = |instance: &str| {
        write_private_json(
            &instances.join(format!("{instance}.json")),
            &json!({
                "version": 1,
                "instance_id": instance,
                "session_id": SESSION,
                "heartbeat_unix_ms": T0,
            }),
        );
    };
    let write_proof = |instance: &str| {
        let directory = instances.join(instance).join("retired-generations-v1");
        fs::create_dir_all(&directory).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).unwrap();
        write_private_json(
            &directory.join(format!("{SESSION}.json")),
            &json!({
                "version": 1,
                "instance_id": instance,
                "session_id": SESSION,
                "process_id": "4242",
                "process_start": "fixture-start",
                "process_start_kind": "posix-ps-start",
                "retired_unix_ms": T0,
                "writes_stopped": true,
                "reason": "bridge_replaced",
            }),
        );
    };
    for instance in [live_instance, dead_instance] {
        write_registry(instance);
        write_proof(instance);
    }
    // A settled artifact root may retain only exact store control files.
    let artifact_root = instances.join(dead_instance).join("artifacts-v1");
    fs::create_dir_all(&artifact_root).unwrap();
    fs::set_permissions(&artifact_root, fs::Permissions::from_mode(0o700)).unwrap();
    for name in ["instance.lock", "clock.json"] {
        let path = artifact_root.join(name);
        fs::write(&path, b"{}\n").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    }
    let unknown_instance = "ffffffffffffffffffffffffffffffff";
    write_registry(unknown_instance);
    let foreign = instances.join(unknown_instance).join("foreign.bin");
    fs::create_dir_all(instances.join(unknown_instance)).unwrap();
    fs::write(&foreign, b"unknown\n").unwrap();
    fs::set_permissions(&foreign, fs::Permissions::from_mode(0o600)).unwrap();
    let unknown_artifact = instances
        .join(unknown_instance)
        .join("artifacts-v1")
        .join("mystery.bin");
    fs::create_dir_all(unknown_artifact.parent().unwrap()).unwrap();
    fs::write(&unknown_artifact, b"unknown\n").unwrap();
    fs::set_permissions(&unknown_artifact, fs::Permissions::from_mode(0o600)).unwrap();

    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    for instance in [dead_instance, unknown_instance] {
        evidence.dead_instances.insert(instance.to_owned());
        evidence
            .dead_instance_unix_ms
            .insert(instance.to_owned(), T0);
    }
    let before = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(instances.join(dead_instance).is_dir(), "{before:?}");

    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !instances.join(dead_instance).exists(),
        "settled dead instance was not removed: {after:?}"
    );
    assert!(
        !instances.join(format!("{dead_instance}.json")).exists(),
        "dead instance registry was not removed: {after:?}"
    );
    assert!(
        !instances
            .join(dead_instance)
            .join("retired-generations-v1")
            .join(format!("{SESSION}.json"))
            .exists(),
        "dead instance retirement proof was not removed"
    );
    assert!(foreign.exists(), "unknown instance content was removed");
    assert!(
        unknown_artifact.exists(),
        "unknown artifact-root content was removed"
    );
    assert!(
        instances.join(unknown_instance).is_dir(),
        "unknown instance tree was removed"
    );
    assert!(
        instances.join(live_instance).is_dir()
            && instances.join(format!("{live_instance}.json")).is_file(),
        "live instance was removed"
    );
}

#[test]
fn pinned_journal_saturation_does_not_starve_a_new_eligible_job() {
    let root = TestRoot::new("journal-fairness");
    let clock = Arc::new(ManualClock::new(T0));
    let instance = root.path().join("instances").join(INSTANCE);
    let jobs = instance.join("jobs");
    fs::create_dir_all(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();

    // A full cap of old, permanently-pinned (unreadable) job records.
    let mut first_observed = serde_json::Map::new();
    for index in 0..4_096u64 {
        let job = format!("{INSTANCE}-{index:032x}");
        let path = jobs.join(format!("{job}.json"));
        fs::write(&path, b"{not-json").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        first_observed.insert(format!("job:{job}"), json!(T0.saturating_sub(86_400_000)));
    }
    write_private_json(
        &instance.join("artifact-maintenance-v1.json"),
        &json!({"version": 1, "first_observed": first_observed}),
    );

    // One new valid terminal job whose 24h window starts now.
    let new_job = format!("{INSTANCE}-ffffffffffffffffffffffffffffffff");
    write_private_json(
        &jobs.join(format!("{new_job}.json")),
        &json!({
            "job_id": new_job,
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "created_unix_ms": T0,
            "updated_unix_ms": T0,
            "log": "",
            "log_truncated": false,
            "wire_version": 1,
        }),
    );
    let evidence = artifacts::MaintenanceEvidence::default();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(jobs.join(format!("{new_job}.json")).exists(), "{report:?}");
    let journal = instance.join("artifact-maintenance-v1.json");
    assert!(fs::metadata(&journal).unwrap().len() <= 1_048_576);
    let value = read_internal_json(&journal);
    assert!(
        value["first_observed"].as_object().unwrap().len() <= 4_096,
        "journal map exceeded its cap"
    );

    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !jobs.join(format!("{new_job}.json")).exists(),
        "a full cap of older pinned deadlines starved the new eligible job: {report:?}"
    );
    // The old pinned bytes must remain untouched and the map must stay capped.
    assert_eq!(
        fs::read(jobs.join(format!("{INSTANCE}-{:032x}.json", 0))).unwrap(),
        b"{not-json"
    );
    let value = read_internal_json(&journal);
    assert!(
        value["first_observed"].as_object().unwrap().len() <= 4_096,
        "journal map exceeded its cap"
    );
}

fn write_instance_registry(root: &TestRoot, instance: &str, session: &str) {
    let instances = root.path().join("instances");
    fs::create_dir_all(&instances).unwrap();
    fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
    write_private_json(
        &instances.join(format!("{instance}.json")),
        &json!({
            "version": 1,
            "instance_id": instance,
            "session_id": session,
            "heartbeat_unix_ms": T0,
        }),
    );
}

#[test]
fn dead_instance_tombstone_retries_both_partial_removal_windows() {
    let instance = "abababababababababababababababab";
    let root = TestRoot::new("dead-retry-tree-gone");
    write_instance_registry(&root, instance, SESSION);
    fs::create_dir_all(root.path().join("instances").join(instance)).unwrap();
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(instance.to_owned());
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    let tombstone = root
        .path()
        .join("instances")
        .join(format!("{instance}.maintenance-dead.json"));
    assert!(
        tombstone.is_file(),
        "external tombstone was not written: {first:?}"
    );
    assert!(root.path().join("instances").join(instance).is_dir());
    assert!(
        root.path()
            .join("instances")
            .join(format!("{instance}.json"))
            .is_file()
    );

    // Simulate the tree unlink succeeding but the registry unlink failing.
    fs::remove_dir_all(root.path().join("instances").join(instance)).unwrap();
    clock.advance(86_400_001);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !root
            .path()
            .join("instances")
            .join(format!("{instance}.json"))
            .exists(),
        "manifest-only dead registry was not retried"
    );
    assert!(
        !tombstone.exists(),
        "tombstone was not retired after success"
    );

    // Registry unlink succeeds but the tree remains: tombstone allows retry.
    let instance = "acacacacacacacacacacacacacacacac";
    let root = TestRoot::new("dead-retry-registry-gone");
    write_instance_registry(&root, instance, SESSION);
    let tree = root.path().join("instances").join(instance);
    fs::create_dir_all(&tree).unwrap();
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(instance.to_owned());
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    let tombstone = root
        .path()
        .join("instances")
        .join(format!("{instance}.maintenance-dead.json"));
    assert!(tombstone.is_file(), "{first:?}");
    fs::remove_file(
        root.path()
            .join("instances")
            .join(format!("{instance}.json")),
    )
    .unwrap();
    clock.advance(86_400_001);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(!tree.exists(), "tree-only dead cleanup was not retried");
    assert!(!tombstone.exists());

    // Real injected unlink failure: after the tree contents are removed, the
    // parent directory is unwritable so the final instance rmdir fails.  The
    // registry must remain until a later sweep succeeds.
    let instance = "b4b4b4b4b4b4b4b4b4b4b4b4b4b4b4b4";
    let root = TestRoot::new("dead-retry-injected");
    write_instance_registry(&root, instance, SESSION);
    let instances = root.path().join("instances");
    let tree = instances.join(instance);
    fs::create_dir_all(&tree).unwrap();
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    evidence.dead_instances.insert(instance.to_owned());
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    let tombstone = instances.join(format!("{instance}.maintenance-dead.json"));
    let registry = instances.join(format!("{instance}.json"));
    assert!(tombstone.is_file());
    clock.advance(86_400_001);
    fs::set_permissions(&instances, fs::Permissions::from_mode(0o500)).unwrap();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        tree.is_dir(),
        "injected rmdir failure unexpectedly removed the tree: {report:?}"
    );
    assert!(
        registry.is_file(),
        "registry was removed before tree success"
    );
    assert!(tombstone.is_file(), "tombstone was lost on failure");
    fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !tree.exists(),
        "retry after injected failure did not finish: {report:?}"
    );
    assert!(!registry.exists());
    assert!(!tombstone.exists());
}

#[test]
fn manifest_only_dead_registry_uses_external_first_observation_not_invented_death() {
    let instance = "adadadadadadadadadadadadadadadad";
    let root = TestRoot::new("dead-manifest-only");
    write_instance_registry(&root, instance, SESSION);
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    // Production leaves the death time empty.
    evidence.dead_instances.insert(instance.to_owned());
    let registry = root
        .path()
        .join("instances")
        .join(format!("{instance}.json"));
    let tombstone = root
        .path()
        .join("instances")
        .join(format!("{instance}.maintenance-dead.json"));
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        registry.is_file(),
        "registry was removed before retention: {first:?}"
    );
    assert!(tombstone.is_file(), "first observation was not persisted");
    clock.advance(86_399_999);
    let second = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        registry.is_file(),
        "registry was removed before a full 24h observation: {second:?}"
    );
    clock.advance(2);
    artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        !registry.exists(),
        "aged manifest-only registry was not removed"
    );
    assert!(!tombstone.exists(), "tombstone was not removed");
}

#[test]
fn dead_instance_unknown_or_malformed_or_live_state_pins() {
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();

    // Unknown root content pins even with a valid tombstone.
    let unknown = "aeaeaeaeaeaeaeaeaeaeaeaeaeaeaeae";
    let root = TestRoot::new("dead-unknown-pin");
    write_instance_registry(&root, unknown, SESSION);
    let tree = root.path().join("instances").join(unknown);
    fs::create_dir_all(&tree).unwrap();
    fs::write(tree.join("foreign.bin"), b"unknown\n").unwrap();
    evidence.dead_instances.insert(unknown.to_owned());
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(86_400_001);
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(tree.is_dir(), "unknown content was removed: {report:?}");
    assert!(
        root.path()
            .join("instances")
            .join(format!("{unknown}.json"))
            .is_file()
    );

    // Malformed external tombstone pins rather than inventing a deadline.
    let malformed = "afafafafafafafafafafafafafafafaf";
    let root = TestRoot::new("dead-malformed-tombstone");
    write_instance_registry(&root, malformed, SESSION);
    fs::create_dir_all(root.path().join("instances").join(malformed)).unwrap();
    write_private_json(
        &root
            .path()
            .join("instances")
            .join(format!("{malformed}.maintenance-dead.json")),
        &json!({"broken": true}),
    );
    evidence.dead_instances.insert(malformed.to_owned());
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        root.path().join("instances").join(malformed).is_dir(),
        "malformed tombstone removed evidence: {report:?}"
    );

    // A live/unknown registry is never removed just because a tome says so.
    let live = "b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0";
    let root = TestRoot::new("dead-live-pin");
    write_instance_registry(&root, live, SESSION);
    fs::create_dir_all(root.path().join("instances").join(live)).unwrap();
    let report = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        root.path().join("instances").join(live).is_dir()
            && root
                .path()
                .join("instances")
                .join(format!("{live}.json"))
                .is_file(),
        "live instance was removed: {report:?}"
    );
}

#[test]
fn dead_instance_cleans_validated_nonartifact_journals_but_pins_render_residue() {
    let clock = Arc::new(ManualClock::new(T0));
    let mut evidence = artifacts::MaintenanceEvidence::default();
    let dead = "b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1";
    let root = TestRoot::new("dead-journals");
    write_instance_registry(&root, dead, SESSION);
    let instance = root.path().join("instances").join(dead);
    let edits = instance.join("edit-requests");
    let natives = instance.join("native-scripts");
    let callbacks = instance.join("callback-observations");
    let script_id = format!("{dead}-{}", "44".repeat(16));
    for directory in [&edits, &natives, &callbacks] {
        fs::create_dir_all(directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
    }
    write_private_json(
        &edits.join("edit-abc123.started.json"),
        &json!({
            "request_id": "AbC123",
            "session_id": SESSION,
            "project_id": PROJECT,
            "target": {"instance_id": dead, "project_id": PROJECT},
            "journal_version": 1,
            "journal_created_unix_ms": T0,
            "journal_updated_unix_ms": T0,
            "arguments": {"steps": []},
            "external_effects": [],
        }),
    );
    write_private_json(
        &edits.join("edit-abc123.outcome.json"),
        &json!({
            "request_id": "AbC123",
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "journal_version": 1,
            "journal_created_unix_ms": T0,
            "journal_updated_unix_ms": T0,
            "steps": [],
            "external_effects": [],
            "large": "x".repeat(1_500_000),
        }),
    );
    write_private_json(
        &natives.join(format!("{script_id}.json")),
        &json!({
            "script_id": script_id,
            "instance_id": dead,
            "session_id": SESSION,
            "project_id": PROJECT,
            "state": "completed",
            "journal_version": 1,
            "created_unix_ms": T0,
            "started_unix_ms": T0,
            "finished_unix_ms": T0,
            "unregistered": true,
            "cleanup_settled_unix_ms": T0,
        }),
    );
    write_private_json(
        &callbacks.join(format!("{script_id}.json")),
        &json!({
            "schema_version": 1,
            "script_id": script_id,
            "instance_id": dead,
            "session_id": SESSION,
            "project_id": PROJECT,
            "events": [{"event": "defer", "unix_ms": T0}],
        }),
    );
    evidence.dead_instances.insert(dead.to_owned());
    let first = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(instance.is_dir(), "{first:?}");
    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        !instance.exists(),
        "validated dead-instance journals were not reclaimed: {after:?}"
    );
    assert!(
        !root
            .path()
            .join("instances")
            .join(format!("{dead}.json"))
            .exists()
    );

    // A malformed journal entry pins the tree.
    let malformed = "b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2";
    let root = TestRoot::new("dead-journals-malformed");
    write_instance_registry(&root, malformed, SESSION);
    let instance = root.path().join("instances").join(malformed);
    fs::create_dir_all(instance.join("edit-requests")).unwrap();
    write_private_json(
        &instance.join("edit-requests/foreign.json"),
        &json!({"unknown": true}),
    );
    evidence.dead_instances.insert(malformed.to_owned());
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        instance.is_dir(),
        "malformed journal was removed: {after:?}"
    );

    // Exact crashed render residue is recognized but pinned: parent death does
    // not prove the separately launched render child stopped.
    let render = "b3b3b3b3b3b3b3b3b3b3b3b3b3b3b3b3";
    let root = TestRoot::new("dead-render-residue");
    write_instance_registry(&root, render, SESSION);
    let instance = root.path().join("instances").join(render);
    fs::create_dir_all(&instance).unwrap();
    let residue = instance.join(format!("mcp-render-{}.sh", "1".repeat(32)));
    fs::write(&residue, b"launcher\n").unwrap();
    fs::set_permissions(&residue, fs::Permissions::from_mode(0o600)).unwrap();
    evidence.dead_instances.insert(render.to_owned());
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    assert!(
        instance.is_dir(),
        "render residue instance was removed: {after:?}"
    );
    assert_eq!(fs::read(&residue).unwrap(), b"launcher\n");

    // A dispatched edit without a recorded terminal outcome is unresolved and
    // pins even for a confirmed-dead instance after 24h.
    let unresolved = "b5b5b5b5b5b5b5b5b5b5b5b5b5b5b5b5";
    let root = TestRoot::new("dead-edit-unresolved");
    write_instance_registry(&root, unresolved, SESSION);
    let instance = root.path().join("instances").join(unresolved);
    fs::create_dir_all(instance.join("edit-requests")).unwrap();
    write_private_json(
        &instance.join("edit-requests/edit-pending.started.json"),
        &json!({
            "request_id": "pending",
            "session_id": SESSION,
            "project_id": PROJECT,
            "arguments": {"steps": []},
            "external_effects": ["file_io"],
        }),
    );
    evidence.dead_instances.insert(unresolved.to_owned());
    let _ = artifacts::maintain_with_clock(root.path(), &evidence, clock.clone()).unwrap();
    clock.advance(86_400_001);
    let after = artifacts::maintain_with_clock(root.path(), &evidence, clock).unwrap();
    assert!(
        instance.is_dir(),
        "unresolved dispatched edit was deleted by dead-parent age alone: {after:?}"
    );
}

fn validate_document(name: &str) -> Value {
    let path = Path::new(env!("MCP_REAPER_ROOT"))
        .join("schemas/planned/artifacts")
        .join(name);
    serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
}

fn read_internal_json(path: &Path) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

#[allow(dead_code)]
fn usage_map(report: &SweepReport) -> BTreeMap<String, usize> {
    let mut map = BTreeMap::new();
    map.insert("inspected".into(), report.inspected);
    map.insert("retired".into(), report.retired);
    map.insert("removed".into(), report.removed);
    map.insert("deferred".into(), report.deferred);
    map
}

#[allow(dead_code)]
fn assert_validator(validator: &Validator, value: &Value) {
    validator.validate(value).unwrap();
}
