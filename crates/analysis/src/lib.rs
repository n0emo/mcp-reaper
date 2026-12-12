//! Private desktop analysis worker for the ART-03 waveform protocol.
//!
//! The installed server invokes this module as
//! `mcp-reaper artifact-worker --bridge-dir ABS --job-id ID`.  The worker
//! only ever resolves one validated private job directory below
//! `<bridge>/instances/<instance>/artifact-workers-v1/<job-id>`, consumes the
//! bounded PCM blocks written by the Lua capture producer, and performs
//! all DSP and hashing in Rust.  It never receives a REAPER accessor, project
//! pointer, arbitrary executable, script or destination path.
//!
//! Protocol files (all owner-tagged messages are protocol v1):
//!
//! * `request.json` -- written once by the bridge before spawning the worker.
//! * `ready.json` -- worker acknowledgement, written after staging is ready.
//! * `block-<n>.part` -> `block-<n>.pcm` -- bridge capture blocks.  The worker
//!   appends each contiguous block to `input.part` and removes it as the
//!   acknowledgement. On supervised POSIX runs the worker exclusively creates
//!   up to two empty private slots before ready and replaces each consumed
//!   slot with the next planned sequence before acknowledging it.
//!   A paired Linux supervisor uses one authenticated, fixed-size ring
//!   (memfd or private disk) selected before readiness instead.
//! * `sealed.json` -- bridge capture completion with exact frame/byte counts.
//! * `progress.json` -- live heartbeat sequence, never a recovery record.
//! * `cancel.json` -- bridge cancellation request.
//! * `waveform.part` -- immutable little-endian f32 channel-major min/max
//!   pairs.
//! * `finished.json` or `error.json` -- terminal worker result.
//!
//! All control files are limited to 16 KiB and every replacement is atomic
//! inside the private job directory.  An exclusive per-job OS lock prevents
//! two helpers from publishing for the same job.  Unix uses `flock`; Windows
//! uses a no-sharing handle plus an exclusive `LockFileEx` byte-range lock,
//! both released by the kernel on process death.
//!
//! Windows opens the volume root and every component down to the job
//! directory relative to the previous handle with reparse-point access
//! disabled and without delete sharing.  Each directory must be owned by the
//! current user with a private DACL; each file must also have a single hard
//! link and no alternate data streams. New objects grant access to the
//! current user and SYSTEM only; existing legacy worker ACLs are accepted.
//! A broader ACL, junction, symbolic link, rename or substituted file is
//! rejected with `path_denied`; the worker never follows it.
//!
//! This module implements native Windows worker mechanics.  It does not claim
//! REAPER host qualification, and it does not by itself enable the Windows
//! bridge producer: the bridge must still be updated and qualified separately.

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::ffi::OsString;
use std::fmt;
#[cfg(unix)]
use std::fs::OpenOptions;
use std::fs::{self, File};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[cfg(windows)]
#[path = "analysis_worker_win.rs"]
mod windows;

#[cfg(target_os = "linux")]
mod pcm;

#[cfg(all(windows, any(test, feature = "test-support")))]
pub mod windows_test_support {
    use std::cell::RefCell;
    use std::io;
    use std::path::{Path, PathBuf};

    /// Restrict a test fixture directory to the current user and SYSTEM with
    /// a protected DACL. Test-only.
    pub fn secure_directory(path: &Path) -> io::Result<()> {
        super::windows::secure_test_directory(path)
    }

    pub fn add_callback_read_ace(path: &Path, current_user: bool) -> io::Result<()> {
        super::windows::add_test_callback_read_ace(path, current_user)
    }

    /// Test-only job handles that permit the owning test to rename the job
    /// directory after the handles are opened.  Production handles deny delete
    /// sharing from every ancestor.
    pub struct TestJob {
        inner: super::windows::JobHandles,
        lock: RefCell<Option<super::windows::JobLock>>,
    }

    impl TestJob {
        pub fn open_allow_delete(
            bridge_dir: &Path,
            instance_id: &str,
            job_id: &str,
        ) -> Result<Self, String> {
            super::windows::JobHandles::open_allow_delete_for_tests(bridge_dir, instance_id, job_id)
                .map(|inner| Self {
                    inner,
                    lock: RefCell::new(None),
                })
                .map_err(|error| error.to_string())
        }

        pub fn atomic_write(&self, name: &str, bytes: &[u8]) -> Result<(), String> {
            self.atomic_write_before_commit(name, bytes, || {})
        }

        pub fn atomic_write_before_commit(
            &self,
            name: &str,
            bytes: &[u8],
            before_commit: impl FnOnce(),
        ) -> Result<(), String> {
            let mut lock = self.lock.borrow_mut();
            if lock.is_none() {
                *lock = Some(
                    self.inner
                        .acquire_lock(None)
                        .map_err(|error| error.to_string())?,
                );
            }
            self.inner
                .atomic_write_before_commit(lock.as_ref().unwrap(), name, bytes, before_commit)
                .map_err(|error| error.to_string())
        }

        pub fn read_job(&self, name: &str, limit: u64) -> Result<Option<Vec<u8>>, String> {
            self.inner
                .read_job(name, limit)
                .map_err(|error| error.to_string())
        }

        pub fn current_job_dir(&self) -> Result<PathBuf, String> {
            self.inner
                .current_job_dir()
                .map_err(|error| error.to_string())
        }
    }
}

pub const PROTOCOL: u64 = 1;
pub const SUBCOMMAND: &str = "artifact-worker";
pub const ARTIFACT_DEADLINE: Duration = Duration::from_secs(600);
pub const LEGACY_INLINE_DEADLINE: Duration = Duration::from_secs(3600);
/// Compatibility alias for the artifact/default production hard bound.
pub const DEFAULT_DEADLINE: Duration = ARTIFACT_DEADLINE;
pub const CONTROL_LIMIT: u64 = 16 * 1024;

const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(1);
pub const MAINTENANCE_INTERVAL: Duration = Duration::from_secs(60);
const POLL_INTERVAL: Duration = Duration::from_millis(100);
const SESSION_HEARTBEAT_TIMEOUT_MS: u64 = 10_000;
const MAX_FRAMES: u64 = 33_554_432;
const MAX_ARTIFACT_BYTES: u64 = 268_435_456;
const MAX_LEGACY_SCALARS: u64 = 8_000_000;
const MAX_ARTIFACT_BINS: u64 = 65_536;
const MAX_LEGACY_BINS: u64 = 256;
const MAX_ARTIFACT_FRAMES_PER_BLOCK: u64 = 1_024;
const MAX_ARTIFACT_SCALARS_PER_BLOCK: u64 = 4_096;
const MAX_LEGACY_SCALARS_PER_BLOCK: u64 = 8_192;
const ANALYSIS_BYTES: usize = 256 * 1024;

const REQUEST: &str = "request.json";
const READY: &str = "ready.json";
const SEALED: &str = "sealed.json";
const PROGRESS: &str = "progress.json";
const CANCEL: &str = "cancel.json";
const FINISHED: &str = "finished.json";
const ERROR: &str = "error.json";
const INPUT: &str = "input.part";
const WAVEFORM: &str = "waveform.part";
const LOCK: &str = ".worker.lock";

/// A protocol error with one of the public analysis-worker error codes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkerError {
    pub code: &'static str,
    pub message: String,
}

impl WorkerError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        let mut message = message.into();
        if message.is_empty() {
            message = code.to_owned();
        }
        if message.chars().count() > 512 {
            message = message.chars().take(512).collect();
        }
        Self { code, message }
    }

    pub fn code(&self) -> &'static str {
        self.code
    }
}

impl fmt::Display for WorkerError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for WorkerError {}

pub type WorkerResult<T> = Result<T, WorkerError>;

/// Fixed owner identity carried by every protocol-v1 message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Owner {
    pub instance_id: String,
    pub session_id: String,
    pub project_id: String,
    pub job_id: String,
}

impl Owner {
    fn from_value(value: &Value, what: &str) -> WorkerResult<Self> {
        let object = expect_object(value, what)?;
        check_keys(
            object,
            &["instance_id", "session_id", "project_id", "job_id"],
            &["instance_id", "session_id", "project_id", "job_id"],
            what,
        )?;
        let instance_id = expect_id(object, "instance_id", what)?;
        let session_id = expect_id(object, "session_id", what)?;
        let project_id = expect_id(object, "project_id", what)?;
        let job_id = expect_string(object, "job_id", what)?;
        validate_job_id(&job_id)?;
        Ok(Self {
            instance_id,
            session_id,
            project_id,
            job_id,
        })
    }

    fn to_value(&self) -> Value {
        json!({
            "instance_id": self.instance_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
        })
    }
}

/// Capture mode selected by the bridge.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Artifact,
    LegacyInline,
}

impl Mode {
    fn parse(value: &str) -> WorkerResult<Self> {
        match value {
            "artifact" => Ok(Self::Artifact),
            "legacy_inline" => Ok(Self::LegacyInline),
            _ => Err(WorkerError::new(
                "invalid_request",
                "mode must be 'artifact' or 'legacy_inline'.",
            )),
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Artifact => "artifact",
            Self::LegacyInline => "legacy_inline",
        }
    }
}

/// A validated `capture` request message.
#[derive(Debug, Clone)]
pub struct Capture {
    pub owner: Owner,
    pub mode: Mode,
    pub frames: u64,
    pub sample_rate_hz: u32,
    pub channels: usize,
    pub bins: usize,
    /// Bins after the legacy clamp to the capture frame count.
    pub effective_bins: usize,
    pub source: Value,
    pub start_seconds: f64,
    pub revision: String,
}

