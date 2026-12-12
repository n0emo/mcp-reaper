//! Private immutable artifact store (ART-01).
//!
//! The store owns only private snapshots below
//! `<bridge>/instances/<instance>/artifacts-v1/`.  Every read is derived from a
//! validated artifact/lease ID and a fixed file name; no caller-supplied path
//! is ever opened.  POSIX builds use descriptor-relative `openat` with
//! `O_NOFOLLOW`, regular-file/identity checks, private modes, and an exclusive
//! per-instance `flock`.  Windows builds use the equivalent backend in
//! `artifacts_windows.rs`: handle-based opens that reject reparse points,
//! devices, hard links and alternate data streams, protected current-user
//! DACLs, volume/file identity plus digest verification, and an exclusive
//! `LockFileEx` byte-range lock.  The same fail-closed error contract applies
//! to operations the Windows backend does not implement.
//!
//! Public integration entry points (the core routes these, this module does not
//! register MCP tools):
//!
//! ```ignore
//! let scope = VerifiedScope::new(instance_id, session_id, project_id)?;
//! let store = ArtifactStore::open(bridge_dir, scope)?;
//! let result = store.dispatch("read_artifact", &arguments)?;
//! let record = store.commit(&owner, format, bytes)?;
//! ```

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::path::Path;
use std::sync::{Arc, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const MAX_SAFE_INTEGER: u64 = 9_007_199_254_740_991;
const ARTIFACT_SCHEMA_JSON: &str =
    include_str!("../../../schemas/planned/artifacts/artifact.schema.json");

pub const MAX_PAYLOAD_BYTES: u64 = 268_435_456;
pub const INSTANCE_CAPACITY_BYTES: u64 = 1_073_741_824;
pub const MAX_ARTIFACTS: usize = 64;
pub const MAX_ACTIVE_PRODUCERS: usize = 2;
pub const MAX_LEASES_PER_ARTIFACT: usize = 16;
pub const MAX_READ_BYTES: u32 = 65_536;
pub const RETENTION_MS: u64 = 3_600_000;
pub const LEASE_MS: u64 = 300_000;
pub const HARD_LEASE_CAP_MS: u64 = 86_400_000;
pub const TOMBSTONE_MS: u64 = 86_400_000;
pub const STAGING_TTL_MS: u64 = 86_400_000;
const MAX_RECORD_BYTES: u64 = 65_536;
/// Production job journals (raw jobs and their core projection sidecars) are
/// written by Lua/Core with a 2 MiB contract.  Every store-side job reader must
/// accept that same bound or valid large journals silently become unpinned
/// "unreadable" records.
const MAX_JOB_BYTES: u64 = 2 * 1024 * 1024;
/// Registry manifests, artifact requests, retirement proofs, and worker
/// control files keep the small 16 KiB contract.
const MAX_CONTROL_BYTES: u64 = 16 * 1024;
/// Compacted maintenance journal target.  This is deliberately below the
/// legacy read fallback so a recovered/grown journal always shrinks back under
/// its normal bound.
const MAX_MAINTENANCE_BYTES: u64 = 1_048_576;
/// One-time recovery bound for pre-compaction legacy journals.  Parsing is
/// capped at this fixed size; anything larger is quarantined without parsing.
const MAX_LEGACY_MAINTENANCE_BYTES: u64 = 16 * 1024 * 1024;
const MAX_FIRST_OBSERVED_ENTRIES: usize = 4_096;
const ID_ATTEMPTS: usize = 16;

pub const LOCAL_OPERATIONS: [&str; 4] = [
    "open_artifact",
    "renew_artifact",
    "read_artifact",
    "release_artifact",
];

/// One of the error codes from the planned operations schema.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ArtifactError {
    code: &'static str,
    message: String,
    staging_disposition: StagingDisposition,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum StagingDisposition {
    #[default]
    Terminal,
    Retryable,
    #[cfg(windows)]
    Contested,
}

impl ArtifactError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            staging_disposition: StagingDisposition::Terminal,
        }
    }

    pub fn code(&self) -> &'static str {
        self.code
    }

    pub fn message(&self) -> &str {
        &self.message
    }

    pub fn is_retryable(&self) -> bool {
        self.staging_disposition == StagingDisposition::Retryable
    }

    pub fn keeps_staging(&self) -> bool {
        self.staging_disposition != StagingDisposition::Terminal
    }

    fn retryable(mut self) -> Self {
        self.staging_disposition = StagingDisposition::Retryable;
        self
    }

    #[cfg(windows)]
    fn keep_staging(mut self) -> Self {
        if !self.is_retryable() {
            self.staging_disposition = StagingDisposition::Contested;
        }
        self
    }

    /// The `error` object used by the planned operation envelope.
    pub fn to_value(&self) -> Value {
        json!({"code": self.code, "message": self.message})
    }

    /// The complete planned `{operation,error}` object.
    pub fn envelope(&self, operation: &str) -> Value {
        json!({"operation": operation, "error": self.to_value()})
    }

    fn invalid(message: impl Into<String>) -> Self {
        Self::new("invalid_request", message)
    }

    fn unavailable() -> Self {
        Self::new("unavailable", "Artifact or lease unavailable.")
    }

    fn range() -> Self {
        Self::new("range", "Artifact offset is beyond the payload.")
    }

    fn limit(message: impl Into<String>) -> Self {
        Self::new("limit", message)
    }

    fn quota(message: impl Into<String>) -> Self {
        Self::new("quota", message)
    }

    fn corrupt(message: impl Into<String>) -> Self {
        Self::new("corrupt", message)
    }

    fn denied() -> Self {
        Self::new("path_denied", "Artifact store access was denied.")
    }

    fn io() -> Self {
        Self::new("io", "Artifact store I/O failed.").retryable()
    }

    fn unsupported() -> Self {
        Self::new(
            "unavailable",
            "This platform does not provide the secure artifact-store filesystem primitives.",
        )
    }
}

impl fmt::Display for ArtifactError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for ArtifactError {}

/// Instance, session, and project IDs already verified against the live bridge.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct VerifiedScope {
    pub instance_id: String,
    pub session_id: String,
    pub project_id: String,
}

impl VerifiedScope {
    pub fn new(
        instance_id: impl Into<String>,
        session_id: impl Into<String>,
        project_id: impl Into<String>,
    ) -> Result<Self, ArtifactError> {
        let scope = Self {
            instance_id: instance_id.into(),
            session_id: session_id.into(),
            project_id: project_id.into(),
        };
        scope.validate()?;
        Ok(scope)
    }

    pub fn validate(&self) -> Result<(), ArtifactError> {
        for (field, value) in [
            ("instance_id", self.instance_id.as_str()),
            ("session_id", self.session_id.as_str()),
            ("project_id", self.project_id.as_str()),
        ] {
            if !valid_hex32(value) {
                return Err(ArtifactError::invalid(format!(
                    "{field} must be 32 lowercase hexadecimal digits."
                )));
            }
        }
        Ok(())
    }
}

/// Immutable owner recorded in an artifact.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Owner {
    pub instance_id: String,
    pub session_id: String,
    pub project_id: String,
    pub job_id: String,
}

impl Owner {
    pub fn new(
        instance_id: impl Into<String>,
        session_id: impl Into<String>,
        project_id: impl Into<String>,
        job_id: impl Into<String>,
    ) -> Result<Self, ArtifactError> {
        let owner = Self {
            instance_id: instance_id.into(),
            session_id: session_id.into(),
            project_id: project_id.into(),
            job_id: job_id.into(),
        };
        owner.validate()?;
        Ok(owner)
    }

    pub fn validate(&self) -> Result<(), ArtifactError> {
        for (field, value) in [
            ("instance_id", self.instance_id.as_str()),
            ("session_id", self.session_id.as_str()),
            ("project_id", self.project_id.as_str()),
        ] {
            if !valid_hex32(value) {
                return Err(ArtifactError::invalid(format!(
                    "{field} must be 32 lowercase hexadecimal digits."
                )));
            }
        }
        let Some(suffix) = self.job_id.strip_prefix(&self.instance_id) else {
            return Err(ArtifactError::invalid(
                "job_id must start with the owning instance ID.",
            ));
        };
        if suffix.len() != 33 || !suffix.starts_with('-') || !valid_hex32(&suffix[1..]) {
            return Err(ArtifactError::invalid(
                "job_id must be <instance_id>-<32 lowercase hexadecimal digits>.",
            ));
        }
        Ok(())
    }

    pub fn to_value(&self) -> Value {
        json!({
            "instance_id": self.instance_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
        })
    }

    fn from_value(value: &Value) -> Option<Self> {
        let owner = Self {
            instance_id: value.get("instance_id")?.as_str()?.to_owned(),
            session_id: value.get("session_id")?.as_str()?.to_owned(),
            project_id: value.get("project_id")?.as_str()?.to_owned(),
            job_id: value.get("job_id")?.as_str()?.to_owned(),
        };
        owner.validate().ok()?;
        Some(owner)
    }

    fn in_scope(&self, scope: &VerifiedScope) -> bool {
        self.instance_id == scope.instance_id
            && self.session_id == scope.session_id
            && self.project_id == scope.project_id
    }
}

/// Limits are fixed for the shipped store.  The constructor with explicit
/// options exists so the deterministic tests can exercise saturation without
/// writing gigabytes.
#[derive(Clone, Debug)]
pub struct StoreConfig {
    pub max_payload_bytes: u64,
    pub instance_capacity_bytes: u64,
    pub max_artifacts: usize,
    pub max_active_producers: usize,
    pub max_leases_per_artifact: usize,
    pub max_read_bytes: u32,
    pub retention_ms: u64,
    pub lease_ms: u64,
    pub hard_lease_cap_ms: u64,
    pub tombstone_ms: u64,
    pub staging_ttl_ms: u64,
}

impl Default for StoreConfig {
    fn default() -> Self {
        Self {
            max_payload_bytes: MAX_PAYLOAD_BYTES,
            instance_capacity_bytes: INSTANCE_CAPACITY_BYTES,
            max_artifacts: MAX_ARTIFACTS,
            max_active_producers: MAX_ACTIVE_PRODUCERS,
            max_leases_per_artifact: MAX_LEASES_PER_ARTIFACT,
            max_read_bytes: MAX_READ_BYTES,
            retention_ms: RETENTION_MS,
            lease_ms: LEASE_MS,
            hard_lease_cap_ms: HARD_LEASE_CAP_MS,
            tombstone_ms: TOMBSTONE_MS,
            staging_ttl_ms: STAGING_TTL_MS,
        }
    }
}

impl StoreConfig {
    fn validate(&self) -> Result<(), ArtifactError> {
        if self.max_payload_bytes == 0
            || self.max_payload_bytes > MAX_PAYLOAD_BYTES
            || self.instance_capacity_bytes == 0
            || self.instance_capacity_bytes > INSTANCE_CAPACITY_BYTES
            || self.max_artifacts == 0
            || self.max_artifacts > MAX_ARTIFACTS
            || self.max_active_producers == 0
            || self.max_active_producers > MAX_ACTIVE_PRODUCERS
            || self.max_leases_per_artifact == 0
            || self.max_leases_per_artifact > MAX_LEASES_PER_ARTIFACT
            || self.max_read_bytes == 0
            || self.max_read_bytes > MAX_READ_BYTES
            || self.retention_ms == 0
            || self.retention_ms > HARD_LEASE_CAP_MS
            || self.lease_ms == 0
            || self.hard_lease_cap_ms < self.retention_ms
            || self.hard_lease_cap_ms > HARD_LEASE_CAP_MS
            || self.tombstone_ms > HARD_LEASE_CAP_MS
            || self.staging_ttl_ms > HARD_LEASE_CAP_MS
        {
            return Err(ArtifactError::invalid(
                "Artifact store limits are outside the planned bounds.",
            ));
        }
        Ok(())
    }
}

pub trait Clock: Send + Sync {
    fn now_unix_ms(&self) -> u64;

    /// Elapsed milliseconds from a stable per-process origin.  Live retention,
    /// lease and hard-cap decisions use this value; persisted UTC is only the
    /// recovery fallback.
    fn now_monotonic_ms(&self) -> u64 {
        self.now_unix_ms()
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now_unix_ms(&self) -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_millis() as u64)
            .unwrap_or(0)
            .min(MAX_SAFE_INTEGER)
    }

    fn now_monotonic_ms(&self) -> u64 {
        static ORIGIN: OnceLock<std::time::Instant> = OnceLock::new();
        let origin = ORIGIN.get_or_init(std::time::Instant::now);
        std::time::Instant::now()
            .duration_since(*origin)
            .as_millis()
            .min(u128::from(MAX_SAFE_INTEGER)) as u64
    }
}

/// Injected clock for deterministic expiry and recovery tests.  `set` and
/// `advance` move both clocks together for legacy tests; the `*_unix` and
/// `*_monotonic` methods inject forward/back wall leaps independently.
#[derive(Debug, Default)]
pub struct ManualClock {
    unix: std::sync::atomic::AtomicU64,
    monotonic: std::sync::atomic::AtomicU64,
}

impl ManualClock {
    pub fn new(now_unix_ms: u64) -> Self {
        let now = now_unix_ms.min(MAX_SAFE_INTEGER);
        Self {
            unix: std::sync::atomic::AtomicU64::new(now),
            monotonic: std::sync::atomic::AtomicU64::new(now),
        }
    }

    pub fn new_with_monotonic(now_unix_ms: u64, now_monotonic_ms: u64) -> Self {
        Self {
            unix: std::sync::atomic::AtomicU64::new(now_unix_ms.min(MAX_SAFE_INTEGER)),
            monotonic: std::sync::atomic::AtomicU64::new(now_monotonic_ms.min(MAX_SAFE_INTEGER)),
        }
    }

    pub fn set(&self, now_unix_ms: u64) {
        let now = now_unix_ms.min(MAX_SAFE_INTEGER);
        self.unix.store(now, std::sync::atomic::Ordering::SeqCst);
        self.monotonic
            .store(now, std::sync::atomic::Ordering::SeqCst);
    }

    pub fn advance(&self, delta_ms: u64) {
        self.advance_unix(delta_ms);
        self.advance_monotonic(delta_ms);
    }

    pub fn set_unix(&self, now_unix_ms: u64) {
        self.unix.store(
            now_unix_ms.min(MAX_SAFE_INTEGER),
            std::sync::atomic::Ordering::SeqCst,
        );
    }

    pub fn advance_unix(&self, delta_ms: u64) {
        let next = self
            .now_unix_ms()
            .saturating_add(delta_ms)
            .min(MAX_SAFE_INTEGER);
        self.set_unix(next);
    }

    pub fn set_monotonic(&self, now_monotonic_ms: u64) {
        self.monotonic.store(
            now_monotonic_ms.min(MAX_SAFE_INTEGER),
            std::sync::atomic::Ordering::SeqCst,
        );
    }

    pub fn advance_monotonic(&self, delta_ms: u64) {
        let next = self
            .now_monotonic_ms()
            .saturating_add(delta_ms)
            .min(MAX_SAFE_INTEGER);
        self.set_monotonic(next);
    }
}

impl Clock for ManualClock {
    fn now_unix_ms(&self) -> u64 {
        self.unix.load(std::sync::atomic::Ordering::SeqCst)
    }

    fn now_monotonic_ms(&self) -> u64 {
        self.monotonic.load(std::sync::atomic::Ordering::SeqCst)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RetireReason {
    Expired,
    Cancelled,
    Lost,
    ProjectClosed,
    Corrupt,
    Failed,
}

impl RetireReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Expired => "expired",
            Self::Cancelled => "cancelled",
            Self::Lost => "lost",
            Self::ProjectClosed => "project_closed",
            Self::Corrupt => "corrupt",
            Self::Failed => "failed",
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct SweepReport {
    pub inspected: usize,
    pub retired: usize,
    pub removed: usize,
    pub deferred: usize,
    /// Staging directories that cannot be released without explicit terminal
    /// ownership evidence.  They are pinned, not deleted by age.
    pub pending_cleanup: Vec<String>,
    pub quarantined: Vec<String>,
}

impl SweepReport {
    pub fn to_value(&self) -> Value {
        json!({
            "inspected": self.inspected,
            "retired": self.retired,
            "removed": self.removed,
            "deferred": self.deferred,
            "pending_cleanup": self.pending_cleanup,
            "quarantined": self.quarantined,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MaintenanceOwnerEvidence {
    pub owner: Owner,
    pub reason: RetireReason,
}

/// Caller-supplied concrete evidence for maintenance.  The store never infers
/// death from age, heartbeat, or a changed session alone.  Core is responsible
/// for populating these sets from its registry/process identity and durable job
/// journals.
#[derive(Clone, Debug, Default)]
pub struct MaintenanceEvidence {
    /// (instance_id, session_id) pairs whose process/generation is confirmed
    /// dead by registry plus OS start/process identity.
    pub dead_generations: BTreeSet<(String, String)>,
    /// Whole instances confirmed dead.
    pub dead_instances: BTreeSet<String>,
    /// Artifact-specific terminal evidence.  Required for journal-less
    /// directories and accepted for any artifact whose recorded owner matches.
    pub terminal_artifacts: BTreeMap<(String, String), MaintenanceOwnerEvidence>,
    /// Full owners of canonical terminal jobs, including ordinary jobs.
    /// Records that independently bind the same owner may use this evidence;
    /// artifact retirement always requires artifact-specific evidence.
    pub terminal_job_owners: BTreeMap<Owner, Option<u64>>,
    /// Authoritative confirmed-death times for generations.
    pub dead_generation_unix_ms: BTreeMap<(String, String), u64>,
    /// Authoritative confirmed-death times for whole instances.
    pub dead_instance_unix_ms: BTreeMap<String, u64>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct MaintenanceReport {
    pub instances: usize,
    pub artifacts_seen: usize,
    pub artifacts_retired: usize,
    pub staging_cleaned: usize,
    pub workers_cleaned: usize,
    pub scopes_swept: usize,
    pub retention_retired: usize,
    pub tombstones_removed: usize,
    pub metadata_removed: usize,
    pub pending: Vec<String>,
    pub pending_reasons: BTreeMap<String, String>,
    pub quarantined: Vec<String>,
}

impl MaintenanceReport {
    pub fn to_value(&self) -> Value {
        json!({
            "instances": self.instances,
            "artifacts_seen": self.artifacts_seen,
            "artifacts_retired": self.artifacts_retired,
            "staging_cleaned": self.staging_cleaned,
            "workers_cleaned": self.workers_cleaned,
            "scopes_swept": self.scopes_swept,
            "retention_retired": self.retention_retired,
            "tombstones_removed": self.tombstones_removed,
            "metadata_removed": self.metadata_removed,
            "pending": self.pending,
            "pending_reasons": self.pending_reasons,
            "quarantined": self.quarantined,
        })
    }
}

/// Enumerate all instance artifact/worker trees and reclaim only entries backed
/// by concrete evidence.  Unknown or contested entries remain pinned.
pub fn maintain(
    bridge_directory: impl AsRef<Path>,
    evidence: &MaintenanceEvidence,
) -> Result<MaintenanceReport, ArtifactError> {
    maintain_with_clock(bridge_directory, evidence, Arc::new(SystemClock))
}

/// Injected-clock maintenance for deterministic retention/tombstone tests and
/// periodic core scheduling.
pub fn maintain_with_clock(
    bridge_directory: impl AsRef<Path>,
    evidence: &MaintenanceEvidence,
    clock: Arc<dyn Clock>,
) -> Result<MaintenanceReport, ArtifactError> {
    #[cfg(any(unix, windows))]
    {
        unix::maintain(bridge_directory.as_ref(), evidence, clock)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (bridge_directory, evidence, clock);
        Err(ArtifactError::unsupported())
    }
}

/// Handle for a private staging producer.
pub struct StagingWriter<'a> {
    #[cfg(any(unix, windows))]
    inner: Option<unix::StagingInner<'a>>,
    #[cfg(not(any(unix, windows)))]
    _marker: std::marker::PhantomData<&'a ArtifactStore>,
    store: &'a ArtifactStore,
    artifact_id: String,
    reserved_bytes: u64,
    written: u64,
    active: bool,
}

impl fmt::Debug for StagingWriter<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("StagingWriter")
            .field("artifact_id", &self.artifact_id)
            .field("reserved_bytes", &self.reserved_bytes)
            .field("written", &self.written)
            .field("active", &self.active)
            .finish()
    }
}

impl<'a> StagingWriter<'a> {
    pub fn artifact_id(&self) -> &str {
        &self.artifact_id
    }

    pub fn reserved_bytes(&self) -> u64 {
        self.reserved_bytes
    }

    pub fn bytes_written(&self) -> u64 {
        self.written
    }

    #[cfg(any(unix, windows))]
    pub fn append(&mut self, bytes: &[u8]) -> Result<(), ArtifactError> {
        let next = self
            .written
            .checked_add(bytes.len() as u64)
            .ok_or_else(|| ArtifactError::limit("Artifact size overflow."))?;
        if next > self.reserved_bytes {
            return Err(ArtifactError::limit(
                "Artifact append exceeds the reserved byte count.",
            ));
        }
        let inner = self
            .inner
            .as_mut()
            .ok_or_else(|| ArtifactError::new("cancelled", "Artifact writer is closed."))?;
        use std::io::Write;
        inner
            .file
            .write_all(bytes)
            .map_err(|_| ArtifactError::io())?;
        self.written = next;
        Ok(())
    }

    #[cfg(not(any(unix, windows)))]
    pub fn append(&mut self, _bytes: &[u8]) -> Result<(), ArtifactError> {
        Err(ArtifactError::unsupported())
    }

    /// Flush, hash, and atomically publish the staged payload.  Success is the
    /// ready-manifest visibility point.
    #[cfg(any(unix, windows))]
    pub fn finish(mut self, format: Value) -> Result<Value, ArtifactError> {
        let inner = self
            .inner
            .take()
            .ok_or_else(|| ArtifactError::new("cancelled", "Artifact writer is closed."))?;
        let result = self.store.finish_staging(
            &self.artifact_id,
            &inner.owner,
            self.reserved_bytes,
            self.written,
            inner.file,
            format,
        );
        if result.is_ok() {
            self.active = false;
        }
        result
    }

    #[cfg(not(any(unix, windows)))]
    pub fn finish(self, _format: Value) -> Result<Value, ArtifactError> {
        Err(ArtifactError::unsupported())
    }

    /// Idempotent within this process.  A concurrent committed artifact is not
    /// aborted.
    pub fn abort(mut self) -> Result<(), ArtifactError> {
        self.active = false;
        // Close the producer handle before deletion.  POSIX permits unlinking
        // an open file, but Windows keeps a delete-pending file visible until
        // every handle (including ours) is closed; the directory cannot then
        // be removed.
        #[cfg(any(unix, windows))]
        let _ = self.inner.take();
        self.store.abort_staging(&self.artifact_id)
    }
}

impl ArtifactStore {
    fn finish_staging(
        &self,
        artifact_id: &str,
        owner: &Owner,
        reserved_bytes: u64,
        written: u64,
        file: std::fs::File,
        format: Value,
    ) -> Result<Value, ArtifactError> {
        #[cfg(any(unix, windows))]
        {
            self.inner.finish_staging(
                self,
                artifact_id,
                owner,
                reserved_bytes,
                written,
                file,
                format,
            )
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (artifact_id, owner, reserved_bytes, written, file, format);
            Err(ArtifactError::unsupported())
        }
    }

    fn abort_staging(&self, artifact_id: &str) -> Result<(), ArtifactError> {
        #[cfg(any(unix, windows))]
        {
            self.inner.abort_staging(self, artifact_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = artifact_id;
            Err(ArtifactError::unsupported())
        }
    }
}

impl Drop for StagingWriter<'_> {
    fn drop(&mut self) {
        if self.active {
            #[cfg(any(unix, windows))]
            let _ = self.inner.take();
            let _ = self.store.abort_staging(&self.artifact_id);
        }
    }
}

pub struct ArtifactStore {
    scope: VerifiedScope,
    config: StoreConfig,
    clock: Arc<dyn Clock>,
    #[cfg(any(unix, windows))]
    inner: unix::StoreInner,
    #[cfg(not(any(unix, windows)))]
    _unsupported: (),
}

impl ArtifactStore {
    /// Open the store for an already-verified scope.  No sweep or deletion is
    /// performed here; call [`ArtifactStore::recover`] at instance startup.
    pub fn open(
        bridge_directory: impl AsRef<Path>,
        scope: VerifiedScope,
    ) -> Result<Self, ArtifactError> {
        Self::open_with(
            bridge_directory.as_ref(),
            scope,
            StoreConfig::default(),
            Arc::new(SystemClock),
        )
    }

    pub fn open_with_clock(
        bridge_directory: impl AsRef<Path>,
        scope: VerifiedScope,
        clock: Arc<dyn Clock>,
    ) -> Result<Self, ArtifactError> {
        Self::open_with(
            bridge_directory.as_ref(),
            scope,
            StoreConfig::default(),
            clock,
        )
    }

    pub fn open_with(
        bridge_directory: impl AsRef<Path>,
        scope: VerifiedScope,
        config: StoreConfig,
        clock: Arc<dyn Clock>,
    ) -> Result<Self, ArtifactError> {
        scope.validate()?;
        config.validate()?;
        #[cfg(any(unix, windows))]
        {
            let inner =
                unix::StoreInner::open(bridge_directory.as_ref(), &scope, &config, clock.clone())?;
            Ok(Self {
                scope,
                config,
                clock,
                inner,
            })
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (bridge_directory, config, clock);
            Err(ArtifactError::unsupported())
        }
    }

    /// Startup reconciliation.  Safe to call more than once.
    pub fn recover(&self) -> Result<SweepReport, ArtifactError> {
        // Recovery reconciles manifests/retention without blocking a new
        // worker heartbeat on whole-payload hashes.  Reads/open still verify.
        self.sweep_metadata()
    }

    pub fn scope(&self) -> &VerifiedScope {
        &self.scope
    }

    pub fn config(&self) -> &StoreConfig {
        &self.config
    }

    pub fn dispatch(&self, operation: &str, arguments: &Value) -> Result<Value, ArtifactError> {
        match operation {
            "open_artifact" => {
                self.check_arguments(arguments)?;
                let artifact_id = required_string(arguments, "artifact_id")?;
                let session = required_string(arguments, "expected_session_id")?;
                self.open_artifact(session, artifact_id)
            }
            "renew_artifact" => {
                self.check_arguments(arguments)?;
                let artifact_id = required_string(arguments, "artifact_id")?;
                let lease_id = required_string(arguments, "lease_id")?;
                let session = required_string(arguments, "expected_session_id")?;
                self.renew_artifact(session, artifact_id, lease_id)
            }
            "read_artifact" => {
                self.check_arguments(arguments)?;
                let artifact_id = required_string(arguments, "artifact_id")?;
                let lease_id = required_string(arguments, "lease_id")?;
                let session = required_string(arguments, "expected_session_id")?;
                let offset = required_u64(arguments, "offset_bytes")?;
                let limit = required_u64(arguments, "limit_bytes")?;
                if offset > self.config.max_payload_bytes {
                    // Offset beyond the managed payload is a typed read-range
                    // failure, not a generic argument shape error.  The direct
                    // `read_artifact` path reports the same typed code.
                    return Err(ArtifactError::range());
                }
                if limit < 1 {
                    return Err(ArtifactError::invalid(
                        "limit_bytes must be from 1 to 65536.",
                    ));
                }
                if limit > u64::from(self.config.max_read_bytes) {
                    return Err(ArtifactError::limit(
                        "limit_bytes exceeds the artifact read limit.",
                    ));
                }
                self.read_artifact(session, artifact_id, lease_id, offset, limit as u32)
            }
            "release_artifact" => {
                self.check_arguments(arguments)?;
                let artifact_id = required_string(arguments, "artifact_id")?;
                let lease_id = required_string(arguments, "lease_id")?;
                let session = required_string(arguments, "expected_session_id")?;
                self.release_artifact(session, artifact_id, lease_id)
            }
            _ => Err(ArtifactError::invalid("Unknown artifact operation.")),
        }
    }

    /// The planned `{operation,result}` success envelope.
    pub fn dispatch_envelope(
        &self,
        operation: &str,
        arguments: &Value,
    ) -> Result<Value, ArtifactError> {
        let result = self.dispatch(operation, arguments)?;
        Ok(json!({"operation": operation, "result": result}))
    }

    pub fn open_artifact(
        &self,
        expected_session_id: &str,
        artifact_id: &str,
    ) -> Result<Value, ArtifactError> {
        self.check_session(expected_session_id)?;
        validate_artifact_id(artifact_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.open_artifact(self, artifact_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = artifact_id;
            Err(ArtifactError::unsupported())
        }
    }

    pub fn renew_artifact(
        &self,
        expected_session_id: &str,
        artifact_id: &str,
        lease_id: &str,
    ) -> Result<Value, ArtifactError> {
        self.check_session(expected_session_id)?;
        validate_artifact_id(artifact_id)?;
        validate_lease_id(lease_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.renew_artifact(self, artifact_id, lease_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (artifact_id, lease_id);
            Err(ArtifactError::unsupported())
        }
    }

    pub fn read_artifact(
        &self,
        expected_session_id: &str,
        artifact_id: &str,
        lease_id: &str,
        offset_bytes: u64,
        limit_bytes: u32,
    ) -> Result<Value, ArtifactError> {
        self.check_session(expected_session_id)?;
        validate_artifact_id(artifact_id)?;
        validate_lease_id(lease_id)?;
        if limit_bytes == 0 {
            return Err(ArtifactError::invalid(
                "limit_bytes must be from 1 to 65536.",
            ));
        }
        if limit_bytes > self.config.max_read_bytes {
            return Err(ArtifactError::limit(
                "limit_bytes exceeds the artifact read limit.",
            ));
        }
        #[cfg(any(unix, windows))]
        {
            self.inner
                .read_artifact(self, artifact_id, lease_id, offset_bytes, limit_bytes)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (artifact_id, lease_id, offset_bytes, limit_bytes);
            Err(ArtifactError::unsupported())
        }
    }

    pub fn release_artifact(
        &self,
        expected_session_id: &str,
        artifact_id: &str,
        lease_id: &str,
    ) -> Result<Value, ArtifactError> {
        self.check_session(expected_session_id)?;
        validate_artifact_id(artifact_id)?;
        validate_lease_id(lease_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.release_artifact(self, artifact_id, lease_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (artifact_id, lease_id);
            Err(ArtifactError::unsupported())
        }
    }

    /// Start a private staging producer.  The reservation is charged before any
    /// work begins and is released by `finish`, `abort`, drop, or sweep.
    pub fn begin_staging(
        &self,
        owner: &Owner,
        reserved_bytes: u64,
    ) -> Result<StagingWriter<'_>, ArtifactError> {
        owner.validate()?;
        self.check_owner(owner)?;
        if reserved_bytes > self.config.max_payload_bytes {
            return Err(ArtifactError::limit(
                "Artifact reservation exceeds the 268435456-byte limit.",
            ));
        }
        #[cfg(any(unix, windows))]
        {
            let inner = self.inner.begin_staging(self, owner, reserved_bytes)?;
            let artifact_id = inner.artifact_id.clone();
            Ok(StagingWriter {
                inner: Some(inner),
                store: self,
                artifact_id,
                reserved_bytes,
                written: 0,
                active: true,
            })
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (owner, reserved_bytes);
            Err(ArtifactError::unsupported())
        }
    }

    /// Convenience path for small in-process producers and tests.
    pub fn commit(
        &self,
        owner: &Owner,
        format: Value,
        bytes: &[u8],
    ) -> Result<Value, ArtifactError> {
        if bytes.len() as u64 > self.config.max_payload_bytes {
            return Err(ArtifactError::limit(
                "Artifact exceeds the 268435456-byte limit.",
            ));
        }
        let mut staging = self.begin_staging(owner, bytes.len() as u64)?;
        staging.append(bytes)?;
        staging.finish(format)
    }

    /// Commit a private staging directory produced by the Lua producer
    /// (`staged.json`, a published `payload`, and the frozen format metadata).
    /// The operation is idempotent: if the ready manifest already exists it
    /// returns the committed artifact, which recovers a lost final job
    /// response.
    pub fn commit_staged(&self, owner: &Owner, artifact_id: &str) -> Result<Value, ArtifactError> {
        owner.validate()?;
        self.check_owner(owner)?;
        validate_artifact_id(artifact_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.commit_staged(self, owner, artifact_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (owner, artifact_id);
            Err(ArtifactError::unsupported())
        }
    }

    /// Validate a committed descriptor without granting a lease or repairing
    /// staging or ready state on the strength of a projected job result.
    pub fn committed_artifact(
        &self,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<Value, ArtifactError> {
        owner.validate()?;
        self.check_owner(owner)?;
        validate_artifact_id(artifact_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.committed_artifact(self, owner, artifact_id)
        }
        #[cfg(not(any(unix, windows)))]
        {
            Err(ArtifactError::unsupported())
        }
    }

    /// Remove a staging directory only after the caller has confirmed from the
    /// job journal that its owner is terminal (failed, cancelled, lost, project
    /// closed, or corrupt).  Age, heartbeat, and PID evidence alone are not
    /// sufficient.  A journal-less staging directory is removed only through
    /// this explicit call; unknown directories otherwise stay pinned.
    pub fn cleanup_staging(
        &self,
        owner: &Owner,
        artifact_id: &str,
        terminal_reason: RetireReason,
    ) -> Result<bool, ArtifactError> {
        owner.validate()?;
        self.check_owner(owner)?;
        validate_artifact_id(artifact_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner
                .cleanup_staging(self, owner, artifact_id, terminal_reason)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (owner, artifact_id, terminal_reason);
            Err(ArtifactError::unsupported())
        }
    }

    /// Retire one artifact.  Ready artifacts keep a tombstone for 24 h; staging
    /// artifacts with a persisted owner are removed immediately.  Journal-less
    /// staging is pinned and requires [`ArtifactStore::cleanup_staging`].
    pub fn retire_artifact(
        &self,
        artifact_id: &str,
        reason: RetireReason,
    ) -> Result<(), ArtifactError> {
        validate_artifact_id(artifact_id)?;
        #[cfg(any(unix, windows))]
        {
            self.inner.retire_artifact(self, artifact_id, reason)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (artifact_id, reason);
            Err(ArtifactError::unsupported())
        }
    }

    /// Retire all ready/staging artifacts owned by a project.
    pub fn invalidate_project(
        &self,
        project_id: &str,
        reason: RetireReason,
    ) -> Result<SweepReport, ArtifactError> {
        if !valid_hex32(project_id) {
            return Err(ArtifactError::invalid(
                "project_id must be 32 lowercase hexadecimal digits.",
            ));
        }
        #[cfg(any(unix, windows))]
        {
            self.inner.invalidate(self, Some(project_id), None, reason)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (project_id, reason);
            Err(ArtifactError::unsupported())
        }
    }

    /// Retire all artifacts from a replaced bridge session/generation.
    pub fn invalidate_session(
        &self,
        session_id: &str,
        reason: RetireReason,
    ) -> Result<SweepReport, ArtifactError> {
        if !valid_hex32(session_id) {
            return Err(ArtifactError::invalid(
                "session_id must be 32 lowercase hexadecimal digits.",
            ));
        }
        #[cfg(any(unix, windows))]
        {
            self.inner.invalidate(self, None, Some(session_id), reason)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (session_id, reason);
            Err(ArtifactError::unsupported())
        }
    }

    /// Sweep expired staging/ready artifacts, retry deferred unlinks, and
    /// remove old tombstones.  Unrecognized entries are quarantined, never
    /// followed or deleted.
    pub fn sweep(&self) -> Result<SweepReport, ArtifactError> {
        #[cfg(any(unix, windows))]
        {
            self.inner.sweep(self, true)
        }
        #[cfg(not(any(unix, windows)))]
        {
            Err(ArtifactError::unsupported())
        }
    }

    /// Retention/tombstone sweep without whole-payload hashing.  Periodic
    /// janitors use this so a first worker process never blocks its heartbeat
    /// while verifying up to 1 GiB.  Open/read still perform integrity checks.
    pub fn sweep_metadata(&self) -> Result<SweepReport, ArtifactError> {
        #[cfg(any(unix, windows))]
        {
            self.inner.sweep(self, false)
        }
        #[cfg(not(any(unix, windows)))]
        {
            Err(ArtifactError::unsupported())
        }
    }

    fn check_session(&self, expected_session_id: &str) -> Result<(), ArtifactError> {
        if !valid_hex32(expected_session_id) {
            return Err(ArtifactError::invalid(
                "expected_session_id must be 32 lowercase hexadecimal digits.",
            ));
        }
        if expected_session_id != self.scope.session_id {
            return Err(ArtifactError::unavailable());
        }
        Ok(())
    }

    fn check_owner(&self, owner: &Owner) -> Result<(), ArtifactError> {
        if !owner.in_scope(&self.scope) {
            return Err(ArtifactError::unavailable());
        }
        Ok(())
    }

    fn check_arguments(&self, arguments: &Value) -> Result<(), ArtifactError> {
        let target = arguments
            .get("target")
            .and_then(Value::as_object)
            .ok_or_else(|| ArtifactError::invalid("Expected a target object."))?;
        let instance = target
            .get("instance_id")
            .and_then(Value::as_str)
            .ok_or_else(|| ArtifactError::invalid("Expected target.instance_id."))?;
        let project = target
            .get("project_id")
            .and_then(Value::as_str)
            .ok_or_else(|| ArtifactError::invalid("Expected target.project_id."))?;
        if !valid_hex32(instance) || !valid_hex32(project) {
            return Err(ArtifactError::invalid(
                "Artifact target IDs must be 32 lowercase hexadecimal digits.",
            ));
        }
        if instance != self.scope.instance_id || project != self.scope.project_id {
            return Err(ArtifactError::unavailable());
        }
        let session = required_string(arguments, "expected_session_id")?;
        self.check_session(session)
    }
}

fn required_string<'a>(arguments: &'a Value, field: &str) -> Result<&'a str, ArtifactError> {
    arguments
        .get(field)
        .and_then(Value::as_str)
        .ok_or_else(|| ArtifactError::invalid(format!("Expected {field}.")))
}

fn required_u64(arguments: &Value, field: &str) -> Result<u64, ArtifactError> {
    arguments
        .get(field)
        .and_then(Value::as_u64)
        .ok_or_else(|| ArtifactError::invalid(format!("Expected an integer {field}.")))
}

fn valid_hex32(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn valid_artifact_id(value: &str) -> bool {
    value.strip_prefix("art1_").is_some_and(valid_hex32)
}

fn valid_lease_id(value: &str) -> bool {
    value.strip_prefix("lease1_").is_some_and(valid_hex32)
}

fn validate_artifact_id(value: &str) -> Result<(), ArtifactError> {
    if valid_artifact_id(value) {
        Ok(())
    } else {
        Err(ArtifactError::invalid(
            "artifact_id must be art1_ followed by 32 lowercase hexadecimal digits.",
        ))
    }
}

fn validate_lease_id(value: &str) -> Result<(), ArtifactError> {
    if valid_lease_id(value) {
        Ok(())
    } else {
        Err(ArtifactError::invalid(
            "lease_id must be lease1_ followed by 32 lowercase hexadecimal digits.",
        ))
    }
}

fn artifact_schema() -> &'static jsonschema::Validator {
    static VALIDATOR: OnceLock<jsonschema::Validator> = OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value =
            serde_json::from_str(ARTIFACT_SCHEMA_JSON).expect("Invalid embedded artifact schema");
        jsonschema::draft202012::new(&schema).expect("Invalid embedded artifact schema")
    })
}

fn hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut output = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        output.push(HEX[(byte >> 4) as usize] as char);
        output.push(HEX[(byte & 0x0f) as usize] as char);
    }
    output
}

fn random_id(prefix: &str) -> Result<String, ArtifactError> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(|_| ArtifactError::io())?;
    Ok(format!("{prefix}{}", hex_lower(&bytes)))
}

fn safe_add(now: u64, delta: u64) -> Result<u64, ArtifactError> {
    let value = now
        .checked_add(delta)
        .filter(|value| *value <= MAX_SAFE_INTEGER)
        .ok_or_else(|| ArtifactError::invalid("Artifact timestamp is out of range."))?;
    Ok(value)
}

#[cfg(unix)]
mod unix {
    use super::*;
    use std::collections::HashMap;
    use std::ffi::CString;
    use std::fs::{self, DirBuilder, File, OpenOptions};
    use std::io::{self, Write};
    use std::os::fd::{AsRawFd, FromRawFd, RawFd};
    use std::os::unix::fs::{DirBuilderExt, FileExt, MetadataExt, OpenOptionsExt};
    use std::path::Path;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Arc, Mutex, MutexGuard};