impl Capture {
    fn from_value(value: &Value) -> WorkerResult<Self> {
        let object = expect_object(value, "capture request")?;
        check_keys(
            object,
            &[
                "protocol",
                "event",
                "owner",
                "mode",
                "encoding",
                "frames",
                "sample_rate_hz",
                "channels",
                "bins",
                "source",
                "start_seconds",
                "revision",
            ],
            &[
                "protocol",
                "event",
                "owner",
                "mode",
                "encoding",
                "frames",
                "sample_rate_hz",
                "channels",
                "bins",
                "source",
                "start_seconds",
                "revision",
            ],
            "capture request",
        )?;
        expect_protocol(object)?;
        if expect_string(object, "event", "capture request")? != "capture" {
            return Err(WorkerError::new(
                "invalid_request",
                "request.json must contain a capture event.",
            ));
        }
        let owner = Owner::from_value(
            object.get("owner").ok_or_else(|| {
                WorkerError::new("invalid_request", "capture request is missing owner.")
            })?,
            "capture owner",
        )?;
        let mode = Mode::parse(&expect_string(object, "mode", "capture request")?)?;
        if expect_string(object, "encoding", "capture request")? != "interleaved_f64le" {
            return Err(WorkerError::new(
                "invalid_request",
                "encoding must be 'interleaved_f64le'.",
            ));
        }
        let frames = expect_integer(object, "frames", "capture request")?;
        let sample_rate_hz = expect_integer(object, "sample_rate_hz", "capture request")?;
        let channels = expect_integer(object, "channels", "capture request")?;
        let bins = expect_integer(object, "bins", "capture request")?;
        let source = object
            .get("source")
            .ok_or_else(|| {
                WorkerError::new("invalid_request", "capture request is missing source.")
            })?
            .clone();
        validate_source(&source)?;
        let start_seconds = object
            .get("start_seconds")
            .and_then(Value::as_f64)
            .filter(|value| value.is_finite())
            .ok_or_else(|| {
                WorkerError::new("invalid_request", "start_seconds must be a finite number.")
            })?;
        if !(-1_000_000_000.0..=1_000_000_000.0).contains(&start_seconds) {
            return Err(WorkerError::new(
                "invalid_request",
                "start_seconds is outside the accessor clock range.",
            ));
        }
        let revision = expect_string(object, "revision", "capture request")?;
        let revision_length = revision.chars().count();
        if !(1..=512).contains(&revision_length) {
            return Err(WorkerError::new(
                "invalid_request",
                "revision must contain 1 to 512 characters.",
            ));
        }

        if frames == 0 || frames > MAX_FRAMES {
            return Err(WorkerError::new(
                "invalid_request",
                "frames must be an integer from 1 to 33554432.",
            ));
        }
        if !(8_000..=192_000).contains(&sample_rate_hz) {
            return Err(WorkerError::new(
                "invalid_request",
                "sample_rate_hz must be an integer from 8000 to 192000.",
            ));
        }
        if !(1..=8).contains(&channels) {
            return Err(WorkerError::new(
                "invalid_request",
                "channels must be an integer from 1 to 8.",
            ));
        }
        if bins == 0 {
            return Err(WorkerError::new(
                "invalid_request",
                "bins must be at least 1.",
            ));
        }
        match mode {
            Mode::Artifact => {
                if bins > MAX_ARTIFACT_BINS || bins > frames {
                    return Err(WorkerError::new(
                        "invalid_request",
                        "artifact bins must be from 1 to 65536 and no greater than frames.",
                    ));
                }
                let scalar_samples = frames.checked_mul(channels).ok_or_else(|| {
                    WorkerError::new("invalid_request", "Capture size overflowed.")
                })?;
                let bytes = scalar_samples.checked_mul(8).ok_or_else(|| {
                    WorkerError::new("invalid_request", "Capture size overflowed.")
                })?;
                if bytes > MAX_ARTIFACT_BYTES {
                    return Err(WorkerError::new(
                        "limit",
                        "Capture exceeds the 268435456-byte artifact limit.",
                    ));
                }
            }
            Mode::LegacyInline => {
                if bins > MAX_LEGACY_BINS {
                    return Err(WorkerError::new(
                        "invalid_request",
                        "legacy bins must be an integer from 1 to 256.",
                    ));
                }
                let scalar_samples = frames.checked_mul(channels).ok_or_else(|| {
                    WorkerError::new("invalid_request", "Capture size overflowed.")
                })?;
                if scalar_samples > MAX_LEGACY_SCALARS {
                    return Err(WorkerError::new(
                        "limit",
                        "Legacy analysis requires at most 8000000 interleaved samples.",
                    ));
                }
            }
        }
        let effective_bins = match mode {
            Mode::Artifact => bins as usize,
            Mode::LegacyInline => bins.min(frames) as usize,
        };

        Ok(Self {
            owner,
            mode,
            frames,
            sample_rate_hz: sample_rate_hz as u32,
            channels: channels as usize,
            bins: bins as usize,
            effective_bins,
            source,
            start_seconds,
            revision,
        })
    }

    pub fn total_input_bytes(&self) -> u64 {
        // All validation above keeps this in a u64 for the accepted limits.
        self.frames
            .saturating_mul(self.channels as u64)
            .saturating_mul(8)
    }

    pub fn frame_bytes(&self) -> u64 {
        self.channels as u64 * 8
    }

    pub fn max_block_frames(&self) -> u64 {
        match self.mode {
            Mode::Artifact => MAX_ARTIFACT_FRAMES_PER_BLOCK
                .min(MAX_ARTIFACT_SCALARS_PER_BLOCK / self.channels as u64),
            // This is the exact legacy block size: min(4096, floor(8192/channels)).
            Mode::LegacyInline => (MAX_LEGACY_SCALARS_PER_BLOCK / self.channels as u64).min(4_096),
        }
    }

    pub fn waveform_bytes(&self) -> u64 {
        (self.effective_bins as u64)
            .saturating_mul(self.channels as u64)
            .saturating_mul(8)
    }
}

/// Per-channel statistics in channel order.
#[derive(Debug, Clone, PartialEq)]
pub struct Metric {
    pub peak: f64,
    pub rms: f64,
    pub dc_offset: f64,
    pub clipped_samples: u64,
}

impl Metric {
    fn to_value(&self) -> Value {
        json!({
            "peak": self.peak,
            "rms": self.rms,
            "dc_offset": self.dc_offset,
            "clipped_samples": self.clipped_samples,
        })
    }
}

/// Result of the pure DSP stage.
#[derive(Debug, Clone)]
pub struct Analysis {
    pub metrics: Vec<Metric>,
    pub waveform: Vec<u8>,
}

/// Validate one decoded `capture` message.  Exposed for contract tests and for
/// a future store-side preflight; the worker itself always revalidates.
pub fn validate_capture(value: &Value) -> WorkerResult<Capture> {
    Capture::from_value(value)
}

/// Successful terminal worker result.
#[derive(Debug, Clone)]
pub struct WorkerOutcome {
    pub frames: u64,
    pub channels: usize,
    pub bins: usize,
    pub waveform_bytes: u64,
    pub sha256: String,
    pub metrics: Vec<Metric>,
}

/// Internal tunables.  Production uses `WorkerConfig::default()`.
///
/// A zero `deadline` means "use the mode hard bound": 600 seconds for
/// `artifact` and 3600 seconds for `legacy_inline`.  A non-zero value is an
/// explicit test/caller override and is honored for both modes.
#[derive(Debug, Clone)]
pub struct WorkerConfig {
    pub deadline: Duration,
    pub heartbeat_interval: Duration,
    pub poll_interval: Duration,
    pub analysis_bytes: usize,
    pub session_heartbeat_timeout: Duration,
    /// Metadata-only artifact maintenance cadence while this helper is alive.
    /// Zero disables the background maintenance tick for focused tests.
    pub maintenance_interval: Duration,
}

impl WorkerConfig {
    pub fn effective_deadline(&self, mode: Mode) -> Duration {
        if !self.deadline.is_zero() {
            return self.deadline;
        }
        match mode {
            Mode::Artifact => ARTIFACT_DEADLINE,
            Mode::LegacyInline => LEGACY_INLINE_DEADLINE,
        }
    }
}

impl Default for WorkerConfig {
    fn default() -> Self {
        Self {
            deadline: Duration::ZERO,
            heartbeat_interval: HEARTBEAT_INTERVAL,
            poll_interval: POLL_INTERVAL,
            analysis_bytes: ANALYSIS_BYTES,
            session_heartbeat_timeout: Duration::from_millis(SESSION_HEARTBEAT_TIMEOUT_MS),
            maintenance_interval: MAINTENANCE_INTERVAL,
        }
    }
}

/// Run one artifact worker for `job_id` below `bridge_dir`.
///
/// This is the entry point wired by `src/main.rs` and is also usable directly
/// from tests.  It writes a terminal `finished.json` or `error.json` before
/// returning a failure.
pub fn run(bridge_dir: &Path, job_id: &str) -> WorkerResult<WorkerOutcome> {
    run_with_config(bridge_dir, job_id, &WorkerConfig::default())
}

/// Run with explicit timing/size tunables.  Kept public so integration tests
/// can exercise deadline and heartbeat behaviour without waiting ten minutes.
pub fn run_with_config(
    bridge_dir: &Path,
    job_id: &str,
    config: &WorkerConfig,
) -> WorkerResult<WorkerOutcome> {
    run_job(bridge_dir, job_id, config, false, None)
}

fn run_job(
    bridge_dir: &Path,
    job_id: &str,
    config: &WorkerConfig,
    supervised: bool,
    inherited_lock: Option<i32>,
) -> WorkerResult<WorkerOutcome> {
    let started = Instant::now();
    let paths = resolve_paths(bridge_dir, job_id, supervised, inherited_lock)?;
    let _maintenance = MaintenanceGuard::start(bridge_dir, config.maintenance_interval);

    // The request is the sole source of the immutable owner and all analysis
    // parameters.  It is read exactly once as bytes so a later replacement can
    // be detected before publication.
    let request_bytes = match job_read(&paths, REQUEST, CONTROL_LIMIT) {
        Ok(Some(bytes)) => bytes,
        Ok(None) => {
            return Err(WorkerError::new(
                "unavailable",
                "The managed job request is not available.",
            ));
        }
        Err(error) => return Err(error),
    };
    let request_value = match parse_json(&request_bytes, REQUEST) {
        Ok(value) => value,
        Err(error) => return Err(error),
    };
    let capture = match Capture::from_value(&request_value) {
        Ok(capture) => capture,
        Err(error) => {
            if let Some(owner) = owner_from_partial_request(&request_value) {
                write_terminal_error(&paths, &owner, &error);
            }
            return Err(error);
        }
    };
    let instance = parse_job_id(job_id)?;
    if capture.owner.instance_id != instance || capture.owner.job_id != job_id {
        let error = WorkerError::new(
            "invalid_request",
            "The capture owner does not match the worker job ID.",
        );
        write_terminal_error(&paths, &capture.owner, &error);
        return Err(error);
    }

    // A retry must distinguish a rejected result from one we couldn't inspect.
    // In particular, a sharing violation can prevent reading either file.
    match read_finished(&paths, &capture) {
        Ok(Some(outcome)) => return Ok(outcome),
        Ok(None) => {}
        Err(error) => {
            if !supervised && matches!(error.code, "corrupt" | "invalid_request" | "limit") {
                job_remove(&paths, FINISHED)?;
                return Err(fail_and_cleanup(&paths, &capture, &error));
            }
            return Err(error);
        }
    }

    let mut effective = config.clone();
    effective.deadline = config.effective_deadline(capture.mode);
    match run_locked(
        &paths,
        &capture,
        &request_bytes,
        started,
        &effective,
        supervised,
    ) {
        Ok(outcome) => Ok(outcome),
        Err(error) if supervised => {
            // The live owner reclaims the entire directory after verified
            // exit and full inventory preflight. Keep its evidence intact.
            if !job_exists(&paths, FINISHED).unwrap_or(true) {
                write_terminal_error(&paths, &capture.owner, &error);
            }
            Err(error)
        }
        Err(error) => Err(fail_and_cleanup(&paths, &capture, &error)),
    }
}

fn run_locked(
    paths: &JobPaths,
    capture: &Capture,
    request_bytes: &[u8],
    started: Instant,
    config: &WorkerConfig,
    supervised: bool,
) -> WorkerResult<WorkerOutcome> {
    let mut session = SessionWatch::new(capture.owner.clone());
    session.check(paths, config)?;

    // Reject a stale ready record from another owner before replacing our own
    // worker-owned control files.
    if let Some(bytes) = job_read(paths, READY, CONTROL_LIMIT)? {
        let value = parse_json(&bytes, READY)?;
        let owner = previous_ready_owner(&value)?;
        if owner != capture.owner {
            return Err(WorkerError::new(
                "invalid_request",
                "Existing ready.json belongs to a different owner.",
            ));
        }
    }

    if !supervised {
        reset_staging(paths)?;
    }
    let mut input = job_open_input(paths)?;
    let mut capture_hash = Sha256::new();
    let queue = BlockQueue::new(paths, capture, supervised)?;
    let ready = queue.ready(&capture.owner);
    // Re-check the live owner immediately before publishing readiness.
    session.check_now(paths, config)?;
    let ready_bytes = json_bytes(&ready)?;
    job_atomic_write(paths, READY, &ready_bytes)?;
    write_progress(paths, &capture.owner, 1, 0)?;
    let mut progress = ProgressWriter::new(config.heartbeat_interval);
    let mut next_sequence = 2_u64;

    // `ready.json` is published after the lock and private input staging exist.
    // Cancellation may already have arrived.
    check_controls(paths, capture, &mut session, started, config)?;

    let mut sequence = 0_u64;
    let mut captured_frames = 0_u64;
    let mut block_frames = None;
    let sealed_bytes = loop {
        check_controls(paths, capture, &mut session, started, config)?;

        if let Some(bytes) = queue.read(sequence)? {
            if sequence == 0 {
                queue.check_transport(&ready_bytes)?;
            }
            let frames = validate_block(capture, &bytes, captured_frames, block_frames, sequence)?;
            input
                .write_all(&bytes)
                .map_err(|error| io_error("Could not append a capture block", error))?;
            capture_hash.update(&bytes);
            queue.acknowledge(sequence)?;
            captured_frames += frames;
            if block_frames.is_none() {
                block_frames = Some(frames);
            }
            sequence += 1;
            // While capture is still running, completed analysis frames stay
            // at zero.  The heartbeat sequence still advances once per second.
            progress.tick(paths, capture, 0, &mut next_sequence)?;
            continue;
        }

        if let Some(bytes) = job_read(paths, SEALED, CONTROL_LIMIT)? {
            queue.check_transport(&ready_bytes)?;
            queue.check_seal(sequence)?;
            if captured_frames != capture.frames {
                return Err(WorkerError::new(
                    "corrupt",
                    "Sealed capture does not contain the expected number of frames.",
                ));
            }
            let value = parse_json(&bytes, SEALED)?;
            validate_sealed(&value, capture, &bytes)?;
            break bytes;
        }

        progress.tick(paths, capture, 0, &mut next_sequence)?;
        std::thread::sleep(config.poll_interval);
    };

    #[cfg(target_os = "linux")]
    drop(queue);
    input
        .sync_all()
        .map_err(|error| io_error("Could not flush captured samples", error))?;
    let input_meta = input
        .metadata()
        .map_err(|error| io_error("Could not inspect captured samples", error))?;
    if !input_meta.is_file() || input_meta.len() != capture.total_input_bytes() {
        return Err(WorkerError::new(
            "corrupt",
            "Captured sample bytes do not match the sealed lengths.",
        ));
    }
    let current_request = job_read(paths, REQUEST, CONTROL_LIMIT)?
        .ok_or_else(|| WorkerError::new("invalid_request", "The capture request disappeared."))?;
    if current_request != request_bytes {
        return Err(WorkerError::new(
            "invalid_request",
            "The capture request changed during analysis.",
        ));
    }

    let (analysis, analyzed_hash) = analyze_file(
        paths,
        &mut input,
        capture,
        &mut session,
        started,
        config,
        &mut progress,
        &mut next_sequence,
    )?;
    // The Windows handle excludes other writers. Unix opens and renames do
    // not honor a mandatory share mode, so verify the bytes actually fed to
    // DSP against the accepted blocks before publishing any result.
    if analyzed_hash != <[u8; 32]>::from(capture_hash.finalize()) {
        return Err(WorkerError::new(
            "corrupt",
            "Captured samples changed before or during analysis.",
        ));
    }
    progress.force(paths, capture, capture.frames, &mut next_sequence)?;

    let sealed_now = job_read(paths, SEALED, CONTROL_LIMIT)?
        .ok_or_else(|| WorkerError::new("corrupt", "The sealed capture record disappeared."))?;
    if sealed_now != sealed_bytes {
        return Err(WorkerError::new(
            "corrupt",
            "The sealed capture record changed during analysis.",
        ));
    }
    check_controls(paths, capture, &mut session, started, config)?;

    if analysis.waveform.len() as u64 != capture.waveform_bytes() {
        return Err(WorkerError::new(
            "corrupt",
            "Waveform staged bytes do not match the expected bin layout.",
        ));
    }
    let digest = sha256_hex(&analysis.waveform);
    job_atomic_write(paths, WAVEFORM, &analysis.waveform)?;
    let waveform_meta = job_metadata(paths, WAVEFORM)?;
    if !waveform_meta.is_file() || waveform_meta.len() != capture.waveform_bytes() {
        return Err(WorkerError::new(
            "corrupt",
            "Waveform staging does not contain the expected byte count.",
        ));
    }
    check_controls(paths, capture, &mut session, started, config)?;
    // The final publication gate is strict, not throttled: the originating
    // owner must still be alive and identical.
    session.check_now(paths, config)?;

    let finished = json!({
        "protocol": PROTOCOL,
        "event": "finished",
        "owner": capture.owner.to_value(),
        "byte_count": analysis.waveform.len() as u64,
        "sha256": digest,
        "metrics": analysis.metrics.iter().map(Metric::to_value).collect::<Vec<_>>(),
    });
    job_atomic_write(paths, FINISHED, &json_bytes(&finished)?)?;

    Ok(WorkerOutcome {
        frames: capture.frames,
        channels: capture.channels,
        bins: capture.effective_bins,
        waveform_bytes: analysis.waveform.len() as u64,
        sha256: digest,
        metrics: analysis.metrics,
    })
}

/// Parse `artifact-worker --bridge-dir ABS --job-id ID [--supervised] [--lock-fd FD]`.
///
/// Only the fixed internal invocation is accepted.  Flag values may contain
/// spaces and Unicode; unrepresentable non-UTF-8 flag names and job IDs are
/// rejected.
pub fn parse_argv<I>(args: I) -> Result<WorkerCommand, String>
where
    I: IntoIterator<Item = OsString>,
{
    let mut args = args.into_iter();
    let command = args
        .next()
        .ok_or_else(|| "expected the internal artifact-worker subcommand".to_owned())?;
    if command.to_str() != Some(SUBCOMMAND) {
        return Err(format!(
            "expected the internal '{SUBCOMMAND}' subcommand; see --help"
        ));
    }
    let mut bridge_dir = None;
    let mut job_id = None;
    let mut supervised = false;
    let mut inherited_lock = None;
    while let Some(argument) = args.next() {
        let flag = argument
            .to_str()
            .ok_or_else(|| "unrepresentable worker argument".to_owned())?;
        match flag {
            "--bridge-dir" => {
                if bridge_dir.is_some() {
                    return Err("--bridge-dir may only be supplied once".to_owned());
                }
                let value = args
                    .next()
                    .filter(|value| !value.is_empty())
                    .ok_or_else(|| "--bridge-dir requires a path".to_owned())?;
                bridge_dir = Some(PathBuf::from(value));
            }
            "--job-id" => {
                if job_id.is_some() {
                    return Err("--job-id may only be supplied once".to_owned());
                }
                let value = args
                    .next()
                    .and_then(|value| value.into_string().ok())
                    .ok_or_else(|| "--job-id requires a UTF-8 job ID".to_owned())?;
                validate_job_id(&value).map_err(|error| error.to_string())?;
                job_id = Some(value);
            }
            "--lock-fd" => {
                if inherited_lock.is_some() {
                    return Err("--lock-fd may only be supplied once".to_owned());
                }
                let descriptor = args
                    .next()
                    .and_then(|value| value.to_str()?.parse::<i32>().ok())
                    .filter(|descriptor| *descriptor >= 3)
                    .ok_or("--lock-fd requires an inherited descriptor of at least 3")?;
                inherited_lock = Some(descriptor);
            }
            "--supervised" => {
                if supervised {
                    return Err("--supervised may only be supplied once".to_owned());
                }
                supervised = true;
            }
            _ => {
                return Err(format!(
                    "unknown artifact-worker argument {flag:?}; see --help"
                ));
            }
        }
    }
    let bridge_dir = bridge_dir.ok_or_else(|| "--bridge-dir is required".to_owned())?;
    if !bridge_dir.is_absolute() {
        return Err("--bridge-dir must be an absolute path".to_owned());
    }
    let job_id = job_id.ok_or_else(|| "--job-id is required".to_owned())?;
    Ok(WorkerCommand {
        bridge_dir,
        job_id,
        supervised: supervised || inherited_lock.is_some(),
        inherited_lock,
    })
}

/// Wire-ready helper for `src/main.rs`.
pub fn run_from_args<I>(args: I) -> Result<(), String>
where
    I: IntoIterator<Item = OsString>,
{
    let command = parse_argv(args)?;
    run_job(
        &command.bridge_dir,
        &command.job_id,
        &WorkerConfig::default(),
        command.supervised,
        command.inherited_lock,
    )
    .map(|_| ())
    .map_err(|error| error.to_string())
}

/// Build the fixed argv used by the bridge when launching the helper.
pub fn fixed_argv(bridge_dir: &Path, job_id: &str) -> Vec<OsString> {
    vec![
        OsString::from(SUBCOMMAND),
        OsString::from("--bridge-dir"),
        bridge_dir.as_os_str().to_owned(),
        OsString::from("--job-id"),
        OsString::from(job_id),
    ]
}

/// Parsed internal invocation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkerCommand {
    pub bridge_dir: PathBuf,
    pub job_id: String,
    pub supervised: bool,
    pub inherited_lock: Option<i32>,
}