    const DIR_MODE: libc::mode_t = 0o700;
    const FILE_MODE: libc::mode_t = 0o600;
    const LOCK_NAME: &str = "instance.lock";
    const CLOCK_NAME: &str = "clock.json";
    const CLOCK_TEMP: &str = "clock.json.tmp";
    const MAINTENANCE_NAME: &str = "artifact-maintenance-v1.json";
    const MAINTENANCE_TEMP: &str = "artifact-maintenance-v1.json.tmp";
    const MAINTENANCE_LEGACY: &str = "artifact-maintenance-v1.json.legacy";
    const MAINTENANCE_LOCK: &str = "artifact-maintenance-v1.lock";
    const INSTANCE_DIRECTORIES: [&str; 9] = [
        "jobs",
        "artifacts-v1",
        "artifact-workers-v1",
        "artifact-requests-v1",
        "retired-generations-v1",
        "edit-requests",
        "native-scripts",
        "callback-observations",
        "render-workers-v1",
    ];
    const DEAD_TOMBSTONE_SUFFIX: &str = ".maintenance-dead.json";
    const DEAD_TOMBSTONE_TEMP_SUFFIX: &str = ".maintenance-dead.json.tmp";
    const INSTANCE_CONTROL_FILES: [&str; 4] = [
        MAINTENANCE_NAME,
        MAINTENANCE_TEMP,
        MAINTENANCE_LEGACY,
        MAINTENANCE_LOCK,
    ];
    /// Exact store-root control names that may remain in a settled
    /// `artifacts-v1` directory.  Anything else (including unknown temps)
    /// pins the dead-instance tree.
    const ARTIFACT_ROOT_CONTROL_FILES: [&str; 3] = [LOCK_NAME, CLOCK_NAME, CLOCK_TEMP];
    const RECORD_NAME: &str = "record.json";
    const RECORD_TEMP: &str = "record.json.tmp";
    const STAGED_NAME: &str = "staged.json";
    // Durable producer reservation v1 (0600, atomic temp+rename at begin):
    // {version:1,state:"reserving",artifact_id,owner,job_id,
    //  created_unix_ms,reserved_bytes,expected_bytes,producer_kind,format,
    //  expected_sha256?}.  It is charged until staged/ready/abort.
    const RESERVATION_NAME: &str = "reservation.json";
    const PAYLOAD_NAME: &str = "payload";
    const PAYLOAD_PART: &str = "payload.part";
    const COMMIT_RESIDUE: [&str; 3] = [PAYLOAD_PART, STAGED_NAME, RESERVATION_NAME];

    #[derive(Clone, Copy)]
    struct UtcState {
        watermark: u64,
        anchor_mono: u64,
        persisted: u64,
    }

    static UTC_STATES: OnceLock<Mutex<HashMap<(u64, u64), UtcState>>> = OnceLock::new();