/// Compute interleaved f64 metrics and channel-major f32 min/max pairs.
///
/// `samples` is interleaved in frame order.  The waveform layout is exactly
/// little-endian `min, max` f32 pairs at byte offset
/// `8 * (channel * bins + bin)`.
pub fn analyze_interleaved(
    samples: &[f64],
    frames: usize,
    channels: usize,
    bins: usize,
) -> WorkerResult<Analysis> {
    if frames == 0 || frames > MAX_FRAMES as usize {
        return Err(WorkerError::new(
            "invalid_request",
            "frames must be an integer from 1 to 33554432.",
        ));
    }
    if !(1..=8).contains(&channels) {
        return Err(WorkerError::new(
            "invalid_request",
            "channels must be an integer from 1 to 8.",
        ));
    }
    if bins == 0 || bins > MAX_ARTIFACT_BINS as usize || bins > frames {
        return Err(WorkerError::new(
            "invalid_request",
            "bins must be from 1 to 65536 and no greater than frames.",
        ));
    }
    let expected = frames
        .checked_mul(channels)
        .ok_or_else(|| WorkerError::new("invalid_request", "Sample count overflowed."))?;
    if samples.len() != expected {
        return Err(WorkerError::new(
            "corrupt",
            "Captured scalar count does not match the requested frame layout.",
        ));
    }

    let mut metrics = vec![
        Metric {
            peak: 0.0,
            rms: 0.0,
            dc_offset: 0.0,
            clipped_samples: 0,
        };
        channels
    ];
    let mut sum_squares = vec![0.0_f64; channels];
    let mut sums = vec![0.0_f64; channels];
    let mut minimums = vec![f64::INFINITY; channels * bins];
    let mut maximums = vec![f64::NEG_INFINITY; channels * bins];

    for frame in 0..frames {
        let bin = ((frame as u64) * (bins as u64) / (frames as u64)) as usize;
        let index = frame * channels;
        for channel in 0..channels {
            let sample = samples[index + channel];
            if !sample.is_finite() {
                return Err(WorkerError::new(
                    "corrupt",
                    "Audio capture contains a non-finite sample.",
                ));
            }
            if sample.abs() > f32::MAX as f64 {
                return Err(WorkerError::new(
                    "corrupt",
                    "Audio capture contains a sample outside the float32 range.",
                ));
            }
            let amplitude = sample.abs();
            let metric = &mut metrics[channel];
            if amplitude > metric.peak {
                metric.peak = amplitude;
            }
            if amplitude >= 1.0 {
                metric.clipped_samples = metric.clipped_samples.saturating_add(1);
            }
            sum_squares[channel] += sample * sample;
            sums[channel] += sample;
            let slot = channel * bins + bin;
            if sample < minimums[slot] {
                minimums[slot] = sample;
            }
            if sample > maximums[slot] {
                maximums[slot] = sample;
            }
        }
    }

    for channel in 0..channels {
        metrics[channel].rms = (sum_squares[channel] / frames as f64).sqrt();
        metrics[channel].dc_offset = sums[channel] / frames as f64;
    }

    let mut waveform = Vec::with_capacity(channels * bins * 8);
    for channel in 0..channels {
        for bin in 0..bins {
            let slot = channel * bins + bin;
            let minimum = minimums[slot];
            let maximum = maximums[slot];
            // Every accepted bin receives at least one frame (`bins <= frames`).
            let minimum = if minimum.is_finite() { minimum } else { 0.0 };
            let maximum = if maximum.is_finite() { maximum } else { 0.0 };
            waveform.extend_from_slice(&(minimum as f32).to_le_bytes());
            waveform.extend_from_slice(&(maximum as f32).to_le_bytes());
        }
    }

    Ok(Analysis { metrics, waveform })
}

fn analyze_file(
    paths: &JobPaths,
    file: &mut File,
    capture: &Capture,
    session: &mut SessionWatch,
    started: Instant,
    config: &WorkerConfig,
    progress: &mut ProgressWriter,
    next_sequence: &mut u64,
) -> WorkerResult<(Analysis, [u8; 32])> {
    file.rewind()
        .map_err(|error| io_error("Could not rewind captured samples", error))?;
    let mut hash = Sha256::new();
    let frame_bytes = capture.frame_bytes() as usize;
    let chunk_bytes = config
        .analysis_bytes
        .max(frame_bytes)
        .checked_div(frame_bytes)
        .unwrap_or(1)
        .max(1)
        * frame_bytes;

    let total_frames = capture.frames as usize;
    let channels = capture.channels;
    let bins = capture.effective_bins;

    let mut metrics = vec![
        Metric {
            peak: 0.0,
            rms: 0.0,
            dc_offset: 0.0,
            clipped_samples: 0,
        };
        channels
    ];
    let mut sum_squares = vec![0.0_f64; channels];
    let mut sums = vec![0.0_f64; channels];
    let mut minimums = vec![f64::INFINITY; channels * bins];
    let mut maximums = vec![f64::NEG_INFINITY; channels * bins];

    let mut frame_base = 0_usize;
    let mut raw = vec![0_u8; chunk_bytes];
    let mut samples = Vec::with_capacity(chunk_bytes / 8);
    while frame_base < total_frames {
        check_controls(paths, capture, session, started, config)?;
        let remaining_frames = total_frames - frame_base;
        let frames = remaining_frames.min(chunk_bytes / frame_bytes);
        let bytes = frames * frame_bytes;
        file.read_exact(&mut raw[..bytes])
            .map_err(|error| io_error("Could not read immutable capture samples", error))?;
        hash.update(&raw[..bytes]);
        samples.clear();
        samples.reserve(frames * channels);
        for chunk in raw[..bytes].chunks_exact(8) {
            let value = f64::from_le_bytes(chunk.try_into().expect("eight-byte chunk"));
            if !value.is_finite() {
                return Err(WorkerError::new(
                    "corrupt",
                    "Audio capture contains a non-finite sample.",
                ));
            }
            if value.abs() > f32::MAX as f64 {
                return Err(WorkerError::new(
                    "corrupt",
                    "Audio capture contains a sample outside the float32 range.",
                ));
            }
            samples.push(value);
        }

        for offset in 0..frames {
            let frame = frame_base + offset;
            let bin = ((frame as u64) * (bins as u64) / (total_frames as u64)) as usize;
            let index = offset * channels;
            for channel in 0..channels {
                let sample = samples[index + channel];
                let amplitude = sample.abs();
                let metric = &mut metrics[channel];
                if amplitude > metric.peak {
                    metric.peak = amplitude;
                }
                if amplitude >= 1.0 {
                    metric.clipped_samples = metric.clipped_samples.saturating_add(1);
                }
                sum_squares[channel] += sample * sample;
                sums[channel] += sample;
                let slot = channel * bins + bin;
                if sample < minimums[slot] {
                    minimums[slot] = sample;
                }
                if sample > maximums[slot] {
                    maximums[slot] = sample;
                }
            }
        }

        frame_base += frames;
        progress.tick(paths, capture, frame_base as u64, next_sequence)?;
    }

    for channel in 0..channels {
        metrics[channel].rms = (sum_squares[channel] / total_frames as f64).sqrt();
        metrics[channel].dc_offset = sums[channel] / total_frames as f64;
    }
    let mut waveform = Vec::with_capacity(channels * bins * 8);
    for channel in 0..channels {
        for bin in 0..bins {
            let slot = channel * bins + bin;
            let minimum = minimums[slot];
            let maximum = maximums[slot];
            let minimum = if minimum.is_finite() { minimum } else { 0.0 };
            let maximum = if maximum.is_finite() { maximum } else { 0.0 };
            waveform.extend_from_slice(&(minimum as f32).to_le_bytes());
            waveform.extend_from_slice(&(maximum as f32).to_le_bytes());
        }
    }
    Ok((Analysis { metrics, waveform }, hash.finalize().into()))
}

struct JobPaths {
    #[cfg(unix)]
    _lock: UnixJobLock,
    #[cfg(unix)]
    job_dir: PathBuf,
    #[cfg(unix)]
    manifest: PathBuf,
    #[cfg(windows)]
    lock: windows::JobLock,
    #[cfg(windows)]
    windows: windows::JobHandles,
}

#[cfg(windows)]
fn resolve_paths(
    bridge_dir: &Path,
    job_id: &str,
    supervised: bool,
    inherited_lock: Option<i32>,
) -> WorkerResult<JobPaths> {
    let instance = parse_job_id(job_id)?;
    let windows = windows::JobHandles::open(bridge_dir, &instance, job_id, supervised)?;
    let lock = windows.acquire_lock(inherited_lock)?;
    Ok(JobPaths { windows, lock })
}

#[cfg(unix)]
fn resolve_paths(
    bridge_dir: &Path,
    job_id: &str,
    supervised: bool,
    inherited_lock: Option<i32>,
) -> WorkerResult<JobPaths> {
    let instance = parse_job_id(job_id)?;
    if !bridge_dir.is_absolute() {
        return Err(WorkerError::new(
            "invalid_request",
            "The bridge directory must be absolute.",
        ));
    }
    ensure_directory(bridge_dir, false, supervised)?;
    let instances = ensure_directory(&bridge_dir.join("instances"), !supervised, supervised)?;
    let instance_dir = ensure_directory(&instances.join(&instance), !supervised, supervised)?;
    let artifact_root = ensure_directory(
        &instance_dir.join("artifact-workers-v1"),
        !supervised,
        supervised,
    )?;
    let job_dir = ensure_directory(&artifact_root.join(job_id), !supervised, supervised)?;
    Ok(JobPaths {
        _lock: acquire_unix_job_lock(&job_dir, inherited_lock)?,
        job_dir,
        manifest: instances.join(format!("{instance}.json")),
    })
}

#[cfg(unix)]
fn ensure_directory(path: &Path, create: bool, supervised: bool) -> WorkerResult<PathBuf> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            if metadata.file_type().is_symlink() {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker path component is a symbolic link.",
                ));
            }
            if !metadata.is_dir() {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker path component is not a directory.",
                ));
            }
            #[cfg(unix)]
            if supervised {
                use std::os::unix::fs::MetadataExt;
                if metadata.uid() != unsafe { libc::geteuid() } || metadata.mode() & 0o077 != 0 {
                    return Err(WorkerError::new(
                        "path_denied",
                        "The supervisor's job directory is not private.",
                    ));
                }
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            if !create {
                return Err(WorkerError::new(
                    "unavailable",
                    "The bridge directory is not available.",
                ));
            }
            match fs::create_dir(path) {
                Ok(()) => {}
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                Err(error) => {
                    return Err(io_error(
                        "Could not create a private worker directory",
                        error,
                    ));
                }
            }
            let metadata = fs::symlink_metadata(path)
                .map_err(|error| io_error("Could not inspect a private worker directory", error))?;
            if metadata.file_type().is_symlink() || !metadata.is_dir() {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker path component is not a private directory.",
                ));
            }
        }
        Err(error) => {
            return Err(io_error(
                "Could not inspect a private worker directory",
                error,
            ));
        }
    }
    #[cfg(unix)]
    if !supervised {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    }
    Ok(path.to_path_buf())
}

fn job_read(paths: &JobPaths, name: &str, limit: u64) -> WorkerResult<Option<Vec<u8>>> {
    #[cfg(windows)]
    {
        return paths.windows.read_job(name, limit);
    }
    #[cfg(unix)]
    {
        read_bounded(&paths.job_dir.join(name), limit, 0, open_read_nofollow)
    }
}

fn manifest_read(paths: &JobPaths) -> WorkerResult<Option<Vec<u8>>> {
    #[cfg(windows)]
    {
        paths.windows.read_manifest(CONTROL_LIMIT)
    }
    #[cfg(unix)]
    {
        read_heartbeat(&paths.manifest, open_read_nofollow)
    }
}

fn job_atomic_write(paths: &JobPaths, name: &str, bytes: &[u8]) -> WorkerResult<()> {
    #[cfg(windows)]
    {
        return paths.windows.atomic_write(&paths.lock, name, bytes);
    }
    #[cfg(unix)]
    {
        atomic_write(&paths.job_dir, name, bytes)
    }
}

fn job_open_input(paths: &JobPaths) -> WorkerResult<File> {
    #[cfg(windows)]
    {
        return paths.windows.open_input_new();
    }
    #[cfg(unix)]
    {
        open_new_private(&paths.job_dir.join(INPUT))
    }
}

fn job_remove(paths: &JobPaths, name: &str) -> WorkerResult<()> {
    #[cfg(windows)]
    {
        return paths.windows.remove(name);
    }
    #[cfg(unix)]
    {
        remove_regular(&paths.job_dir.join(name))
    }
}

fn job_exists(paths: &JobPaths, name: &str) -> WorkerResult<bool> {
    #[cfg(windows)]
    {
        return paths.windows.file_exists(name);
    }
    #[cfg(unix)]
    {
        match fs::symlink_metadata(paths.job_dir.join(name)) {
            Ok(metadata) => {
                if metadata.file_type().is_symlink() || !metadata.is_file() {
                    return Err(WorkerError::new(
                        "path_denied",
                        "A private worker path is not a regular file.",
                    ));
                }
                Ok(true)
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(io_error("Could not inspect a private worker file", error)),
        }
    }
}

fn job_metadata(paths: &JobPaths, name: &str) -> WorkerResult<fs::Metadata> {
    #[cfg(windows)]
    {
        return paths.windows.metadata(name);
    }
    #[cfg(unix)]
    {
        fs::metadata(paths.job_dir.join(name))
            .map_err(|error| io_error("Could not inspect private worker staging", error))
    }
}

fn job_current_dir(paths: &JobPaths) -> WorkerResult<PathBuf> {
    #[cfg(windows)]
    {
        return paths.windows.current_job_dir();
    }
    #[cfg(unix)]
    {
        Ok(paths.job_dir.clone())
    }
}

fn reset_staging(paths: &JobPaths) -> WorkerResult<()> {
    for name in [
        READY,
        PROGRESS,
        ERROR,
        ".ready.json.tmp",
        ".progress.json.tmp",
        ".error.json.tmp",
        ".finished.json.tmp",
        ".waveform.part.tmp",
    ] {
        job_remove(paths, name)?;
    }
    job_remove(paths, WAVEFORM)?;
    // A restarted helper never resumes a partially captured accessor.  Leave
    // capture blocks untouched (they may be freshly pre-published by a bridge)
    // but replace the assembled input with a fresh file. Reopening an old file
    // could expose the new capture to descriptors left over from an older run.
    job_remove(paths, INPUT)
}

fn check_controls(
    paths: &JobPaths,
    capture: &Capture,
    session: &mut SessionWatch,
    started: Instant,
    config: &WorkerConfig,
) -> WorkerResult<()> {
    if let Some(bytes) = job_read(paths, CANCEL, CONTROL_LIMIT)? {
        let value = parse_json(&bytes, CANCEL)?;
        let owner = parse_owner_message(&value, "cancel", "cancel")?;
        if owner != capture.owner {
            return Err(WorkerError::new(
                "corrupt",
                "cancel.json belongs to a different owner.",
            ));
        }
        return Err(WorkerError::new(
            "cancelled",
            "The analysis job was cancelled.",
        ));
    }
    if started.elapsed() > config.deadline {
        return Err(WorkerError::new(
            "deadline",
            "The analysis worker exceeded its elapsed deadline.",
        ));
    }
    session.check(paths, config)?;
    Ok(())
}

fn validate_block(
    capture: &Capture,
    bytes: &[u8],
    captured_frames: u64,
    block_frames: Option<u64>,
    sequence: u64,
) -> WorkerResult<u64> {
    if bytes.is_empty() {
        return Err(WorkerError::new(
            "corrupt",
            "A capture block must contain at least one frame.",
        ));
    }
    let frame_bytes = capture.frame_bytes();
    if bytes.len() as u64 % frame_bytes != 0 {
        return Err(WorkerError::new(
            "corrupt",
            "A capture block ends in a partial sample frame.",
        ));
    }
    let frames = bytes.len() as u64 / frame_bytes;
    if frames > capture.max_block_frames() {
        return Err(WorkerError::new(
            "corrupt",
            "A capture block is larger than the bounded block size.",
        ));
    }
    let remaining = capture.frames.saturating_sub(captured_frames);
    if frames > remaining {
        return Err(WorkerError::new(
            "corrupt",
            "A capture block overruns the sealed frame count.",
        ));
    }
    let final_block = frames == remaining;
    match (capture.mode, block_frames) {
        (Mode::LegacyInline, _) => {
            // Legacy capture uses exactly min(4096, floor(8192/channels))
            // frames for every non-final block.  The final block may be
            // shorter.  Do not silently accept a producer with different
            // buffer semantics.
            if !final_block && frames != capture.max_block_frames() {
                return Err(WorkerError::new(
                    "corrupt",
                    "Legacy capture did not use the documented block size.",
                ));
            }
            if final_block && frames > capture.max_block_frames() {
                return Err(WorkerError::new(
                    "corrupt",
                    "Legacy final block is larger than the documented block size.",
                ));
            }
        }
        // Artifact capture establishes its exact bounded block size from the
        // first block, which may legally be smaller than the 1024-frame cap.
        (Mode::Artifact, Some(expected)) if !final_block && frames != expected => {
            return Err(WorkerError::new(
                "corrupt",
                format!("Capture block {sequence} is not the established exact block size."),
            ));
        }
        (Mode::Artifact, Some(expected)) if frames > expected => {
            return Err(WorkerError::new(
                "corrupt",
                "The final capture block is larger than the established block size.",
            ));
        }
        _ => {}
    }
    Ok(frames)
}

fn validate_sealed(value: &Value, capture: &Capture, bytes: &[u8]) -> WorkerResult<()> {
    let object = expect_object(value, "sealed message")?;
    check_keys(
        object,
        &["protocol", "event", "owner", "byte_count", "frame_count"],
        &["protocol", "event", "owner", "byte_count", "frame_count"],
        "sealed message",
    )?;
    expect_protocol(object)?;
    if expect_string(object, "event", "sealed message")? != "sealed" {
        return Err(WorkerError::new(
            "corrupt",
            "sealed.json does not contain a sealed event.",
        ));
    }
    let owner = Owner::from_value(
        object
            .get("owner")
            .ok_or_else(|| WorkerError::new("corrupt", "sealed message is missing owner."))?,
        "sealed owner",
    )?;
    if owner != capture.owner {
        return Err(WorkerError::new(
            "corrupt",
            "sealed.json belongs to a different owner.",
        ));
    }
    let byte_count = expect_integer(object, "byte_count", "sealed message")?;
    let frame_count = expect_integer(object, "frame_count", "sealed message")?;
    if byte_count != capture.total_input_bytes() || frame_count != capture.frames {
        return Err(WorkerError::new(
            "corrupt",
            "sealed.json lengths do not match the capture request.",
        ));
    }
    // Parse twice from the same captured bytes to make the immutable snapshot
    // explicit and to reject trailing garbage.
    let reparsed = parse_json(bytes, SEALED)?;
    if reparsed != *value {
        return Err(WorkerError::new(
            "corrupt",
            "sealed.json changed while reading.",
        ));
    }
    Ok(())
}

fn previous_ready_owner(value: &Value) -> WorkerResult<Owner> {
    // A previous launch's descriptors are never valid in this process.
    if value.get("pcm_v1").is_some() {
        return Err(WorkerError::new("corrupt", "Stale PCM readiness record."));
    }
    parse_owner_message(value, "ready", "ready")
}

fn parse_owner_message(value: &Value, event: &str, what: &str) -> WorkerResult<Owner> {
    let object = expect_object(value, what)?;
    check_keys(
        object,
        &["protocol", "event", "owner"],
        &["protocol", "event", "owner"],
        what,
    )?;
    expect_protocol(object)?;
    if expect_string(object, "event", what)? != event {
        return Err(WorkerError::new(
            "corrupt",
            format!("{what} does not contain the expected event."),
        ));
    }
    Owner::from_value(
        object
            .get("owner")
            .ok_or_else(|| WorkerError::new("corrupt", format!("{what} is missing owner.")))?,
        &format!("{what} owner"),
    )
}

fn read_finished(paths: &JobPaths, capture: &Capture) -> WorkerResult<Option<WorkerOutcome>> {
    let Some(bytes) = job_read(paths, FINISHED, CONTROL_LIMIT)? else {
        return Ok(None);
    };
    let value = parse_json(&bytes, FINISHED)?;
    let object = expect_object(&value, "finished message")?;
    check_keys(
        object,
        &[
            "protocol",
            "event",
            "owner",
            "byte_count",
            "sha256",
            "metrics",
        ],
        &[
            "protocol",
            "event",
            "owner",
            "byte_count",
            "sha256",
            "metrics",
        ],
        "finished message",
    )?;
    expect_protocol(object)?;
    if expect_string(object, "event", "finished message")? != "finished" {
        return Err(WorkerError::new(
            "corrupt",
            "finished.json does not contain a finished event.",
        ));
    }
    let owner = Owner::from_value(
        object
            .get("owner")
            .ok_or_else(|| WorkerError::new("corrupt", "finished message is missing owner."))?,
        "finished owner",
    )?;
    if owner != capture.owner {
        return Err(WorkerError::new(
            "corrupt",
            "finished.json belongs to a different owner.",
        ));
    }
    let byte_count = expect_integer(object, "byte_count", "finished message")?;
    if byte_count != capture.waveform_bytes() {
        return Err(WorkerError::new(
            "corrupt",
            "finished.json has an unexpected waveform byte count.",
        ));
    }
    let sha256 = expect_string(object, "sha256", "finished message")?;
    if !is_lower_hex(&sha256, 64) {
        return Err(WorkerError::new(
            "corrupt",
            "finished.json has an invalid SHA-256 digest.",
        ));
    }
    let metrics = parse_metrics(
        object
            .get("metrics")
            .ok_or_else(|| WorkerError::new("corrupt", "finished message is missing metrics."))?,
        capture.channels,
    )?;
    let waveform = job_read(paths, WAVEFORM, capture.waveform_bytes())?
        .ok_or_else(|| WorkerError::new("corrupt", "finished waveform staging is missing."))?;
    if waveform.len() as u64 != byte_count || sha256_hex(&waveform) != sha256 {
        return Err(WorkerError::new(
            "corrupt",
            "finished waveform staging does not match its descriptor.",
        ));
    }
    Ok(Some(WorkerOutcome {
        frames: capture.frames,
        channels: capture.channels,
        bins: capture.effective_bins,
        waveform_bytes: byte_count,
        sha256,
        metrics,
    }))
}

fn parse_metrics(value: &Value, channels: usize) -> WorkerResult<Vec<Metric>> {
    let array = value
        .as_array()
        .ok_or_else(|| WorkerError::new("corrupt", "metrics must be an array."))?;
    if array.len() != channels {
        return Err(WorkerError::new(
            "corrupt",
            "metrics must contain one row per channel.",
        ));
    }
    array
        .iter()
        .map(|item| {
            let object = expect_object(item, "metric row")?;
            check_keys(
                object,
                &["peak", "rms", "dc_offset", "clipped_samples"],
                &["peak", "rms", "dc_offset", "clipped_samples"],
                "metric row",
            )?;
            let peak = expect_f64(object, "peak", "metric row")?;
            let rms = expect_f64(object, "rms", "metric row")?;
            let dc_offset = expect_f64(object, "dc_offset", "metric row")?;
            let clipped_samples = expect_integer(object, "clipped_samples", "metric row")?;
            if peak < 0.0
                || rms < 0.0
                || !peak.is_finite()
                || !rms.is_finite()
                || !dc_offset.is_finite()
                || clipped_samples > MAX_FRAMES
            {
                return Err(WorkerError::new(
                    "corrupt",
                    "finished.json contains an invalid metric row.",
                ));
            }
            Ok(Metric {
                peak,
                rms,
                dc_offset,
                clipped_samples,
            })
        })
        .collect()
}

fn write_progress(
    paths: &JobPaths,
    owner: &Owner,
    sequence: u64,
    frame_count: u64,
) -> WorkerResult<()> {
    let value = json!({
        "protocol": PROTOCOL,
        "event": "progress",
        "owner": owner.to_value(),
        "frame_count": frame_count,
        "sequence": sequence,
    });
    job_atomic_write(paths, PROGRESS, &json_bytes(&value)?)
}

struct ProgressWriter {
    interval: Duration,
    last: Instant,
}

impl ProgressWriter {
    fn new(interval: Duration) -> Self {
        Self {
            interval,
            last: Instant::now(),
        }
    }

    fn tick(
        &mut self,
        paths: &JobPaths,
        capture: &Capture,
        frame_count: u64,
        sequence: &mut u64,
    ) -> WorkerResult<()> {
        if self.last.elapsed() < self.interval {
            return Ok(());
        }
        self.last = Instant::now();
        write_progress(paths, &capture.owner, *sequence, frame_count)?;
        *sequence = sequence.saturating_add(1);
        Ok(())
    }

    fn force(
        &mut self,
        paths: &JobPaths,
        capture: &Capture,
        frame_count: u64,
        sequence: &mut u64,
    ) -> WorkerResult<()> {
        write_progress(paths, &capture.owner, *sequence, frame_count)?;
        *sequence = sequence.saturating_add(1);
        self.last = Instant::now();
        Ok(())
    }
}

struct SessionWatch {
    owner: Owner,
    last_check: Option<Instant>,
}

impl SessionWatch {
    fn new(owner: Owner) -> Self {
        Self {
            owner,
            last_check: None,
        }
    }

    fn check(&mut self, paths: &JobPaths, config: &WorkerConfig) -> WorkerResult<()> {
        // Never let a coarse application heartbeat interval weaken the
        // ten-second ownership bound: poll the registry at least once a second.
        let interval = config.heartbeat_interval.min(Duration::from_secs(1));
        if let Some(last) = self.last_check {
            if last.elapsed() < interval {
                return Ok(());
            }
        }
        self.check_now(paths, config)
    }

    /// Verify the live originating session registry entry.  The worker never
    /// proceeds without a fresh heartbeat from the exact originating owner.
    fn check_now(&mut self, paths: &JobPaths, config: &WorkerConfig) -> WorkerResult<()> {
        self.last_check = Some(Instant::now());
        let lost = |message: &str| WorkerError::new("worker_lost", message.to_owned());
        let bytes = manifest_read(paths)?
            .ok_or_else(|| lost("The originating bridge session heartbeat is not available."))?;
        let value = serde_json::from_slice::<Value>(&bytes)
            .map_err(|_| lost("The session registry entry is invalid."))?;
        let object = value
            .as_object()
            .ok_or_else(|| lost("The session registry entry is invalid."))?;
        let instance = object
            .get("instance_id")
            .and_then(Value::as_str)
            .ok_or_else(|| lost("The session registry entry has no instance identity."))?;
        let session = object
            .get("session_id")
            .and_then(Value::as_str)
            .ok_or_else(|| lost("The session registry entry has no session identity."))?;
        if instance != self.owner.instance_id || session != self.owner.session_id {
            return Err(lost(
                "The originating bridge session identity changed or was replaced.",
            ));
        }
        let heartbeat = object
            .get("heartbeat_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| lost("The session registry entry has no heartbeat."))?;
        let now = now_unix_ms();
        let timeout_ms =
            u64::try_from(config.session_heartbeat_timeout.as_millis()).unwrap_or(u64::MAX);
        let age = now.saturating_sub(heartbeat);
        if heartbeat == 0 || age >= timeout_ms || heartbeat > now.saturating_add(timeout_ms) {
            return Err(lost("The originating bridge session heartbeat is stale."));
        }
        Ok(())
    }
}

fn owner_from_partial_request(value: &Value) -> Option<Owner> {
    value
        .as_object()
        .and_then(|object| object.get("owner"))
        .and_then(|owner| Owner::from_value(owner, "capture owner").ok())
}

fn write_terminal_error(paths: &JobPaths, owner: &Owner, error: &WorkerError) {
    let value = json!({
        "protocol": PROTOCOL,
        "event": "error",
        "owner": owner.to_value(),
        "code": error.code,
        "message": error.message,
    });
    if let Ok(bytes) = json_bytes(&value) {
        let _ = job_atomic_write(paths, ERROR, &bytes);
    }
}

fn fail_and_cleanup(paths: &JobPaths, capture: &Capture, error: &WorkerError) -> WorkerError {
    write_terminal_error(paths, &capture.owner, error);
    match cleanup_staging(paths) {
        Ok(()) => error.clone(),
        Err(cleanup_error) => WorkerError::new(
            error.code,
            format!(
                "{} (staging cleanup failed: {})",
                error.message, cleanup_error.message
            ),
        ),
    }
}

fn cleanup_staging(paths: &JobPaths) -> WorkerResult<()> {
    for name in [INPUT, WAVEFORM, ".waveform.part.tmp", ".finished.json.tmp"] {
        job_remove(paths, name)?;
    }
    let job_dir = job_current_dir(paths)?;
    let entries = match fs::read_dir(&job_dir) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(io_error("Could not enumerate private staging", error)),
    };
    for entry in entries {
        let entry =
            entry.map_err(|error| io_error("Could not read a private staging entry", error))?;
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        if is_block_file(name) {
            job_remove(paths, name)?;
        }
    }
    Ok(())
}

fn is_block_file(name: &str) -> bool {
    let Some(rest) = name.strip_prefix("block-") else {
        return false;
    };
    let Some(number) = rest
        .strip_suffix(".pcm")
        .or_else(|| rest.strip_suffix(".part"))
    else {
        return false;
    };
    !number.is_empty()
        && number.bytes().all(|byte| byte.is_ascii_digit())
        && (number == "0" || !number.starts_with('0'))
}

fn block_name(sequence: u64) -> String {
    format!("block-{sequence}.pcm")
}

fn capture_block_limit(capture: &Capture) -> u64 {
    capture
        .max_block_frames()
        .saturating_mul(capture.frame_bytes())
}

struct BlockQueue<'a> {
    paths: &'a JobPaths,
    limit: u64,
    #[cfg(unix)]
    reservations: u64,
    #[cfg(target_os = "linux")]
    ring: Option<pcm::Ring>,
}