    fn utc_states() -> &'static Mutex<HashMap<(u64, u64), UtcState>> {
        UTC_STATES.get_or_init(|| Mutex::new(HashMap::new()))
    }

    fn init_utc_state(root_key: (u64, u64), persisted: u64, now_mono: u64) {
        let mut states = utc_states()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let initial = UtcState {
            watermark: persisted,
            anchor_mono: now_mono,
            persisted,
        };
        let state = states.entry(root_key).or_insert(initial);
        if persisted == 0 {
            // A new directory can reuse an inode whose previous clock state
            // is still cached. Without a journal, start a fresh timeline.
            *state = initial;
        } else if persisted > state.watermark {
            state.watermark = persisted;
            state.persisted = persisted;
        }
    }

    #[derive(Clone, Debug, PartialEq, Eq, Hash)]
    struct MonoArtifactKey {
        root: (u64, u64),
        artifact: String,
    }

    #[derive(Clone, Debug, PartialEq, Eq, Hash)]
    struct MonoLeaseKey {
        artifact: MonoArtifactKey,
        lease: String,
    }

    #[derive(Clone, Copy, Debug)]
    struct MonoWindow {
        retention: u64,
        hardcap: u64,
    }

    static MONO_ARTIFACTS: OnceLock<Mutex<HashMap<MonoArtifactKey, MonoWindow>>> = OnceLock::new();
    static MONO_LEASES: OnceLock<Mutex<HashMap<MonoLeaseKey, u64>>> = OnceLock::new();

    fn mono_artifacts() -> &'static Mutex<HashMap<MonoArtifactKey, MonoWindow>> {
        MONO_ARTIFACTS.get_or_init(|| Mutex::new(HashMap::new()))
    }

    fn mono_leases() -> &'static Mutex<HashMap<MonoLeaseKey, u64>> {
        MONO_LEASES.get_or_init(|| Mutex::new(HashMap::new()))
    }

    #[derive(Clone, Debug, PartialEq, Eq, Hash)]
    struct VerifiedKey {
        root: (u64, u64),
        artifact: String,
    }

    static VERIFIED_CACHE: OnceLock<Mutex<HashMap<VerifiedKey, FileStamp>>> = OnceLock::new();
    static VERIFIED_HASH_COUNTS: OnceLock<Mutex<HashMap<String, u64>>> = OnceLock::new();
    static VERIFIED_HASH_TOTAL: AtomicU64 = AtomicU64::new(0);

    fn verified_cache() -> &'static Mutex<HashMap<VerifiedKey, FileStamp>> {
        VERIFIED_CACHE.get_or_init(|| Mutex::new(HashMap::new()))
    }

    fn verified_hash_counts() -> &'static Mutex<HashMap<String, u64>> {
        VERIFIED_HASH_COUNTS.get_or_init(|| Mutex::new(HashMap::new()))
    }

    fn record_verification_hash(artifact_id: &str) {
        VERIFIED_HASH_TOTAL.fetch_add(1, Ordering::SeqCst);
        *verified_hash_counts()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .entry(artifact_id.to_owned())
            .or_insert(0) += 1;
    }

    /// Deterministic test hook: number of full payload hashes performed for one
    /// artifact in this process.  Production code uses the same counter for
    /// diagnostics without exposing payload data.
    pub fn verification_hash_count_for_tests(artifact_id: &str) -> u64 {
        verified_hash_counts()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .get(artifact_id)
            .copied()
            .unwrap_or(0)
    }

    /// Deterministic test hook for the process-wide total.
    pub fn verification_hash_total_for_tests() -> u64 {
        VERIFIED_HASH_TOTAL.load(Ordering::SeqCst)
    }

    struct MaintenanceJournal {
        first_observed: BTreeMap<String, u64>,
        /// Keys observed by the current pass.  Only meaningful while
        /// `finish_pass` is being computed.
        touched: BTreeSet<String>,
        /// Touched keys whose records cannot make progress yet (unreadable,
        /// malformed, pending work, active/no-death jobs, temp requests).
        /// Compaction may evict these before any eligible deadline; evicting a
        /// pinned key only delays a future cleanup, never advances retention.
        pinned: BTreeSet<String>,
        dirty: bool,
        /// Number of retained deadlines dropped by bounded compaction this
        /// pass.  Dropping a deadline can only make retention later, never
        /// earlier.
        compacted: usize,
        /// An oversized/malformed legacy journal was quarantined and replaced
        /// by a fresh bounded journal.
        recovered: bool,
    }

    impl MaintenanceJournal {
        fn empty() -> Self {
            Self {
                first_observed: BTreeMap::new(),
                touched: BTreeSet::new(),
                pinned: BTreeSet::new(),
                dirty: false,
                compacted: 0,
                recovered: false,
            }
        }

        fn load(instance: &File) -> Result<Self, ArtifactError> {
            let stat = match stat_at(instance.as_raw_fd(), MAINTENANCE_NAME) {
                Ok(stat) => stat,
                Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Self::empty()),
                Err(error) => return Err(map_io(error)),
            };
            if !is_regular(&stat) || stat.st_size < 0 {
                return Err(ArtifactError::corrupt(
                    "Private maintenance journal is not a regular file.",
                ));
            }
            if stat.st_size as u64 > MAX_LEGACY_MAINTENANCE_BYTES {
                Self::quarantine(instance)?;
                let mut journal = Self::empty();
                journal.recovered = true;
                journal.dirty = true;
                return Ok(journal);
            }
            let bytes = match read_regular_at(
                instance.as_raw_fd(),
                MAINTENANCE_NAME,
                MAX_LEGACY_MAINTENANCE_BYTES,
            ) {
                Ok(Some((bytes, _stamp))) => bytes,
                Ok(None) => return Ok(Self::empty()),
                // A private/ownership/type violation is contested state, not
                // permission to move someone else's file aside.
                Err(error) if error.code() == "path_denied" => return Err(error),
                Err(_) => {
                    Self::quarantine(instance)?;
                    let mut journal = Self::empty();
                    journal.recovered = true;
                    journal.dirty = true;
                    return Ok(journal);
                }
            };
            let parsed = serde_json::from_slice::<Value>(&bytes)
                .ok()
                .and_then(|value| {
                    if value.get("version").and_then(Value::as_u64) != Some(1) {
                        return None;
                    }
                    let entries = value.get("first_observed")?.as_object()?;
                    let mut first_observed = BTreeMap::new();
                    for (key, timestamp) in entries {
                        let timestamp = timestamp
                            .as_u64()
                            .filter(|value| *value <= MAX_SAFE_INTEGER)?;
                        first_observed.insert(key.clone(), timestamp);
                    }
                    Some(first_observed)
                });
            let Some(first_observed) = parsed else {
                Self::quarantine(instance)?;
                let mut journal = Self::empty();
                journal.recovered = true;
                journal.dirty = true;
                return Ok(journal);
            };
            let mut journal = Self {
                first_observed,
                ..Self::empty()
            };
            // A legacy journal may be within the recovery read bound but still
            // above the compact target.  Shrink it now so the next load is
            // back in the normal bound.
            journal.compact_to_bounds();
            Ok(journal)
        }

        /// Move an unparseable/oversized derived maintenance cache aside and
        /// let a fresh bounded journal be written.  Artifact/job data is not
        /// touched; only first-observed deadlines restart (conservatively
        /// later).  The fixed `.legacy` name keeps the quarantine bounded.
        fn quarantine(instance: &File) -> Result<(), ArtifactError> {
            match rename_at(
                instance.as_raw_fd(),
                MAINTENANCE_NAME,
                instance.as_raw_fd(),
                MAINTENANCE_LEGACY,
            ) {
                Ok(()) => sync_directory(instance.as_raw_fd()),
                Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
                Err(error) => Err(map_io(error)),
            }
        }

        fn touch(&mut self, key: &str) {
            self.touched.insert(key.to_owned());
        }

        /// Mark a touched key as currently unable to progress.  Pinned keys
        /// yield capacity to eligible deadlines during compaction.
        fn pin(&mut self, key: &str) {
            self.touched.insert(key.to_owned());
            self.pinned.insert(key.to_owned());
        }

        /// Remove a deadline only when the authoritative record was actually
        /// reclaimed.  Shared keys (request/sidecar projections) must not
        /// forget it before the raw job is processed in the same pass.
        fn forget(&mut self, key: &str) {
            if self.first_observed.remove(key).is_some() {
                self.dirty = true;
            }
        }

        fn terminal_deadline(
            &mut self,
            key: String,
            evidence_unix_ms: Option<u64>,
            now_unix_ms: u64,
        ) -> u64 {
            self.touched.insert(key.clone());
            let observed = *self.first_observed.entry(key).or_insert_with(|| {
                self.dirty = true;
                now_unix_ms
            });
            evidence_unix_ms.map_or(observed, |evidence| evidence.max(observed))
        }

        /// Drop deadlines for records that no longer exist in this pass, then
        /// enforce the bounded entry/byte limits.  This is only allowed when
        /// every metadata directory was fully enumerable; a failed scan keeps
        /// the old deadlines rather than forgetting evidence.
        fn finish_pass(&mut self, all_scanned: bool) {
            if all_scanned {
                let before = self.first_observed.len();
                self.first_observed
                    .retain(|key, _| self.touched.contains(key));
                if self.first_observed.len() != before {
                    self.dirty = true;
                }
            }
            self.compact_to_bounds();
            self.touched.clear();
            self.pinned.clear();
        }

        fn compact_to_bounds(&mut self) {
            if self.first_observed.len() > MAX_FIRST_OBSERVED_ENTRIES {
                // Fairness rule: eligible (progress-capable) deadlines are
                // retained before pinned ones.  Without this, a full cap of
                // unreadable/blocked jobs would evict every new eligible job,
                // resetting its first observation each pass and starving GC
                // forever.
                let mut eligible: Vec<(String, u64)> = Vec::new();
                let mut pinned: Vec<(String, u64)> = Vec::new();
                for (key, timestamp) in &self.first_observed {
                    let entry = (key.clone(), *timestamp);
                    if self.pinned.contains(key) {
                        pinned.push(entry);
                    } else {
                        eligible.push(entry);
                    }
                }
                let order = |left: &(String, u64), right: &(String, u64)| {
                    left.1.cmp(&right.1).then_with(|| left.0.cmp(&right.0))
                };
                eligible.sort_by(order);
                pinned.sort_by(order);
                let mut kept: BTreeMap<String, u64> = BTreeMap::new();
                for (key, timestamp) in eligible.into_iter().take(MAX_FIRST_OBSERVED_ENTRIES) {
                    kept.insert(key, timestamp);
                }
                let remaining = MAX_FIRST_OBSERVED_ENTRIES.saturating_sub(kept.len());
                // Use spare capacity for the oldest pinned deadlines.  If a
                // pinned record later resolves, its preserved (or restarted)
                // deadline still delays but never advances cleanup.
                for (key, timestamp) in pinned.into_iter().take(remaining) {
                    kept.insert(key, timestamp);
                }
                let dropped = self.first_observed.len().saturating_sub(kept.len());
                self.first_observed = kept;
                self.compacted = self.compacted.saturating_add(dropped);
                self.dirty = true;
            }
            while self.serialized_len() > MAX_MAINTENANCE_BYTES as usize {
                // Key formats are bounded (`job:`/`generation:`/`instance:`),
                // so the entry cap normally keeps this well under the byte
                // bound.  If a legacy journal still exceeds it, drop a pinned
                // entry first; only then fall back to the newest eligible.
                let victim = self
                    .first_observed
                    .iter()
                    .filter(|(key, _)| self.pinned.contains(*key))
                    .max_by(|left, right| left.1.cmp(right.1).then_with(|| left.0.cmp(right.0)))
                    .or_else(|| {
                        self.first_observed.iter().max_by(|left, right| {
                            left.1.cmp(right.1).then_with(|| left.0.cmp(right.0))
                        })
                    })
                    .map(|(key, _)| key.clone());
                let Some(key) = victim else {
                    break;
                };
                self.first_observed.remove(&key);
                self.compacted = self.compacted.saturating_add(1);
                self.dirty = true;
            }
        }

        fn serialized_len(&self) -> usize {
            serde_json::to_vec(&json!({
                "version": 1,
                "first_observed": self.first_observed,
            }))
            .map(|bytes| bytes.len())
            .unwrap_or(usize::MAX)
        }

        fn save(&mut self, instance: &File) -> Result<(), ArtifactError> {
            if !self.dirty {
                return Ok(());
            }
            self.compact_to_bounds();
            let bytes = serde_json::to_vec(&json!({
                "version": 1,
                "first_observed": self.first_observed,
            }))
            .map_err(|_| ArtifactError::io())?;
            if bytes.len() as u64 > MAX_MAINTENANCE_BYTES {
                return Err(ArtifactError::io());
            }
            clear_private_temporary(instance, MAINTENANCE_TEMP, MAX_MAINTENANCE_BYTES)?;
            let mut file = create_private_file(instance.as_raw_fd(), MAINTENANCE_TEMP)?;
            if file.write_all(&bytes).is_err() || file.sync_all().is_err() {
                let _ = safe_unlink(instance.as_raw_fd(), MAINTENANCE_TEMP);
                return Err(ArtifactError::io());
            }
            drop(file);
            if rename_at(
                instance.as_raw_fd(),
                MAINTENANCE_TEMP,
                instance.as_raw_fd(),
                MAINTENANCE_NAME,
            )
            .is_err()
            {
                let _ = safe_unlink(instance.as_raw_fd(), MAINTENANCE_TEMP);
                return Err(ArtifactError::io());
            }
            sync_directory(instance.as_raw_fd())?;
            self.dirty = false;
            Ok(())
        }
    }

    struct InstanceLock(File);

    impl Drop for InstanceLock {
        fn drop(&mut self) {
            let _ = unsafe { libc::flock(self.0.as_raw_fd(), libc::LOCK_UN) };
        }
    }

    fn lock_instance(instance: &File) -> Result<InstanceLock, ArtifactError> {
        let directory = instance.as_raw_fd();
        let file = match create_private_file(directory, MAINTENANCE_LOCK) {
            Ok(file) => file,
            Err(_) => open_regular_file(directory, MAINTENANCE_LOCK, None, true).map_err(map_io)?,
        };
        try_exclusive_lock(&file)?;
        Ok(InstanceLock(file))
    }

    fn try_exclusive_lock(file: &File) -> Result<(), ArtifactError> {
        loop {
            if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
                return Ok(());
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(map_io(error));
            }
        }
    }

    pub(super) struct StoreInner {
        root: File,
        root_key: (u64, u64),
        lock_file: File,
        lock: Mutex<()>,
        clock: Arc<dyn Clock>,
    }

    impl StoreInner {
        pub(super) fn open(
            bridge_directory: &Path,
            scope: &VerifiedScope,
            _config: &StoreConfig,
            clock: Arc<dyn Clock>,
        ) -> Result<Self, ArtifactError> {
            let bridge = open_or_create_bridge(bridge_directory)?;
            let instances = open_child_directory(&bridge, "instances", false).map_err(map_io)?;
            let instance =
                open_child_directory(&instances, &scope.instance_id, false).map_err(map_io)?;
            let root = open_child_directory(&instance, "artifacts-v1", true).map_err(map_io)?;
            let metadata = root.metadata().map_err(map_io)?;
            let root_key = (metadata.dev(), metadata.ino());
            let lock_file = open_lock_file(&root)?;
            let inner = Self {
                root,
                root_key,
                lock_file,
                lock: Mutex::new(()),
                clock,
            };
            {
                // Serialize the journal read and cache initialization with
                // writers so a stale missing-journal read cannot reset them.
                let _guard = inner.acquire_lock(libc::LOCK_EX)?;
                let persisted = read_clock_watermark(&inner.root)?;
                init_utc_state(root_key, persisted, inner.clock.now_monotonic_ms());
            }
            Ok(inner)
        }

        fn lock(&self) -> Result<StoreLock<'_>, ArtifactError> {
            self.lock_with(libc::LOCK_EX)
        }

        fn lock_with(&self, mode: libc::c_int) -> Result<StoreLock<'_>, ArtifactError> {
            let guard = self.acquire_lock(mode)?;
            if mode & libc::LOCK_EX != 0 {
                self.observe_utc()?;
            }
            Ok(guard)
        }

        fn acquire_lock(&self, mode: libc::c_int) -> Result<StoreLock<'_>, ArtifactError> {
            let guard = self
                .lock
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let fd = self.lock_file.as_raw_fd();
            loop {
                let status = unsafe { libc::flock(fd, mode) };
                if status == 0 {
                    break;
                }
                let error = io::Error::last_os_error();
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(map_io(error));
            }
            Ok(StoreLock { fd, _guard: guard })
        }

        fn observe_utc(&self) -> Result<u64, ArtifactError> {
            let now_unix = self.clock.now_unix_ms().min(MAX_SAFE_INTEGER);
            let now_mono = self.clock.now_monotonic_ms();
            let mut states = utc_states()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let state = states.entry(self.root_key).or_insert(UtcState {
                watermark: 0,
                anchor_mono: now_mono,
                persisted: 0,
            });
            if now_mono < state.anchor_mono {
                // The process-wide state is keyed by store root, but the
                // monotonic timeline belongs to the supplied clock.  A lower
                // sample means this store was opened with a different
                // monotonic source (deterministic tests inject independent
                // clocks).  The cached wall watermark belongs to the previous
                // timeline, so it must not clamp timestamps written by the new
                // source.  `SystemClock` uses one process-wide `Instant` origin
                // and can never move backwards, so persisted-wall rollback
                // protection across real processes is unchanged.
                state.watermark = 0;
                state.anchor_mono = now_mono;
            }
            let elapsed = now_mono.saturating_sub(state.anchor_mono);
            let candidate = now_unix
                .max(state.watermark.saturating_add(elapsed))
                .min(MAX_SAFE_INTEGER);
            if candidate > state.persisted {
                write_clock_watermark(&self.root, candidate)?;
                state.persisted = candidate;
            }
            state.watermark = candidate;
            state.anchor_mono = now_mono;
            Ok(candidate)
        }

        fn effective_utc(&self) -> u64 {
            utc_states()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .get(&self.root_key)
                .map(|state| state.watermark)
                .unwrap_or(0)
        }

        fn artifact_key(&self, _store: &ArtifactStore, artifact_id: &str) -> MonoArtifactKey {
            MonoArtifactKey {
                root: self.root_key,
                artifact: artifact_id.to_owned(),
            }
        }

        fn remember_artifact_mono(&self, store: &ArtifactStore, artifact_id: &str) {
            let now = store.clock.now_monotonic_ms();
            let window = MonoWindow {
                retention: now
                    .saturating_add(store.config.retention_ms)
                    .min(MAX_SAFE_INTEGER),
                hardcap: now
                    .saturating_add(store.config.hard_lease_cap_ms)
                    .min(MAX_SAFE_INTEGER),
            };
            mono_artifacts()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .entry(self.artifact_key(store, artifact_id))
                .or_insert(window);
        }

        fn artifact_window(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            artifact: &Value,
        ) -> Result<MonoWindow, ArtifactError> {
            let key = self.artifact_key(store, artifact_id);
            {
                let windows = mono_artifacts()
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                if let Some(window) = windows.get(&key) {
                    return Ok(*window);
                }
            }
            let now_mono = store.clock.now_monotonic_ms();
            let effective = self.effective_utc();
            let created = artifact_created(artifact)?;
            let retention_utc = safe_add(created, store.config.retention_ms)?;
            let hardcap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
            let window = MonoWindow {
                retention: now_mono
                    .saturating_add(retention_utc.saturating_sub(effective))
                    .min(MAX_SAFE_INTEGER),
                hardcap: now_mono
                    .saturating_add(hardcap_utc.saturating_sub(effective))
                    .min(MAX_SAFE_INTEGER),
            };
            Ok(*mono_artifacts()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .entry(key)
                .or_insert(window))
        }

        fn forget_artifact_mono(&self, store: &ArtifactStore, artifact_id: &str) {
            let key = self.artifact_key(store, artifact_id);
            mono_artifacts()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .remove(&key);
            mono_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .retain(|lease, _| lease.artifact != key);
        }

        fn remember_lease_mono(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            lease_id: &str,
            expires_mono: u64,
        ) {
            mono_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(
                    MonoLeaseKey {
                        artifact: self.artifact_key(store, artifact_id),
                        lease: lease_id.to_owned(),
                    },
                    expires_mono,
                );
        }

        fn lease_mono_expiry(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            lease_id: &str,
            utc_expiry: u64,
        ) -> u64 {
            let key = MonoLeaseKey {
                artifact: self.artifact_key(store, artifact_id),
                lease: lease_id.to_owned(),
            };
            {
                let leases = mono_leases()
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                if let Some(expiry) = leases.get(&key) {
                    return *expiry;
                }
            }
            let now = store.clock.now_monotonic_ms();
            let value = now
                .saturating_add(utc_expiry.saturating_sub(self.effective_utc()))
                .min(MAX_SAFE_INTEGER);
            *mono_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .entry(key)
                .or_insert(value)
        }

        fn forget_lease_mono(&self, store: &ArtifactStore, artifact_id: &str, lease_id: &str) {
            mono_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .remove(&MonoLeaseKey {
                    artifact: self.artifact_key(store, artifact_id),
                    lease: lease_id.to_owned(),
                });
        }

        pub(super) fn open_artifact(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
        ) -> Result<Value, ArtifactError> {
            for _ in 0..3 {
                let ready = {
                    let _lock = self.lock()?;
                    let ready = self.load_ready(store, artifact_id)?;
                    self.check_new_lease_allowed(store, &ready)?;
                    if self.cache_matches(artifact_id, &ready.stamp) {
                        return self.grant_lease(store, ready);
                    }
                    ready
                };
                if !self.verify_ready(store, &ready)? {
                    self.retire_artifact(store, artifact_id, RetireReason::Corrupt)?;
                    return Err(ArtifactError::corrupt(
                        "Private artifact integrity check failed.",
                    ));
                }
            }
            Err(ArtifactError::corrupt(
                "Private artifact changed while it was being verified.",
            ))
        }

        pub(super) fn renew_artifact(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            lease_id: &str,
        ) -> Result<Value, ArtifactError> {
            let _lock = self.lock()?;
            let ready = self.load_ready(store, artifact_id)?;
            let window = self.artifact_window(store, artifact_id, &ready.artifact)?;
            let now_mono = store.clock.now_monotonic_ms();
            let effective = self.effective_utc();
            let created = artifact_created(&ready.artifact)?;
            let hard_cap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
            let mut leases = leases_from_record(&ready.record)?;
            let Some(index) = leases
                .iter()
                .position(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
            else {
                return Err(ArtifactError::unavailable());
            };
            if leases[index].get("released").and_then(Value::as_bool) != Some(false) {
                return Err(ArtifactError::unavailable());
            }
            let expires_utc = leases[index]
                .get("expires_unix_ms")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease."))?;
            let expires_mono = self.lease_mono_expiry(store, artifact_id, lease_id, expires_utc);
            if now_mono >= expires_mono
                || now_mono >= window.hardcap
                || now_mono >= window.retention && now_mono >= window.hardcap
            {
                return Err(ArtifactError::unavailable());
            }
            let next_mono = now_mono
                .saturating_add(store.config.lease_ms)
                .min(window.hardcap);
            if next_mono <= now_mono {
                return Err(ArtifactError::unavailable());
            }
            let next_utc = effective
                .saturating_add(store.config.lease_ms)
                .min(hard_cap_utc)
                .max(effective);
            leases[index]["expires_unix_ms"] = json!(next_utc);
            write_ready_record(&ready.directory, &ready.artifact, &leases)?;
            self.remember_lease_mono(store, artifact_id, lease_id, next_mono);
            Ok(json!({
                "lease_id": lease_id,
                "lease_expires_unix_ms": next_utc,
            }))
        }

        pub(super) fn read_artifact(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            lease_id: &str,
            offset_bytes: u64,
            limit_bytes: u32,
        ) -> Result<Value, ArtifactError> {
            let ready = {
                let _lock = self.lock()?;
                let ready = self.load_ready(store, artifact_id)?;
                let window = self.artifact_window(store, artifact_id, &ready.artifact)?;
                let now_mono = store.clock.now_monotonic_ms();
                let leases = leases_from_record(&ready.record)?;
                let Some(lease) = leases
                    .iter()
                    .find(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
                else {
                    return Err(ArtifactError::unavailable());
                };
                if lease.get("released").and_then(Value::as_bool) != Some(false) {
                    return Err(ArtifactError::unavailable());
                }
                let expires_utc = lease
                    .get("expires_unix_ms")
                    .and_then(Value::as_u64)
                    .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease."))?;
                let expires_mono =
                    self.lease_mono_expiry(store, artifact_id, lease_id, expires_utc);
                if now_mono >= expires_mono || now_mono >= window.hardcap {
                    return Err(ArtifactError::unavailable());
                }
                // The payload descriptor is pinned while the metadata lock is
                // held.  A release or retirement after this point may unlink
                // the name, but this in-flight read keeps the bytes open.
                ready
            };

            if !self.cache_matches(artifact_id, &ready.stamp)
                && !self.verify_ready(store, &ready)?
            {
                self.retire_artifact(store, artifact_id, RetireReason::Corrupt)?;
                return Err(ArtifactError::corrupt(
                    "Private artifact integrity check failed.",
                ));
            }

            let total = ready
                .artifact
                .get("byte_count")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
            if offset_bytes > total {
                return Err(ArtifactError::range());
            }
            let length = u64::from(limit_bytes).min(total - offset_bytes);
            let mut buffer = vec![0u8; length as usize];
            if length > 0 {
                ready
                    .payload
                    .read_exact_at(&mut buffer, offset_bytes)
                    .map_err(|_| ArtifactError::io())?;
            }
            let after = file_stamp(&ready.payload.metadata().map_err(|_| ArtifactError::io())?);
            if after != ready.stamp {
                self.retire_artifact(store, artifact_id, RetireReason::Corrupt)?;
                return Err(ArtifactError::corrupt(
                    "Private artifact changed during the read.",
                ));
            }
            let eof = offset_bytes + length == total;
            Ok(json!({
                "artifact_id": artifact_id,
                "offset_bytes": offset_bytes,
                "total_bytes": total,
                "data_hex": hex_lower(&buffer),
                "eof": eof,
            }))
        }

        pub(super) fn release_artifact(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            lease_id: &str,
        ) -> Result<Value, ArtifactError> {
            let _lock = self.lock()?;
            let ready = self.load_ready(store, artifact_id)?;
            let mut leases = leases_from_record(&ready.record)?;
            let Some(index) = leases
                .iter()
                .position(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
            else {
                return Err(ArtifactError::unavailable());
            };
            if leases[index].get("released").and_then(Value::as_bool) == Some(true) {
                return Ok(json!({"released": true}));
            }
            leases[index]["released"] = json!(true);
            let now_mono = store.clock.now_monotonic_ms();
            self.prune_expired_leases_at(store, artifact_id, &mut leases, now_mono);
            prune_released_leases(&mut leases, store.config.max_leases_per_artifact);
            write_ready_record(&ready.directory, &ready.artifact, &leases)?;
            self.forget_lease_mono(store, artifact_id, lease_id);
            Ok(json!({"released": true}))
        }

        fn check_new_lease_allowed(
            &self,
            store: &ArtifactStore,
            ready: &Ready,
        ) -> Result<(), ArtifactError> {
            let artifact_id = ready
                .artifact
                .get("artifact_id")
                .and_then(Value::as_str)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
            let window = self.artifact_window(store, artifact_id, &ready.artifact)?;
            let now = store.clock.now_monotonic_ms();
            if now >= window.retention || now >= window.hardcap {
                return Err(ArtifactError::unavailable());
            }
            Ok(())
        }

        fn grant_lease(&self, store: &ArtifactStore, ready: Ready) -> Result<Value, ArtifactError> {
            let artifact_id = ready
                .artifact
                .get("artifact_id")
                .and_then(Value::as_str)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
            let window = self.artifact_window(store, artifact_id, &ready.artifact)?;
            let now_mono = store.clock.now_monotonic_ms();
            let effective = self.effective_utc();
            let created = artifact_created(&ready.artifact)?;
            let hard_cap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
            let mut leases = leases_from_record(&ready.record)?;
            let active = leases
                .iter()
                .filter(|lease| {
                    if lease.get("released").and_then(Value::as_bool) != Some(false) {
                        return false;
                    }
                    let Some(id) = lease.get("lease_id").and_then(Value::as_str) else {
                        return false;
                    };
                    let Some(utc) = lease.get("expires_unix_ms").and_then(Value::as_u64) else {
                        return false;
                    };
                    self.lease_mono_expiry(store, artifact_id, id, utc) > now_mono
                })
                .count();
            if active >= store.config.max_leases_per_artifact {
                return Err(ArtifactError::quota(
                    "Artifact already has the maximum number of open leases.",
                ));
            }
            let expires_mono = now_mono
                .saturating_add(store.config.lease_ms)
                .min(window.hardcap);
            if expires_mono <= now_mono {
                return Err(ArtifactError::unavailable());
            }
            let expires_utc = effective
                .saturating_add(store.config.lease_ms)
                .min(hard_cap_utc)
                .max(effective);
            self.prune_expired_leases_at(store, artifact_id, &mut leases, now_mono);
            let mut lease_id = None;
            for _ in 0..ID_ATTEMPTS {
                let candidate = random_id("lease1_")?;
                if !leases.iter().any(|lease| {
                    lease.get("lease_id").and_then(Value::as_str) == Some(candidate.as_str())
                }) {
                    lease_id = Some(candidate);
                    break;
                }
            }
            let lease_id = lease_id.ok_or_else(|| ArtifactError::io())?;
            leases.push(json!({
                "lease_id": lease_id,
                "expires_unix_ms": expires_utc,
                "released": false,
            }));
            write_ready_record(&ready.directory, &ready.artifact, &leases)?;
            self.remember_lease_mono(store, artifact_id, &lease_id, expires_mono);
            Ok(json!({
                "artifact": ready.artifact,
                "lease_id": lease_id,
                "lease_expires_unix_ms": expires_utc,
            }))
        }

        fn prune_expired_leases_at(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            leases: &mut Vec<Value>,
            now_mono: u64,
        ) {
            leases.retain(|lease| {
                if lease.get("released").and_then(Value::as_bool) == Some(true) {
                    return true;
                }
                let Some(id) = lease.get("lease_id").and_then(Value::as_str) else {
                    return false;
                };
                let Some(utc) = lease.get("expires_unix_ms").and_then(Value::as_u64) else {
                    return false;
                };
                self.lease_mono_expiry(store, artifact_id, id, utc) > now_mono
            });
        }

        pub(super) fn begin_staging(
            &self,
            store: &ArtifactStore,
            owner: &Owner,
            reserved_bytes: u64,
        ) -> Result<StagingInner<'_>, ArtifactError> {
            let _lock = self.lock()?;
            let mut report = SweepReport::default();
            self.sweep_locked(store, &mut report, false)?;
            let usage = self.usage_locked()?;
            if usage.staging >= store.config.max_active_producers {
                return Err(ArtifactError::quota("Artifact producer slots are full."));
            }
            if usage.artifacts >= store.config.max_artifacts {
                return Err(ArtifactError::quota(
                    "Artifact count limit reached for this instance.",
                ));
            }
            let charged = usage
                .charged_bytes
                .checked_add(reserved_bytes)
                .ok_or_else(|| ArtifactError::quota("Artifact quota overflow."))?;
            if charged > store.config.instance_capacity_bytes {
                return Err(ArtifactError::quota(
                    "Artifact storage quota would be exceeded.",
                ));
            }

            let now = self.effective_utc();
            let mut artifact_id = None;
            for _ in 0..ID_ATTEMPTS {
                let candidate = random_id("art1_")?;
                match mkdir_at(self.root.as_raw_fd(), &candidate) {
                    Ok(()) => {
                        artifact_id = Some(candidate);
                        break;
                    }
                    Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                    Err(error) => return Err(map_io(error)),
                }
            }
            let artifact_id = artifact_id.ok_or_else(|| ArtifactError::io())?;
            let result = (|| {
                let directory = self.open_artifact_directory(&artifact_id)?;
                let file = create_private_file(directory.as_raw_fd(), PAYLOAD_PART)?;
                let record = json!({
                    "version": 1,
                    "state": "staging",
                    "artifact_id": artifact_id.clone(),
                    "owner": owner.to_value(),
                    "created_unix_ms": now,
                    "reserved_bytes": reserved_bytes,
                });
                write_record_atomic(&directory, &record)?;
                sync_directory(directory.as_raw_fd())?;
                Ok(StagingInner {
                    artifact_id: artifact_id.clone(),
                    owner: owner.clone(),
                    file,
                    _marker: std::marker::PhantomData,
                })
            })();
            if result.is_err() {
                let _ = remove_artifact_directory(self.root.as_raw_fd(), &artifact_id);
            }
            result
        }

        pub(super) fn finish_staging(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            owner: &Owner,
            reserved_bytes: u64,
            written: u64,
            file: File,
            format: Value,
        ) -> Result<Value, ArtifactError> {
            let _lock = self.lock()?;
            let directory = self.open_artifact_directory(artifact_id)?;
            let Some(record) = read_record(&directory)? else {
                return Err(ArtifactError::new(
                    "cancelled",
                    "Artifact staging record is no longer present.",
                ));
            };
            if record.get("state").and_then(Value::as_str) != Some("staging") {
                return Err(ArtifactError::new(
                    "cancelled",
                    "Artifact staging was retired before commit.",
                ));
            }
            if record.get("artifact_id").and_then(Value::as_str) != Some(artifact_id) {
                return Err(ArtifactError::corrupt("Malformed staging record."));
            }
            let recorded_owner = record
                .get("owner")
                .and_then(Owner::from_value)
                .ok_or_else(|| ArtifactError::corrupt("Malformed staging owner."))?;
            if recorded_owner != *owner {
                return Err(ArtifactError::unavailable());
            }
            let created = record
                .get("created_unix_ms")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed staging timestamp."))?;
            let now = self.effective_utc();
            if now >= safe_add(created, store.config.staging_ttl_ms)? {
                return Err(ArtifactError::new(
                    "deadline",
                    "Artifact staging deadline has elapsed.",
                ));
            }
            if record.get("reserved_bytes").and_then(Value::as_u64) != Some(reserved_bytes) {
                return Err(ArtifactError::corrupt("Malformed staging reservation."));
            }

            file.sync_all().map_err(|_| ArtifactError::io())?;
            let metadata = file.metadata().map_err(|_| ArtifactError::io())?;
            if !metadata.is_file()
                || metadata.size() != written
                || written > reserved_bytes
                || written > store.config.max_payload_bytes
            {
                return Err(ArtifactError::limit(
                    "Staged artifact length does not match its reservation.",
                ));
            }
            verify_private_file(&metadata, true).map_err(|_| ArtifactError::denied())?;
            let sha256 = hash_file(&file, written)?;
            let created_unix_ms = now;
            let expires_unix_ms = safe_add(created_unix_ms, store.config.retention_ms)?;
            let artifact = json!({
                "version": 1,
                "artifact_id": artifact_id,
                "owner": owner.to_value(),
                "created_unix_ms": created_unix_ms,
                "expires_unix_ms": expires_unix_ms,
                "byte_count": written,
                "sha256": sha256,
                "format": format,
            });
            if !artifact_schema().is_valid(&artifact) {
                return Err(ArtifactError::invalid(
                    "Artifact metadata or format does not match the planned schema.",
                ));
            }

            rename_at(
                directory.as_raw_fd(),
                PAYLOAD_PART,
                directory.as_raw_fd(),
                PAYLOAD_NAME,
            )
            .map_err(|_| ArtifactError::io())?;
            sync_directory(directory.as_raw_fd())?;
            if let Err(error) = write_ready_record(&directory, &artifact, &[]) {
                let _ = rename_at(
                    directory.as_raw_fd(),
                    PAYLOAD_NAME,
                    directory.as_raw_fd(),
                    PAYLOAD_PART,
                );
                let _ = sync_directory(directory.as_raw_fd());
                return Err(error);
            }
            let _ = self.collect_commit_residue(artifact_id, owner, directory);
            self.remember_artifact_mono(store, artifact_id);
            // `rename` changes the payload ctime on some filesystems, so the
            // verified stamp is taken again after publication.
            let published_stamp = file_stamp(&file.metadata().map_err(|_| ArtifactError::io())?);
            self.remember(artifact_id, published_stamp);
            Ok(artifact)
        }

        pub(super) fn commit_staged(
            &self,
            store: &ArtifactStore,
            owner: &Owner,
            artifact_id: &str,
        ) -> Result<Value, ArtifactError> {
            let _lock = self.lock()?;
            let directory = self.open_artifact_directory(artifact_id)?;
            if let Some(record) = read_record(&directory)? {
                match record.get("state").and_then(Value::as_str) {
                    Some("ready") => {
                        // Idempotent recovery: the ready manifest is the
                        // visibility point, even if the caller lost the
                        // original success response.
                        let ready = self.load_ready(store, artifact_id)?;
                        let committed_owner = ready
                            .artifact
                            .get("owner")
                            .and_then(Owner::from_value)
                            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact owner."))?;
                        if committed_owner != *owner {
                            return Err(ArtifactError::unavailable());
                        }
                        let verified = if self.cache_matches(artifact_id, &ready.stamp) {
                            true
                        } else {
                            self.verify_ready(store, &ready)?
                        };
                        if !verified {
                            drop(ready);
                            let _ =
                                self.retire_locked(store, artifact_id, RetireReason::Corrupt)?;
                            return Err(ArtifactError::corrupt(
                                "Private artifact integrity check failed.",
                            ));
                        }
                        let artifact = ready.artifact.clone();
                        drop(ready);
                        let _ = self.collect_commit_residue(artifact_id, owner, directory);
                        // Do not create a fresh monotonic window here: an
                        // idempotent commit after process restart must derive
                        // any remaining lifetime from the persisted UTC
                        // watermark, never from the new process start.
                        let _ = self.artifact_window(store, artifact_id, &artifact);
                        Ok(artifact)
                    }
                    Some("retired") => Err(ArtifactError::unavailable()),
                    Some("staging") => Err(ArtifactError::new(
                        "unavailable",
                        "Artifact staging has not been published by its writer.",
                    )),
                    _ => Err(ArtifactError::corrupt(
                        "Malformed private artifact journal.",
                    )),
                }
            } else {
                let staged = read_staged(&directory)?;
                let reservation = read_reservation(&directory)?;
                let manifest = staged.as_ref().or(reservation.as_ref());
                let Some(manifest) = manifest else {
                    return Err(ArtifactError::unavailable());
                };
                if manifest.get("artifact_id").and_then(Value::as_str) != Some(artifact_id) {
                    return Err(ArtifactError::corrupt(
                        "Staged artifact ID does not match its directory.",
                    ));
                }
                let staged_owner = staged.as_ref().and_then(record_owner);
                let reservation_owner = reservation.as_ref().and_then(record_owner);
                if staged_owner.is_some()
                    && reservation_owner.is_some()
                    && staged_owner != reservation_owner
                {
                    return Err(ArtifactError::corrupt(
                        "Staged and reserved owner disagree.",
                    ));
                }
                let recorded_owner = staged_owner
                    .clone()
                    .or_else(|| reservation_owner.clone())
                    .ok_or_else(|| ArtifactError::corrupt("Malformed staging owner."))?;
                if recorded_owner != *owner {
                    return Err(ArtifactError::unavailable());
                }
                let staged_created = staged
                    .as_ref()
                    .and_then(|value| value.get("created_unix_ms"))
                    .and_then(Value::as_u64);
                let reserved_created = reservation
                    .as_ref()
                    .and_then(|value| value.get("created_unix_ms"))
                    .and_then(Value::as_u64);
                let created = reserved_created
                    .or(staged_created)
                    .ok_or_else(|| ArtifactError::corrupt("Malformed staged timestamp."))?;
                let staged_reserved = staged
                    .as_ref()
                    .and_then(|value| value.get("reserved_bytes"))
                    .and_then(Value::as_u64);
                let reserved_reserved = reservation
                    .as_ref()
                    .and_then(|value| value.get("reserved_bytes"))
                    .and_then(Value::as_u64);
                if staged_reserved.is_some()
                    && reserved_reserved.is_some()
                    && staged_reserved != reserved_reserved
                {
                    return Err(ArtifactError::corrupt(
                        "Staged and reserved byte reservations disagree.",
                    ));
                }
                let reserved = reserved_reserved
                    .or(staged_reserved)
                    .ok_or_else(|| ArtifactError::corrupt("Malformed staged reservation."))?;
                let staged_bytes = staged
                    .as_ref()
                    .and_then(|value| value.get("byte_count"))
                    .and_then(Value::as_u64);
                let expected = reservation
                    .as_ref()
                    .and_then(|value| value.get("expected_bytes"))
                    .and_then(Value::as_u64)
                    .or(staged_bytes)
                    .unwrap_or(reserved);
                if staged_bytes.is_some() && staged_bytes != Some(expected) {
                    return Err(ArtifactError::corrupt(
                        "Staged byte count does not match its reservation.",
                    ));
                }
                let byte_count = expected;
                if reserved > store.config.max_payload_bytes
                    || byte_count > reserved
                    || byte_count > store.config.max_payload_bytes
                {
                    return Err(ArtifactError::limit(
                        "Staged artifact exceeds its reservation or the managed limit.",
                    ));
                }
                let staged_format = staged
                    .as_ref()
                    .and_then(|value| value.get("format"))
                    .cloned();
                let reserved_format = reservation
                    .as_ref()
                    .and_then(|value| value.get("format"))
                    .cloned();
                if staged_format.is_some()
                    && reserved_format.is_some()
                    && staged_format != reserved_format
                {
                    return Err(ArtifactError::corrupt(
                        "Staged and reserved format metadata disagree.",
                    ));
                }
                let format = staged_format
                    .or(reserved_format)
                    .ok_or_else(|| ArtifactError::corrupt("Missing staged format."))?;
                let now = self.effective_utc();
                if now >= safe_add(created, store.config.staging_ttl_ms)? {
                    return Err(ArtifactError::new(
                        "deadline",
                        "Artifact staging deadline has elapsed.",
                    ));
                }
                let usage = self.usage_excluding_locked(Some(artifact_id))?;
                if usage.artifacts.saturating_add(1) > store.config.max_artifacts {
                    return Err(ArtifactError::quota(
                        "Artifact count limit would be exceeded by commit.",
                    ));
                }
                let charged = usage
                    .charged_bytes
                    .checked_add(byte_count)
                    .ok_or_else(|| ArtifactError::quota("Artifact quota overflow."))?;
                if charged > store.config.instance_capacity_bytes {
                    return Err(ArtifactError::quota(
                        "Artifact storage quota would be exceeded by commit.",
                    ));
                }
                if staged.is_some() {
                    sync_control_file(&directory, STAGED_NAME)?;
                }
                if reservation.is_some() {
                    sync_control_file(&directory, RESERVATION_NAME)?;
                }
                sync_directory(directory.as_raw_fd())?;
                let payload = open_payload(&directory, byte_count, "staged payload")?;
                payload.sync_all().map_err(|_| ArtifactError::io())?;
                let metadata = payload.metadata().map_err(|_| ArtifactError::io())?;
                let stamp = file_stamp(&metadata);
                let sha256 = hash_file(&payload, byte_count)?;
                let expected_sha = staged
                    .as_ref()
                    .and_then(|value| value.get("expected_sha256"))
                    .and_then(Value::as_str)
                    .or_else(|| {
                        reservation
                            .as_ref()
                            .and_then(|value| value.get("expected_sha256"))
                            .and_then(Value::as_str)
                    });
                if let Some(expected) = expected_sha {
                    if !valid_sha256(expected) {
                        return Err(ArtifactError::corrupt(
                            "Malformed staged digest expectation.",
                        ));
                    }
                    if expected != sha256 {
                        return Err(ArtifactError::new(
                            "source_changed",
                            "Staged artifact digest does not match its producer descriptor.",
                        ));
                    }
                }
                let artifact = json!({
                    "version": 1,
                    "artifact_id": artifact_id,
                    "owner": owner.to_value(),
                    "created_unix_ms": now,
                    "expires_unix_ms": safe_add(now, store.config.retention_ms)?,
                    "byte_count": byte_count,
                    "sha256": sha256,
                    "format": format,
                });
                if !artifact_schema().is_valid(&artifact) {
                    return Err(ArtifactError::corrupt(
                        "Staged artifact metadata does not match the planned schema.",
                    ));
                }
                write_ready_record(&directory, &artifact, &[])?;
                let _ = self.collect_commit_residue(artifact_id, owner, directory);
                self.remember_artifact_mono(store, artifact_id);
                self.remember(artifact_id, stamp);
                Ok(artifact)
            }
        }

        fn collect_commit_residue(
            &self,
            artifact_id: &str,
            owner: &Owner,
            directory: File,
        ) -> Result<(), ArtifactError> {
            let inventory =
                artifact_cleanup_inventory(self.root.as_raw_fd(), artifact_id, directory)?;
            if read_cleanup_owner(&inventory.directory, artifact_id)?.as_ref() != Some(owner) {
                return Err(ArtifactError::unavailable());
            }
            inventory.check_complete()?;
            for name in COMMIT_RESIDUE {
                if inventory.entries.contains_key(name) {
                    inventory.unlink(name)?;
                }
            }
            Ok(())
        }

        pub(super) fn cleanup_staging(
            &self,
            store: &ArtifactStore,
            owner: &Owner,
            artifact_id: &str,
            _terminal_reason: RetireReason,
        ) -> Result<bool, ArtifactError> {
            let _lock = self.lock()?;
            self.cleanup_staging_locked(store, owner, artifact_id)
        }

        fn cleanup_staging_locked(
            &self,
            store: &ArtifactStore,
            owner: &Owner,
            artifact_id: &str,
        ) -> Result<bool, ArtifactError> {
            let Ok(directory) = self.open_artifact_directory(artifact_id) else {
                return Ok(false);
            };
            let Ok(inventory) =
                artifact_cleanup_inventory(self.root.as_raw_fd(), artifact_id, directory)
            else {
                return Ok(false);
            };
            let directory = &inventory.directory;
            if let Some(record) = read_record(directory)? {
                if record.get("state").and_then(Value::as_str) != Some("staging") {
                    return Ok(false);
                }
            }
            if read_cleanup_owner(directory, artifact_id)?
                .is_some_and(|recorded| recorded != *owner)
            {
                return Err(ArtifactError::unavailable());
            }
            // A journal-less directory has no owner to verify.  Reaching this
            // point is only possible through the explicit cleanup API; age and
            // heartbeat alone never call it.
            let removed = remove_artifact_inventory(&inventory)?;
            if removed {
                self.forget_artifact_mono(store, artifact_id);
                self.forget(artifact_id);
            }
            Ok(removed)
        }

        pub(super) fn committed_artifact(
            &self,
            store: &ArtifactStore,
            owner: &Owner,
            artifact_id: &str,
        ) -> Result<Value, ArtifactError> {
            let _lock = self.lock_with(libc::LOCK_SH)?;
            let ready = self.load_ready(store, artifact_id)?;
            if Owner::from_value(&ready.artifact["owner"]).as_ref() != Some(owner) {
                return Err(ArtifactError::unavailable());
            }
            if !self.verify_ready(store, &ready)? {
                return Err(ArtifactError::corrupt(
                    "Committed artifact payload digest disagrees with its descriptor.",
                ));
            }
            Ok(ready.artifact)
        }

        pub(super) fn abort_staging(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
        ) -> Result<(), ArtifactError> {
            let _lock = self.lock()?;
            let Ok(directory) = self.open_artifact_directory(artifact_id) else {
                return Ok(());
            };
            match read_record(&directory)? {
                None => {
                    // A journal-less directory is pinned.  Only the explicit
                    // cleanup_staging API may remove it.
                }
                Some(record) => match record.get("state").and_then(Value::as_str) {
                    Some("staging") => {
                        let inventory = artifact_cleanup_inventory(
                            self.root.as_raw_fd(),
                            artifact_id,
                            directory,
                        )?;
                        let owner = read_cleanup_owner(&inventory.directory, artifact_id)?
                            .ok_or_else(|| ArtifactError::corrupt("Missing staging owner."))?;
                        if !owner.in_scope(&store.scope) {
                            return Err(ArtifactError::unavailable());
                        }
                        remove_artifact_inventory(&inventory)?;
                    }
                    Some("ready") | Some("retired") => {}
                    _ => {
                        return Err(ArtifactError::corrupt(
                            "Malformed private artifact journal.",
                        ));
                    }
                },
            }
            self.forget_artifact_mono(store, artifact_id);
            Ok(())
        }

        pub(super) fn retire_artifact(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            reason: RetireReason,
        ) -> Result<(), ArtifactError> {
            let _lock = self.lock()?;
            self.retire_locked(store, artifact_id, reason)?;
            Ok(())
        }

        fn retire_locked(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            reason: RetireReason,
        ) -> Result<bool, ArtifactError> {
            self.retire_owned_locked(store, artifact_id, reason, None)
        }

        fn retire_owned_locked(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
            reason: RetireReason,
            expected_owner: Option<&Owner>,
        ) -> Result<bool, ArtifactError> {
            let Ok(directory) = self.open_artifact_directory(artifact_id) else {
                return Ok(false);
            };
            let Ok(inventory) =
                artifact_cleanup_inventory(self.root.as_raw_fd(), artifact_id, directory)
            else {
                return Ok(false);
            };
            let directory = &inventory.directory;
            let Some(owner) = read_cleanup_owner(directory, artifact_id)? else {
                // Journal-less directories require separate, artifact-specific evidence.
                return Ok(false);
            };
            if owner.instance_id != store.scope.instance_id
                || expected_owner.is_some_and(|expected| expected != &owner)
            {
                return Err(ArtifactError::unavailable());
            }
            let record = read_record(directory)?;
            match record.as_ref().and_then(|record| record["state"].as_str()) {
                None | Some("staging") => {
                    let removed = remove_artifact_inventory(&inventory)?;
                    if removed {
                        self.forget_artifact_mono(store, artifact_id);
                    }
                    Ok(removed)
                }
                Some("ready") => {
                    leases_from_record(record.as_ref().expect("ready record"))?;
                    inventory.check_complete()?;
                    let retired = json!({
                        "version": 1,
                        "state": "retired",
                        "artifact_id": artifact_id,
                        "owner": owner.to_value(),
                        "retired_unix_ms": self.effective_utc(),
                        "reason": reason.as_str(),
                    });
                    write_record_atomic(directory, &retired)?;
                    self.forget(artifact_id);
                    self.forget_artifact_mono(store, artifact_id);
                    for name in inventory.entries.keys() {
                        if !matches!(name.as_str(), RECORD_NAME | RECORD_TEMP) {
                            inventory.unlink(name)?;
                        }
                    }
                    Ok(true)
                }
                Some("retired") => {
                    self.forget_artifact_mono(store, artifact_id);
                    Ok(true)
                }
                _ => Err(ArtifactError::corrupt(
                    "Malformed private artifact journal.",
                )),
            }
        }

        pub(super) fn invalidate(
            &self,
            store: &ArtifactStore,
            project_id: Option<&str>,
            session_id: Option<&str>,
            reason: RetireReason,
        ) -> Result<SweepReport, ArtifactError> {
            let _lock = self.lock()?;
            let mut report = SweepReport::default();
            let names = list_directory(self.root.as_raw_fd())?;
            for name in names {
                let name = String::from_utf8_lossy(&name).into_owned();
                if !valid_artifact_id(&name) {
                    continue;
                }
                report.inspected += 1;
                let Ok(directory) = self.open_artifact_directory(&name) else {
                    report.quarantined.push(name);
                    continue;
                };
                let record = read_record(&directory)?;
                let staged = if record.is_none() {
                    read_staged(&directory)?
                } else {
                    None
                };
                if record.is_none() && staged.is_none() {
                    continue;
                }
                let manifest = record.as_ref().or(staged.as_ref()).expect("manifest");
                let Some(owner) = artifact_manifest_owner(manifest, &name).filter(|owner| {
                    owner.instance_id == store.scope.instance_id
                        && project_id.is_none_or(|value| owner.project_id == value)
                        && session_id.is_none_or(|value| owner.session_id == value)
                }) else {
                    continue;
                };
                let state = record
                    .as_ref()
                    .and_then(|record| record.get("state"))
                    .and_then(Value::as_str)
                    .unwrap_or("staging");
                match Some(state) {
                    Some("staging") => {
                        drop(directory);
                        if self.retire_owned_locked(store, &name, reason, Some(&owner))? {
                            report.removed += 1;
                        } else {
                            report.deferred += 1;
                        }
                    }
                    Some("ready") => {
                        // Drop the pre-read descriptor before reopening through
                        // the retirement path, which writes the tombstone.
                        drop(directory);
                        if self.retire_owned_locked(store, &name, reason, Some(&owner))? {
                            report.retired += 1;
                        } else {
                            report.deferred += 1;
                        }
                    }
                    Some("retired") => {}
                    _ => report.quarantined.push(name),
                }
            }
            Ok(report)
        }

        pub(super) fn sweep(
            &self,
            store: &ArtifactStore,
            verify_hashes: bool,
        ) -> Result<SweepReport, ArtifactError> {
            let _lock = self.lock()?;
            let mut report = SweepReport::default();
            self.sweep_locked(store, &mut report, verify_hashes)?;
            Ok(report)
        }

        fn sweep_locked(
            &self,
            store: &ArtifactStore,
            report: &mut SweepReport,
            verify_hashes: bool,
        ) -> Result<(), ArtifactError> {
            let utc_now = self.effective_utc();
            let names = list_directory(self.root.as_raw_fd())?;
            for name in names {
                if matches!(
                    name.as_slice(),
                    b"instance.lock" | b"clock.json" | b"clock.json.tmp"
                ) {
                    continue;
                }
                let name_string = String::from_utf8_lossy(&name).into_owned();
                if !valid_artifact_id(&name_string) {
                    report.quarantined.push(name_string);
                    continue;
                }
                report.inspected += 1;
                let directory = match self.open_artifact_directory(&name_string) {
                    Ok(directory) => directory,
                    Err(_) => {
                        report.quarantined.push(name_string);
                        continue;
                    }
                };
                let record = match read_record(&directory) {
                    Ok(record) => record,
                    Err(_) => {
                        drop(directory);
                        report.quarantined.push(name_string);
                        continue;
                    }
                };
                let staged = if record.is_none() {
                    match read_staging_manifest(&directory) {
                        Ok(staged) => staged,
                        Err(_) => {
                            drop(directory);
                            report.quarantined.push(name_string);
                            continue;
                        }
                    }
                } else {
                    None
                };
                if record.is_none() && staged.is_none() {
                    // No serialized owner or terminal proof exists.  Age and
                    // heartbeat are not death evidence, so pin the directory
                    // and require an explicit cleanup_staging call.
                    drop(directory);
                    report.deferred += 1;
                    report.pending_cleanup.push(name_string);
                    continue;
                }
                let manifest = record.as_ref().or(staged.as_ref()).expect("manifest");
                let state = record
                    .as_ref()
                    .and_then(|record| record.get("state"))
                    .and_then(Value::as_str)
                    .unwrap_or("staging");
                match Some(state) {
                    Some("staging") => {
                        let owner = record_owner(manifest);
                        let Some(owner) = owner else {
                            report.quarantined.push(name_string);
                            continue;
                        };
                        let created = manifest.get("created_unix_ms").and_then(Value::as_u64);
                        let expired = created
                            .and_then(|created| safe_add(created, store.config.staging_ttl_ms).ok())
                            .is_some_and(|deadline| utc_now >= deadline);
                        if owner.session_id != store.scope.session_id || expired {
                            // Session replacement and elapsed age are not
                            // deletion evidence.  Keep the reservation charged
                            // until maintenance supplies terminal job or
                            // confirmed-death evidence.
                            report.deferred += 1;
                            report.pending_cleanup.push(name_string);
                        }
                    }
                    Some("ready") => {
                        let artifact =
                            match record.as_ref().and_then(|record| record.get("artifact")) {
                                Some(artifact) => artifact.clone(),
                                None => {
                                    report.quarantined.push(name_string);
                                    continue;
                                }
                            };
                        let artifact_id = artifact
                            .get("artifact_id")
                            .and_then(Value::as_str)
                            .unwrap_or_default();
                        let owner = artifact.get("owner").and_then(Owner::from_value);
                        let valid = artifact_id == name_string
                            && artifact_schema().is_valid(&artifact)
                            && owner.is_some();
                        if !valid {
                            drop(directory);
                            report.quarantined.push(name_string);
                            continue;
                        }
                        let owner = owner.unwrap();
                        if owner.instance_id != store.scope.instance_id {
                            drop(directory);
                            report.quarantined.push(name_string);
                            continue;
                        }
                        if owner.session_id != store.scope.session_id {
                            // A ready artifact from an old generation is pinned
                            // until maintenance supplies confirmed generation
                            // death or terminal job evidence.
                            drop(directory);
                            report.deferred += 1;
                            report.pending_cleanup.push(name_string);
                            continue;
                        }
                        let byte_count = artifact
                            .get("byte_count")
                            .and_then(Value::as_u64)
                            .unwrap_or(u64::MAX);
                        let payload = match open_payload(&directory, byte_count, "artifact payload")
                        {
                            Ok(payload) => payload,
                            Err(error) if error.is_retryable() => {
                                report.deferred += 1;
                                continue;
                            }
                            Err(_) => {
                                drop(directory);
                                if self.retire_locked(store, &name_string, RetireReason::Corrupt)? {
                                    report.retired += 1;
                                } else {
                                    report.deferred += 1;
                                }
                                continue;
                            }
                        };
                        let metadata = payload.metadata().map_err(|_| ArtifactError::io())?;
                        let stamp = file_stamp(&metadata);
                        let ready = Ready {
                            directory,
                            payload,
                            record: record.as_ref().expect("ready record").clone(),
                            artifact: artifact.clone(),
                            stamp,
                        };
                        let verified = !verify_hashes
                            || self.cache_matches(&name_string, &stamp)
                            || self.verify_ready(store, &ready)?;
                        if !verified {
                            drop(ready);
                            if self.retire_locked(store, &name_string, RetireReason::Corrupt)? {
                                report.retired += 1;
                            } else {
                                report.deferred += 1;
                            }
                            continue;
                        }
                        let leases = match leases_from_record(&ready.record) {
                            Ok(leases) => leases,
                            Err(_) => {
                                drop(ready);
                                report.quarantined.push(name_string);
                                continue;
                            }
                        };
                        let window = self
                            .artifact_window(store, &name_string, &artifact)
                            .unwrap_or(MonoWindow {
                                retention: 0,
                                hardcap: 0,
                            });
                        // Sample monotonic time after any lazy window
                        // initialization so an already-expired UTC record maps
                        // to an expired window in this same sweep.
                        let decision_mono = store.clock.now_monotonic_ms();
                        let active = decision_mono < window.hardcap
                            && leases.iter().any(|lease| {
                                if lease.get("released").and_then(Value::as_bool) != Some(false) {
                                    return false;
                                }
                                let Some(id) = lease.get("lease_id").and_then(Value::as_str) else {
                                    return false;
                                };
                                let Some(expires) =
                                    lease.get("expires_unix_ms").and_then(Value::as_u64)
                                else {
                                    return false;
                                };
                                self.lease_mono_expiry(store, &name_string, id, expires)
                                    > decision_mono
                            });
                        let directory = ready.directory;
                        if decision_mono >= window.retention && !active {
                            drop(directory);
                            if self.retire_locked(store, &name_string, RetireReason::Expired)? {
                                report.retired += 1;
                            } else {
                                report.deferred += 1;
                            }
                        } else if has_commit_residue(&directory)
                            && self
                                .collect_commit_residue(&name_string, &owner, directory)
                                .is_err()
                        {
                            report.deferred += 1;
                            report.pending_cleanup.push(name_string);
                        }
                    }
                    Some("retired") => {
                        let cleanup = (|| {
                            let inventory = artifact_cleanup_inventory(
                                self.root.as_raw_fd(),
                                &name_string,
                                directory,
                            )?;
                            let owner = read_cleanup_owner(&inventory.directory, &name_string)?
                                .ok_or_else(|| {
                                    ArtifactError::corrupt(
                                        "Retired artifact has no validated owner.",
                                    )
                                })?;
                            if owner.instance_id != store.scope.instance_id {
                                return Err(ArtifactError::denied());
                            }
                            let retired = plausible_time(manifest, "retired_unix_ms", utc_now)
                                .ok_or_else(|| {
                                    ArtifactError::corrupt("Invalid retired artifact timestamp.")
                                })?;
                            if utc_now >= safe_add(retired, store.config.tombstone_ms)? {
                                remove_artifact_inventory(&inventory)
                            } else {
                                // Keep the durable tombstone and retry just the
                                // residual data after an interrupted retirement.
                                inventory.check_complete()?;
                                for name in inventory.entries.keys() {
                                    if name != RECORD_NAME {
                                        inventory.unlink(name)?;
                                    }
                                }
                                Ok(false)
                            }
                        })();
                        match cleanup {
                            Ok(true) => report.removed += 1,
                            Ok(false) => {}
                            Err(_) => {
                                report.deferred += 1;
                                report.pending_cleanup.push(name_string);
                            }
                        }
                    }
                    _ => report.quarantined.push(name_string),
                }
            }
            Ok(())
        }

        fn usage_locked(&self) -> Result<Usage, ArtifactError> {
            self.usage_excluding_locked(None)
        }

        fn usage_excluding_locked(&self, skip: Option<&str>) -> Result<Usage, ArtifactError> {
            let mut usage = Usage::default();
            let names = list_directory(self.root.as_raw_fd())?;
            for name in names {
                let name = String::from_utf8_lossy(&name).into_owned();
                if !valid_artifact_id(&name) || skip == Some(name.as_str()) {
                    continue;
                }
                let Ok(directory) = self.open_artifact_directory(&name) else {
                    continue;
                };
                let record = read_charge_manifest(&directory)?;
                let Some(record) = record else {
                    continue;
                };
                let state = record.get("state").and_then(Value::as_str).unwrap_or(
                    if record.get("reserved_bytes").is_some() {
                        "staging"
                    } else {
                        ""
                    },
                );
                match Some(state) {
                    Some("reserving" | "reserved" | "staging") => {
                        let reserved = record
                            .get("reserved_bytes")
                            .and_then(Value::as_u64)
                            .ok_or_else(|| {
                                ArtifactError::corrupt("Malformed private artifact reservation.")
                            })?;
                        usage.staging += 1;
                        usage.artifacts += 1;
                        usage.charged_bytes = usage.charged_bytes.saturating_add(reserved);
                    }
                    Some("ready") => {
                        let bytes = record
                            .get("artifact")
                            .and_then(|artifact| artifact.get("byte_count"))
                            .and_then(Value::as_u64)
                            .ok_or_else(|| {
                                ArtifactError::corrupt("Malformed private artifact record.")
                            })?;
                        usage.artifacts += 1;
                        usage.charged_bytes = usage.charged_bytes.saturating_add(bytes);
                    }
                    Some("retired") => {}
                    _ => {
                        return Err(ArtifactError::corrupt(
                            "Malformed private artifact journal state.",
                        ));
                    }
                }
            }
            Ok(usage)
        }

        fn open_artifact_directory(&self, artifact_id: &str) -> Result<File, ArtifactError> {
            open_existing_child_directory(&self.root, artifact_id, true).map_err(
                |error| match error.kind() {
                    io::ErrorKind::NotFound => ArtifactError::unavailable(),
                    io::ErrorKind::PermissionDenied => ArtifactError::denied(),
                    _ if invalid_entry(&error) => {
                        ArtifactError::corrupt("Artifact directory is not a private directory.")
                    }
                    _ => ArtifactError::io(),
                },
            )
        }

        fn load_ready(
            &self,
            store: &ArtifactStore,
            artifact_id: &str,
        ) -> Result<Ready, ArtifactError> {
            let directory = self.open_artifact_directory(artifact_id)?;
            let record = read_record(&directory)?.ok_or_else(ArtifactError::unavailable)?;
            if record.get("state").and_then(Value::as_str) != Some("ready") {
                return Err(ArtifactError::unavailable());
            }
            let artifact = record
                .get("artifact")
                .cloned()
                .ok_or_else(|| ArtifactError::corrupt("Malformed ready record."))?;
            if !artifact_schema().is_valid(&artifact) {
                return Err(ArtifactError::corrupt("Malformed artifact metadata."));
            }
            if artifact.get("artifact_id").and_then(Value::as_str) != Some(artifact_id) {
                return Err(ArtifactError::corrupt(
                    "Artifact ID does not match its directory.",
                ));
            }
            let owner = artifact
                .get("owner")
                .and_then(Owner::from_value)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact owner."))?;
            if owner.instance_id != store.scope.instance_id
                || owner.session_id != store.scope.session_id
                || owner.project_id != store.scope.project_id
            {
                return Err(ArtifactError::unavailable());
            }
            let byte_count = artifact
                .get("byte_count")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact size."))?;
            if byte_count > store.config.max_payload_bytes {
                return Err(ArtifactError::corrupt(
                    "Artifact size exceeds the managed limit.",
                ));
            }
            let created = artifact_created(&artifact)?;
            let expires = artifact
                .get("expires_unix_ms")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact expiry."))?;
            let hard_cap = safe_add(created, store.config.hard_lease_cap_ms)?;
            if expires < created || expires > hard_cap {
                return Err(ArtifactError::corrupt("Artifact expiry is out of range."));
            }
            let payload = open_payload(&directory, byte_count, "artifact payload")?;
            let metadata = payload.metadata().map_err(|_| ArtifactError::io())?;
            let stamp = file_stamp(&metadata);
            leases_from_record(&record)?;
            Ok(Ready {
                directory,
                payload,
                record,
                artifact,
                stamp,
            })
        }

        fn verify_ready(
            &self,
            store: &ArtifactStore,
            ready: &Ready,
        ) -> Result<bool, ArtifactError> {
            if self.cache_matches(
                ready
                    .artifact
                    .get("artifact_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default(),
                &ready.stamp,
            ) {
                return Ok(true);
            }
            let id = ready
                .artifact
                .get("artifact_id")
                .and_then(Value::as_str)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
            let expected = ready
                .artifact
                .get("sha256")
                .and_then(Value::as_str)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact digest."))?;
            let size = ready
                .artifact
                .get("byte_count")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact size."))?;
            record_verification_hash(id);
            let actual = hash_file(&ready.payload, size)?;
            if actual != expected {
                self.forget(id);
                return Ok(false);
            }
            let after = file_stamp(&ready.payload.metadata().map_err(|_| ArtifactError::io())?);
            if after != ready.stamp {
                return Ok(false);
            }
            self.remember(id, after);
            // Keep the store parameter in the signature for future generation
            // checks and to mirror the platform-neutral API.
            let _ = store;
            Ok(true)
        }

        fn cache_matches(&self, artifact_id: &str, stamp: &FileStamp) -> bool {
            verified_cache()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .get(&VerifiedKey {
                    root: self.root_key,
                    artifact: artifact_id.to_owned(),
                })
                == Some(stamp)
        }

        fn remember(&self, artifact_id: &str, stamp: FileStamp) {
            verified_cache()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(
                    VerifiedKey {
                        root: self.root_key,
                        artifact: artifact_id.to_owned(),
                    },
                    stamp,
                );
        }

        fn forget(&self, artifact_id: &str) {
            verified_cache()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .remove(&VerifiedKey {
                    root: self.root_key,
                    artifact: artifact_id.to_owned(),
                });
        }
    }

    pub(super) fn maintain(
        bridge_directory: &Path,
        evidence: &MaintenanceEvidence,
        clock: Arc<dyn Clock>,
    ) -> Result<MaintenanceReport, ArtifactError> {
        let mut report = MaintenanceReport::default();
        let mut scopes: BTreeSet<(String, String, String)> = BTreeSet::new();
        let bridge = open_or_create_bridge(bridge_directory)?;
        let instances = match open_existing_child_directory(&bridge, "instances", false) {
            Ok(instances) => instances,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(report),
            Err(error) => return Err(map_io(error)),
        };
        let names = list_directory(instances.as_raw_fd())?;
        let mut dead_instance_candidates: Vec<(String, u64)> = Vec::new();
        for name in names {
            let instance_id = String::from_utf8_lossy(&name).into_owned();
            if !valid_hex32(&instance_id) {
                continue;
            }
            report.instances += 1;
            let instance = match open_existing_child_directory(&instances, &instance_id, false) {
                Ok(instance) => instance,
                Err(_) => {
                    report.quarantined.push(instance_id);
                    continue;
                }
            };
            let now_unix = clock.now_unix_ms().min(MAX_SAFE_INTEGER);
            let journal_guard = lock_instance(&instance).ok();
            let mut journal = journal_guard
                .as_ref()
                .and_then(|_| MaintenanceJournal::load(&instance).ok());
            // Write the external death proof before any cleanup using it.
            let mut death_first_observed = None;
            if evidence.dead_instances.contains(&instance_id) {
                let anchor = journal.as_mut().map_or_else(
                    || {
                        evidence
                            .dead_instance_unix_ms
                            .get(&instance_id)
                            .copied()
                            .unwrap_or(now_unix)
                    },
                    |journal| {
                        journal.terminal_deadline(
                            instance_key(&instance_id),
                            evidence.dead_instance_unix_ms.get(&instance_id).copied(),
                            now_unix,
                        )
                    },
                );
                match ensure_dead_tombstone(&instances, &instance_id, anchor) {
                    Ok(first) => death_first_observed = Some(first),
                    Err(_) => note_pending(
                        &mut report,
                        format!("{instance_id}:death-tombstone"),
                        "confirmed-death tombstone could not be persisted; instance cleanup pinned",
                    ),
                }
            }
            let store_root_result = open_existing_child_directory(&instance, "artifacts-v1", false);
            if let Ok(store_root) = store_root_result {
                let artifacts = list_directory(store_root.as_raw_fd())?;
                for name in artifacts {
                    let artifact_id = String::from_utf8_lossy(&name).into_owned();
                    if !valid_artifact_id(&artifact_id) {
                        continue;
                    }
                    report.artifacts_seen += 1;
                    let Ok(directory) =
                        open_existing_child_directory(&store_root, &artifact_id, false)
                    else {
                        report.quarantined.push(artifact_id);
                        continue;
                    };
                    let manifest = match read_charge_manifest(&directory) {
                        Ok(manifest) => manifest,
                        Err(_) => {
                            report.quarantined.push(artifact_id);
                            continue;
                        }
                    };
                    let recorded_owner = match read_cleanup_owner(&directory, &artifact_id) {
                        Ok(owner)
                            if owner
                                .as_ref()
                                .is_none_or(|owner| owner.instance_id == instance_id) =>
                        {
                            owner
                        }
                        _ => {
                            note_pending(
                                &mut report,
                                artifact_id,
                                "contested artifact owner manifest",
                            );
                            continue;
                        }
                    };
                    let terminal = evidence
                        .terminal_artifacts
                        .get(&(instance_id.clone(), artifact_id.clone()));
                    if terminal.is_some_and(|proof| {
                        proof.owner.validate().is_err()
                            || proof.owner.instance_id != instance_id
                            || recorded_owner
                                .as_ref()
                                .is_some_and(|owner| owner != &proof.owner)
                    }) {
                        note_pending(
                            &mut report,
                            artifact_id,
                            "terminal artifact owner does not match the recorded owner",
                        );
                        continue;
                    }
                    let Some(owner) =
                        recorded_owner.or_else(|| terminal.map(|proof| proof.owner.clone()))
                    else {
                        note_pending(
                            &mut report,
                            artifact_id,
                            "journal-less staging has no artifact-specific terminal evidence",
                        );
                        continue;
                    };
                    scopes.insert((
                        instance_id.clone(),
                        owner.session_id.clone(),
                        owner.project_id.clone(),
                    ));
                    let state = manifest
                        .as_ref()
                        .and_then(|manifest| manifest.get("state"))
                        .and_then(Value::as_str);
                    if state == Some("retired") {
                        // The normal scoped sweep retries residual payload and
                        // keeps the retirement tombstone for its own window.
                        continue;
                    }
                    let reason = terminal.map(|proof| proof.reason).or_else(|| {
                        (death_first_observed.is_some()
                            || evidence
                                .dead_generations
                                .contains(&(instance_id.clone(), owner.session_id.clone())))
                        .then_some(RetireReason::Lost)
                    });
                    let Some(reason) = reason else {
                        note_pending(
                            &mut report,
                            artifact_id,
                            "no exact terminal artifact or confirmed-death evidence",
                        );
                        continue;
                    };
                    let Ok(scope) =
                        VerifiedScope::new(&instance_id, &owner.session_id, &owner.project_id)
                    else {
                        note_pending(&mut report, artifact_id, "artifact owner scope is invalid");
                        continue;
                    };
                    let Ok(store) =
                        ArtifactStore::open_with_clock(bridge_directory, scope, clock.clone())
                    else {
                        note_pending(
                            &mut report,
                            artifact_id,
                            "artifact store is unavailable for cleanup",
                        );
                        continue;
                    };
                    let result = store
                        .inner
                        .lock_with(libc::LOCK_EX | libc::LOCK_NB)
                        .and_then(|_lock| {
                            if state == Some("ready") {
                                store.inner.retire_owned_locked(
                                    &store,
                                    &artifact_id,
                                    reason,
                                    Some(&owner),
                                )
                            } else {
                                store
                                    .inner
                                    .cleanup_staging_locked(&store, &owner, &artifact_id)
                            }
                        });
                    match result {
                        Ok(true) => {
                            if state == Some("ready") {
                                report.artifacts_retired += 1;
                            } else {
                                report.staging_cleaned += 1;
                            }
                        }
                        Ok(false) | Err(_) => note_pending(
                            &mut report,
                            artifact_id,
                            "artifact cleanup failed and remains pending",
                        ),
                    }
                }
            }
            if let Some(_guard) = journal_guard.as_ref()
                && let Ok(workers) =
                    open_existing_child_directory(&instance, "artifact-workers-v1", false)
            {
                let jobs = list_directory(workers.as_raw_fd())?;
                for name in jobs {
                    let job_id = String::from_utf8_lossy(&name).into_owned();
                    if !valid_job_id(&job_id, &instance_id) {
                        continue;
                    }
                    let Ok(directory) = open_existing_child_directory(&workers, &job_id, false)
                    else {
                        report.quarantined.push(job_id);
                        continue;
                    };
                    let Ok(inventory) =
                        CleanupInventory::capture_worker(workers.as_raw_fd(), &job_id, directory)
                    else {
                        note_pending(
                            &mut report,
                            job_id,
                            "worker inventory is unavailable or unowned",
                        );
                        continue;
                    };
                    let Ok(owner) = worker_owner(&inventory.directory, &instance_id, &job_id)
                    else {
                        note_pending(
                            &mut report,
                            job_id,
                            "worker has no independently validated owner",
                        );
                        continue;
                    };
                    let job = lookup_raw_job(&instance, &instance_id, &job_id);
                    if !raw_job_agrees(&job, &owner) {
                        note_pending(
                            &mut report,
                            job_id,
                            "worker and authoritative job owner disagree",
                        );
                        continue;
                    }
                    let generation_dead = evidence
                        .dead_generations
                        .contains(&(instance_id.clone(), owner.session_id.clone()))
                        && generation_retention_elapsed(
                            journal.as_mut(),
                            &instance_id,
                            &owner.session_id,
                            evidence,
                            now_unix,
                        );
                    if terminal_job_evidence(evidence, &owner, &job).is_none()
                        && death_first_observed.is_none()
                        && !generation_dead
                    {
                        note_pending(
                            &mut report,
                            job_id,
                            "worker has no exact terminal job or confirmed-death evidence",
                        );
                        continue;
                    }
                    match remove_worker_directory(&owner, inventory) {
                        Ok(()) => report.workers_cleaned += 1,
                        Err(error) => note_pending(&mut report, job_id, error.message()),
                    }
                }
            }
            if let (Some(_guard), Some(journal)) = (journal_guard.as_ref(), journal.as_mut()) {
                let requests_ok = cleanup_request_metadata(
                    &instance,
                    &instance_id,
                    evidence,
                    death_first_observed,
                    now_unix,
                    journal,
                    &mut report,
                );
                let sidecars_ok = cleanup_job_sidecars(
                    &instance,
                    &instance_id,
                    evidence,
                    death_first_observed,
                    now_unix,
                    journal,
                    &mut report,
                );
                let raw_jobs_ok = cleanup_raw_jobs(
                    &instance,
                    &instance_id,
                    evidence,
                    death_first_observed,
                    now_unix,
                    journal,
                    &mut report,
                );
                journal.finish_pass(requests_ok && sidecars_ok && raw_jobs_ok);
                if journal.recovered {
                    note_pending(
                        &mut report,
                        format!("{instance_id}:maintenance-journal"),
                        "oversized or malformed legacy maintenance journal quarantined; deadlines restarted conservatively",
                    );
                }
                if journal.compacted > 0 {
                    note_pending(
                        &mut report,
                        format!("{instance_id}:maintenance-journal"),
                        "maintenance journal compacted to its bounded contract; dropped deadlines restart conservatively",
                    );
                }
                if journal.save(&instance).is_err() {
                    note_pending(
                        &mut report,
                        format!("{instance_id}:maintenance-journal"),
                        "maintenance journal could not be persisted",
                    );
                }
            } else {
                note_pending(
                    &mut report,
                    instance_id.clone(),
                    "maintenance journal lock/read unavailable; metadata pinned",
                );
            }
            if let Some(first_observed) = death_first_observed {
                dead_instance_candidates.push((instance_id.clone(), first_observed));
            }
        }
        for (instance_id, session_id, project_id) in scopes {
            let Ok(scope) = VerifiedScope::new(&instance_id, &session_id, &project_id) else {
                continue;
            };
            let Ok(store) = ArtifactStore::open_with_clock(bridge_directory, scope, clock.clone())
            else {
                continue;
            };
            match store
                .inner
                .lock_with(libc::LOCK_EX | libc::LOCK_NB)
                .and_then(|_lock| {
                    let mut sweep = SweepReport::default();
                    store.inner.sweep_locked(&store, &mut sweep, false)?;
                    Ok(sweep)
                }) {
                Ok(sweep) => {
                    report.scopes_swept += 1;
                    report.retention_retired += sweep.retired;
                    report.tombstones_removed += sweep.removed;
                    for artifact in sweep.pending_cleanup {
                        if !report.pending_reasons.contains_key(&artifact) {
                            note_pending(
                                &mut report,
                                artifact,
                                "artifact retention cleanup remains pending",
                            );
                        }
                    }
                }
                Err(_) => {
                    note_pending(
                        &mut report,
                        format!("{instance_id}/{session_id}/{project_id}"),
                        "retention sweep failed for scope",
                    );
                }
            }
        }
        let now_unix = clock.now_unix_ms().min(MAX_SAFE_INTEGER);
        for (instance_id, first_observed) in dead_instance_candidates {
            if first_observed
                .checked_add(TOMBSTONE_MS)
                .is_none_or(|cleanup| now_unix < cleanup)
            {
                continue;
            }
            match cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report) {
                Ok(()) => {}
                Err(error) => note_pending(&mut report, instance_id, error.message()),
            }
        }
        // Manifest-only orphans and post-partial-failure state live outside
        // directory iteration.  Revisit both registry files and external
        // death tombstones; every decision is anchored to the tombstone's
        // >=24h observation, never to age alone.
        let mut cleanup_ids: BTreeSet<String> = BTreeSet::new();
        for name in list_directory(instances.as_raw_fd())? {
            let name = String::from_utf8_lossy(&name).into_owned();
            if let Some(instance_id) = name.strip_suffix(DEAD_TOMBSTONE_SUFFIX) {
                if valid_hex32(instance_id) {
                    cleanup_ids.insert(instance_id.to_owned());
                }
            } else if let Some(instance_id) = name.strip_suffix(".json") {
                if valid_hex32(instance_id) {
                    cleanup_ids.insert(instance_id.to_owned());
                }
            }
        }
        for instance_id in cleanup_ids {
            let has_tree = stat_at_optional(instances.as_raw_fd(), instance_id.as_bytes())
                .map(|stat| stat.is_some())
                .unwrap_or(true);
            let registry_name = format!("{instance_id}.json");
            let has_registry = stat_at_optional(instances.as_raw_fd(), registry_name.as_bytes())
                .map(|stat| stat.is_some())
                .unwrap_or(true);
            let has_tombstone = stat_at_optional(
                instances.as_raw_fd(),
                dead_tombstone_name(&instance_id).as_bytes(),
            )
            .map(|stat| stat.is_some())
            .unwrap_or(true);
            if !has_tree && !has_registry && !has_tombstone {
                continue;
            }
            let dead = evidence.dead_instances.contains(&instance_id);
            if has_registry && !dead {
                note_pending(
                    &mut report,
                    instance_id,
                    "dead instance registry has no confirmed-death evidence; pinned",
                );
                continue;
            }
            if has_registry || (has_tree && dead) {
                if let Err(_) = ensure_dead_tombstone(&instances, &instance_id, now_unix) {
                    note_pending(
                        &mut report,
                        format!("{instance_id}:death-tombstone"),
                        "confirmed-death tombstone could not be persisted; instance cleanup pinned",
                    );
                    continue;
                }
                if let Err(error) =
                    cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report)
                {
                    note_pending(&mut report, instance_id, error.message());
                }
            } else if !has_tree && has_tombstone {
                match read_dead_tombstone(&instances, &instance_id) {
                    Ok(Some(first_observed))
                        if first_observed
                            .checked_add(TOMBSTONE_MS)
                            .is_some_and(|cleanup| now_unix >= cleanup) =>
                    {
                        let _ = remove_dead_tombstone(&instances, &instance_id);
                    }
                    Ok(_) => {}
                    Err(_) => note_pending(
                        &mut report,
                        format!("{instance_id}:death-tombstone"),
                        "malformed confirmed-death tombstone; pinned",
                    ),
                }
            } else if has_tree && has_tombstone {
                if let Err(error) =
                    cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report)
                {
                    note_pending(&mut report, instance_id, error.message());
                }
            } else if has_tree && !dead {
                note_pending(
                    &mut report,
                    instance_id,
                    "live/unknown instance tree has no confirmed-death evidence; pinned",
                );
            }
        }
        Ok(report)
    }

    fn job_key(job_id: &str) -> String {
        format!("job:{job_id}")
    }

    fn generation_key(instance_id: &str, session_id: &str) -> String {
        format!("generation:{instance_id}:{session_id}")
    }

    fn instance_key(instance_id: &str) -> String {
        format!("instance:{instance_id}")
    }

    fn max_evidence(values: &[Option<u64>]) -> Option<u64> {
        values.iter().flatten().copied().max()
    }

    /// A retired-generation proof authorizes cleanup only after the required
    /// 24h retention measured from the proof/confirmed-death time (or from the
    /// first maintenance observation when no authoritative time exists).
    /// Without a durable journal the deadline cannot be established, so the
    /// caller keeps the record pinned.
    fn generation_retention_elapsed(
        journal: Option<&mut MaintenanceJournal>,
        instance_id: &str,
        session_id: &str,
        evidence: &MaintenanceEvidence,
        now_unix_ms: u64,
    ) -> bool {
        let Some(journal) = journal else {
            return false;
        };
        let deadline = journal.terminal_deadline(
            generation_key(instance_id, session_id),
            evidence
                .dead_generation_unix_ms
                .get(&(instance_id.to_owned(), session_id.to_owned()))
                .copied(),
            now_unix_ms,
        );
        deadline
            .checked_add(TOMBSTONE_MS)
            .is_some_and(|cleanup| now_unix_ms >= cleanup)
    }

    const WORKER_CLEANUP: &str = "worker-cleanup.json";

    fn worker_control_owner(
        directory: &File,
        name: &str,
        event: &str,
        instance_id: &str,
        job_id: &str,
    ) -> Result<Option<Owner>, ArtifactError> {
        let Some((bytes, _)) = read_regular_at(directory.as_raw_fd(), name, MAX_CONTROL_BYTES)?
        else {
            return Ok(None);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed analysis worker owner record."))?;
        let owner = value
            .get("owner")
            .and_then(Owner::from_value)
            .filter(|owner| owner.instance_id == instance_id && owner.job_id == job_id);
        match owner {
            Some(owner)
                if value["protocol"].as_u64() == Some(1)
                    && value["event"].as_str() == Some(event) =>
            {
                Ok(Some(owner))
            }
            _ => Err(ArtifactError::corrupt(
                "Invalid analysis worker owner record.",
            )),
        }
    }

    fn worker_owner(
        directory: &File,
        instance_id: &str,
        job_id: &str,
    ) -> Result<Owner, ArtifactError> {
        let request =
            worker_control_owner(directory, "request.json", "capture", instance_id, job_id)?;
        let cleanup = worker_control_owner(
            directory,
            WORKER_CLEANUP,
            "cleanup_confirmed",
            instance_id,
            job_id,
        )?;
        if matches!((&request, &cleanup), (Some(request), Some(cleanup)) if request != cleanup) {
            return Err(ArtifactError::corrupt(
                "Worker cleanup receipt has a different owner.",
            ));
        }
        request
            .or(cleanup)
            .ok_or_else(|| ArtifactError::corrupt("Missing analysis worker owner record."))
    }

    /// Returns false only when the request directory could not be enumerated
    /// completely.  Per-record read/parse failures are pinned by touching the
    /// relevant key and are not permission to prune its deadline.
    fn cleanup_request_metadata(
        instance: &File,
        instance_id: &str,
        evidence: &MaintenanceEvidence,
        dead_observed: Option<u64>,
        now_unix_ms: u64,
        journal: &mut MaintenanceJournal,
        report: &mut MaintenanceReport,
    ) -> bool {
        let directory = match open_existing_child_directory(instance, "artifact-requests-v1", true)
        {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return true,
            Err(_) => return false,
        };
        let names = match list_directory(directory.as_raw_fd()) {
            Ok(names) => names,
            Err(_) => return false,
        };
        for name in names {
            let name_string = String::from_utf8_lossy(&name).into_owned();
            let Some((request_id, temp)) = request_record_name(&name_string) else {
                continue;
            };
            // A temp request carries no job/session evidence; keep the
            // instance-level deadline while it exists.
            if temp {
                journal.pin(&instance_key(instance_id));
            }
            let (value, stamp) =
                match read_regular_at(directory.as_raw_fd(), &name_string, MAX_CONTROL_BYTES) {
                    Ok(Some((bytes, stamp))) if !temp => {
                        match serde_json::from_slice::<Value>(&bytes) {
                            Ok(value) => (value, stamp),
                            Err(_) => {
                                journal.pin(&instance_key(instance_id));
                                continue;
                            }
                        }
                    }
                    Ok(Some((_, stamp))) => (Value::Null, stamp),
                    Ok(None) => continue,
                    Err(_) => {
                        journal.pin(&instance_key(instance_id));
                        continue;
                    }
                };
            if !temp
                && (value.get("version").and_then(Value::as_u64) != Some(1)
                    || value.get("request_id").and_then(Value::as_str) != Some(request_id)
                    || value["instance_id"].as_str() != Some(instance_id)
                    || !value
                        .get("project_id")
                        .and_then(Value::as_str)
                        .is_some_and(valid_hex32))
            {
                journal.pin(&instance_key(instance_id));
                continue;
            }
            let request_session = value["session_id"]
                .as_str()
                .filter(|session| valid_hex32(session));
            let owner = Owner::from_value(&value);
            let job_lookup = owner
                .as_ref()
                .map(|owner| lookup_raw_job(instance, instance_id, &owner.job_id));
            if value.get("launch_id").is_some() {
                let key = owner
                    .as_ref()
                    .map_or_else(|| instance_key(instance_id), |owner| job_key(&owner.job_id));
                let termination =
                    owner
                        .as_ref()
                        .zip(job_lookup.as_ref())
                        .and_then(|(owner, job)| {
                            modern_request_termination(instance, &value, owner, job, now_unix_ms)
                        });
                // A nonce without a durable job link may already have
                // dispatched. Parent death and an old request key cannot
                // supply proof that the producer and its children stopped.
                let Some(termination) = termination else {
                    journal.pin(&key);
                    continue;
                };
                journal.terminal_deadline(key.clone(), Some(termination), now_unix_ms);
                // Lua's journal times have one-second resolution. Wait
                // through that final second, as the real replay path does.
                if (now_unix_ms / 1000 * 1000).saturating_sub(termination) > TOMBSTONE_MS {
                    if unlink_inspected_file(&directory, &name_string, &stamp).is_ok() {
                        report.metadata_removed += 1;
                    } else {
                        journal.pin(&key);
                        note_pending(
                            report,
                            name_string,
                            "settled export request cleanup remains pending",
                        );
                    }
                } else {
                    // Keep the canonical job until this key has completed its
                    // own retention window or carries durable terminal proof.
                    journal.pin(&key);
                }
                continue;
            }
            let request_time = if temp {
                None
            } else {
                let Some(created) = plausible_time(&value, "created_unix_ms", now_unix_ms) else {
                    journal.pin(&instance_key(instance_id));
                    continue;
                };
                let state_valid = match value["state"].as_str() {
                    Some("job") => owner.as_ref().zip(job_lookup.as_ref()).is_some_and(|(owner, job)| {
                        raw_job_agrees(job, owner)
                            && !matches!(job, RawJobLookup::Parsed(job) if job.get("artifact_export_request").is_some())
                    }),
                    Some("prelaunch") => value.get("job_id").is_none(),
                    _ => false,
                };
                if request_session.is_none()
                    || !state_valid
                    || [
                        "artifact_id",
                        "source_kind",
                        "terminal_unix_ms",
                        "terminal_state",
                    ]
                    .iter()
                    .any(|field| value.get(field).is_some())
                    || value.get("generation").is_some_and(|generation| {
                        generation["session_id"].as_str() != request_session
                    })
                {
                    let key = owner
                        .as_ref()
                        .map_or_else(|| instance_key(instance_id), |owner| job_key(&owner.job_id));
                    journal.pin(&key);
                    continue;
                }
                Some(created)
            };
            let key = if let Some(owner) = &owner {
                job_key(&owner.job_id)
            } else if let Some(session) = request_session {
                generation_key(instance_id, session)
            } else {
                instance_key(instance_id)
            };
            journal.touch(&key);
            let job_terminal = owner
                .as_ref()
                .zip(job_lookup.as_ref())
                .and_then(|(owner, job)| terminal_job_evidence(evidence, owner, job));
            let dead_generation = request_session.is_some_and(|session| {
                evidence
                    .dead_generations
                    .contains(&(instance_id.to_owned(), session.to_owned()))
            });
            let terminal = job_terminal.is_some() || dead_observed.is_some() || dead_generation;
            if !terminal {
                journal.pin(&key);
                continue;
            }
            let job_time = job_terminal.copied().flatten();
            let dead_generation_time = if dead_generation {
                request_session.and_then(|session| {
                    evidence
                        .dead_generation_unix_ms
                        .get(&(instance_id.to_owned(), session.to_owned()))
                        .copied()
                })
            } else {
                None
            };
            let evidence_time =
                max_evidence(&[job_time, dead_observed, dead_generation_time, request_time]);
            let deadline = journal.terminal_deadline(key.clone(), evidence_time, now_unix_ms);
            if deadline
                .checked_add(TOMBSTONE_MS)
                .is_none_or(|cleanup| now_unix_ms < cleanup)
            {
                continue;
            }
            // The request may outlive its job journal; do not remove while the
            // matching job still has staging/payload or a pending worker, and
            // never treat an unreadable journal as proof that it is safe.
            if let Some(owner) = &owner {
                let job = match &job_lookup {
                    Some(RawJobLookup::Parsed(job)) => Some(job),
                    _ => None,
                };
                if job_has_pending_work(instance, owner, job, &[]) {
                    journal.pin(&key);
                    continue;
                }
            }
            if unlink_inspected_file(&directory, &name_string, &stamp).is_ok() {
                report.metadata_removed += 1;
            } else {
                note_pending(
                    report,
                    name_string,
                    "request cleanup failed and remains pending",
                );
            }
        }
        true
    }

    fn proven_export_terminal(value: &Value) -> Option<&str> {
        value
            .as_str()
            .filter(|state| matches!(*state, "completed" | "failed" | "cancelled" | "expired"))
    }

    fn modern_request_termination(
        instance: &File,
        request: &Value,
        owner: &Owner,
        lookup: &RawJobLookup,
        now: u64,
    ) -> Option<u64> {
        if request["state"].as_str() != Some("job")
            || request.get("generation").is_some_and(|generation| {
                generation["session_id"].as_str() != Some(&owner.session_id)
            })
        {
            return None;
        }
        let launch_id = request["launch_id"].as_str().filter(|id| valid_hex32(id))?;
        let artifact_id = request["artifact_id"]
            .as_str()
            .filter(|id| valid_artifact_id(id))?;
        let canonical = request["canonical"].as_str()?;
        let source_kind = request["source_kind"]
            .as_str()
            .filter(|kind| matches!(*kind, "midi" | "render" | "waveform"))?;
        let created = plausible_time(request, "created_unix_ms", now)?;
        let request_terminal = match (
            request.get("terminal_unix_ms"),
            request.get("terminal_state"),
        ) {
            (None, None) => None,
            (Some(_), Some(state)) => Some((
                plausible_time(request, "terminal_unix_ms", now).filter(|time| *time >= created)?,
                proven_export_terminal(state)?,
            )),
            _ => return None,
        };
        let (terminal, raw) = match lookup {
            RawJobLookup::Parsed(job) => {
                let state = proven_export_terminal(&job["state"])?;
                let started =
                    plausible_time(job, "created_unix_ms", now).filter(|time| *time >= created)?;
                let updated =
                    plausible_time(job, "updated_unix_ms", now).filter(|time| *time >= started)?;
                let expected_link = json!({
                    "version": 1, "job_id": owner.job_id, "request_id": request["request_id"],
                    "launch_id": launch_id, "canonical": canonical, "source_kind": source_kind, "artifact_id": artifact_id,
                });
                if !raw_job_agrees(lookup, owner)
                    || job["wire_version"].as_u64() != Some(1)
                    || !job["log"].is_string()
                    || !job["log_truncated"].is_boolean()
                    || job["persistence_phase"].as_str() != Some("terminal")
                    || job
                        .get("recovery_write_failed")
                        .is_some_and(|failed| failed.as_bool() != Some(false))
                    || job["artifact_error"]["code"].as_str() == Some("worker_lost")
                    || job["artifact_producer"]
                        != json!({"version": 1, "kind": "export", "artifact_ids": [artifact_id]})
                    || job["artifact_export_request"] != expected_link
                    || request_terminal.is_some_and(|(_, recorded_state)| recorded_state != state)
                {
                    return None;
                }
                (
                    request_terminal.map_or(updated, |(time, _)| updated.max(time)),
                    Some(job),
                )
            }
            RawJobLookup::Missing => (request_terminal?.0, None),
            RawJobLookup::Unreadable => return None,
        };
        let ids = [artifact_id.to_owned()];
        if job_has_pending_work(instance, owner, raw, &ids)
            || !request_projection_agrees(instance, owner, artifact_id).ok()?
            || !export_artifact_is_settled(instance, owner, artifact_id).ok()?
        {
            return None;
        }
        Some(terminal)
    }

    fn request_projection_agrees(
        instance: &File,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<bool, ArtifactError> {
        let jobs = match open_existing_child_directory(instance, "jobs", false) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
            Err(error) => return Err(map_io(error)),
        };
        let name = format!("{}.mcp-artifact.json", owner.job_id);
        let Some((bytes, _)) = read_regular_at(jobs.as_raw_fd(), &name, MAX_JOB_BYTES)? else {
            return Ok(true);
        };
        let projection: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Invalid job projection."))?;
        if projection["version"].as_u64() != Some(1)
            || Owner::from_value(&projection).as_ref() != Some(owner)
            || projection
                .get("cleanup_pending")
                .is_some_and(|pending| pending.as_bool() != Some(false))
        {
            return Ok(false);
        }
        match projection["state"].as_str() {
            Some("failed") => {
                Ok(projection.get("artifact").is_none() && projection.get("artifacts").is_none())
            }
            Some("completed") => {
                let descriptor = &projection["artifact"];
                Ok(artifact_schema().is_valid(descriptor)
                    && descriptor["artifact_id"].as_str() == Some(artifact_id)
                    && Owner::from_value(&descriptor["owner"]).as_ref() == Some(owner)
                    && projection.get("artifacts").is_none_or(|list| {
                        list.as_array()
                            .is_some_and(|list| list.as_slice() == std::slice::from_ref(descriptor))
                    }))
            }
            _ => Ok(false),
        }
    }

    fn export_artifact_is_settled(
        instance: &File,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<bool, ArtifactError> {
        let artifacts = match open_existing_child_directory(instance, "artifacts-v1", false) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
            Err(error) => return Err(map_io(error)),
        };
        let directory = match open_existing_child_directory(&artifacts, artifact_id, false) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
            Err(error) => return Err(map_io(error)),
        };
        let inventory = artifact_cleanup_inventory(artifacts.as_raw_fd(), artifact_id, directory)?;
        let Some(record) = read_record(&inventory.directory)? else {
            return Ok(inventory.entries.is_empty());
        };
        if artifact_manifest_owner(&record, artifact_id).as_ref() != Some(owner) {
            return Ok(false);
        }
        inventory.check_complete()?;
        match record["state"].as_str() {
            Some("ready") => Ok(inventory.entries.len() == 2
                && inventory.entries.get(PAYLOAD_NAME).is_some_and(|payload| {
                    record["artifact"]["byte_count"].as_u64() == Some(payload.st_size as u64)
                })),
            Some("retired") => Ok(inventory.entries.len() == 1),
            _ => Ok(false),
        }
    }

    fn cleanup_job_sidecars(
        instance: &File,
        instance_id: &str,
        evidence: &MaintenanceEvidence,
        dead_observed: Option<u64>,
        now_unix_ms: u64,
        journal: &mut MaintenanceJournal,
        report: &mut MaintenanceReport,
    ) -> bool {
        let directory = match open_existing_child_directory(instance, "jobs", true) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return true,
            Err(_) => return false,
        };
        let names = match list_directory(directory.as_raw_fd()) {
            Ok(names) => names,
            Err(_) => return false,
        };
        for name in names {
            let name_string = String::from_utf8_lossy(&name).into_owned();
            let Some(job_id) = sidecar_job_id(&name_string, instance_id) else {
                continue;
            };
            let key = job_key(job_id);
            journal.touch(&key);
            if journal.pinned.contains(&key) {
                continue;
            }
            let (value, stamp) =
                match read_regular_at(directory.as_raw_fd(), &name_string, MAX_JOB_BYTES) {
                    Ok(Some((bytes, stamp))) => match serde_json::from_slice::<Value>(&bytes) {
                        Ok(value) => (value, stamp),
                        Err(_) => {
                            journal.pin(&key);
                            continue;
                        }
                    },
                    Ok(None) => continue,
                    Err(_) => {
                        journal.pin(&key);
                        continue;
                    }
                };
            if value.get("version").and_then(Value::as_u64) != Some(1)
                || value.get("job_id").and_then(Value::as_str) != Some(job_id)
                || value.get("instance_id").and_then(Value::as_str) != Some(instance_id)
                || !matches!(
                    value.get("state").and_then(Value::as_str),
                    Some("completed" | "failed")
                )
            {
                journal.pin(&key);
                continue;
            }
            let Some(owner) = Owner::from_value(&value) else {
                journal.pin(&key);
                continue;
            };
            let job_lookup = lookup_raw_job(instance, instance_id, job_id);
            if !raw_job_agrees(&job_lookup, &owner) {
                journal.pin(&key);
                continue;
            }
            let job_terminal = terminal_job_evidence(evidence, &owner, &job_lookup);
            let generation_dead = evidence
                .dead_generations
                .contains(&(instance_id.to_owned(), owner.session_id.clone()));
            if !(job_terminal.is_some() || generation_dead || dead_observed.is_some()) {
                journal.pin(&key);
                continue;
            }
            let evidence_time = max_evidence(&[
                job_terminal.copied().flatten(),
                generation_dead
                    .then(|| {
                        evidence
                            .dead_generation_unix_ms
                            .get(&(instance_id.to_owned(), owner.session_id.clone()))
                            .copied()
                    })
                    .flatten(),
                dead_observed,
            ]);
            let sidecar_ids = manifest_artifact_ids(&value);
            let Some(sidecar_ids) = sidecar_ids else {
                journal.pin(&key);
                continue;
            };
            let job = match job_lookup {
                RawJobLookup::Parsed(job) => Some(job),
                RawJobLookup::Missing => None,
                RawJobLookup::Unreadable => {
                    journal.pin(&key);
                    continue;
                }
            };
            let deadline = journal.terminal_deadline(key.clone(), evidence_time, now_unix_ms);
            if job_has_pending_work(instance, &owner, job.as_ref(), sidecar_ids.as_slice()) {
                journal.pin(&key);
                continue;
            }
            if deadline
                .checked_add(TOMBSTONE_MS)
                .is_none_or(|cleanup| now_unix_ms < cleanup)
            {
                continue;
            }
            if unlink_inspected_file(&directory, &name_string, &stamp).is_ok() {
                report.metadata_removed += 1;
            } else {
                note_pending(
                    report,
                    name_string,
                    "job projection cleanup failed and remains pending",
                );
            }
        }
        true
    }

    fn cleanup_raw_jobs(
        instance: &File,
        instance_id: &str,
        evidence: &MaintenanceEvidence,
        dead_observed: Option<u64>,
        now_unix_ms: u64,
        journal: &mut MaintenanceJournal,
        report: &mut MaintenanceReport,
    ) -> bool {
        let directory = match open_existing_child_directory(instance, "jobs", true) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return true,
            Err(_) => return false,
        };
        let names = match list_directory(directory.as_raw_fd()) {
            Ok(names) => names,
            Err(_) => return false,
        };
        for name in names {
            let name_string = String::from_utf8_lossy(&name).into_owned();
            let Some(job_id) = raw_job_id(&name_string, instance_id) else {
                continue;
            };
            let key = job_key(job_id);
            journal.touch(&key);
            if journal.pinned.contains(&key) {
                continue;
            }
            let (value, stamp) =
                match read_regular_at(directory.as_raw_fd(), &name_string, MAX_JOB_BYTES) {
                    Ok(Some((bytes, stamp))) => match serde_json::from_slice::<Value>(&bytes) {
                        Ok(value) => (value, stamp),
                        Err(_) => {
                            journal.pin(&key);
                            continue;
                        }
                    },
                    Ok(None) => continue,
                    Err(_) => {
                        journal.pin(&key);
                        continue;
                    }
                };
            let Some(owner) = Owner::from_value(&value)
                .filter(|owner| owner.job_id == job_id && owner.instance_id == instance_id)
            else {
                journal.pin(&key);
                continue;
            };
            let Some(state) = value.get("state").and_then(Value::as_str) else {
                journal.pin(&key);
                continue;
            };
            let terminal_state = matches!(
                state,
                "completed" | "failed" | "cancelled" | "lost" | "expired"
            );
            if !terminal_state
                && !matches!(state, "queued" | "running" | "cancelling" | "unreachable")
            {
                journal.pin(&key);
                continue;
            }
            let generation = (instance_id.to_owned(), owner.session_id.clone());
            let generation_dead = evidence.dead_generations.contains(&generation);
            if !terminal_state && !(generation_dead || dead_observed.is_some()) {
                // A live/uncertain job journal is never expired by age alone.
                journal.pin(&key);
                continue;
            }
            let updated = terminal_state
                .then(|| {
                    value
                        .get("updated_unix_ms")
                        .and_then(Value::as_u64)
                        .filter(|value| *value <= MAX_SAFE_INTEGER)
                })
                .flatten();
            let dead_generation_time = generation_dead
                .then(|| evidence.dead_generation_unix_ms.get(&generation).copied())
                .flatten();
            let terminal_job_time = terminal_state
                .then(|| evidence.terminal_job_owners.get(&owner).copied().flatten())
                .flatten();
            let evidence_time = max_evidence(&[
                updated,
                terminal_job_time,
                dead_generation_time,
                dead_observed,
            ]);
            let ids = manifest_artifact_ids(&value);
            let Some(ids) = ids else {
                journal.pin(&key);
                continue;
            };
            let deadline = journal.terminal_deadline(key.clone(), evidence_time, now_unix_ms);
            if job_has_pending_work(instance, &owner, Some(&value), ids.as_slice()) {
                journal.pin(&key);
                continue;
            }
            if deadline
                .checked_add(TOMBSTONE_MS)
                .is_none_or(|cleanup| now_unix_ms < cleanup)
            {
                continue;
            }
            if unlink_inspected_file(&directory, &name_string, &stamp).is_ok() {
                // The raw job is the authoritative record for this key.  Its
                // removal is the only point where forgetting the deadline
                // cannot reset a still-present request/sidecar projection in
                // the same pass.
                journal.forget(&key);
                report.metadata_removed += 1;
            } else {
                note_pending(
                    report,
                    name_string,
                    "job journal cleanup failed and remains pending",
                );
            }
        }
        true
    }

    enum RawJobLookup {
        /// No journal exists (never written or already reclaimed).
        Missing,
        /// A name exists but is malformed, private-unverified, oversized, or
        /// otherwise not safely readable.  This is not proof of absence.
        Unreadable,
        Parsed(Value),
    }

    fn raw_job_agrees(job: &RawJobLookup, expected: &Owner) -> bool {
        match job {
            RawJobLookup::Missing => true,
            RawJobLookup::Parsed(value) => {
                Owner::from_value(value).as_ref() == Some(expected)
                    && matches!(
                        value["state"].as_str(),
                        Some(
                            "queued"
                                | "running"
                                | "cancelling"
                                | "unreachable"
                                | "completed"
                                | "failed"
                                | "cancelled"
                                | "expired"
                                | "lost"
                        )
                    )
            }
            RawJobLookup::Unreadable => false,
        }
    }

    fn terminal_job_evidence<'a>(
        evidence: &'a MaintenanceEvidence,
        owner: &Owner,
        job: &RawJobLookup,
    ) -> Option<&'a Option<u64>> {
        let terminal = evidence.terminal_job_owners.get(owner)?;
        match job {
            RawJobLookup::Parsed(value)
                if matches!(
                    value["state"].as_str(),
                    Some("completed" | "failed" | "cancelled" | "expired" | "lost")
                ) =>
            {
                Some(terminal)
            }
            RawJobLookup::Missing => Some(terminal),
            _ => None,
        }
    }

    fn lookup_raw_job(instance: &File, instance_id: &str, job_id: &str) -> RawJobLookup {
        if !valid_job_id(job_id, instance_id) {
            return RawJobLookup::Missing;
        }
        let directory = match open_existing_child_directory(instance, "jobs", true) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return RawJobLookup::Missing,
            Err(_) => return RawJobLookup::Unreadable,
        };
        let bytes = match read_regular_at(
            directory.as_raw_fd(),
            &format!("{job_id}.json"),
            MAX_JOB_BYTES,
        ) {
            Ok(None) => return RawJobLookup::Missing,
            Ok(Some((bytes, _))) => bytes,
            Err(_) => return RawJobLookup::Unreadable,
        };
        let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
            return RawJobLookup::Unreadable;
        };
        if !Owner::from_value(&value)
            .is_some_and(|owner| owner.job_id == job_id && owner.instance_id == instance_id)
        {
            return RawJobLookup::Unreadable;
        }
        RawJobLookup::Parsed(value)
    }

    fn manifest_artifact_ids(value: &Value) -> Option<Vec<String>> {
        let mut ids = Vec::new();
        if let Some(marker) = value.get("artifact_producer") {
            let Some(marker) = marker.as_object() else {
                return None;
            };
            if marker.get("version").and_then(Value::as_u64) != Some(1) {
                return None;
            }
            let Some(list) = marker.get("artifact_ids").and_then(Value::as_array) else {
                return None;
            };
            if list.is_empty() || list.len() > 16 {
                return None;
            }
            for id in list {
                let id = id.as_str().filter(|id| valid_artifact_id(id))?;
                if !ids.iter().any(|existing: &String| existing == id) {
                    ids.push(id.to_owned());
                }
            }
        }
        if let Some(artifact) = value.get("artifact") {
            if let Some(id) = artifact.get("artifact_id").and_then(Value::as_str) {
                if !valid_artifact_id(id) {
                    return None;
                }
                if !ids.iter().any(|existing| existing == id) {
                    ids.push(id.to_owned());
                }
            }
        }
        if let Some(artifacts) = value.get("artifacts").and_then(Value::as_array) {
            for artifact in artifacts {
                let Some(id) = artifact.get("artifact_id").and_then(Value::as_str) else {
                    return None;
                };
                if !valid_artifact_id(id) {
                    return None;
                }
                if !ids.iter().any(|existing| existing == id) {
                    ids.push(id.to_owned());
                }
            }
        }
        Some(ids)
    }

    fn job_has_pending_work(
        instance: &File,
        owner: &Owner,
        job: Option<&Value>,
        extra_ids: &[String],
    ) -> bool {
        let job_id = owner.job_id.as_str();
        match open_existing_child_directory(instance, "artifact-workers-v1", true) {
            Ok(workers) => match open_existing_child_directory(&workers, job_id, true) {
                Ok(_) => return true,
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(_) => return true,
            },
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(_) => return true,
        }
        let mut ids = extra_ids.to_vec();
        if let Some(job) = job {
            let Some(marked) = manifest_artifact_ids(job) else {
                return true;
            };
            for id in marked {
                if !ids.iter().any(|existing| existing == &id) {
                    ids.push(id);
                }
            }
        }
        // The producer marker may be absent or incomplete (legacy journals,
        // requests, sidecars).  Before any terminal metadata is reclaimed, scan
        // the artifact tree itself for directories owned by this job.
        match open_existing_child_directory(instance, "artifacts-v1", true) {
            Ok(artifacts) => {
                let Ok(names) = list_directory(artifacts.as_raw_fd()) else {
                    return true;
                };
                for name in names {
                    let id = String::from_utf8_lossy(&name).into_owned();
                    if !valid_artifact_id(&id) || ids.iter().any(|existing| existing == &id) {
                        continue;
                    }
                    let directory = match open_existing_child_directory(&artifacts, &id, true) {
                        Ok(directory) => directory,
                        Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                        Err(_) => return true,
                    };
                    match read_charge_manifest(&directory) {
                        Ok(Some(manifest)) => {
                            if record_owner(&manifest).is_some_and(|owner| owner.job_id == job_id) {
                                ids.push(id);
                            }
                        }
                        Ok(None) => {
                            // No manifest means the owner cannot be attributed.
                            // If it still holds staged payload bytes, treat this
                            // job's metadata as pending rather than lose the
                            // only cross-reference to that data.
                            if has_staged_payload(&directory) {
                                return true;
                            }
                        }
                        Err(_) => return true,
                    }
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(_) => return true,
        }
        if ids.is_empty() {
            return false;
        }
        let artifacts = match open_existing_child_directory(instance, "artifacts-v1", false) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return false,
            Err(_) => return true,
        };
        for id in ids {
            let directory = match open_existing_child_directory(&artifacts, &id, true) {
                Ok(directory) => directory,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(_) => return true,
            };
            let Ok(Some(record)) = read_charge_manifest(&directory) else {
                return true;
            };
            if artifact_manifest_owner(&record, &id).as_ref() != Some(owner) {
                return true;
            }
            match record["state"].as_str() {
                Some("ready") if !has_commit_residue(&directory) => {}
                // A failed retirement unlink must retain its job evidence.
                Some("retired") if !has_staged_payload(&directory) => {}
                _ => return true,
            }
        }
        false
    }

    fn has_staged_payload(directory: &File) -> bool {
        for name in [PAYLOAD_NAME, PAYLOAD_PART] {
            match stat_at_optional(directory.as_raw_fd(), name.as_bytes()) {
                Ok(None) => {}
                Ok(Some(_)) | Err(_) => return true,
            }
        }
        false
    }

    fn has_commit_residue(directory: &File) -> bool {
        COMMIT_RESIDUE.iter().any(|name| {
            !matches!(
                stat_at_optional(directory.as_raw_fd(), name.as_bytes()),
                Ok(None)
            )
        })
    }

    fn valid_retirement_proof(proof: &Value, instance_id: &str, session_id: &str) -> bool {
        let kind = proof
            .get("process_start_kind")
            .and_then(Value::as_str)
            .or_else(|| proof.get("process_start_type").and_then(Value::as_str));
        proof.get("version").and_then(Value::as_u64) == Some(1)
            && proof.get("instance_id").and_then(Value::as_str) == Some(instance_id)
            && proof.get("session_id").and_then(Value::as_str) == Some(session_id)
            && proof.get("writes_stopped").and_then(Value::as_bool) == Some(true)
            && proof
                .get("retired_unix_ms")
                .and_then(Value::as_u64)
                .is_some_and(|value| value <= MAX_SAFE_INTEGER)
            && matches!(
                proof.get("reason").and_then(Value::as_str),
                Some("shutdown" | "bridge_replaced")
            )
            && proof
                .get("process_id")
                .and_then(Value::as_str)
                .is_some_and(|pid| !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit()))
            && proof
                .get("process_start")
                .and_then(Value::as_str)
                .is_some_and(|start| !start.is_empty())
            && matches!(kind, Some("posix-ps-start" | "linux-proc-start"))
    }

    fn preflight_retirement_directory(
        inventory: &CleanupInventory,
        instance_id: &str,
        now_unix_ms: u64,
    ) -> Result<(), ArtifactError> {
        for name in inventory.entries.keys() {
            let session_id = name
                .strip_suffix(".json")
                .filter(|session| valid_hex32(session))
                .ok_or_else(|| ArtifactError::corrupt("Unknown retirement proof entry."))?;
            let proof = cleanup_json(inventory, name, MAX_CONTROL_BYTES)?;
            if !valid_retirement_proof(&proof, instance_id, session_id)
                || !plausible_time(&proof, "retired_unix_ms", now_unix_ms)
                    .is_some_and(|retired| retention_elapsed(retired, now_unix_ms))
            {
                return Err(ArtifactError::corrupt(
                    "Unsettled retirement proof pins cleanup.",
                ));
            }
        }
        Ok(())
    }

    fn edit_request_file(name: &str) -> Option<(&str, &str)> {
        let body = name.strip_prefix("edit-")?.strip_suffix(".json")?;
        let (id, phase) = body.rsplit_once('.')?;
        if id.is_empty()
            || id.len() > 128
            || !id.bytes().all(|byte| {
                byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_' || byte == b'-'
            })
        {
            return None;
        }
        matches!(phase, "started" | "outcome" | "retiring").then_some((id, phase))
    }

    fn plausible_time(value: &Value, field: &str, now: u64) -> Option<u64> {
        value[field]
            .as_u64()
            .filter(|time| (1..=now.min(MAX_SAFE_INTEGER)).contains(time))
    }

    fn retention_elapsed(time: u64, now: u64) -> bool {
        now.checked_sub(time)
            .is_some_and(|elapsed| elapsed >= TOMBSTONE_MS)
    }

    fn cleanup_json(
        inventory: &CleanupInventory,
        name: &str,
        max_bytes: u64,
    ) -> Result<Value, ArtifactError> {
        inventory.require_regular(name, true)?;
        let Some((bytes, stamp)) =
            read_regular_at(inventory.directory.as_raw_fd(), name, max_bytes)?
        else {
            return Err(ArtifactError::corrupt("Missing cleanup journal."));
        };
        if identity(&inventory.entries[name]) != (stamp.dev, stamp.ino) {
            return Err(ArtifactError::denied());
        }
        inventory.check_entry(name)?;
        serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed cleanup journal."))
    }

    struct EditHalf {
        id: String,
        session_id: String,
        project_id: String,
        created: u64,
        instance_bound: bool,
    }

    #[derive(Default)]
    struct EditPair {
        started: Option<EditHalf>,
        outcome: Option<EditHalf>,
        retiring: Option<EditHalf>,
    }

    fn edit_half(
        value: &Value,
        id: &str,
        phase: &str,
        instance_id: &str,
        now: u64,
    ) -> Option<EditHalf> {
        let request_id = value["request_id"].as_str()?;
        let session_id = value["session_id"].as_str().filter(|id| valid_hex32(id))?;
        let project_id = value["project_id"].as_str().filter(|id| valid_hex32(id))?;
        let created = plausible_time(value, "journal_created_unix_ms", now)?;
        let updated = plausible_time(value, "journal_updated_unix_ms", now)?;
        let instance_bound = value["journal_instance_id"].as_str() == Some(instance_id);
        if request_id.to_ascii_lowercase() != id
            || value["journal_version"].as_u64() != Some(1)
            || (value.get("journal_instance_id").is_some() && !instance_bound)
        {
            return None;
        }
        let valid = if phase == "started" {
            updated == created
                && value["target"]["instance_id"].as_str() == Some(instance_id)
                && value["target"]
                    .get("project_id")
                    .is_none_or(|target| target.as_str() == Some(project_id))
                && value["arguments"].is_object()
        } else {
            updated >= created
                && retention_elapsed(updated, now)
                && matches!(
                    value["state"].as_str(),
                    Some("completed" | "failed" | "partial")
                )
                && value["steps"].is_array()
                && value["external_effects"].is_array()
        };
        valid.then(|| EditHalf {
            id: request_id.to_owned(),
            session_id: session_id.to_owned(),
            project_id: project_id.to_owned(),
            created,
            instance_bound,
        })
    }

    struct EditRemoval {
        started: Option<String>,
        outcome: Option<String>,
        fence: String,
    }

    fn preflight_edit_directory(
        inventory: &CleanupInventory,
        instance_id: &str,
        now: u64,
    ) -> Result<Vec<EditRemoval>, ArtifactError> {
        let mut pairs: BTreeMap<&str, EditPair> = BTreeMap::new();
        let mut bytes = 0u64;
        for (name, stat) in &inventory.entries {
            bytes = bytes.saturating_add(stat.st_size as u64);
            if inventory.entries.len() > 512 || bytes > 128 * 1024 * 1024 {
                return Err(ArtifactError::corrupt(
                    "Edit journal exceeds its inventory limits.",
                ));
            }
            let (id, phase) = edit_request_file(name).ok_or_else(|| {
                ArtifactError::corrupt("Unknown edit journal entry pins cleanup.")
            })?;
            let limit = if phase == "started" {
                MAX_JOB_BYTES
            } else {
                1536 * 1024
            };
            let value = cleanup_json(inventory, name, limit)?;
            let half = edit_half(&value, id, phase, instance_id, now).ok_or_else(|| {
                ArtifactError::corrupt("Recent, unresolved or invalid edit journal pins cleanup.")
            })?;
            let pair = pairs.entry(id).or_default();
            match phase {
                "started" => pair.started = Some(half),
                "outcome" => pair.outcome = Some(half),
                _ => pair.retiring = Some(half),
            }
        }
        let mut removals = Vec::new();
        for (id, pair) in pairs {
            let contested =
                || ArtifactError::corrupt("Unpaired or conflicting edit journal pins cleanup.");
            let last = match (&pair.outcome, &pair.retiring) {
                (Some(half), None) | (None, Some(half)) => half,
                _ => return Err(contested()),
            };
            match &pair.started {
                Some(started)
                    if started.id == last.id
                        && started.session_id == last.session_id
                        && started.project_id == last.project_id
                        && started.created == last.created => {}
                None if pair.retiring.is_some() && last.instance_bound => {}
                _ => return Err(contested()),
            }
            removals.push(EditRemoval {
                started: pair.started.map(|_| format!("edit-{id}.started.json")),
                outcome: pair.outcome.map(|_| format!("edit-{id}.outcome.json")),
                fence: format!("edit-{id}.retiring.json"),
            });
        }
        Ok(removals)
    }

    fn collect_edits(
        inventory: &mut CleanupInventory,
        removals: Vec<EditRemoval>,
        report: &mut MaintenanceReport,
    ) -> Result<(), ArtifactError> {
        let fd = inventory.directory.as_raw_fd();
        for removal in removals {
            if let Some(outcome) = removal.outcome {
                inventory.rename(&outcome, &removal.fence)?;
                sync_directory(fd)?;
            }
            if let Some(started) = removal.started {
                inventory.unlink(&started)?;
                report.metadata_removed += 1;
                sync_directory(fd)?;
            }
            inventory.unlink(&removal.fence)?;
            report.metadata_removed += 1;
        }
        sync_directory(fd)?;
        inventory.remove_directory()
    }

    struct NativeSettlement {
        owner: Owner,
        created: u64,
        finished: u64,
    }

    fn script_owner(value: &Value, script_id: &str, instance_id: &str) -> Option<Owner> {
        if value["script_id"].as_str() != Some(script_id)
            || value["instance_id"].as_str() != Some(instance_id)
        {
            return None;
        }
        Owner::new(
            instance_id,
            value["session_id"].as_str()?,
            value["project_id"].as_str()?,
            script_id,
        )
        .ok()
    }

    fn native_settlement(
        value: &Value,
        script_id: &str,
        instance_id: &str,
        now: u64,
    ) -> Option<NativeSettlement> {
        let owner = script_owner(value, script_id, instance_id)?;
        let created = plausible_time(value, "created_unix_ms", now)?;
        let finished = plausible_time(value, "finished_unix_ms", now)?;
        let settled = plausible_time(value, "cleanup_settled_unix_ms", now)?;
        let in_lifetime = |field| {
            value.get(field).is_none()
                || plausible_time(value, field, now)
                    .is_some_and(|time| (created..=finished).contains(&time))
        };
        (value["journal_version"].as_u64() == Some(1)
            && matches!(
                value["state"].as_str(),
                Some("completed" | "stopped" | "failed")
            )
            && value
                .get("cleanup_pending")
                .is_none_or(|pending| pending.as_bool() == Some(false))
            && value["unregistered"].as_bool() == Some(true)
            && created <= finished
            && finished <= settled
            && retention_elapsed(finished, now)
            && in_lifetime("started_unix_ms")
            && in_lifetime("last_callback_unix_ms"))
        .then_some(NativeSettlement {
            owner,
            created,
            finished,
        })
    }

    fn callback_settled(value: &Value, native: &NativeSettlement, now: u64) -> Option<()> {
        let owner = script_owner(value, &native.owner.job_id, &native.owner.instance_id)?;
        let events = value["events"].as_array()?;
        if owner != native.owner
            || value["schema_version"].as_u64() != Some(1)
            || !(1..=32).contains(&events.len())
        {
            return None;
        }
        let mut previous = native.created;
        for event in events {
            let name = event["event"].as_str()?;
            let time = plausible_time(event, "unix_ms", now)?;
            if !(1..=64).contains(&name.len())
                || !name.as_bytes()[0].is_ascii_lowercase()
                || !name
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
                || !(previous..=native.finished).contains(&time)
            {
                return None;
            }
            previous = time;
        }
        retention_elapsed(previous, now).then_some(())
    }

    fn preflight_native_journals(
        scripts: Option<&CleanupInventory>,
        callbacks: Option<&CleanupInventory>,
        instance_id: &str,
        now: u64,
    ) -> Result<(), ArtifactError> {
        let mut matched = BTreeMap::new();
        let mut bytes = 0u64;
        for inventory in [scripts, callbacks].into_iter().flatten() {
            let mut seen = BTreeSet::new();
            for (name, stat) in &inventory.entries {
                bytes = bytes.saturating_add(stat.st_size as u64);
                let script_id = name
                    .strip_suffix(".json")
                    .or_else(|| name.strip_suffix(".json.previous"))
                    .filter(|id| valid_job_id(id, instance_id))
                    .ok_or_else(|| {
                        ArtifactError::corrupt(
                            "Unknown or outstanding native script entry pins cleanup.",
                        )
                    })?;
                if bytes > 64 * 1024 * 1024 || !seen.insert(script_id) || seen.len() > 64 {
                    return Err(ArtifactError::corrupt(
                        "Contested or oversized native journal pins cleanup.",
                    ));
                }
                if inventory.name == "native-scripts" {
                    let value = cleanup_json(inventory, name, MAX_JOB_BYTES)?;
                    let settled = native_settlement(&value, script_id, instance_id, now)
                        .ok_or_else(|| ArtifactError::corrupt("Recent, unregistered-unconfirmed, or active native script pins cleanup."))?;
                    matched.insert(script_id, settled);
                } else {
                    let value = cleanup_json(inventory, name, 128 * 1024)?;
                    matched
                        .get(script_id)
                        .and_then(|native| callback_settled(&value, native, now))
                        .ok_or_else(|| {
                            ArtifactError::corrupt(
                                "Unmatched, recent, or invalid callback proof pins cleanup.",
                            )
                        })?;
                }
            }
        }
        Ok(())
    }

    const RENDER_FILES: [&str; 9] = [
        "done",
        "done.tmp",
        "cancel",
        "cancel.abandon",
        "log",
        "log.err",
        "lock",
        "lock.tmp",
        "profile",
    ];

    fn is_render_token(value: &str) -> bool {
        value.strip_prefix("mcp-render-").is_some_and(|guid| {
            guid.len() == 32 && guid.bytes().all(|byte| byte.is_ascii_hexdigit())
        })
    }

    fn render_residue(name: &str) -> Option<(&str, &str)> {
        let (token, suffix) = name.split_once('.')?;
        (is_render_token(token)
            && (RENDER_FILES.contains(&suffix) || matches!(suffix, "sh" | "ps1")))
        .then_some((token, suffix))
    }

    struct RenderRemoval {
        owner_file: Option<String>,
        receipt_name: String,
        receipt: Option<Value>,
        files: Vec<String>,
        profile: Option<CleanupInventory>,
        _lock: Option<File>,
    }

    fn preflight_render_residue(
        instance: &CleanupInventory,
        owners: Option<&CleanupInventory>,
        instance_id: &str,
        now: u64,
    ) -> Result<Vec<RenderRemoval>, ArtifactError> {
        let mut residue: BTreeMap<&str, Vec<(&str, &str)>> = BTreeMap::new();
        for name in instance.entries.keys() {
            if let Some((token, suffix)) = render_residue(name) {
                residue.entry(token).or_default().push((name, suffix));
            }
        }
        let mut removals = Vec::new();
        let mut seen_tokens = BTreeSet::new();
        if let Some(owners) = owners {
            let mut records: BTreeMap<&str, (Option<&str>, Option<&str>)> = BTreeMap::new();
            for name in owners.entries.keys() {
                let (token, retiring) = if let Some(token) = name.strip_suffix(".retiring.json") {
                    (token, true)
                } else {
                    (name.strip_suffix(".json").unwrap_or_default(), false)
                };
                if !is_render_token(token) {
                    return Err(ArtifactError::corrupt(
                        "Unknown or conflicting render owner entry pins cleanup.",
                    ));
                }
                let pair = records.entry(token).or_default();
                if retiring {
                    pair.1 = Some(name);
                } else {
                    pair.0 = Some(name);
                }
            }
            for (token, (owner_file, receipt_file)) in records {
                if !seen_tokens.insert(token.to_ascii_lowercase()) {
                    return Err(ArtifactError::corrupt(
                        "Conflicting render owner token spelling.",
                    ));
                }
                let receipt = receipt_file
                    .map(|name| cleanup_json(owners, name, MAX_CONTROL_BYTES))
                    .transpose()?;
                let original = owner_file
                    .map(|name| cleanup_json(owners, name, MAX_CONTROL_BYTES))
                    .transpose()?;
                let value = match &receipt {
                    Some(receipt)
                        if receipt["version"].as_u64() == Some(1)
                            && receipt["event"].as_str() == Some("render_cleanup_confirmed")
                            && original
                                .as_ref()
                                .is_none_or(|original| original == &receipt["owner"]) =>
                    {
                        &receipt["owner"]
                    }
                    Some(_) => {
                        return Err(ArtifactError::corrupt("Contested render cleanup receipt."));
                    }
                    None => original
                        .as_ref()
                        .ok_or_else(|| ArtifactError::corrupt("Missing render owner."))?,
                };
                let owner = Owner::from_value(value)
                    .filter(|owner| owner.instance_id == instance_id)
                    .ok_or_else(|| ArtifactError::corrupt("Render journal has no exact owner."))?;
                let Some(created) = plausible_time(value, "created_unix_ms", now) else {
                    return Err(ArtifactError::corrupt("Invalid render creation time."));
                };
                let Some(updated) =
                    plausible_time(value, "updated_unix_ms", now).filter(|time| *time >= created)
                else {
                    return Err(ArtifactError::corrupt("Invalid render update time."));
                };
                if value["version"].as_u64() != Some(2) || value["token"].as_str() != Some(token) {
                    return Err(ArtifactError::corrupt(
                        "Unbound or legacy render owner pins cleanup.",
                    ));
                }
                let known_names = render_known_names(value, token).ok_or_else(|| {
                    ArtifactError::corrupt("Invalid render file inventory in owner record.")
                })?;
                let entries = residue.remove(token).unwrap_or_default();
                if entries.iter().any(|(name, _)| !known_names.contains(name)) {
                    return Err(ArtifactError::corrupt(
                        "Render file is absent from the exact owner inventory.",
                    ));
                }
                let state = value["state"].as_str();
                let launched = plausible_time(value, "launched_unix_ms", updated)
                    .filter(|time| *time >= created);
                let recorded_settlement = state == Some("settled")
                    && value["worker_stopped"].as_bool() == Some(true)
                    && value["status_seen"].as_bool() == Some(true)
                    && plausible_time(value, "worker_exit_unix_ms", updated)
                        .is_some_and(|time| time >= launched.unwrap_or(created));
                let state_valid = match state {
                    Some("prepared" | "launching") => value.get("launched_unix_ms").is_none(),
                    Some("running") => launched.is_some(),
                    Some("settled") => {
                        recorded_settlement
                            && (value.get("launched_unix_ms").is_none() || launched.is_some())
                    }
                    _ => false,
                };
                if !state_valid
                    || (!recorded_settlement
                        && ["worker_stopped", "status_seen", "worker_exit_unix_ms"]
                            .iter()
                            .any(|field| value.get(field).is_some()))
                {
                    return Err(ArtifactError::corrupt(
                        "Unknown render lifecycle state pins cleanup.",
                    ));
                }
                // The writer durably leaves prepared before ExecProcess.
                // Any child-produced file contradicts that pre-launch state.
                let prepared = state == Some("prepared");
                if prepared
                    && entries
                        .iter()
                        .any(|(_, suffix)| !matches!(*suffix, "sh" | "ps1"))
                {
                    return Err(ArtifactError::corrupt(
                        "Prepared render has possible launch residue.",
                    ));
                }
                let binding = format!(
                    "version=2\ntoken={token}\ninstance_id={}\nsession_id={}\nproject_id={}\njob_id={}\n",
                    owner.instance_id, owner.session_id, owner.project_id, owner.job_id
                );
                let locked = render_wire(
                    instance,
                    token,
                    "lock",
                    &binding,
                    receipt.is_some() || recorded_settlement,
                )?;
                let mut held_lock = None;
                if let Some((name, body)) = &locked {
                    // A valid record names one exact child. The process probe
                    // is read-only and treats a live/reused PID as unresolved.
                    held_lock = Some(instance.lock_verified(name, &instance.entries[name])?);
                    if !render_child_dead(body) {
                        return Err(ArtifactError::corrupt(
                            "Render child is live or its exit is unconfirmed.",
                        ));
                    }
                }
                let status = render_wire(
                    instance,
                    token,
                    "done",
                    &binding,
                    receipt.is_some() || recorded_settlement,
                )?;
                let status_code = status
                    .as_ref()
                    .map(|(_, body)| {
                        render_status(body).ok_or_else(|| {
                            ArtifactError::corrupt("Malformed render status pins cleanup.")
                        })
                    })
                    .transpose()?;
                let published_settlement =
                    status_code.is_some_and(|code| code != 0 || locked.is_some());
                let receipt_settlement = match receipt
                    .as_ref()
                    .and_then(|receipt| receipt.get("status"))
                {
                    Some(proof) if !proof.is_null() => {
                        let body = proof
                            .as_str()
                            .and_then(|proof| proof.strip_prefix(&binding))
                            .filter(|body| {
                                render_status(body).is_some()
                                    && status.as_ref().is_none_or(|(_, current)| current == body)
                            })
                            .ok_or_else(|| {
                                ArtifactError::corrupt(
                                    "Render receipt lacks matching stopped status.",
                                )
                            })?;
                        !prepared && !body.is_empty()
                    }
                    _ => false,
                };
                if !(prepared || published_settlement || recorded_settlement || receipt_settlement)
                {
                    // The launcher identity is not in this wire version. A
                    // dead child cannot certify that the launcher stopped
                    // writing or successfully published its final status.
                    return Err(ArtifactError::corrupt(
                        "Render launcher settlement is unconfirmed.",
                    ));
                }
                let mut profile = None;
                let mut files = Vec::new();
                for (file, suffix) in entries {
                    match suffix {
                        "profile" => {
                            profile = Some(preflight_render_profile(instance.child(file)?)?)
                        }
                        "lock" | "lock.tmp" | "done" | "done.tmp" => files.push(file.to_owned()),
                        _ => {
                            instance.require_regular(file, false)?;
                            files.push(file.to_owned());
                        }
                    }
                }
                // Remove aliases first, then ordinary data, then the
                // canonical child proof files.
                files.sort_by_key(|name| {
                    if name.ends_with(".tmp") {
                        0
                    } else if name.ends_with(".done") || name.ends_with(".lock") {
                        2
                    } else {
                        1
                    }
                });
                removals.push(RenderRemoval {
                    owner_file: owner_file.map(str::to_owned),
                    receipt_name: format!("{token}.retiring.json"),
                    receipt: receipt.is_none().then(|| {
                        json!({
                            "version": 1, "event": "render_cleanup_confirmed", "owner": value,
                            "status": status.map(|(_, body)| format!("{binding}{body}")),
                        })
                    }),
                    files,
                    profile,
                    _lock: held_lock,
                });
            }
        }
        if !residue.is_empty() {
            return Err(ArtifactError::corrupt(
                "Render residue has no matching owner record.",
            ));
        }
        Ok(removals)
    }

    fn render_known_names<'a>(value: &'a Value, token: &str) -> Option<BTreeSet<&'a str>> {
        let encoded = value["known_files"].as_array()?;
        let mut names = BTreeSet::new();
        let mut suffixes = BTreeSet::new();
        for name in encoded {
            let name = name.as_str()?;
            let (record_token, suffix) = render_residue(name)?;
            if record_token != token || !suffixes.insert(suffix) {
                return None;
            }
            names.insert(name);
        }
        (suffixes.len() == RENDER_FILES.len() + 1
            && RENDER_FILES.iter().all(|suffix| suffixes.contains(suffix)))
        .then_some(names)
    }

    /// POSIX publishes these two records via link(2). A two-link inode is
    /// accepted only if both exact sibling names account for both links.
    fn render_wire(
        inventory: &CleanupInventory,
        token: &str,
        suffix: &str,
        binding: &str,
        allow_remaining_temp: bool,
    ) -> Result<Option<(String, String)>, ArtifactError> {
        let name = format!("{token}.{suffix}");
        let temporary = format!("{name}.tmp");
        let (selected, links) = match (
            inventory.entries.get(&name),
            inventory.entries.get(&temporary),
        ) {
            (None, None) => return Ok(None),
            (Some(_), None) => (name, 1),
            (None, Some(_)) if allow_remaining_temp => (temporary, 1),
            (Some(file), Some(temp)) if identity(file) == identity(temp) => {
                inventory.require_regular_links(&temporary, true, 2)?;
                (name, 2)
            }
            _ => {
                return Err(ArtifactError::corrupt(
                    "Contested render atomic publication pins cleanup.",
                ));
            }
        };
        inventory.require_regular_links(&selected, true, links)?;
        let Some((bytes, stamp)) =
            read_regular_at_links(inventory.directory.as_raw_fd(), &selected, 1024, links)?
        else {
            return Err(ArtifactError::corrupt(
                "Render proof disappeared during preflight.",
            ));
        };
        if identity(&inventory.entries[&selected]) != (stamp.dev, stamp.ino) {
            return Err(ArtifactError::denied());
        }
        inventory.check_entry(&selected)?;
        let body = std::str::from_utf8(&bytes)
            .ok()
            .and_then(|text| text.strip_prefix(binding))
            .filter(|text| text.is_ascii())
            .ok_or_else(|| {
                ArtifactError::corrupt("Render proof does not match the exact owner.")
            })?;
        Ok(Some((selected, body.to_owned())))
    }

    fn render_status(body: &str) -> Option<i32> {
        let (code, digest) = body.strip_prefix("exit_code=")?.split_once("\nsha256=")?;
        let digest = digest.strip_suffix('\n')?;
        let status: i32 = code.parse().ok()?;
        (status.to_string() == code
            && (if status == 0 {
                valid_sha256(digest)
            } else {
                digest.is_empty()
            }))
        .then_some(status)
    }

    fn render_child_dead(body: &str) -> bool {
        let Some(lines) = body.strip_suffix('\n') else {
            return false;
        };
        let mut lines = lines.split('\n');
        let (Some(pid), Some(start), Some("kind=posix-ps-start"), None) = (
            lines.next().and_then(|line| line.strip_prefix("pid=")),
            lines.next().and_then(|line| line.strip_prefix("start=")),
            lines.next(),
            lines.next(),
        ) else {
            return false;
        };
        let Ok(parsed) = pid.parse::<i32>() else {
            return false;
        };
        if parsed <= 0 || parsed.to_string() != pid || !valid_posix_render_start(start) {
            return false;
        }
        let result = unsafe { libc::kill(parsed, 0) };
        result == -1 && io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
    }

    fn valid_posix_render_start(start: &str) -> bool {
        let pieces: Vec<_> = start.split_ascii_whitespace().collect();
        let [day, month, date, time, year] = pieces.as_slice() else {
            return false;
        };
        const DAYS: [&str; 7] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
        const MONTHS: [&str; 12] = [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ];
        let mut time = time.split(':');
        let mut component = |bound| {
            time.next().is_some_and(|field| {
                field.len() == 2
                    && field.bytes().all(|byte| byte.is_ascii_digit())
                    && field.parse::<u8>().is_ok_and(|value| value <= bound)
            })
        };
        DAYS.contains(day)
            && MONTHS.contains(month)
            && date
                .parse::<u8>()
                .is_ok_and(|value| (1..=31).contains(&value))
            && year.len() == 4
            && year.parse::<u16>().is_ok_and(|value| value >= 1970)
            && component(23)
            && component(59)
            && component(60)
            && time.next().is_none()
    }

    fn preflight_render_profile(
        profile: CleanupInventory,
    ) -> Result<CleanupInventory, ArtifactError> {
        for (name, stat) in &profile.entries {
            if matches!(
                name.as_str(),
                "Effects" | "Presets" | "presets" | "Data" | "UserPlugins"
            ) {
                if stat.st_mode & libc::S_IFMT != libc::S_IFLNK || stat.st_nlink != 1 {
                    return Err(ArtifactError::corrupt("Render resource link is contested."));
                }
            } else if matches!(
                name.as_str(),
                "reaper.ini" | "reaper-fxoptions.ini" | "reaper-install-rev.txt"
            ) || ["reaper-vstplugins", "reaper-clap"].iter().any(|prefix| {
                name.strip_prefix(prefix)
                    .and_then(|name| name.strip_suffix(".ini"))
                    .is_some_and(|suffix| {
                        suffix
                            .bytes()
                            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
                    })
            }) {
                profile.require_regular(name, false)?;
            } else {
                return Err(ArtifactError::corrupt(
                    "Unknown render profile entry pins cleanup.",
                ));
            }
        }
        Ok(profile)
    }

    fn collect_render_residue(
        instance: &mut CleanupInventory,
        owners: &mut CleanupInventory,
        plans: Vec<RenderRemoval>,
    ) -> Result<(), ArtifactError> {
        for plan in plans {
            if let Some(receipt) = &plan.receipt {
                // Preserve the verified owner and actual status before
                // removing the files that proved settlement. The receipt's
                // name by itself does not certify anything on retry.
                publish_cleanup_receipt(owners, &plan.receipt_name, receipt)?;
            }
            if let Some(profile) = &plan.profile {
                profile.check_complete()?;
                for file in profile.entries.keys() {
                    profile.unlink(file)?;
                }
                profile.remove_directory()?;
            }
            for file in &plan.files {
                instance.unlink(file)?;
                let removed = identity(&instance.entries[file]);
                if let Some(base) = file.strip_suffix(".tmp")
                    && let Some(expected) = instance.entries.get_mut(base)
                    && identity(expected) == removed
                {
                    let current = stat_at(instance.directory.as_raw_fd(), base).map_err(map_io)?;
                    if current.st_nlink != 1
                        || identity(&current) != identity(expected)
                        || current.st_mode != expected.st_mode
                        || current.st_uid != expected.st_uid
                        || current.st_size != expected.st_size
                        || current.st_mtime != expected.st_mtime
                        || current.st_mtime_nsec != expected.st_mtime_nsec
                    {
                        return Err(ArtifactError::denied());
                    }
                    *expected = current;
                }
            }
            sync_directory(instance.directory.as_raw_fd())?;
            if let Some(owner_file) = &plan.owner_file {
                owners.unlink(owner_file)?;
                owners.entries.remove(owner_file);
                sync_directory(owners.directory.as_raw_fd())?;
            }
            owners.unlink(&plan.receipt_name)?;
            owners.entries.remove(&plan.receipt_name);
        }
        Ok(())
    }

    fn dead_tombstone_name(instance_id: &str) -> String {
        format!("{instance_id}{DEAD_TOMBSTONE_SUFFIX}")
    }

    fn read_dead_tombstone(
        instances: &File,
        instance_id: &str,
    ) -> Result<Option<u64>, ArtifactError> {
        Ok(read_dead_tombstone_record(instances, instance_id)?.map(|(observed, _)| observed))
    }

    fn read_dead_tombstone_record(
        instances: &File,
        instance_id: &str,
    ) -> Result<Option<(u64, FileStamp)>, ArtifactError> {
        let name = dead_tombstone_name(instance_id);
        let Some((bytes, stamp)) =
            read_regular_at(instances.as_raw_fd(), &name, MAX_CONTROL_BYTES)?
        else {
            return Ok(None);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed confirmed-death tombstone."))?;
        if value.get("version").and_then(Value::as_u64) != Some(1)
            || value.get("instance_id").and_then(Value::as_str) != Some(instance_id)
        {
            return Err(ArtifactError::corrupt(
                "Malformed confirmed-death tombstone.",
            ));
        }
        value
            .get("first_observed_unix_ms")
            .and_then(Value::as_u64)
            .filter(|value| *value <= MAX_SAFE_INTEGER)
            .map(|observed| Some((observed, stamp)))
            .ok_or_else(|| ArtifactError::corrupt("Malformed confirmed-death tombstone."))
    }

    /// Durable first-observation record kept outside the instance tree.  It is
    /// written before any registry/tree unlink so a later failure never erases
    /// the only death evidence.  Existing observations are never lowered.
    fn ensure_dead_tombstone(
        instances: &File,
        instance_id: &str,
        first_observed_unix_ms: u64,
    ) -> Result<u64, ArtifactError> {
        // Never move an existing first observation.  It is the durable anchor;
        // raising it on every sweep would postpone cleanup forever.
        if let Some(existing) = read_dead_tombstone(instances, instance_id)? {
            return Ok(existing);
        }
        let first_observed = first_observed_unix_ms.min(MAX_SAFE_INTEGER);
        let name = dead_tombstone_name(instance_id);
        let temporary = format!("{instance_id}{DEAD_TOMBSTONE_TEMP_SUFFIX}");
        let bytes = serde_json::to_vec(&json!({
            "version": 1,
            "instance_id": instance_id,
            "first_observed_unix_ms": first_observed,
        }))
        .map_err(|_| ArtifactError::io())?;
        clear_private_temporary(instances, &temporary, MAX_CONTROL_BYTES)?;
        let mut file = create_private_file(instances.as_raw_fd(), &temporary)?;
        if file.write_all(&bytes).is_err() || file.sync_all().is_err() {
            let _ = safe_unlink(instances.as_raw_fd(), &temporary);
            return Err(ArtifactError::io());
        }
        let stamp = file_stamp(&file.metadata().map_err(map_io)?);
        check_inspected_file(instances, &temporary, &stamp)?;
        if let Err(error) = rename_new_at(instances.as_raw_fd(), &temporary, &name) {
            unlink_inspected_file(instances, &temporary, &stamp)?;
            if error.kind() == io::ErrorKind::AlreadyExists {
                sync_directory(instances.as_raw_fd())?;
                return read_dead_tombstone(instances, instance_id)?.ok_or_else(ArtifactError::io);
            }
            return Err(map_io(error));
        }
        sync_directory(instances.as_raw_fd())?;
        Ok(first_observed)
    }

    fn remove_dead_tombstone(instances: &File, instance_id: &str) -> Result<(), ArtifactError> {
        if let Some((_, stamp)) = read_dead_tombstone_record(instances, instance_id)? {
            unlink_inspected_file(instances, &dead_tombstone_name(instance_id), &stamp)?;
        }
        sync_directory(instances.as_raw_fd())
    }

    /// Descriptor-relative, fully-settled cleanup for a confirmed-dead
    /// instance.  Any unknown entry, non-empty data directory, unreadable
    /// registry manifest, or contested proof pins the whole tree.
    fn cleanup_dead_instance(
        instances: &File,
        instance_id: &str,
        now_unix_ms: u64,
        report: &mut MaintenanceReport,
    ) -> Result<(), ArtifactError> {
        // The external tombstone is the durable death evidence.  If it is
        // absent (for example a tree that disappeared before the first sweep),
        // create it now and wait the required observation window.
        let first_observed = match read_dead_tombstone(instances, instance_id)? {
            Some(first_observed) => first_observed,
            None => ensure_dead_tombstone(instances, instance_id, now_unix_ms)?,
        };
        if first_observed
            .checked_add(TOMBSTONE_MS)
            .is_none_or(|cleanup| now_unix_ms < cleanup)
        {
            return Ok(());
        }
        let manifest_name = format!("{instance_id}.json");
        let manifest_stamp =
            match read_regular_at(instances.as_raw_fd(), &manifest_name, MAX_CONTROL_BYTES) {
                Ok(Some((bytes, stamp))) => {
                    let value: Value = serde_json::from_slice(&bytes)
                        .map_err(|_| ArtifactError::corrupt("Malformed instance registry."))?;
                    if value.get("instance_id").and_then(Value::as_str) != Some(instance_id) {
                        return Err(ArtifactError::corrupt(
                            "Instance registry manifest does not match its name.",
                        ));
                    }
                    check_inspected_file(instances, &manifest_name, &stamp)?;
                    Some(stamp)
                }
                Ok(None) => None,
                Err(error) => return Err(error),
            };
        let instance = match open_existing_child_directory(instances, instance_id, false) {
            Ok(instance) => instance,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                if let Some(stamp) = &manifest_stamp {
                    unlink_inspected_file(instances, &manifest_name, stamp)?;
                    report.metadata_removed += 1;
                    sync_directory(instances.as_raw_fd())?;
                }
                remove_dead_tombstone(instances, instance_id)?;
                return Ok(());
            }
            Err(error) => return Err(map_io(error)),
        };
        let _instance_lock = lock_instance(&instance)?;
        let mut instance = CleanupInventory::capture(instances.as_raw_fd(), instance_id, instance)?;
        let mut directories = BTreeMap::new();
        let mut edit_removals = Vec::new();
        let mut controls = Vec::new();
        let mut _artifact_lock = None;
        for name in instance.entries.keys() {
            if INSTANCE_DIRECTORIES.contains(&name.as_str()) {
                let directory = instance.child(name)?;
                match name.as_str() {
                    "edit-requests" => {
                        edit_removals =
                            preflight_edit_directory(&directory, instance_id, now_unix_ms)?
                    }
                    "retired-generations-v1" => {
                        preflight_retirement_directory(&directory, instance_id, now_unix_ms)?
                    }
                    "artifacts-v1" => {
                        for entry in directory.entries.keys() {
                            if !ARTIFACT_ROOT_CONTROL_FILES.contains(&entry.as_str()) {
                                return Err(ArtifactError::corrupt(
                                    "Artifact root still contains unsettled entries.",
                                ));
                            }
                            directory.require_regular(entry, true)?;
                        }
                        _artifact_lock = directory.lock_if_present(LOCK_NAME)?;
                    }
                    "native-scripts" | "callback-observations" | "render-workers-v1" => {}
                    _ if directory.entries.is_empty() => {}
                    _ => {
                        return Err(ArtifactError::corrupt(
                            "Instance data directory is not settled.",
                        ));
                    }
                }
                directories.insert(name.clone(), directory);
            } else if INSTANCE_CONTROL_FILES.contains(&name.as_str()) {
                instance.require_regular(name, true)?;
                controls.push(name.clone());
            } else if render_residue(name).is_none() {
                return Err(ArtifactError::corrupt(
                    "Unknown instance entry pins cleanup.",
                ));
            }
        }
        preflight_native_journals(
            directories.get("native-scripts"),
            directories.get("callback-observations"),
            instance_id,
            now_unix_ms,
        )?;
        let render = preflight_render_residue(
            &instance,
            directories.get("render-workers-v1"),
            instance_id,
            now_unix_ms,
        )?;
        instance.check_complete()?;
        for directory in directories.values() {
            directory.check_complete()?;
        }
        for plan in &render {
            if let Some(profile) = &plan.profile {
                profile.check_complete()?;
            }
        }

        if let Some(render_owners) = directories.get_mut("render-workers-v1") {
            collect_render_residue(&mut instance, render_owners, render)?;
        }
        if let Some(edits) = directories.get_mut("edit-requests") {
            collect_edits(edits, edit_removals, report)?;
        }
        directories.remove("edit-requests");
        // A callback must retain its authoritative native record until the
        // callback unlink succeeds, including across interrupted cleanup.
        if let Some(callbacks) = directories.remove("callback-observations") {
            collect_plain_directory(&callbacks, report)?;
        }
        for directory in directories.values() {
            collect_plain_directory(directory, report)?;
        }
        for name in controls {
            instance.unlink(&name)?;
        }
        instance.remove_directory()?;
        // The tree is gone; only now remove the production registry.  The
        // external tombstone remains until the registry unlink succeeds, so a
        // failure here is retried by the manifest-only pass.
        if let Some(stamp) = &manifest_stamp {
            unlink_inspected_file(instances, &manifest_name, stamp)?;
            report.metadata_removed += 1;
        }
        remove_dead_tombstone(instances, instance_id)?;
        sync_directory(instances.as_raw_fd())?;
        Ok(())
    }

    fn collect_plain_directory(
        inventory: &CleanupInventory,
        report: &mut MaintenanceReport,
    ) -> Result<(), ArtifactError> {
        for name in inventory.entries.keys() {
            inventory.unlink(name)?;
            report.metadata_removed += 1;
        }
        sync_directory(inventory.directory.as_raw_fd())?;
        inventory.remove_directory()
    }

    fn request_record_name(name: &str) -> Option<(&str, bool)> {
        if let Some(base) = name.strip_suffix(".json") {
            return valid_hex32(base).then_some((base, false));
        }
        let body = name.strip_suffix(".tmp")?;
        let (request, suffix) = body.rsplit_once('.')?;
        let request = request.strip_suffix(".json")?;
        if !valid_hex32(request) || !valid_hex32(suffix) {
            return None;
        }
        Some((request, true))
    }

    fn sidecar_job_id<'a>(name: &'a str, instance_id: &str) -> Option<&'a str> {
        let job_id = name.strip_suffix(".mcp-artifact.json")?;
        valid_job_id(job_id, instance_id).then_some(job_id)
    }

    fn raw_job_id<'a>(name: &'a str, instance_id: &str) -> Option<&'a str> {
        let job_id = name.strip_suffix(".json")?;
        valid_job_id(job_id, instance_id).then_some(job_id)
    }

    fn note_pending(report: &mut MaintenanceReport, id: String, reason: &str) {
        report.pending.push(id.clone());
        report.pending_reasons.insert(id, reason.to_owned());
    }

    fn valid_job_id(value: &str, instance_id: &str) -> bool {
        let Some(suffix) = value.strip_prefix(instance_id) else {
            return false;
        };
        suffix.len() == 33 && suffix.starts_with('-') && valid_hex32(&suffix[1..])
    }

    fn remove_worker_directory(
        owner: &Owner,
        mut inventory: CleanupInventory,
    ) -> Result<(), ArtifactError> {
        if inventory.entries.len() > 4096 {
            return Err(ArtifactError::corrupt(
                "Analysis worker inventory exceeds its limit.",
            ));
        }
        for name in inventory.entries.keys() {
            if !is_known_worker_file(name.as_bytes()) {
                return Err(ArtifactError::corrupt("Unknown worker entry pins cleanup."));
            }
            inventory.require_regular(name, true)?;
        }
        if inventory
            .entries
            .get(".worker.lock")
            .is_some_and(|stat| stat.st_size != 0)
        {
            return Err(ArtifactError::corrupt("Malformed analysis worker lock."));
        }
        let _lock = inventory.lock_if_present(".worker.lock")?;
        let fd = inventory.directory.as_raw_fd();
        let marked = inventory.entries.contains_key(WORKER_CLEANUP);
        let exit = read_regular_at(fd, "worker.exit", 64)?;
        if exit
            .as_ref()
            .is_some_and(|(bytes, _)| !valid_worker_exit(bytes))
            || (!marked && exit.is_none())
        {
            return Err(ArtifactError::corrupt(
                "Analysis worker exit is unconfirmed.",
            ));
        }
        inventory.check_complete()?;
        thaw_worker_snapshot(&mut inventory)?;
        if !marked {
            let receipt =
                json!({"protocol": 1, "event": "cleanup_confirmed", "owner": owner.to_value()});
            publish_cleanup_receipt(&mut inventory, WORKER_CLEANUP, &receipt)?;
        }
        for name in inventory.entries.keys() {
            if !matches!(
                name.as_str(),
                WORKER_CLEANUP | "worker.exit" | "request.json" | ".worker.lock"
            ) {
                inventory.unlink(name)?;
            }
        }
        for name in ["worker.exit", "request.json", ".worker.lock"] {
            if inventory.entries.contains_key(name) {
                inventory.unlink(name)?;
            }
        }
        inventory.unlink(WORKER_CLEANUP)?;
        inventory.remove_directory()
    }

    fn thaw_worker_snapshot(inventory: &mut CleanupInventory) -> Result<(), ArtifactError> {
        #[cfg(target_os = "macos")]
        if let Some(expected) = inventory.entries.get("worker.exec")
            && is_frozen_worker_snapshot(expected)
        {
            // The Darwin launcher freezes its exclusive 0500 snapshot before
            // exec. Only the original single-link snapshot can be thawed, and
            // only after worker settlement and the complete preflight.
            inventory.check_binding()?;
            inventory.check_entry("worker.exec")?;
            let file =
                open_regular_file(inventory.directory.as_raw_fd(), "worker.exec", None, true)
                    .map_err(map_io)?;
            if !same_cleanup_entry(expected, &stat_file(&file).map_err(map_io)?) {
                return Err(ArtifactError::denied());
            }
            if unsafe { libc::fchflags(file.as_raw_fd(), expected.st_flags & !libc::UF_IMMUTABLE) }
                != 0
            {
                return Err(map_io(io::Error::last_os_error()));
            }
            let stat = stat_file(&file).map_err(map_io)?;
            inventory.entries.insert("worker.exec".to_owned(), stat);
            inventory.check_complete()?;
        }
        #[cfg(not(target_os = "macos"))]
        let _ = inventory;
        Ok(())
    }

    fn valid_worker_exit(bytes: &[u8]) -> bool {
        std::str::from_utf8(bytes).is_ok_and(|text| {
            text.strip_suffix('\n').is_some_and(|code| {
                (1..=3).contains(&code.len())
                    && code.bytes().all(|byte| byte.is_ascii_digit())
                    && code.parse::<u8>().is_ok()
            })
        })
    }

    fn publish_cleanup_receipt(
        inventory: &mut CleanupInventory,
        name: &str,
        receipt: &Value,
    ) -> Result<(), ArtifactError> {
        let fd = inventory.directory.as_raw_fd();
        let temporary = format!("{name}.{}.tmp", random_id("")?);
        let bytes = serde_json::to_vec(receipt).map_err(|_| ArtifactError::io())?;
        if bytes.len() as u64 > MAX_CONTROL_BYTES {
            return Err(ArtifactError::corrupt(
                "Cleanup receipt exceeds the private control limit.",
            ));
        }
        let mut file = create_private_file(fd, &temporary)?;
        file.write_all(&bytes)
            .and_then(|_| file.sync_all())
            .map_err(map_io)?;
        let stat = stat_file(&file).map_err(map_io)?;
        rename_new_at(fd, &temporary, name).map_err(map_io)?;
        sync_directory(fd)?;
        inventory
            .entries
            .insert(name.to_owned(), stat_at(fd, name).map_err(map_io)?);
        if identity(&stat) != identity(&inventory.entries[name]) {
            return Err(ArtifactError::denied());
        }
        inventory.check_complete()
    }

    fn is_known_worker_file(name: &[u8]) -> bool {
        const EXACT: &[&[u8]] = &[
            b".worker.lock",
            b"worker.sh",
            b"worker.ps1",
            b"worker.exec",
            b"worker.pid",
            b"worker.pid.part",
            b"worker.exit",
            b"worker.exit.part",
            b"worker.log",
            b"worker.log.err",
            b"request.json",
            b"worker-cleanup.json",
            b"ready.json",
            b"sealed.json",
            b"progress.json",
            b"cancel.json",
            b"finished.json",
            b"error.json",
            b"input.part",
            b"waveform.part",
            b".ready.json.tmp",
            b".progress.json.tmp",
            b".error.json.tmp",
            b".finished.json.tmp",
            // Exact Rust analysis-worker atomic output for `waveform.part`.
            // This is a known in-flight/leftover name, not a wildcard: any
            // other temp name still pins the worker directory.
            b".waveform.part.tmp",
        ];
        if EXACT.contains(&name) {
            return true;
        }
        if let Some(rest) = name.strip_prefix(b"block-") {
            if let Some(sequence) = rest
                .strip_suffix(b".part")
                .or_else(|| rest.strip_suffix(b".pcm"))
            {
                return !sequence.is_empty() && sequence.iter().all(u8::is_ascii_digit);
            }
        }
        // Lua's atomic control temp form: <known-name>.<32hex-session>.tmp
        if let Some(body) = name.strip_suffix(b".tmp") {
            if let Some(index) = body.iter().rposition(|byte| *byte == b'.') {
                let (base, session) = body.split_at(index);
                let session = session.get(1..).unwrap_or_default();
                return valid_hex32(&String::from_utf8_lossy(session))
                    && base.ends_with(b".json")
                    && !base.starts_with(b".")
                    && EXACT.contains(&base);
            }
        }
        false
    }

    pub(super) struct StagingInner<'a> {
        pub(super) artifact_id: String,
        pub(super) owner: Owner,
        pub(super) file: File,
        pub(super) _marker: std::marker::PhantomData<&'a ArtifactStore>,
    }

    struct StoreLock<'a> {
        fd: RawFd,
        _guard: MutexGuard<'a, ()>,
    }

    impl Drop for StoreLock<'_> {
        fn drop(&mut self) {
            let _ = unsafe { libc::flock(self.fd, libc::LOCK_UN) };
        }
    }

    struct Ready {
        directory: File,
        payload: File,
        record: Value,
        artifact: Value,
        stamp: FileStamp,
    }

    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
    struct FileStamp {
        dev: u64,
        ino: u64,
        size: u64,
        mtime: i64,
        mtime_nsec: i64,
        ctime: i64,
        ctime_nsec: i64,
    }

    fn file_stamp(metadata: &fs::Metadata) -> FileStamp {
        FileStamp {
            dev: metadata.dev(),
            ino: metadata.ino(),
            size: metadata.size(),
            mtime: metadata.mtime(),
            mtime_nsec: metadata.mtime_nsec(),
            ctime: metadata.ctime(),
            ctime_nsec: metadata.ctime_nsec(),
        }
    }

    #[derive(Default)]
    struct Usage {
        charged_bytes: u64,
        artifacts: usize,
        staging: usize,
    }

    fn open_or_create_bridge(path: &Path) -> Result<File, ArtifactError> {
        if !path.exists() {
            let mut builder = DirBuilder::new();
            builder.recursive(true).mode(DIR_MODE as u32);
            builder.create(path).map_err(map_io)?;
        }
        let mut options = OpenOptions::new();
        options
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC);
        let file = options.open(path).map_err(|error| match error.kind() {
            io::ErrorKind::PermissionDenied => ArtifactError::denied(),
            _ => map_io(error),
        })?;
        let metadata = file.metadata().map_err(map_io)?;
        if !metadata.is_dir() || metadata.uid() != unsafe { libc::geteuid() } {
            return Err(ArtifactError::denied());
        }
        Ok(file)
    }

    fn open_child_directory(parent: &File, name: &str, private: bool) -> io::Result<File> {
        let name_c = c_string(name)?;
        loop {
            let status = unsafe { libc::mkdirat(parent.as_raw_fd(), name_c.as_ptr(), DIR_MODE) };
            if status == 0 {
                break;
            }
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::AlreadyExists => break,
                io::ErrorKind::Interrupted => continue,
                _ => return Err(error),
            }
        }
        open_existing_child_directory(parent, name, private)
    }

    fn open_existing_child_directory(parent: &File, name: &str, private: bool) -> io::Result<File> {
        let before = stat_at(parent.as_raw_fd(), name)?;
        if !is_directory(&before) {
            return Err(io::Error::new(
                io::ErrorKind::NotADirectory,
                "expected a real directory",
            ));
        }
        let expected = identity(&before);
        let file = open_at(
            parent.as_raw_fd(),
            name,
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0,
        )?;
        let after = stat_file(&file)?;
        if !is_directory(&after) || identity(&after) != expected {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "directory changed between lookup and open",
            ));
        }
        let metadata = file.metadata()?;
        let uid = unsafe { libc::geteuid() };
        if metadata.uid() != uid {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "directory is not owned by the current user",
            ));
        }
        if private {
            // Tighten a store root that we own, then require 0700.
            if metadata.mode() & 0o077 != 0 {
                let status = unsafe { libc::fchmod(file.as_raw_fd(), DIR_MODE) };
                if status != 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            let metadata = file.metadata()?;
            if metadata.mode() & 0o077 != 0 {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "artifact directory must be private (mode 0700)",
                ));
            }
        }
        Ok(file)
    }

    fn open_lock_file(root: &File) -> Result<File, ArtifactError> {
        let fd = root.as_raw_fd();
        let file = open_regular_file(fd, LOCK_NAME, None, true)
            .or_else(|problem| {
                if problem.kind() == io::ErrorKind::NotFound {
                    match create_private_file(fd, LOCK_NAME) {
                        Ok(file) => Ok(file),
                        Err(_) => open_regular_file(fd, LOCK_NAME, None, true),
                    }
                } else {
                    Err(problem)
                }
            })
            .map_err(map_io)?;
        let metadata = file.metadata().map_err(map_io)?;
        if metadata.len() > 4096 {
            return Err(ArtifactError::corrupt(
                "Private lock file is unexpectedly large.",
            ));
        }
        Ok(file)
    }

    fn create_private_file(directory: RawFd, name: &str) -> Result<File, ArtifactError> {
        let file = open_at(
            directory,
            name,
            libc::O_RDWR | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            FILE_MODE,
        )
        .map_err(map_io)?;
        let status = unsafe { libc::fchmod(file.as_raw_fd(), FILE_MODE) };
        if status != 0 {
            return Err(map_io(io::Error::last_os_error()));
        }
        Ok(file)
    }

    fn open_payload(
        directory: &File,
        byte_count: u64,
        description: &str,
    ) -> Result<File, ArtifactError> {
        open_regular_file(directory.as_raw_fd(), PAYLOAD_NAME, Some(byte_count), true)
            .map_err(|error| payload_open_error(error, description))
    }

    fn invalid_entry(error: &io::Error) -> bool {
        matches!(
            error.kind(),
            io::ErrorKind::InvalidData | io::ErrorKind::NotADirectory | io::ErrorKind::IsADirectory
        ) || error.raw_os_error() == Some(libc::ELOOP)
    }

    // Only positive evidence of a missing or unsafe payload authorizes terminal
    // handling. A failed syscall alone must not destroy a producer's staging.
    fn payload_open_error(error: io::Error, description: &str) -> ArtifactError {
        match error.kind() {
            io::ErrorKind::NotFound => {
                ArtifactError::corrupt(format!("Private {description} is missing."))
            }
            io::ErrorKind::PermissionDenied => ArtifactError::denied(),
            _ if invalid_entry(&error) => ArtifactError::corrupt(format!(
                "Private {description} is not a private regular file."
            )),
            _ => ArtifactError::io(),
        }
    }

    #[test]
    fn payload_open_errors_preserve_only_unconfirmed_failures() {
        for errno in [
            libc::EMFILE,
            libc::ENFILE,
            libc::EIO,
            libc::EAGAIN,
            libc::ENOMEM,
        ] {
            let error = payload_open_error(io::Error::from_raw_os_error(errno), "staged payload");
            assert_eq!(error.code(), "io");
            assert!(error.is_retryable() && error.keeps_staging());
        }
        for (error, code) in [
            (io::Error::from_raw_os_error(libc::ENOENT), "corrupt"),
            (io::Error::from_raw_os_error(libc::ELOOP), "corrupt"),
            (io::ErrorKind::InvalidData.into(), "corrupt"),
            (io::ErrorKind::PermissionDenied.into(), "path_denied"),
        ] {
            let error = payload_open_error(error, "staged payload");
            assert_eq!(error.code(), code);
            assert!(!error.keeps_staging());
        }
    }

    fn open_regular_file(
        directory: RawFd,
        name: &str,
        expected_size: Option<u64>,
        private: bool,
    ) -> io::Result<File> {
        let before = stat_at(directory, name)?;
        if !is_regular(&before) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "expected a regular file",
            ));
        }
        let expected = identity(&before);
        #[cfg(debug_assertions)]
        if name == PAYLOAD_NAME && std::env::var_os("MCP_REAPER_TEST_PAYLOAD_EMFILE").is_some() {
            return Err(io::Error::from_raw_os_error(libc::EMFILE));
        }
        let file = open_at(
            directory,
            name,
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK,
            0,
        )?;
        let after = stat_file(&file)?;
        if !is_regular(&after) || identity(&after) != expected {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "file changed between lookup and open",
            ));
        }
        let metadata = file.metadata()?;
        if let Some(expected_size) = expected_size {
            if metadata.len() != expected_size {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "file size does not match its descriptor",
                ));
            }
        }
        if private {
            verify_private_file(&metadata, true)?;
        }
        Ok(file)
    }

    fn verify_private_file(metadata: &fs::Metadata, single_link: bool) -> io::Result<()> {
        let uid = unsafe { libc::geteuid() };
        if !metadata.is_file()
            || metadata.uid() != uid
            || metadata.mode() & 0o077 != 0
            || (single_link && metadata.nlink() != 1)
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "file is not a private single-link regular file",
            ));
        }
        Ok(())
    }

    /// Inventory a confined directory before deleting any of its contents.
    /// Callers must classify every entry, then recheck the complete inventory
    /// and the parent/name binding before applying the removal plan.
    struct CleanupInventory {
        parent: RawFd,
        name: String,
        directory: File,
        stat: libc::stat,
        entries: BTreeMap<String, libc::stat>,
    }

    impl CleanupInventory {
        fn capture(parent: RawFd, name: &str, directory: File) -> Result<Self, ArtifactError> {
            Self::capture_directory(parent, name, directory, false)
        }

        fn capture_worker(
            parent: RawFd,
            name: &str,
            directory: File,
        ) -> Result<Self, ArtifactError> {
            Self::capture_directory(parent, name, directory, true)
        }

        fn capture_directory(
            parent: RawFd,
            name: &str,
            directory: File,
            worker: bool,
        ) -> Result<Self, ArtifactError> {
            let stat = stat_file(&directory).map_err(map_io)?;
            let bound = stat_at(parent, name).map_err(map_io)?;
            let parent_stat = stat_at(parent, ".").map_err(map_io)?;
            if !cleanup_directory_writable(&stat)
                || !cleanup_directory_writable(&parent_stat)
                || parent_stat.st_dev != stat.st_dev
                || !same_cleanup_entry(&stat, &bound)
            {
                return Err(ArtifactError::denied());
            }
            let mut entries = BTreeMap::new();
            for entry in list_directory(directory.as_raw_fd())? {
                let entry = String::from_utf8(entry).map_err(|_| ArtifactError::denied())?;
                let child = stat_at(directory.as_raw_fd(), &entry).map_err(map_io)?;
                if child.st_uid != stat.st_uid
                    || child.st_dev != stat.st_dev
                    || !(cleanup_flags_allow_removal(&child)
                        || (worker && entry == "worker.exec" && is_frozen_worker_snapshot(&child)))
                {
                    return Err(ArtifactError::denied());
                }
                entries.insert(entry, child);
            }
            Ok(Self {
                parent,
                name: name.to_owned(),
                directory,
                stat,
                entries,
            })
        }

        fn check_binding(&self) -> Result<(), ArtifactError> {
            let bound = stat_at(self.parent, &self.name).map_err(map_io)?;
            let parent = stat_at(self.parent, ".").map_err(map_io)?;
            if !same_cleanup_entry(&self.stat, &bound)
                || !cleanup_directory_writable(&bound)
                || !cleanup_directory_writable(&parent)
            {
                return Err(ArtifactError::denied());
            }
            Ok(())
        }

        fn check_entry(&self, name: &str) -> Result<(), ArtifactError> {
            let expected = self.entries.get(name).ok_or_else(ArtifactError::denied)?;
            let current = stat_at(self.directory.as_raw_fd(), name).map_err(map_io)?;
            if !same_cleanup_entry(expected, &current) {
                return Err(ArtifactError::denied());
            }
            Ok(())
        }

        fn check_complete(&self) -> Result<(), ArtifactError> {
            self.check_binding()?;
            let names = list_directory(self.directory.as_raw_fd())?;
            if !names
                .iter()
                .map(Vec::as_slice)
                .eq(self.entries.keys().map(|name| name.as_bytes()))
            {
                return Err(ArtifactError::denied());
            }
            for name in self.entries.keys() {
                self.check_entry(name)?;
            }
            Ok(())
        }

        fn child(&self, name: &str) -> Result<Self, ArtifactError> {
            self.check_entry(name)?;
            let directory =
                open_existing_child_directory(&self.directory, name, false).map_err(map_io)?;
            let child = Self::capture(self.directory.as_raw_fd(), name, directory)?;
            if !same_cleanup_entry(&self.entries[name], &child.stat) {
                return Err(ArtifactError::denied());
            }
            Ok(child)
        }

        fn rename(&mut self, from: &str, to: &str) -> Result<(), ArtifactError> {
            self.check_binding()?;
            self.check_entry(from)?;
            let fd = self.directory.as_raw_fd();
            rename_new_at(fd, from, to).map_err(map_io)?;
            let expected = self
                .entries
                .remove(from)
                .ok_or_else(ArtifactError::denied)?;
            let actual = stat_at(fd, to).map_err(map_io)?;
            if identity(&expected) != identity(&actual) {
                return Err(ArtifactError::denied());
            }
            self.entries.insert(to.to_owned(), actual);
            Ok(())
        }

        fn require_regular(&self, name: &str, private: bool) -> Result<(), ArtifactError> {
            self.require_regular_links(name, private, 1)
        }

        fn require_regular_links(
            &self,
            name: &str,
            private: bool,
            links: u64,
        ) -> Result<(), ArtifactError> {
            let stat = self.entries.get(name).ok_or_else(ArtifactError::denied)?;
            if !is_regular(stat)
                || stat.st_nlink as u64 != links
                || stat.st_mode & if private { 0o077 } else { 0o022 } != 0
            {
                return Err(ArtifactError::denied());
            }
            Ok(())
        }

        fn lock_if_present(&self, name: &str) -> Result<Option<File>, ArtifactError> {
            let Some(stat) = self.entries.get(name) else {
                return Ok(None);
            };
            self.require_regular(name, true)?;
            self.lock_verified(name, stat).map(Some)
        }

        fn lock_verified(&self, name: &str, stat: &libc::stat) -> Result<File, ArtifactError> {
            let file = open_at(
                self.directory.as_raw_fd(),
                name,
                libc::O_RDONLY | libc::O_NONBLOCK | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                0,
            )
            .map_err(map_io)?;
            if !same_cleanup_entry(stat, &stat_file(&file).map_err(map_io)?) {
                return Err(ArtifactError::denied());
            }
            try_exclusive_lock(&file)?;
            Ok(file)
        }

        fn unlink(&self, name: &str) -> Result<(), ArtifactError> {
            self.check_binding()?;
            self.check_entry(name)?;
            if !cleanup_flags_allow_removal(&self.entries[name]) {
                return Err(ArtifactError::denied());
            }
            safe_unlink(self.directory.as_raw_fd(), name).map_err(map_io)
        }

        fn remove_directory(&self) -> Result<(), ArtifactError> {
            self.check_binding()?;
            let name = c_string(&self.name).map_err(map_io)?;
            if unsafe { libc::unlinkat(self.parent, name.as_ptr(), libc::AT_REMOVEDIR) } != 0 {
                return Err(map_io(io::Error::last_os_error()));
            }
            Ok(())
        }
    }

    fn cleanup_directory_writable(stat: &libc::stat) -> bool {
        is_directory(stat)
            && stat.st_uid == unsafe { libc::geteuid() }
            && stat.st_mode & 0o322 == 0o300
            && cleanup_flags_allow_removal(stat)
    }

    fn cleanup_flags_allow_removal(stat: &libc::stat) -> bool {
        #[cfg(target_os = "macos")]
        {
            return stat.st_flags
                & (libc::UF_IMMUTABLE | libc::UF_APPEND | libc::SF_IMMUTABLE | libc::SF_APPEND)
                == 0;
        }
        #[cfg(not(target_os = "macos"))]
        {
            let _ = stat;
            true
        }
    }

    fn is_frozen_worker_snapshot(stat: &libc::stat) -> bool {
        #[cfg(target_os = "macos")]
        {
            is_regular(stat)
                && stat.st_mode & 0o777 == 0o500
                && stat.st_nlink == 1
                && stat.st_flags & libc::UF_IMMUTABLE != 0
                && stat.st_flags & (libc::UF_APPEND | libc::SF_IMMUTABLE | libc::SF_APPEND) == 0
        }
        #[cfg(not(target_os = "macos"))]
        {
            let _ = stat;
            false
        }
    }

    fn same_cleanup_entry(before: &libc::stat, after: &libc::stat) -> bool {
        #[cfg(target_os = "macos")]
        if before.st_flags != after.st_flags {
            return false;
        }
        identity(before) == identity(after)
            && before.st_mode == after.st_mode
            && before.st_uid == after.st_uid
            && (is_directory(before)
                || (before.st_nlink == after.st_nlink
                    && before.st_size == after.st_size
                    && before.st_mtime == after.st_mtime
                    && before.st_mtime_nsec == after.st_mtime_nsec
                    && before.st_ctime == after.st_ctime
                    && before.st_ctime_nsec == after.st_ctime_nsec))
    }

    fn read_record(directory: &File) -> Result<Option<Value>, ArtifactError> {
        let Some((bytes, _stamp)) =
            read_regular_at(directory.as_raw_fd(), RECORD_NAME, MAX_RECORD_BYTES)?
        else {
            return Ok(None);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed private artifact journal."))?;
        if !value.is_object() || value.get("version").and_then(Value::as_u64) != Some(1) {
            return Err(ArtifactError::corrupt(
                "Malformed private artifact journal.",
            ));
        }
        Ok(Some(value))
    }

    fn read_regular_at(
        directory: RawFd,
        name: &str,
        max_bytes: u64,
    ) -> Result<Option<(Vec<u8>, FileStamp)>, ArtifactError> {
        read_regular_at_links(directory, name, max_bytes, 1)
    }

    fn read_regular_at_links(
        directory: RawFd,
        name: &str,
        max_bytes: u64,
        links: u64,
    ) -> Result<Option<(Vec<u8>, FileStamp)>, ArtifactError> {
        let before = match stat_at(directory, name) {
            Ok(stat) => stat,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(map_io(error)),
        };
        if !is_regular(&before) || before.st_size < 0 || before.st_size as u64 > max_bytes {
            return Err(ArtifactError::corrupt(
                "Private artifact journal is not a bounded regular file.",
            ));
        }
        let expected = identity(&before);
        let file = open_at(
            directory,
            name,
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK,
            0,
        )
        .map_err(map_io)?;
        let after = stat_file(&file).map_err(map_io)?;
        if !is_regular(&after) || identity(&after) != expected {
            return Err(ArtifactError::corrupt(
                "Private artifact journal changed during open.",
            ));
        }
        let metadata = file.metadata().map_err(map_io)?;
        verify_private_file(&metadata, false).map_err(|_| ArtifactError::denied())?;
        if metadata.nlink() != links {
            return Err(ArtifactError::denied());
        }
        let length = metadata.len();
        if length > max_bytes {
            return Err(ArtifactError::corrupt(
                "Private artifact journal exceeds the size limit.",
            ));
        }
        let mut bytes = vec![0u8; length as usize];
        if length > 0 {
            file.read_exact_at(&mut bytes, 0).map_err(map_io)?;
        }
        let stamp = file_stamp(&metadata);
        let current = stat_at(directory, name).map_err(map_io)?;
        if stamp != file_stamp(&file.metadata().map_err(map_io)?)
            || !same_cleanup_entry(&after, &current)
        {
            return Err(ArtifactError::corrupt(
                "Private artifact journal changed while being read.",
            ));
        }
        Ok(Some((bytes, stamp)))
    }

    fn check_inspected_file(
        directory: &File,
        name: &str,
        stamp: &FileStamp,
    ) -> Result<(), ArtifactError> {
        let fd = directory.as_raw_fd();
        if !cleanup_directory_writable(&stat_file(directory).map_err(map_io)?) {
            return Err(ArtifactError::denied());
        }
        let current = stat_at(fd, name).map_err(map_io)?;
        if !is_regular(&current)
            || current.st_uid != unsafe { libc::geteuid() }
            || current.st_mode & 0o077 != 0
            || current.st_nlink != 1
            || !cleanup_flags_allow_removal(&current)
            || identity(&current) != (stamp.dev, stamp.ino)
            || current.st_size as u64 != stamp.size
            || (current.st_mtime as i64, current.st_mtime_nsec as i64)
                != (stamp.mtime, stamp.mtime_nsec)
            || (current.st_ctime as i64, current.st_ctime_nsec as i64)
                != (stamp.ctime, stamp.ctime_nsec)
        {
            return Err(ArtifactError::denied());
        }
        Ok(())
    }

    fn unlink_inspected_file(
        directory: &File,
        name: &str,
        stamp: &FileStamp,
    ) -> Result<(), ArtifactError> {
        check_inspected_file(directory, name, stamp)?;
        safe_unlink(directory.as_raw_fd(), name).map_err(map_io)
    }

    fn clear_private_temporary(
        directory: &File,
        name: &str,
        limit: u64,
    ) -> Result<(), ArtifactError> {
        if let Some((_, stamp)) = read_regular_at(directory.as_raw_fd(), name, limit)? {
            unlink_inspected_file(directory, name, &stamp)?;
        }
        Ok(())
    }

    fn read_clock_watermark(root: &File) -> Result<u64, ArtifactError> {
        let Some((bytes, _stamp)) = read_regular_at(root.as_raw_fd(), CLOCK_NAME, 4_096)? else {
            return Ok(0);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed private clock journal."))?;
        if value.get("version").and_then(Value::as_u64) != Some(1) {
            return Err(ArtifactError::corrupt("Malformed private clock journal."));
        }
        value
            .get("watermark_unix_ms")
            .and_then(Value::as_u64)
            .filter(|value| *value <= MAX_SAFE_INTEGER)
            .ok_or_else(|| ArtifactError::corrupt("Malformed private clock watermark."))
    }

    fn write_clock_watermark(root: &File, watermark: u64) -> Result<(), ArtifactError> {
        let bytes = serde_json::to_vec(&json!({
            "version": 1,
            "watermark_unix_ms": watermark.min(MAX_SAFE_INTEGER),
        }))
        .map_err(|_| ArtifactError::io())?;
        clear_private_temporary(root, CLOCK_TEMP, 4096)?;
        let mut file = create_private_file(root.as_raw_fd(), CLOCK_TEMP)?;
        if file.write_all(&bytes).is_err() || file.sync_all().is_err() {
            let _ = safe_unlink(root.as_raw_fd(), CLOCK_TEMP);
            return Err(ArtifactError::io());
        }
        drop(file);
        if rename_at(root.as_raw_fd(), CLOCK_TEMP, root.as_raw_fd(), CLOCK_NAME).is_err() {
            let _ = safe_unlink(root.as_raw_fd(), CLOCK_TEMP);
            return Err(ArtifactError::io());
        }
        sync_directory(root.as_raw_fd())
    }

    fn sync_control_file(directory: &File, name: &str) -> Result<(), ArtifactError> {
        let file = open_at(
            directory.as_raw_fd(),
            name,
            libc::O_RDWR | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0,
        )
        .map_err(map_io)?;
        let metadata = file.metadata().map_err(map_io)?;
        if !metadata.is_file() {
            return Err(ArtifactError::corrupt(
                "Private control metadata is not a regular file.",
            ));
        }
        file.sync_all().map_err(|_| ArtifactError::io())
    }

    fn write_ready_record(
        directory: &File,
        artifact: &Value,
        leases: &[Value],
    ) -> Result<(), ArtifactError> {
        let record = json!({
            "version": 1,
            "state": "ready",
            "artifact": artifact,
            "leases": leases,
        });
        write_record_atomic(directory, &record)
    }

    fn write_record_atomic(directory: &File, value: &Value) -> Result<(), ArtifactError> {
        let bytes = serde_json::to_vec(value).map_err(|_| ArtifactError::io())?;
        if bytes.len() as u64 > MAX_RECORD_BYTES {
            return Err(ArtifactError::invalid(
                "Artifact journal exceeds the size limit.",
            ));
        }
        clear_private_temporary(directory, RECORD_TEMP, MAX_RECORD_BYTES)
            .map_err(|_| ArtifactError::io())?;
        let mut file = create_private_file(directory.as_raw_fd(), RECORD_TEMP)?;
        if file.write_all(&bytes).is_err() || file.sync_all().is_err() {
            let _ = safe_unlink(directory.as_raw_fd(), RECORD_TEMP);
            return Err(ArtifactError::io());
        }
        drop(file);
        if rename_at(
            directory.as_raw_fd(),
            RECORD_TEMP,
            directory.as_raw_fd(),
            RECORD_NAME,
        )
        .is_err()
        {
            let _ = safe_unlink(directory.as_raw_fd(), RECORD_TEMP);
            return Err(ArtifactError::io());
        }
        sync_directory(directory.as_raw_fd())?;
        Ok(())
    }

    fn hash_file(file: &File, length: u64) -> Result<String, ArtifactError> {
        let mut hasher = Sha256::new();
        let mut buffer = vec![0u8; 65_536];
        let mut offset = 0u64;
        while offset < length {
            let chunk = (length - offset).min(buffer.len() as u64) as usize;
            file.read_exact_at(&mut buffer[..chunk], offset)
                .map_err(|_| ArtifactError::io())?;
            hasher.update(&buffer[..chunk]);
            offset += chunk as u64;
        }
        Ok(format!("{:x}", hasher.finalize()))
    }

    fn valid_sha256(value: &str) -> bool {
        value.len() == 64
            && value
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    }

    fn read_staged(directory: &File) -> Result<Option<Value>, ArtifactError> {
        let Some((bytes, _stamp)) =
            read_regular_at(directory.as_raw_fd(), STAGED_NAME, MAX_RECORD_BYTES)?
        else {
            return Ok(None);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed staged artifact manifest."))?;
        if !value.is_object()
            || value.get("version").and_then(Value::as_u64) != Some(1)
            || value.get("state").and_then(Value::as_str) != Some("staging")
            || !valid_durability(&value)
        {
            return Err(ArtifactError::corrupt(
                "Malformed staged artifact manifest.",
            ));
        }
        Ok(Some(value))
    }

    fn valid_durability(value: &Value) -> bool {
        match value.get("durability") {
            None => true,
            Some(marker) => matches!(marker.as_str(), Some("atomic_unsynced" | "file_synced")),
        }
    }

    fn read_charge_manifest(directory: &File) -> Result<Option<Value>, ArtifactError> {
        if let Some(record) = read_record(directory)? {
            return Ok(Some(record));
        }
        if let Some(staged) = read_staged(directory)? {
            return Ok(Some(staged));
        }
        read_reservation(directory)
    }

    fn read_staging_manifest(directory: &File) -> Result<Option<Value>, ArtifactError> {
        if let Some(record) = read_record(directory)? {
            return Ok(
                (record.get("state").and_then(Value::as_str) == Some("staging")).then_some(record),
            );
        }
        if let Some(staged) = read_staged(directory)? {
            return Ok(Some(staged));
        }
        read_reservation(directory)
    }

    fn read_reservation(directory: &File) -> Result<Option<Value>, ArtifactError> {
        let Some((bytes, _stamp)) =
            read_regular_at(directory.as_raw_fd(), RESERVATION_NAME, MAX_RECORD_BYTES)?
        else {
            return Ok(None);
        };
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Malformed artifact reservation."))?;
        if !value.is_object()
            || value.get("version").and_then(Value::as_u64) != Some(1)
            || !matches!(
                value.get("state").and_then(Value::as_str),
                Some("reserving" | "reserved" | "staging")
            )
        {
            return Err(ArtifactError::corrupt("Malformed artifact reservation."));
        }
        Ok(Some(value))
    }

    fn record_owner(record: &Value) -> Option<Owner> {
        record.get("owner").and_then(Owner::from_value).or_else(|| {
            record
                .get("artifact")
                .and_then(|artifact| artifact.get("owner"))
                .and_then(Owner::from_value)
        })
    }

    fn artifact_created(artifact: &Value) -> Result<u64, ArtifactError> {
        artifact
            .get("created_unix_ms")
            .and_then(Value::as_u64)
            .filter(|value| *value <= MAX_SAFE_INTEGER)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact timestamp."))
    }

    fn leases_from_record(record: &Value) -> Result<Vec<Value>, ArtifactError> {
        let leases = record
            .get("leases")
            .and_then(Value::as_array)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease list."))?;
        if leases.len() > 32 {
            return Err(ArtifactError::corrupt("Too many artifact leases."));
        }
        for lease in leases {
            let Some(object) = lease.as_object() else {
                return Err(ArtifactError::corrupt("Malformed artifact lease."));
            };
            if object.len() != 3
                || !object.contains_key("lease_id")
                || !object.contains_key("expires_unix_ms")
                || !object.contains_key("released")
                || !lease
                    .get("lease_id")
                    .and_then(Value::as_str)
                    .is_some_and(valid_lease_id)
                || lease
                    .get("expires_unix_ms")
                    .and_then(Value::as_u64)
                    .is_none()
                || lease.get("released").and_then(Value::as_bool).is_none()
            {
                return Err(ArtifactError::corrupt("Malformed artifact lease."));
            }
        }
        Ok(leases.clone())
    }

    fn prune_released_leases(leases: &mut Vec<Value>, keep: usize) {
        let mut released: Vec<usize> = leases
            .iter()
            .enumerate()
            .filter(|(_, lease)| lease.get("released").and_then(Value::as_bool) == Some(true))
            .map(|(index, _)| index)
            .collect();
        while released.len() > keep {
            let index = released.remove(0);
            leases.remove(index);
            for remaining in &mut released {
                if *remaining > index {
                    *remaining -= 1;
                }
            }
        }
    }

    fn remove_artifact_directory(root: RawFd, artifact_id: &str) -> Result<bool, ArtifactError> {
        if !valid_artifact_id(artifact_id) {
            return Ok(false);
        }
        let directory = match open_at(
            root,
            artifact_id,
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0,
        ) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
            Err(_) => return Ok(false),
        };
        let Ok(inventory) = artifact_cleanup_inventory(root, artifact_id, directory) else {
            return Ok(false);
        };
        remove_artifact_inventory(&inventory)
    }

    fn artifact_cleanup_inventory(
        root: RawFd,
        artifact_id: &str,
        directory: File,
    ) -> Result<CleanupInventory, ArtifactError> {
        let inventory = CleanupInventory::capture(root, artifact_id, directory)?;
        for name in inventory.entries.keys() {
            if !is_known_artifact_file(name.as_bytes()) {
                return Err(ArtifactError::corrupt(
                    "Unknown artifact entry pins cleanup.",
                ));
            }
            inventory.require_regular(name, true)?;
        }
        Ok(inventory)
    }

    fn artifact_manifest_owner(record: &Value, artifact_id: &str) -> Option<Owner> {
        let manifest = match record["state"].as_str()? {
            "ready" => record
                .get("artifact")
                .filter(|value| artifact_schema().is_valid(value))?,
            "staging" | "reserving" | "reserved" | "retired" => record,
            _ => return None,
        };
        let owner = Owner::from_value(manifest.get("owner")?)?;
        (manifest["artifact_id"].as_str() == Some(artifact_id)
            && manifest
                .get("job_id")
                .is_none_or(|id| id.as_str() == Some(&owner.job_id)))
        .then_some(owner)
    }

    fn read_cleanup_owner(
        directory: &File,
        artifact_id: &str,
    ) -> Result<Option<Owner>, ArtifactError> {
        let mut result = None;
        for manifest in [
            read_record(directory)?,
            read_staged(directory)?,
            read_reservation(directory)?,
        ]
        .into_iter()
        .flatten()
        {
            let owner = artifact_manifest_owner(&manifest, artifact_id).ok_or_else(|| {
                ArtifactError::corrupt("Artifact cleanup manifest has invalid ownership.")
            })?;
            if result.as_ref().is_some_and(|expected| expected != &owner) {
                return Err(ArtifactError::corrupt(
                    "Artifact cleanup manifests disagree on ownership.",
                ));
            }
            result = Some(owner);
        }
        Ok(result)
    }

    fn remove_artifact_inventory(inventory: &CleanupInventory) -> Result<bool, ArtifactError> {
        inventory.check_complete()?;
        // Keep the owner manifest(s) until all payload and temporary entries
        // are gone so an interrupted unlink can be retried against the owner.
        for name in inventory.entries.keys() {
            if !matches!(name.as_str(), RESERVATION_NAME | STAGED_NAME | RECORD_NAME) {
                inventory.unlink(name)?;
            }
        }
        for name in [RESERVATION_NAME, STAGED_NAME, RECORD_NAME] {
            if inventory.entries.contains_key(name) {
                inventory.unlink(name)?;
            }
        }
        inventory.remove_directory()?;
        Ok(true)
    }

    fn is_known_artifact_file(name: &[u8]) -> bool {
        if matches!(
            name,
            b"record.json"
                | b"record.json.tmp"
                | b"staged.json"
                | b"reservation.json"
                | b"payload"
                | b"payload.part"
        ) {
            return true;
        }
        // Producer atomic writes use <known-name>.<32hex>.tmp.  Only the two
        // artifact control names are accepted here; arbitrary temp names pin.
        for base in [
            b"reservation.json".as_slice(),
            b"staged.json".as_slice(),
            b"record.json".as_slice(),
        ] {
            if let Some(rest) = name.strip_prefix(base) {
                if let Some(suffix) = rest.strip_prefix(b".") {
                    if let Some(session) = suffix.strip_suffix(b".tmp") {
                        return session.len() == 32
                            && session
                                .iter()
                                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(byte));
                    }
                }
            }
        }
        false
    }

    fn list_directory(directory: RawFd) -> Result<Vec<Vec<u8>>, ArtifactError> {
        // Open a fresh descriptor for "." so the stream has its own offset.
        // `dup` shares a directory offset with the held descriptor.
        let duplicate = unsafe {
            libc::openat(
                directory,
                c".".as_ptr(),
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
                0,
            )
        };
        if duplicate < 0 {
            return Err(map_io(io::Error::last_os_error()));
        }
        let stream = unsafe { libc::fdopendir(duplicate) };
        if stream.is_null() {
            unsafe {
                libc::close(duplicate);
            }
            return Err(map_io(io::Error::last_os_error()));
        }
        let mut names = Vec::new();
        loop {
            #[cfg(any(target_os = "linux", target_os = "macos"))]
            unsafe {
                *directory_errno() = 0;
            }
            let entry = unsafe { libc::readdir(stream) };
            if entry.is_null() {
                #[cfg(any(target_os = "linux", target_os = "macos"))]
                {
                    let code = unsafe { *directory_errno() };
                    if code != 0 {
                        unsafe { libc::closedir(stream) };
                        return Err(map_io(io::Error::from_raw_os_error(code)));
                    }
                }
                break;
            }
            let name = unsafe { std::ffi::CStr::from_ptr((*entry).d_name.as_ptr()) }
                .to_bytes()
                .to_vec();
            if name != b"." && name != b".." {
                names.push(name);
            }
        }
        unsafe {
            libc::closedir(stream);
        }
        names.sort();
        Ok(names)
    }

    #[cfg(target_os = "linux")]
    unsafe fn directory_errno() -> *mut libc::c_int {
        unsafe { libc::__errno_location() }
    }

    #[cfg(target_os = "macos")]
    unsafe fn directory_errno() -> *mut libc::c_int {
        unsafe { libc::__error() }
    }

    fn stat_at(directory: RawFd, name: &str) -> io::Result<libc::stat> {
        let name = c_string(name)?;
        let mut stat: libc::stat = unsafe { std::mem::zeroed() };
        let status = unsafe {
            libc::fstatat(
                directory,
                name.as_ptr(),
                &mut stat,
                libc::AT_SYMLINK_NOFOLLOW,
            )
        };
        if status != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(stat)
    }

    fn stat_at_optional(
        directory: RawFd,
        name: &[u8],
    ) -> Result<Option<libc::stat>, ArtifactError> {
        let name = CString::new(name).map_err(|_| ArtifactError::io())?;
        let mut stat: libc::stat = unsafe { std::mem::zeroed() };
        let status = unsafe {
            libc::fstatat(
                directory,
                name.as_ptr(),
                &mut stat,
                libc::AT_SYMLINK_NOFOLLOW,
            )
        };
        if status == 0 {
            return Ok(Some(stat));
        }
        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::NotFound {
            Ok(None)
        } else {
            Err(map_io(error))
        }
    }

    fn stat_file(file: &File) -> io::Result<libc::stat> {
        let mut stat: libc::stat = unsafe { std::mem::zeroed() };
        let status = unsafe { libc::fstat(file.as_raw_fd(), &mut stat) };
        if status != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(stat)
    }

    fn identity(stat: &libc::stat) -> (u64, u64) {
        (stat.st_dev as u64, stat.st_ino as u64)
    }

    fn is_directory(stat: &libc::stat) -> bool {
        stat.st_mode & libc::S_IFMT == libc::S_IFDIR
    }

    fn is_regular(stat: &libc::stat) -> bool {
        stat.st_mode & libc::S_IFMT == libc::S_IFREG
    }

    fn c_string(value: &str) -> io::Result<CString> {
        CString::new(value).map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "NUL in name"))
    }

    fn open_at(
        directory: RawFd,
        name: &str,
        flags: libc::c_int,
        mode: libc::mode_t,
    ) -> io::Result<File> {
        let name = c_string(name)?;
        loop {
            let fd = unsafe { libc::openat(directory, name.as_ptr(), flags, mode as libc::c_uint) };
            if fd >= 0 {
                return Ok(unsafe { File::from_raw_fd(fd) });
            }
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
    }

    fn mkdir_at(directory: RawFd, name: &str) -> io::Result<()> {
        let name = c_string(name)?;
        loop {
            let status = unsafe { libc::mkdirat(directory, name.as_ptr(), DIR_MODE) };
            if status == 0 {
                return Ok(());
            }
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
    }

    fn rename_at(
        old_directory: RawFd,
        old_name: &str,
        new_directory: RawFd,
        new_name: &str,
    ) -> io::Result<()> {
        let old_name = c_string(old_name)?;
        let new_name = c_string(new_name)?;
        let status = unsafe {
            libc::renameat(
                old_directory,
                old_name.as_ptr(),
                new_directory,
                new_name.as_ptr(),
            )
        };
        if status == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }

    /// Atomically publish to an unoccupied private name; a conflicting entry
    /// is never replaced by a cleanup operation.
    fn rename_new_at(directory: RawFd, from: &str, to: &str) -> io::Result<()> {
        let from = c_string(from)?;
        let to = c_string(to)?;
        #[cfg(target_os = "linux")]
        let status = unsafe {
            libc::renameat2(
                directory,
                from.as_ptr(),
                directory,
                to.as_ptr(),
                libc::RENAME_NOREPLACE,
            )
        };
        #[cfg(target_os = "macos")]
        let status = unsafe {
            libc::renameatx_np(
                directory,
                from.as_ptr(),
                directory,
                to.as_ptr(),
                libc::RENAME_EXCL,
            )
        };
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        let status = unsafe {
            let linked = libc::linkat(directory, from.as_ptr(), directory, to.as_ptr(), 0);
            if linked == 0 {
                libc::unlinkat(directory, from.as_ptr(), 0)
            } else {
                linked
            }
        };
        if status != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn safe_unlink(directory: RawFd, name: &str) -> io::Result<()> {
        let name = c_string(name)?;
        let status = unsafe { libc::unlinkat(directory, name.as_ptr(), 0) };
        if status == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }

    fn sync_directory(directory: RawFd) -> Result<(), ArtifactError> {
        let status = unsafe { libc::fsync(directory) };
        if status == 0 {
            return Ok(());
        }
        let error = io::Error::last_os_error();
        // Some filesystems reject fsync on directories.  The rename is still
        // ordered by the filesystem; treat this as best-effort metadata flush.
        if error.raw_os_error() == Some(libc::EINVAL) || error.raw_os_error() == Some(libc::ENOTSUP)
        {
            return Ok(());
        }
        Err(map_io(error))
    }

    fn map_io(error: io::Error) -> ArtifactError {
        match error.kind() {
            io::ErrorKind::PermissionDenied => ArtifactError::denied(),
            _ => ArtifactError::io(),
        }
    }
}

/// Windows implements the same internal contract as the POSIX module.  It is
/// deliberately named `unix` inside this file so the platform-neutral store
/// logic above has one internal interface on both families.
#[cfg(windows)]
#[path = "artifacts_windows.rs"]
mod unix;

#[cfg(windows)]
#[allow(unused_imports)] // Only the bridge-fs CLI and its tests consume this export.
pub use unix::bridge_fs as windows_bridge_fs;

#[cfg(windows)]
pub mod windows_metadata {
    #[allow(unused_imports)] // Standalone artifact-store tests also include this module.
    pub use super::unix::{
        list_metadata_directory, list_optional_metadata_directory, prepare_bridge_directory,
        publish_metadata_file, read_metadata_file, sync_metadata_directory, sync_metadata_json,
        trusted_metadata_directory,
    };
}

#[cfg(any(unix, windows))]
pub use unix::{verification_hash_count_for_tests, verification_hash_total_for_tests};

#[cfg(not(any(unix, windows)))]
mod unix {
    use super::*;

    pub(super) struct StoreInner;
    pub(super) struct StagingInner<'a> {
        pub(super) artifact_id: String,
        pub(super) owner: Owner,
        pub(super) _marker: std::marker::PhantomData<&'a ArtifactStore>,
    }

    impl StoreInner {
        pub(super) fn open(
            _bridge_directory: &Path,
            _scope: &VerifiedScope,
            _config: &StoreConfig,
            _clock: Arc<dyn Clock>,
        ) -> Result<Self, ArtifactError> {
            Err(ArtifactError::unsupported())
        }
    }
}