impl<'a> BlockQueue<'a> {
    fn new(paths: &'a JobPaths, capture: &Capture, supervised: bool) -> WorkerResult<Self> {
        #[cfg(windows)]
        let _ = supervised;
        let queue = Self {
            paths,
            limit: capture_block_limit(capture),
            #[cfg(unix)]
            reservations: if supervised {
                capture.frames.div_ceil(capture.max_block_frames())
            } else {
                0
            },
            #[cfg(target_os = "linux")]
            ring: if supervised {
                pcm::Ring::launch(paths)?
            } else {
                None
            },
        };
        #[cfg(target_os = "linux")]
        if queue.ring.is_some() {
            queue.reject_disk_blocks()?;
            return Ok(queue);
        }
        // Portable file protocol only. Never reserve a second transport.
        #[cfg(unix)]
        for sequence in 0..2 {
            queue.reserve(sequence)?;
        }
        Ok(queue)
    }

    #[cfg(unix)]
    fn reserve(&self, sequence: u64) -> WorkerResult<()> {
        if sequence < self.reservations {
            open_new_private(&self.paths.job_dir.join(format!("block-{sequence}.part")))?;
        }
        Ok(())
    }

    fn ready(&self, owner: &Owner) -> Value {
        let ready = ready_value(owner);
        #[cfg(target_os = "linux")]
        if let Some(ring) = &self.ring {
            let mut ready = ready;
            ready["pcm_v1"] = ring.offer();
            return ready;
        }
        ready
    }

    fn read(&self, sequence: u64) -> WorkerResult<Option<Vec<u8>>> {
        #[cfg(target_os = "linux")]
        if let Some(ring) = &self.ring {
            return ring.read(sequence, self.limit);
        }
        job_read(self.paths, &block_name(sequence), self.limit)
    }

    fn acknowledge(&self, sequence: u64) -> WorkerResult<()> {
        #[cfg(target_os = "linux")]
        if let Some(ring) = &self.ring {
            return ring.acknowledge(sequence);
        }
        #[cfg(unix)]
        self.reserve(sequence + 2)?;
        job_remove(self.paths, &block_name(sequence))
    }

    fn check_transport(&self, _ready: &[u8]) -> WorkerResult<()> {
        #[cfg(target_os = "linux")]
        if self.ring.is_some() {
            if job_read(self.paths, READY, CONTROL_LIMIT)?.as_deref() != Some(_ready) {
                return Err(WorkerError::new("corrupt", "PCM offer changed."));
            }
            self.reject_disk_blocks()?;
        }
        Ok(())
    }

    #[cfg(target_os = "linux")]
    fn reject_disk_blocks(&self) -> WorkerResult<()> {
        let failure = |e| io_error("Could not inspect PCM staging", e);
        for (index, entry) in fs::read_dir(&self.paths.job_dir)
            .map_err(failure)?
            .enumerate()
        {
            if index >= 4096 {
                return Err(WorkerError::new(
                    "limit",
                    "Excessive worker staging entries.",
                ));
            }
            if entry
                .map_err(failure)?
                .file_name()
                .to_str()
                .is_some_and(is_block_file)
            {
                return Err(WorkerError::new("corrupt", "Mixed PCM transports."));
            }
        }
        Ok(())
    }

    fn check_seal(&self, sequence: u64) -> WorkerResult<()> {
        #[cfg(target_os = "linux")]
        if let Some(ring) = &self.ring {
            return ring.check_seal(sequence);
        }
        if job_exists(self.paths, &block_name(sequence))?
            || job_exists(self.paths, &format!("block-{sequence}.part"))?
        {
            return Err(WorkerError::new(
                "corrupt",
                "A capture block appeared after the sealed record.",
            ));
        }
        Ok(())
    }
}

fn ready_value(owner: &Owner) -> Value {
    json!({
        "protocol": PROTOCOL,
        "event": "ready",
        "owner": owner.to_value(),
    })
}

fn json_bytes(value: &Value) -> WorkerResult<Vec<u8>> {
    serde_json::to_vec(value).map_err(|error| {
        WorkerError::new("io", format!("Could not encode a worker message: {error}"))
    })
}

fn parse_json(bytes: &[u8], what: &str) -> WorkerResult<Value> {
    serde_json::from_slice(bytes)
        .map_err(|error| WorkerError::new("corrupt", format!("{what} is not valid JSON: {error}")))
}

#[cfg(unix)]
fn read_heartbeat(
    path: &Path,
    open: impl Fn(&Path) -> io::Result<File>,
) -> WorkerResult<Option<Vec<u8>>> {
    // The bridge atomically replaces this file on every heartbeat. Retry
    // a raced lookup from scratch, still requiring a stable primary.
    read_bounded(path, CONTROL_LIMIT, 2, open)
}

#[cfg(unix)]
fn read_bounded(
    path: &Path,
    limit: u64,
    replacement_retries: u8,
    open: impl Fn(&Path) -> io::Result<File>,
) -> WorkerResult<Option<Vec<u8>>> {
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(io_error("Could not inspect a private worker file", error)),
    };
    if metadata.file_type().is_symlink() {
        return Err(WorkerError::new(
            "path_denied",
            "A private worker file is a symbolic link.",
        ));
    }
    if !metadata.is_file() {
        return Err(WorkerError::new(
            "path_denied",
            "A private worker path is not a regular file.",
        ));
    }
    if metadata.len() > limit {
        return Err(WorkerError::new(
            "limit",
            "A private worker file exceeds its size limit.",
        ));
    }
    let mut file = match open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(io_error("Could not open a private worker file", error)),
    };
    let opened = file
        .metadata()
        .map_err(|error| io_error("Could not inspect an opened worker file", error))?;
    if !opened.is_file() || opened.len() > limit {
        return Err(WorkerError::new(
            "path_denied",
            "A private worker file changed while opening.",
        ));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if metadata.dev() != opened.dev() || metadata.ino() != opened.ino() {
            if replacement_retries > 0 {
                drop(file);
                return read_bounded(path, limit, replacement_retries - 1, open);
            }
            return Err(WorkerError::new(
                "path_denied",
                "A private worker file was substituted while opening.",
            ));
        }
    }
    let mut bytes = Vec::new();
    let reader = &mut file;
    reader
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| io_error("Could not read a private worker file", error))?;
    if bytes.len() as u64 > limit {
        return Err(WorkerError::new(
            "limit",
            "A private worker file exceeds its size limit.",
        ));
    }
    Ok(Some(bytes))
}

#[cfg(unix)]
fn open_read_nofollow(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true);
    apply_no_follow(&mut options);
    options.open(path)
}

#[cfg(unix)]
fn apply_no_follow(options: &mut OpenOptions) {
    use std::os::unix::fs::OpenOptionsExt;
    options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
}

#[cfg(unix)]
fn open_new_private(path: &Path) -> WorkerResult<File> {
    let mut options = OpenOptions::new();
    options.read(true).write(true).create_new(true);
    apply_no_follow(&mut options);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options
        .open(path)
        .map_err(|error| io_error("Could not exclusively create private sample staging", error))
}

#[cfg(unix)]
fn atomic_write(directory: &Path, name: &str, bytes: &[u8]) -> WorkerResult<()> {
    if name.contains('/') || name.contains('\\') || name == "." || name == ".." {
        return Err(WorkerError::new(
            "invalid_request",
            "Invalid worker control name.",
        ));
    }
    let destination = directory.join(name);
    if let Ok(metadata) = fs::symlink_metadata(&destination) {
        if metadata.file_type().is_symlink() || !metadata.is_file() {
            return Err(WorkerError::new(
                "path_denied",
                "A worker control destination is not a regular file.",
            ));
        }
    }
    let temporary = directory.join(format!(".{name}.tmp"));
    remove_regular(&temporary)?;
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    apply_no_follow(&mut options);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&temporary)
        .map_err(|error| io_error("Could not create a temporary worker control", error))?;
    file.write_all(bytes)
        .map_err(|error| io_error("Could not write a temporary worker control", error))?;
    // Only a live worker can advance this heartbeat. Waiting for the disk
    // journal here can itself cause a heartbeat timeout and stall both PCM
    // slots. Keep atomic visibility for progress and sync all other records.
    let durable = name != PROGRESS;
    if durable {
        file.sync_all()
            .map_err(|error| io_error("Could not flush a temporary worker control", error))?;
    }
    drop(file);
    replace_file(&temporary, &destination)?;
    if durable {
        sync_directory(directory);
    }
    Ok(())
}

#[cfg(all(windows, any(test, feature = "test-support")))]
fn replace_file(source: &Path, destination: &Path) -> WorkerResult<()> {
    windows::replace_file(source, destination)
}

#[cfg(unix)]
fn replace_file(source: &Path, destination: &Path) -> WorkerResult<()> {
    // A single rename replaces an existing destination atomically.  Never
    // remove the destination and retry: that would expose an absent file and
    // destroy the previous record if the second rename fails.
    fs::rename(source, destination)
        .map_err(|error| io_error("Could not publish a worker control", error))
}

#[cfg(not(any(unix, windows)))]
fn replace_file(source: &Path, destination: &Path) -> WorkerResult<()> {
    fs::rename(source, destination)
        .map_err(|error| io_error("Could not publish a worker control", error))
}

#[cfg(any(test, feature = "test-support"))]
pub fn replace_file_for_tests(source: &Path, destination: &Path) -> WorkerResult<()> {
    replace_file(source, destination)
}

#[cfg(unix)]
fn sync_directory(directory: &Path) {
    if let Ok(file) = File::open(directory) {
        let _ = file.sync_all();
    }
}

#[cfg(unix)]
fn remove_regular(path: &Path) -> WorkerResult<()> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            if metadata.file_type().is_symlink() || !metadata.is_file() {
                return Err(WorkerError::new(
                    "path_denied",
                    "Refusing to remove a non-regular private worker file.",
                ));
            }
            fs::remove_file(path)
                .map_err(|error| io_error("Could not remove a private worker file", error))
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(io_error(
            "Could not inspect a private worker file for removal",
            error,
        )),
    }
}

fn expect_object<'a>(value: &'a Value, what: &str) -> WorkerResult<&'a Map<String, Value>> {
    value
        .as_object()
        .ok_or_else(|| WorkerError::new("invalid_request", format!("{what} must be an object.")))
}

fn check_keys(
    object: &Map<String, Value>,
    allowed: &[&str],
    required: &[&str],
    what: &str,
) -> WorkerResult<()> {
    for key in object.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(WorkerError::new(
                "invalid_request",
                format!("{what} contains unknown property '{key}'."),
            ));
        }
    }
    for key in required {
        if !object.contains_key(*key) {
            return Err(WorkerError::new(
                "invalid_request",
                format!("{what} is missing property '{key}'."),
            ));
        }
    }
    Ok(())
}

fn expect_protocol(object: &Map<String, Value>) -> WorkerResult<()> {
    let protocol = object
        .get("protocol")
        .and_then(Value::as_u64)
        .ok_or_else(|| WorkerError::new("invalid_request", "protocol must be 1."))?;
    if protocol != PROTOCOL {
        return Err(WorkerError::new(
            "invalid_request",
            "Unsupported analysis-worker protocol version.",
        ));
    }
    Ok(())
}

fn expect_string(object: &Map<String, Value>, key: &str, what: &str) -> WorkerResult<String> {
    object
        .get(key)
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .ok_or_else(|| {
            WorkerError::new("invalid_request", format!("{what}.{key} must be a string."))
        })
}

fn expect_id(object: &Map<String, Value>, key: &str, what: &str) -> WorkerResult<String> {
    let value = expect_string(object, key, what)?;
    if !is_hex32(&value) {
        return Err(WorkerError::new(
            "invalid_request",
            format!("{what}.{key} must be 32 lowercase hexadecimal characters."),
        ));
    }
    Ok(value)
}

fn expect_integer(object: &Map<String, Value>, key: &str, what: &str) -> WorkerResult<u64> {
    object.get(key).and_then(Value::as_u64).ok_or_else(|| {
        WorkerError::new(
            "invalid_request",
            format!("{what}.{key} must be a nonnegative integer."),
        )
    })
}

fn expect_f64(object: &Map<String, Value>, key: &str, what: &str) -> WorkerResult<f64> {
    object
        .get(key)
        .and_then(Value::as_f64)
        .filter(|value| value.is_finite())
        .ok_or_else(|| WorkerError::new("invalid_request", format!("{what}.{key} must be finite.")))
}

fn validate_source(value: &Value) -> WorkerResult<()> {
    let object = expect_object(value, "capture source")?;
    let origin = expect_string(object, "origin", "capture source")?;
    match origin.as_str() {
        "project_seconds" => {
            check_keys(
                object,
                &["track_guid", "origin"],
                &["track_guid", "origin"],
                "capture source",
            )?;
            let guid = expect_string(object, "track_guid", "capture source")?;
            if !is_guid(&guid) {
                return Err(WorkerError::new(
                    "invalid_request",
                    "capture source.track_guid must be a GUID.",
                ));
            }
        }
        "take_accessor_seconds" => {
            check_keys(
                object,
                &["take_guid", "origin"],
                &["take_guid", "origin"],
                "capture source",
            )?;
            let guid = expect_string(object, "take_guid", "capture source")?;
            if !is_guid(&guid) {
                return Err(WorkerError::new(
                    "invalid_request",
                    "capture source.take_guid must be a GUID.",
                ));
            }
        }
        _ => {
            return Err(WorkerError::new(
                "invalid_request",
                "capture source.origin must be project_seconds or take_accessor_seconds.",
            ));
        }
    }
    Ok(())
}

fn validate_job_id(value: &str) -> WorkerResult<()> {
    parse_job_id(value).map(|_| ())
}

fn parse_job_id(value: &str) -> WorkerResult<String> {
    if value.len() != 65 {
        return Err(WorkerError::new(
            "invalid_request",
            "Invalid worker job ID.",
        ));
    }
    let (instance, key) = value
        .split_once('-')
        .ok_or_else(|| WorkerError::new("invalid_request", "Invalid worker job ID."))?;
    if !is_hex32(instance) || !is_hex32(key) {
        return Err(WorkerError::new(
            "invalid_request",
            "Invalid worker job ID.",
        ));
    }
    Ok(instance.to_owned())
}

fn is_hex32(value: &str) -> bool {
    is_lower_hex(value, 32)
}

fn is_lower_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn is_guid(value: &str) -> bool {
    let Some(inner) = value
        .strip_prefix('{')
        .and_then(|value| value.strip_suffix('}'))
    else {
        return false;
    };
    let mut chunks = inner.split('-');
    let lengths = [8, 4, 4, 4, 12];
    for length in lengths {
        let Some(chunk) = chunks.next() else {
            return false;
        };
        if chunk.len() != length || !chunk.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            return false;
        }
    }
    chunks.next().is_none()
}

fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis() as u64)
        .unwrap_or(0)
}

fn io_error(context: &str, error: io::Error) -> WorkerError {
    WorkerError::new("io", format!("{context}: {error}"))
}

// ---------------------------------------------------------------------------
// Exclusive per-job OS lock
// ---------------------------------------------------------------------------

/// Unix `flock` and native Windows `LockFileEx` are both lock-qualified.
/// Other targets fail closed with `worker_unavailable` and never claim secure
/// locking.
pub fn secure_lock_supported() -> bool {
    cfg!(any(unix, windows))
}

#[cfg(unix)]
struct UnixJobLock {
    file: File,
    inherited: bool,
}

#[cfg(unix)]
impl Drop for UnixJobLock {
    fn drop(&mut self) {
        // A concurrent fork can keep a direct worker's descriptor alive until
        // exec, blocking an immediate retry. Only the direct owner may unlock.
        // An inherited description stays locked by the supervisor until exit.
        if !self.inherited {
            let _ = self.file.unlock();
        }
    }
}

#[cfg(unix)]
fn acquire_unix_job_lock(
    directory: &Path,
    inherited_lock: Option<i32>,
) -> WorkerResult<UnixJobLock> {
    let path = directory.join(LOCK);
    let file = match inherited_lock {
        Some(descriptor) => open_inherited_lock(&path, descriptor)?,
        None => open_lock_file(&path)?,
    };
    unix_flock(&file)?;
    Ok(UnixJobLock {
        file,
        inherited: inherited_lock.is_some(),
    })
}

#[cfg(unix)]
fn open_inherited_lock(path: &Path, descriptor: i32) -> WorkerResult<File> {
    use std::os::fd::FromRawFd;
    use std::os::unix::fs::MetadataExt;

    // Duplicate the supplied descriptor, leaving ownership of the inherited
    // descriptor alone. The returned File is always a newly owned descriptor.
    let duplicate = unsafe { libc::fcntl(descriptor, libc::F_DUPFD_CLOEXEC, 3) };
    if duplicate < 0 {
        return Err(io_error(
            "The supplied worker lock descriptor is unavailable",
            io::Error::last_os_error(),
        ));
    }
    let file = unsafe { File::from_raw_fd(duplicate) };
    let opened = file
        .metadata()
        .map_err(|error| io_error("Could not inspect the inherited worker lock", error))?;
    let named = fs::symlink_metadata(path)
        .map_err(|error| io_error("Could not inspect the named worker lock", error))?;
    if !opened.is_file()
        || !named.is_file()
        || opened.dev() != named.dev()
        || opened.ino() != named.ino()
        || opened.uid() != unsafe { libc::geteuid() }
        || opened.mode() & 0o077 != 0
        || opened.nlink() != 1
    {
        return Err(WorkerError::new(
            "path_denied",
            "The inherited lock does not identify this private worker job.",
        ));
    }
    Ok(file)
}

#[cfg(unix)]
fn open_lock_file(path: &Path) -> WorkerResult<File> {
    if let Ok(metadata) = fs::symlink_metadata(path) {
        if metadata.file_type().is_symlink() || !metadata.is_file() {
            return Err(WorkerError::new(
                "path_denied",
                "The worker lock path is not a regular file.",
            ));
        }
    }
    let mut options = OpenOptions::new();
    options.read(true).write(true).create(true);
    apply_no_follow(&mut options);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options
        .open(path)
        .map_err(|error| io_error("Could not open the worker lock", error))
}

#[cfg(unix)]
mod unix_lock {
    use std::io;
    use std::os::raw::c_int;
    use std::os::unix::io::AsRawFd;

    unsafe extern "C" {
        fn flock(fd: c_int, operation: c_int) -> c_int;
    }

    const LOCK_EX: c_int = 2;
    const LOCK_NB: c_int = 4;

    pub fn lock(file: &std::fs::File) -> io::Result<()> {
        // SAFETY: `file` owns a live descriptor for the duration of the call.
        let result = unsafe { flock(file.as_raw_fd(), LOCK_EX | LOCK_NB) };
        if result == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }
}

#[cfg(unix)]
fn unix_flock(file: &File) -> WorkerResult<()> {
    match unix_lock::lock(file) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => Err(WorkerError::new(
            "worker_unavailable",
            "Another worker owns this job.",
        )),
        Err(error) => Err(io_error("Could not lock the private worker job", error)),
    }
}

// ---------------------------------------------------------------------------
// Metadata-only artifact maintenance while the helper is alive
// ---------------------------------------------------------------------------

fn perform_metadata_maintenance(bridge_directory: &Path) {
    // Empty evidence is deliberately conservative: retention/tombstone-only
    // maintenance.  Uncertain staging, unknown files and unproven deaths stay
    // pinned.  This call is metadata-only and does not hash whole payloads.
    let evidence = artifacts::MaintenanceEvidence::default();
    let _ = artifacts::maintain(bridge_directory, &evidence);
}

struct MaintenanceGuard {
    stop: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl MaintenanceGuard {
    fn start(bridge_directory: &Path, interval: Duration) -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        if interval.is_zero() {
            return Self { stop, handle: None };
        }
        let bridge = bridge_directory.to_path_buf();
        let thread_stop = stop.clone();
        let handle = thread::spawn(move || {
            loop {
                // Wait one full interval before the first tick so short helper
                // runs never pay for maintenance at startup.
                let mut remaining = interval;
                while remaining > Duration::ZERO && !thread_stop.load(Ordering::SeqCst) {
                    let slice = remaining.min(Duration::from_millis(100));
                    thread::sleep(slice);
                    remaining = remaining.saturating_sub(slice);
                }
                if thread_stop.load(Ordering::SeqCst) {
                    break;
                }
                perform_metadata_maintenance(&bridge);
            }
        });
        Self {
            stop,
            handle: Some(handle),
        }
    }
}

impl Drop for MaintenanceGuard {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

/// Lowercase hexadecimal SHA-256 of `bytes`.
pub fn sha256_hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[cfg(unix)]
    #[test]
    fn heartbeat_reopens_after_atomic_replacement_but_job_reads_reject_it() {
        let dir = std::env::temp_dir().join(format!("heartbeat-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("primary");
        let next = dir.join("next");
        let replace_on_open = |path: &Path| {
            if next.exists() {
                fs::rename(&next, path)?;
            }
            open_read_nofollow(path)
        };
        fs::write(&path, b"old").unwrap();
        fs::write(&next, b"fresh").unwrap();
        assert_eq!(
            read_heartbeat(&path, replace_on_open).unwrap().unwrap(),
            b"fresh"
        );
        fs::write(&next, b"substitute").unwrap();
        let error = read_bounded(&path, CONTROL_LIMIT, 0, replace_on_open).unwrap_err();
        assert_eq!(error.code, "path_denied");
        fs::remove_file(path).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn analysis_worker_refuses_stale_pcm_and_extended_cancel() {
        let owner = Owner {
            instance_id: "1".repeat(32),
            session_id: "2".repeat(32),
            project_id: "3".repeat(32),
            job_id: format!("{}-{}", "1".repeat(32), "4".repeat(32)),
        };
        let mut message = ready_value(&owner);
        assert_eq!(previous_ready_owner(&message).unwrap(), owner);
        message["pcm_v1"] = json!({"kind":"memfd","fd":7});
        assert_eq!(
            previous_ready_owner(&message).unwrap_err().message,
            "Stale PCM readiness record."
        );
        message["event"] = json!("cancel");
        assert!(parse_owner_message(&message, "cancel", "cancel").is_err());
    }

    #[test]
    fn analysis_worker_sha256_matches_known_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn analysis_worker_golden_mono_vector() {
        let analysis = analyze_interleaved(&[-1.0, 0.5, 0.0, 1.0], 4, 1, 2).unwrap();
        assert_eq!(analysis.metrics[0].peak, 1.0);
        assert!((analysis.metrics[0].rms - 0.75).abs() < 1e-12);
        assert!((analysis.metrics[0].dc_offset - 0.125).abs() < 1e-12);
        assert_eq!(analysis.metrics[0].clipped_samples, 2);
        assert_eq!(
            analysis.waveform,
            [
                0x00, 0x00, 0x80, 0xbf, 0x00, 0x00, 0x00, 0x3f, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
                0x80, 0x3f
            ]
        );
        assert_eq!(
            sha256_hex(&analysis.waveform),
            "11704dc1bf03e8bf468d3c747d23a4d3c207cab9cce00ca44c8adc5040d4cd4f"
        );
    }

    #[test]
    fn analysis_worker_legacy_block_size_is_the_original_limit() {
        let capture = validate_capture(&json!({
            "protocol": 1,
            "event": "capture",
            "owner": {
                "instance_id": "11111111111111111111111111111111",
                "session_id": "22222222222222222222222222222222",
                "project_id": "33333333333333333333333333333333",
                "job_id": "11111111111111111111111111111111-44444444444444444444444444444444",
            },
            "mode": "legacy_inline",
            "encoding": "interleaved_f64le",
            "frames": 65_537,
            "sample_rate_hz": 48_000,
            "channels": 1,
            "bins": 128,
            "source": {
                "take_guid": "{a0000000-0000-0000-0000-000000000000}",
                "origin": "take_accessor_seconds",
            },
            "start_seconds": 0,
            "revision": "r1",
        }))
        .unwrap();
        assert_eq!(capture.max_block_frames(), 4_096);
        assert_eq!(capture.total_input_bytes(), 65_537 * 8);
    }

    #[test]
    fn analysis_worker_secure_lock_platform_contract() {
        assert_eq!(secure_lock_supported(), cfg!(any(unix, windows)));
    }

    #[test]
    fn analysis_worker_effective_deadlines_are_mode_specific() {
        let defaults = WorkerConfig::default();
        assert_eq!(
            defaults.effective_deadline(Mode::Artifact),
            ARTIFACT_DEADLINE
        );
        assert_eq!(
            defaults.effective_deadline(Mode::LegacyInline),
            LEGACY_INLINE_DEADLINE
        );
        assert_eq!(ARTIFACT_DEADLINE, Duration::from_secs(600));
        assert_eq!(LEGACY_INLINE_DEADLINE, Duration::from_secs(3600));

        let short = WorkerConfig {
            deadline: Duration::from_millis(125),
            ..WorkerConfig::default()
        };
        assert_eq!(
            short.effective_deadline(Mode::Artifact),
            Duration::from_millis(125)
        );
        assert_eq!(
            short.effective_deadline(Mode::LegacyInline),
            Duration::from_millis(125)
        );
    }
}

#[cfg(all(test, unix))]
mod unix_job_lock_tests {
    use super::{LOCK, acquire_unix_job_lock};
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn dropping_direct_lock_releases_it_while_a_duplicate_fd_remains_open() {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let directory =
            std::env::temp_dir().join(format!("job-lock-{}-{nonce}", std::process::id()));
        fs::create_dir(&directory).unwrap();

        let guard = acquire_unix_job_lock(&directory, None).unwrap();
        // Like a descriptor inherited across fork, this shares the open file description.
        let duplicate = guard.file.try_clone().unwrap();
        drop(guard);

        let reacquired = acquire_unix_job_lock(&directory, None);
        drop(duplicate);
        fs::remove_file(directory.join(LOCK)).unwrap();
        fs::remove_dir(&directory).unwrap();
        reacquired.expect("dropping the direct guard should release the lock");
    }
}
