//! ART-03 analysis worker contract, DSP golden vectors and protocol tests.
//!

use analysis_worker::{
    ARTIFACT_DEADLINE, LEGACY_INLINE_DEADLINE, Mode, WorkerConfig, WorkerError,
    analyze_interleaved, fixed_argv, parse_argv, run, run_with_config, sha256_hex,
    validate_capture,
};
#[cfg(unix)]
use artifacts::{ArtifactStore, Owner as StoreOwner, StoreConfig, SystemClock, VerifiedScope};
use serde_json::{Value, json};
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
#[cfg(unix)]
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const PROJECT: &str = "33333333333333333333333333333333";
const KEY: &str = "44444444444444444444444444444444";
const JOB: &str = "11111111111111111111111111111111-44444444444444444444444444444444";
const TAKE: &str = "{a0000000-0000-0000-0000-000000000000}";

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new() -> Self {
        Self::with_prefix("mcp-reaper-analysis-worker")
    }

    fn with_prefix(prefix: &str) -> Self {
        let counter = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!("{prefix}-{}-{counter}", std::process::id()));
        fs::create_dir_all(&path).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        }
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn owner() -> Value {
    json!({
        "instance_id": INSTANCE,
        "session_id": SESSION,
        "project_id": PROJECT,
        "job_id": JOB,
    })
}

fn capture(mode: &str, frames: u64, rate: u64, channels: u64, bins: u64) -> Value {
    json!({
        "protocol": 1,
        "event": "capture",
        "owner": owner(),
        "mode": mode,
        "encoding": "interleaved_f64le",
        "frames": frames,
        "sample_rate_hz": rate,
        "channels": channels,
        "bins": bins,
        "source": {
            "take_guid": TAKE,
            "origin": "take_accessor_seconds",
        },
        "start_seconds": 0,
        "revision": "r1",
    })
}

fn job_dir(bridge: &Path) -> PathBuf {
    bridge
        .join("instances")
        .join(INSTANCE)
        .join("artifact-workers-v1")
        .join(JOB)
}

fn setup(request: &Value) -> (TempDir, PathBuf) {
    let temp = TempDir::new();
    let bridge = temp.path().join("bridge");
    let directory = job_dir(&bridge);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(&directory)
            .unwrap();
    }
    #[cfg(not(unix))]
    fs::create_dir_all(&directory).unwrap();
    #[cfg(windows)]
    {
        // Integration fixtures start in the shared temp directory.  Give every
        // component the same current-user private DACL the bridge installs.
        for path in [
            bridge.clone(),
            bridge.join("instances"),
            bridge.join("instances").join(INSTANCE),
            bridge
                .join("instances")
                .join(INSTANCE)
                .join("artifact-workers-v1"),
            directory.clone(),
        ] {
            analysis_worker::windows_test_support::secure_directory(&path).unwrap();
        }
    }
    write_json(&directory.join("request.json"), request);
    write_heartbeat(&bridge, SESSION, 0);
    (temp, bridge)
}

fn heartbeat_path(bridge: &Path) -> PathBuf {
    bridge.join("instances").join(format!("{INSTANCE}.json"))
}

fn previous_heartbeat_path(bridge: &Path) -> PathBuf {
    heartbeat_path(bridge).with_extension("json.previous")
}

fn write_heartbeat(bridge: &Path, session: &str, age_ms: u64) {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    write_json(
        &heartbeat_path(bridge),
        &json!({
            "instance_id": INSTANCE,
            "session_id": session,
            "heartbeat_unix_ms": now.saturating_sub(age_ms),
            "reaper_version": "7.99",
            "bridge_version": "0.1.5",
            "process_id": "1",
            "process_start": "1",
        }),
    );
}

fn write_json(path: &Path, value: &Value) {
    // Control files are published atomically, matching the production writer.
    // A plain write lets an active worker observe a partial cancel/ready JSON
    // document and report `corrupt` instead of the intended protocol result.
    let mut temporary = path.as_os_str().to_os_string();
    temporary.push(".fixture.tmp");
    let temporary = PathBuf::from(temporary);
    fs::write(&temporary, serde_json::to_vec(value).unwrap()).unwrap();
    fs::rename(&temporary, path).unwrap();
}

fn samples_bytes(samples: &[f64]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(samples.len() * 8);
    for sample in samples {
        bytes.extend_from_slice(&sample.to_le_bytes());
    }
    bytes
}

fn write_block(directory: &Path, sequence: u64, samples: &[f64]) {
    let part = directory.join(format!("block-{sequence}.part"));
    let pcm = directory.join(format!("block-{sequence}.pcm"));
    fs::write(&part, samples_bytes(samples)).unwrap();
    fs::rename(part, pcm).unwrap();
}

fn write_sealed(directory: &Path, frames: u64, channels: u64) {
    write_json(
        &directory.join("sealed.json"),
        &json!({
            "protocol": 1,
            "event": "sealed",
            "owner": owner(),
            "byte_count": frames * channels * 8,
            "frame_count": frames,
        }),
    );
}

fn write_cancel(directory: &Path, owner: &Value) {
    write_json(
        &directory.join("cancel.json"),
        &json!({"protocol": 1, "event": "cancel", "owner": owner}),
    );
}

fn read_json(path: &Path) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

fn last_progress(directory: &Path) -> Value {
    read_json(&directory.join("progress.json"))
}

fn artifact_state(directory: &Path) -> Option<String> {
    let bytes = fs::read(directory.join("record.json")).ok()?;
    let value: Value = serde_json::from_slice(&bytes).ok()?;
    value
        .get("state")
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
}

fn wait_ready(directory: &Path) {
    let ready = directory.join("ready.json");
    let start = std::time::Instant::now();
    while !ready.exists() && start.elapsed() < Duration::from_secs(2) {
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(ready.exists(), "worker never published ready.json");
}

fn wait_block_consumed(directory: &Path) {
    let block = directory.join("block-0.pcm");
    let start = std::time::Instant::now();
    while block.exists() && start.elapsed() < Duration::from_secs(2) {
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(
        !block.exists(),
        "worker never acknowledged the capture block"
    );
}

fn assert_close(actual: f64, expected: f64) {
    assert!(
        (actual - expected).abs() <= 1e-12,
        "expected {expected}, got {actual}"
    );
}

#[test]
fn sha256_matches_known_vectors() {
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
fn default_worker_deadlines_match_the_lua_mode_bounds() {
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
    // Lua's omitted-deadline legacy safety bound is 3600 seconds, not 600.
    assert_eq!(LEGACY_INLINE_DEADLINE, Duration::from_secs(3600));

    let explicit = WorkerConfig {
        deadline: Duration::from_millis(175),
        ..WorkerConfig::default()
    };
    assert_eq!(
        explicit.effective_deadline(Mode::Artifact),
        Duration::from_millis(175)
    );
    assert_eq!(
        explicit.effective_deadline(Mode::LegacyInline),
        Duration::from_millis(175)
    );
}

#[test]
fn golden_mono_vector_matches_plan_expectations() {
    let analysis = analyze_interleaved(&[-1.0, 0.5, 0.0, 1.0], 4, 1, 2).unwrap();
    assert_eq!(analysis.metrics.len(), 1);
    let metric = &analysis.metrics[0];
    assert_eq!(metric.peak, 1.0);
    assert_close(metric.rms, 0.75);
    assert_close(metric.dc_offset, 0.125);
    assert_eq!(metric.clipped_samples, 2);
    assert_eq!(analysis.waveform, samples_f32(&[-1.0, 0.5, 0.0, 1.0]));
    assert_eq!(
        sha256_hex(&analysis.waveform),
        "11704dc1bf03e8bf468d3c747d23a4d3c207cab9cce00ca44c8adc5040d4cd4f"
    );
}

fn samples_f32(values: &[f64]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(values.len() * 4);
    for value in values {
        bytes.extend_from_slice(&(*value as f32).to_le_bytes());
    }
    bytes
}

#[test]
fn silence_and_clipping_are_distinct() {
    let silence = analyze_interleaved(&[0.0; 16], 16, 1, 1).unwrap();
    assert_eq!(silence.metrics[0].peak, 0.0);
    assert_eq!(silence.metrics[0].rms, 0.0);
    assert_eq!(silence.metrics[0].dc_offset, 0.0);
    assert_eq!(silence.metrics[0].clipped_samples, 0);
    assert_eq!(silence.waveform, samples_f32(&[0.0, 0.0]));

    let clipping = analyze_interleaved(&[-1.5, -1.0, 0.0, 1.5], 4, 1, 1).unwrap();
    assert_eq!(clipping.metrics[0].peak, 1.5);
    assert_close(clipping.metrics[0].rms, (5.5_f64 / 4.0).sqrt());
    assert_close(clipping.metrics[0].dc_offset, -0.25);
    assert_eq!(clipping.metrics[0].clipped_samples, 3);
    assert_eq!(clipping.waveform, samples_f32(&[-1.5, 1.5]));
}

#[test]
fn nondivisible_bins_and_multichannel_waveform_are_channel_major() {
    let samples = [
        -2.0, 10.0, // frame 0
        -1.0, 11.0, // frame 1
        0.0, 12.0, // frame 2
        1.0, 13.0, // frame 3
        2.0, 14.0, // frame 4
    ];
    let analysis = analyze_interleaved(&samples, 5, 2, 2).unwrap();
    assert_eq!(analysis.metrics.len(), 2);
    assert_eq!(analysis.metrics[0].peak, 2.0);
    assert_eq!(analysis.metrics[0].clipped_samples, 4);
    assert_eq!(analysis.metrics[1].peak, 14.0);
    assert_eq!(analysis.metrics[1].clipped_samples, 5);
    let expected = samples_f32(&[
        -2.0, 0.0, // channel 0, bin 0
        1.0, 2.0, // channel 0, bin 1
        10.0, 12.0, // channel 1, bin 0
        13.0, 14.0, // channel 1, bin 1
    ]);
    assert_eq!(analysis.waveform, expected);
}

#[test]
fn nonfinite_and_float32_overflow_inputs_are_rejected() {
    assert_eq!(
        analyze_interleaved(&[0.0, f64::NAN], 2, 1, 1)
            .unwrap_err()
            .code,
        "corrupt"
    );
    assert_eq!(
        analyze_interleaved(&[f64::INFINITY], 1, 1, 1)
            .unwrap_err()
            .code,
        "corrupt"
    );
    assert_eq!(
        analyze_interleaved(&[4.0e38], 1, 1, 1).unwrap_err().code,
        "corrupt"
    );
}

#[test]
fn capture_limits_and_modes_are_validated() {
    let artifact = validate_capture(&capture("artifact", 16, 48_000, 1, 1)).unwrap();
    assert_eq!(artifact.max_block_frames(), 1_024);
    assert_eq!(artifact.total_input_bytes(), 128);

    let eight_channels = validate_capture(&capture("artifact", 16, 48_000, 8, 1)).unwrap();
    assert_eq!(eight_channels.max_block_frames(), 512);

    assert_eq!(
        validate_capture(&capture("artifact", 8, 48_000, 1, 9))
            .unwrap_err()
            .code,
        "invalid_request"
    );
    assert_eq!(
        validate_capture(&capture("artifact", 33_554_432, 48_000, 2, 1))
            .unwrap_err()
            .code,
        "limit"
    );
    assert_eq!(
        validate_capture(&capture("artifact", 100, 7_999, 1, 1))
            .unwrap_err()
            .code,
        "invalid_request"
    );
    assert_eq!(
        validate_capture(&capture("legacy_inline", 65_537, 48_000, 1, 128))
            .unwrap()
            .effective_bins,
        128
    );
    let clamped = validate_capture(&capture("legacy_inline", 16, 48_000, 1, 128)).unwrap();
    assert_eq!(clamped.effective_bins, 16);
    assert_eq!(
        validate_capture(&capture("legacy_inline", 16, 48_000, 1, 257))
            .unwrap_err()
            .code,
        "invalid_request"
    );
    assert_eq!(
        validate_capture(&capture("legacy_inline", 8_000_001, 48_000, 1, 1))
            .unwrap_err()
            .code,
        "limit"
    );
    let mut unknown = capture("artifact", 16, 48_000, 1, 1);
    unknown["command"] = json!("arbitrary");
    assert_eq!(
        validate_capture(&unknown).unwrap_err().code,
        "invalid_request"
    );
    let mut version = capture("artifact", 16, 48_000, 1, 1);
    version["protocol"] = json!(2);
    assert_eq!(
        validate_capture(&version).unwrap_err().code,
        "invalid_request"
    );
}

#[test]
fn complete_capture_protocol_publishes_exact_waveform_and_metrics() {
    let (_temp, bridge) = setup(&capture("artifact", 6, 48_000, 1, 2));
    let directory = job_dir(&bridge);
    // Establish a three-frame exact block size, then a final block of three.
    write_block(&directory, 0, &[-1.0, 0.0, 0.5]);
    write_block(&directory, 1, &[0.0, 1.0, -1.0]);
    write_sealed(&directory, 6, 1);

    let outcome = run(&bridge, JOB).unwrap();
    assert_eq!(outcome.frames, 6);
    assert_eq!(outcome.channels, 1);
    assert_eq!(outcome.bins, 2);
    assert_eq!(outcome.waveform_bytes, 16);
    assert_close(outcome.metrics[0].peak, 1.0);
    assert_close(outcome.metrics[0].rms, (3.25_f64 / 6.0).sqrt());
    assert_close(outcome.metrics[0].dc_offset, (-0.5_f64) / 6.0);
    assert_eq!(outcome.metrics[0].clipped_samples, 3);

    assert!(directory.join("ready.json").is_file());
    assert!(directory.join("finished.json").is_file());
    assert!(!directory.join("error.json").exists());
    assert!(!directory.join("block-0.pcm").exists());
    assert!(!directory.join("block-1.pcm").exists());
    assert_eq!(
        fs::metadata(directory.join("input.part")).unwrap().len(),
        48
    );
    let waveform = fs::read(directory.join("waveform.part")).unwrap();
    assert_eq!(waveform.len(), 16);
    assert_eq!(sha256_hex(&waveform), outcome.sha256);

    let finished = read_json(&directory.join("finished.json"));
    assert_eq!(finished["event"], "finished");
    assert_eq!(finished["owner"], owner());
    assert_eq!(finished["byte_count"], 16);
    assert_eq!(finished["sha256"], outcome.sha256);
    assert_eq!(finished["metrics"][0]["peak"], 1.0);
    assert_eq!(last_progress(&directory)["frame_count"], 6);
    assert_eq!(last_progress(&directory)["event"], "progress");

    // Re-running a completed worker is idempotent.
    let again = run(&bridge, JOB).unwrap();
    assert_eq!(again.sha256, outcome.sha256);
    assert_eq!(again.metrics, outcome.metrics);
}

#[test]
fn assembled_input_cannot_substitute_samples_by_name() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let worker = std::thread::spawn(move || {
        let config = WorkerConfig {
            deadline: Duration::from_secs(5),
            ..WorkerConfig::default()
        };
        run_with_config(&bridge, JOB, &config)
    });
    wait_ready(&directory);
    write_block(&directory, 0, &[0.25, -0.5]);
    wait_block_consumed(&directory);

    let input = directory.join("input.part");
    let moved = directory.join("moved.part");
    #[cfg(windows)]
    {
        assert!(fs::rename(&input, &moved).is_err());
        assert!(fs::OpenOptions::new().write(true).open(&input).is_err());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::rename(&input, &moved).unwrap();
        fs::write(&input, samples_bytes(&[1.0, 1.0])).unwrap();
        fs::set_permissions(&input, fs::Permissions::from_mode(0o600)).unwrap();
    }
    write_sealed(&directory, 2, 1);
    let outcome = worker.join().unwrap().unwrap();
    assert_close(outcome.metrics[0].peak, 0.5);
    assert_eq!(
        fs::read(directory.join("waveform.part")).unwrap(),
        samples_f32(&[-0.5, 0.25])
    );
}

#[cfg(unix)]
#[test]
fn same_size_write_through_input_alias_is_detected_before_publication() {
    let (temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let worker = std::thread::spawn(move || {
        let config = WorkerConfig {
            deadline: Duration::from_secs(5),
            ..WorkerConfig::default()
        };
        run_with_config(&bridge, JOB, &config)
    });
    wait_ready(&directory);
    write_block(&directory, 0, &[0.25, -0.5]);
    wait_block_consumed(&directory);

    let changed = samples_bytes(&[1.0, 1.0]);
    let alias = temp.path().join("input-alias");
    fs::hard_link(directory.join("input.part"), &alias).unwrap();
    fs::write(&alias, &changed).unwrap();
    write_sealed(&directory, 2, 1);

    let error = worker.join().unwrap().unwrap_err();
    assert_eq!(error.code, "corrupt");
    assert!(error.message.contains("samples changed"), "{error}");
    assert!(!directory.join("finished.json").exists());
    assert!(!directory.join("waveform.part").exists());
    assert_eq!(fs::read(alias).unwrap(), changed);
}

#[test]
fn legacy_mode_clamps_bins_and_uses_its_existing_precision() {
    let (_temp, bridge) = setup(&capture("legacy_inline", 5, 44_100, 1, 128));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &[-1.0, 0.5, 0.0, 1.0, 0.0]);
    write_sealed(&directory, 5, 1);

    let outcome = run(&bridge, JOB).unwrap();
    assert_eq!(outcome.bins, 5);
    assert_eq!(outcome.waveform_bytes, 40);
    assert_close(outcome.metrics[0].rms, (2.25_f64 / 5.0).sqrt());
    assert_close(outcome.metrics[0].dc_offset, 0.5 / 5.0);
    assert_eq!(outcome.metrics[0].clipped_samples, 2);
    assert_eq!(
        read_json(&directory.join("finished.json"))["byte_count"],
        40
    );
}

#[test]
fn legacy_uses_the_exact_planned_block_size() {
    // Legacy frames use min(4096, floor(8192/channels)); only the final block
    // may be shorter.
    let (_temp, bridge) = setup(&capture("legacy_inline", 5_000, 48_000, 1, 128));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &vec![0.0; 4_096]);
    write_block(&directory, 1, &vec![0.0; 904]);
    write_sealed(&directory, 5_000, 1);
    let outcome = run(&bridge, JOB).unwrap();
    assert_eq!(outcome.frames, 5_000);
    assert_eq!(outcome.bins, 128);
    assert_eq!(outcome.waveform_bytes, 1_024);
}

#[test]
fn legacy_rejects_a_schema_lenient_smaller_block_mode() {
    let (_temp, bridge) = setup(&capture("legacy_inline", 5_000, 48_000, 1, 128));
    let directory = job_dir(&bridge);
    // The shared artifact buffer is not a valid legacy capture mode.
    write_block(&directory, 0, &vec![0.0; 1_024]);
    write_sealed(&directory, 5_000, 1);
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "corrupt");
    assert!(!directory.join("finished.json").exists());
    assert_eq!(read_json(&directory.join("error.json"))["code"], "corrupt");
}

#[test]
fn internal_cli_invocation_round_trips_the_fixed_argv() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 2));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &[-1.0, 0.5, 0.0, 1.0]);
    write_sealed(&directory, 4, 1);

    let status = std::process::Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("artifact-worker")
        .arg("--bridge-dir")
        .arg(&bridge)
        .arg("--job-id")
        .arg(JOB)
        .status()
        .unwrap();
    assert!(status.success());
    let finished = read_json(&directory.join("finished.json"));
    assert_eq!(finished["event"], "finished");
    assert_eq!(finished["byte_count"], 16);
    assert_eq!(
        finished["sha256"],
        "11704dc1bf03e8bf468d3c747d23a4d3c207cab9cce00ca44c8adc5040d4cd4f"
    );
}

#[cfg(windows)]
fn supervised_worker_command(bridge: &Path) -> std::process::Command {
    let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_mcp-reaper"));
    command.args(fixed_argv(bridge, JOB)).arg("--supervised");
    command
}

#[cfg(windows)]
#[test]
fn windows_supervised_cli_preserves_staging_until_owner_cleanup() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let mut worker = supervised_worker_command(&bridge).spawn().unwrap();
    wait_ready(&directory);
    let captured = [0.25, -0.5];
    write_block(&directory, 0, &captured);
    wait_block_consumed(&directory);
    let pending = directory.join("block-1.part");
    fs::write(&pending, b"pending block").unwrap();
    write_cancel(&directory, &owner());
    assert!(!worker.wait().unwrap().success());

    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "cancelled"
    );
    assert_eq!(
        fs::read(directory.join("input.part")).unwrap(),
        samples_bytes(&captured)
    );
    assert_eq!(fs::read(pending).unwrap(), b"pending block");
    assert!(directory.join(".worker.lock").is_file());
    assert!(!directory.join("finished.json").exists());
    fs::remove_dir_all(&directory).unwrap();
    assert!(!directory.exists());
}

#[cfg(windows)]
#[test]
fn windows_supervised_cli_rejects_contested_input_without_resetting_staging() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let input = directory.join("input.part");
    let staging = directory.join(".waveform.part.tmp");
    fs::write(&input, b"previous capture").unwrap();
    fs::write(&staging, b"previous staging").unwrap();

    let output = supervised_worker_command(&bridge).output().unwrap();
    assert!(!output.status.success());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "worker_unavailable"
    );
    assert_eq!(fs::read(input).unwrap(), b"previous capture");
    assert_eq!(fs::read(staging).unwrap(), b"previous staging");
    assert!(!directory.join("ready.json").exists());
}

#[cfg(windows)]
#[test]
fn windows_lua_settles_and_removes_rust_worker_outputs() {
    use std::process::Command;

    let lua = std::env::var_os("MCP_REAPER_LUA").or_else(|| {
        ["lua", "lua5.4", "lua54", "lua5.3"]
            .into_iter()
            .find(|name| Command::new(name).arg("-v").output().is_ok())
            .map(OsString::from)
    });
    let Some(lua) = lua else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };

    // Leave room under the Windows PowerShell path limit for the full cleanup
    // marker name; this fixture tests ACL interoperability.
    let temp = TempDir::with_prefix("mr-acl");
    let bridge = temp.path();
    analysis_worker::windows_test_support::secure_directory(bridge).unwrap();
    // Let Rust create the missing private directories and its actual lock.
    // The following supervised run reuses them after provision of the request.
    assert_eq!(run(bridge, JOB).unwrap_err().code, "unavailable");
    let directory = job_dir(bridge);
    write_json(
        &directory.join("request.json"),
        &capture("artifact", 2, 48_000, 1, 1),
    );
    write_heartbeat(bridge, SESSION, 0);
    write_block(&directory, 0, &[0.25, -0.5]);
    write_sealed(&directory, 2, 1);
    let worker = supervised_worker_command(bridge).output().unwrap();
    assert!(
        worker.status.success(),
        "{}",
        String::from_utf8_lossy(&worker.stderr)
    );
    for name in [
        ".worker.lock",
        "ready.json",
        "progress.json",
        "input.part",
        "waveform.part",
        "finished.json",
    ] {
        assert!(directory.join(name).is_file(), "{name}");
    }

    let root = Path::new(env!("MCP_REAPER_ROOT"));
    let result = Command::new(lua)
        .arg("tests/fixtures/analysis-worker-windows-cleanup.lua")
        .current_dir(root)
        .env("MCP_REAPER_ROOT", root)
        .env("MCP_REAPER_TEST_SPOOL", bridge)
        .env("MCP_REAPER_TEST_INSTANCE", INSTANCE)
        .env("MCP_REAPER_TEST_SESSION", SESSION)
        .env("MCP_REAPER_TEST_PROJECT", PROJECT)
        .env("MCP_REAPER_TEST_JOB", JOB)
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "Lua worker settlement failed:\n{}\n{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(!directory.exists());
}

#[test]
fn direct_retry_preserves_finished_result_when_either_file_is_inaccessible() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &[-0.5, 0.75]);
    write_sealed(&directory, 2, 1);
    let setup_config = WorkerConfig {
        session_heartbeat_timeout: Duration::from_secs(120),
        ..WorkerConfig::default()
    };
    let outcome = run_with_config(&bridge, JOB, &setup_config).unwrap();
    let snapshot = || {
        ["finished.json", "waveform.part", "input.part"]
            .map(|name| fs::read(directory.join(name)).unwrap())
    };
    let original = snapshot();
    for name in ["finished.json", "waveform.part"] {
        let path = directory.join(name);
        #[cfg(windows)]
        let guard = {
            use std::os::windows::fs::OpenOptionsExt;
            // Deny reads but allow deletion so the lock cannot mask a cleanup bug.
            fs::OpenOptions::new()
                .read(true)
                .share_mode(4) // FILE_SHARE_DELETE
                .open(&path)
                .unwrap()
        };
        #[cfg(unix)]
        {
            fs::rename(&path, directory.join("saved")).unwrap();
            std::os::unix::fs::symlink("saved", &path).unwrap();
        }
        let error = run(&bridge, JOB).unwrap_err();
        assert!(
            matches!(error.code, "io" | "path_denied"),
            "{name}: {error}"
        );
        #[cfg(windows)]
        drop(guard);
        #[cfg(unix)]
        fs::rename(directory.join("saved"), &path).unwrap();

        assert!(!directory.join("error.json").exists(), "{name}");
        assert_eq!(snapshot(), original, "{name}");
        assert_eq!(run(&bridge, JOB).unwrap().sha256, outcome.sha256);
    }
}

#[test]
fn direct_retry_resets_staging_before_publishing_a_new_capture() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let input = directory.join("input.part");
    let stale = directory.join(".progress.json.tmp");
    fs::write(&input, b"previous capture").unwrap();
    fs::write(&stale, b"previous staging").unwrap();
    let captured = [0.25, -0.5];
    write_block(&directory, 0, &captured);
    write_sealed(&directory, 2, 1);

    assert_eq!(run(&bridge, JOB).unwrap().frames, 2);
    assert_eq!(fs::read(input).unwrap(), samples_bytes(&captured));
    assert!(!stale.exists());
    assert!(directory.join("finished.json").exists());
}

#[cfg(unix)]
#[test]
fn supervised_worker_retains_the_launchers_lock_and_staging_until_exit() {
    use std::fs::OpenOptions;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::OpenOptionsExt;
    use std::os::unix::process::CommandExt;
    use std::process::Command;

    let (_temp, bridge) = setup(&capture("artifact", 3072, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(directory.join(".worker.lock"))
        .unwrap();
    let descriptor = lock.as_raw_fd();
    assert_eq!(
        unsafe { libc::flock(descriptor, libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    let mut command = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"));
    command
        .args(fixed_argv(&bridge, JOB))
        .args(["--lock-fd", &descriptor.to_string()]);
    // Rust-created descriptors are close-on-exec. Retain the launcher's exact
    // open description in the child, matching the production supervisor.
    unsafe {
        command.pre_exec(move || {
            if libc::fcntl(descriptor, libc::F_SETFD, 0) < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = command.spawn().unwrap();
    wait_ready(&directory);
    use std::os::unix::fs::PermissionsExt;
    for sequence in 0..2 {
        let slot = directory.join(format!("block-{sequence}.part"));
        assert_eq!(slot.metadata().unwrap().permissions().mode() & 0o777, 0o600);
    }
    assert!(!directory.join("block-2.part").exists());
    write_block(&directory, 0, &[0.; 1024]);
    wait_block_consumed(&directory);
    assert!(directory.join("block-2.part").is_file());
    write_cancel(&directory, &owner());
    assert!(!child.wait().unwrap().success());
    assert!(directory.join("input.part").is_file());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "cancelled"
    );
    assert_eq!(run(&bridge, JOB).unwrap_err().code, "worker_unavailable");
    drop(lock);
    assert_eq!(run(&bridge, JOB).unwrap_err().code, "cancelled");
}

#[cfg(unix)]
#[test]
#[ignore = "requires Lua, Python and a binary built from the current source tree"]
fn provisioned_worker_admission_and_lifecycle_on_the_offline_host() {
    use std::process::{Command, Stdio};
    use std::sync::atomic::AtomicBool;
    use std::thread;
    use std::time::Instant;

    let temp = TempDir::new();
    let scratch = temp.path().canonicalize().unwrap();
    let resource = scratch.join("private analysis resource");
    fs::create_dir(&resource).unwrap();
    let root = Path::new(env!("MCP_REAPER_ROOT"));
    let binary = env!("CARGO_BIN_EXE_mcp-reaper");
    let build = Command::new(binary).arg("build-info").output().unwrap();
    assert!(build.status.success());
    let build: Value = serde_json::from_slice(&build.stdout).unwrap();
    let install = Command::new("python3")
        .arg(root.join("scripts/install-bridge.py"))
        .arg("provision-worker")
        .arg("--resource-dir")
        .arg(&resource)
        .arg("--bridge-dir")
        .arg(root.join("bridge"))
        .arg("--source-root")
        .arg(root)
        .arg("--binary")
        .arg(binary)
        .arg("--version")
        .arg(build["version"].as_str().unwrap())
        .arg("--target")
        .arg(build["target"].as_str().unwrap())
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .unwrap();
    assert!(
        install.status.success(),
        "Production provisioning failed:\n{}\n{}",
        String::from_utf8_lossy(&install.stdout),
        String::from_utf8_lossy(&install.stderr)
    );

    let clock = scratch.join("test-clock");
    let clock_part = scratch.join("test-clock.part");
    fs::write(&clock, "0").unwrap();
    let stop = AtomicBool::new(false);
    thread::scope(|scope| {
        scope.spawn(|| {
            let started = Instant::now();
            while !stop.load(Ordering::Acquire) {
                fs::write(&clock_part, started.elapsed().as_secs_f64().to_string()).unwrap();
                fs::rename(&clock_part, &clock).unwrap();
                thread::sleep(Duration::from_millis(1));
            }
        });
        let host_os = if cfg!(target_os = "macos") {
            "macOS"
        } else {
            "Linux"
        };
        let lua = std::env::var_os("MCP_REAPER_ANALYSIS_LUA").unwrap_or_else(|| "lua".into());
        let result = Command::new(lua)
            .arg(root.join("tests/analysis_offline.lua"))
            .arg("--provisioned")
            .arg(&resource)
            .arg(&scratch)
            .arg(&clock)
            .arg(host_os)
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .spawn();
        let result = result.map(|mut child| {
            let watchdog = Instant::now() + Duration::from_secs(90);
            loop {
                if let Some(status) = child.try_wait().unwrap() {
                    break Some(status);
                }
                if Instant::now() >= watchdog {
                    child.kill().unwrap();
                    child.wait().unwrap();
                    break None;
                }
                thread::sleep(Duration::from_millis(20));
            }
        });
        stop.store(true, Ordering::Release);
        let status = result.unwrap().expect("offline analysis fixture timed out");
        assert!(status.success(), "offline analysis fixture exited {status}");
    });
}

#[test]
fn cancellation_before_capture_writes_terminal_error_and_cleans_staging() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &[0.0; 8]);
    write_cancel(&directory, &owner());

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "cancelled");
    let recorded = read_json(&directory.join("error.json"));
    assert_eq!(recorded["event"], "error");
    assert_eq!(recorded["code"], "cancelled");
    assert_eq!(recorded["owner"], owner());
    assert!(!directory.join("finished.json").exists());
    assert!(!directory.join("waveform.part").exists());
    assert!(!directory.join("input.part").exists());
    assert!(!directory.join("block-0.pcm").exists());
}

#[test]
fn elapsed_deadline_is_enforced_without_a_sealed_capture() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_millis(150),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let error = run_with_config(&bridge, JOB, &config).unwrap_err();
    assert_eq!(error.code, "deadline");
    assert_eq!(read_json(&directory.join("error.json"))["code"], "deadline");
    assert!(!directory.join("finished.json").exists());
}

#[test]
fn explicit_short_deadline_applies_to_legacy_inline_mode() {
    let (_temp, bridge) = setup(&capture("legacy_inline", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_millis(150),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let error = run_with_config(&bridge, JOB, &config).unwrap_err();
    assert_eq!(error.code, "deadline");
    assert_eq!(read_json(&directory.join("error.json"))["code"], "deadline");
    assert!(!directory.join("finished.json").exists());
}

#[test]
fn short_sealed_and_partial_blocks_are_corrupt() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &[0.0, 1.0]);
    write_sealed(&directory, 4, 1);
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "corrupt");
    assert_eq!(read_json(&directory.join("error.json"))["code"], "corrupt");

    let (_temp, bridge) = setup(&capture("artifact", 1, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    fs::write(directory.join("block-0.pcm"), [0_u8; 9]).unwrap();
    write_sealed(&directory, 1, 1);
    assert_eq!(run(&bridge, JOB).unwrap_err().code, "corrupt");
}

#[test]
fn oversized_control_file_and_block_are_bounded() {
    let (temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    fs::write(directory.join("request.json"), vec![b' '; 16 * 1024 + 1]).unwrap();
    assert_eq!(run(&bridge, JOB).unwrap_err().code, "limit");
    drop(temp);

    let (_temp, bridge) = setup(&capture("artifact", 1_025, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_block(&directory, 0, &vec![0.0; 1_025]);
    write_sealed(&directory, 1_025, 1);
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "limit");
}

#[test]
fn foreign_cancel_owner_is_rejected() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let mut foreign = owner();
    foreign["session_id"] = json!("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
    write_cancel(&directory, &foreign);
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "corrupt");
    assert_eq!(read_json(&directory.join("error.json"))["code"], "corrupt");
}

#[test]
fn stale_session_heartbeat_reports_worker_lost() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_heartbeat(&bridge, SESSION, 20_000);
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "worker_lost");
    assert!(!directory.join("ready.json").exists());
    assert!(!directory.join("finished.json").exists());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "worker_lost"
    );
}

#[test]
fn missing_owner_heartbeat_fails_closed_before_ready() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    fs::remove_file(heartbeat_path(&bridge)).unwrap();

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "worker_lost");
    assert!(!directory.join("ready.json").exists());
    assert!(!directory.join("finished.json").exists());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "worker_lost"
    );
}

#[cfg(windows)]
#[test]
fn previous_owner_heartbeat_covers_manifest_publication_gap() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    fs::rename(heartbeat_path(&bridge), previous_heartbeat_path(&bridge)).unwrap();
    write_block(&directory, 0, &[0.25, -0.5]);
    write_sealed(&directory, 2, 1);

    assert_eq!(run(&bridge, JOB).unwrap().frames, 2);
    assert!(directory.join("finished.json").exists());
}

#[cfg(unix)]
#[test]
fn missing_unix_primary_heartbeat_is_lost_even_with_fresh_matching_backup() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    fs::rename(heartbeat_path(&bridge), previous_heartbeat_path(&bridge)).unwrap();
    assert_eq!(run(&bridge, JOB).unwrap_err().code, "worker_lost");
    assert!(!directory.join("ready.json").exists());
    assert!(!directory.join("finished.json").exists());
}

#[test]
fn primary_owner_heartbeat_overrides_previous_even_when_changed_or_stopped() {
    for (session, stopped) in [("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", false), (SESSION, true)] {
        let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
        let directory = job_dir(&bridge);
        let primary = heartbeat_path(&bridge);
        fs::rename(&primary, previous_heartbeat_path(&bridge)).unwrap();
        write_heartbeat(&bridge, session, 0);
        if stopped {
            let mut heartbeat = read_json(&primary);
            heartbeat["heartbeat_unix_ms"] = json!(0);
            write_json(&primary, &heartbeat);
        }

        assert_eq!(run(&bridge, JOB).unwrap_err().code, "worker_lost");
        assert!(!directory.join("ready.json").exists());
        assert!(!directory.join("finished.json").exists());
    }
}

#[cfg(windows)]
#[test]
fn previous_owner_heartbeat_must_still_be_current_and_match() {
    for (session, age_ms) in [("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 0), (SESSION, 20_000)] {
        let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
        write_heartbeat(&bridge, session, age_ms);
        fs::rename(heartbeat_path(&bridge), previous_heartbeat_path(&bridge)).unwrap();
        assert_eq!(run(&bridge, JOB).unwrap_err().code, "worker_lost");
        assert!(!job_dir(&bridge).join("ready.json").exists());
    }
}

#[test]
fn deleted_owner_heartbeat_during_capture_is_worker_lost() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_secs(5),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let bridge_clone = bridge.clone();
    let worker = std::thread::spawn(move || run_with_config(&bridge_clone, JOB, &config));
    wait_ready(&directory);
    fs::remove_file(heartbeat_path(&bridge)).unwrap();

    let error = worker.join().unwrap().unwrap_err();
    assert_eq!(error.code, "worker_lost");
    assert!(!directory.join("finished.json").exists());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "worker_lost"
    );
}

#[test]
fn replaced_owner_session_during_capture_is_worker_lost() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_secs(5),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let bridge_clone = bridge.clone();
    let worker = std::thread::spawn(move || run_with_config(&bridge_clone, JOB, &config));
    wait_ready(&directory);
    write_heartbeat(&bridge, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 0);

    let error = worker.join().unwrap().unwrap_err();
    assert_eq!(error.code, "worker_lost");
    assert!(!directory.join("finished.json").exists());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "worker_lost"
    );
}

#[test]
fn unknown_ready_properties_are_rejected_without_finishing() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_json(
        &directory.join("ready.json"),
        &json!({
            "protocol": 1,
            "event": "ready",
            "owner": owner(),
            "command": "arbitrary",
        }),
    );

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "invalid_request");
    assert!(!directory.join("finished.json").exists());
    assert!(directory.join("error.json").is_file());
}

#[test]
fn unknown_finished_properties_are_rejected_and_removed() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    write_json(
        &directory.join("finished.json"),
        &json!({
            "protocol": 1,
            "event": "finished",
            "owner": owner(),
            "byte_count": 8,
            "sha256": "af5570f5a1810b7af78caf4bc70a660f0df51e42baf91d4de5b2328de0e83dfc",
            "metrics": [{"peak": 0, "rms": 0, "dc_offset": 0, "clipped_samples": 0}],
            "command": "arbitrary",
        }),
    );

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "invalid_request");
    assert!(!directory.join("finished.json").exists());
    assert_eq!(
        read_json(&directory.join("error.json"))["code"],
        "invalid_request"
    );
}

#[test]
fn finished_metrics_must_match_the_capture_channel_count() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 2, 1));
    let directory = job_dir(&bridge);
    let waveform = vec![0_u8; 16];
    fs::write(directory.join("waveform.part"), &waveform).unwrap();
    write_json(
        &directory.join("finished.json"),
        &json!({
            "protocol": 1,
            "event": "finished",
            "owner": owner(),
            "byte_count": 16,
            "sha256": sha256_hex(&waveform),
            "metrics": [{"peak": 0, "rms": 0, "dc_offset": 0, "clipped_samples": 0}],
        }),
    );

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "corrupt");
    assert!(!directory.join("finished.json").exists());
    assert_eq!(read_json(&directory.join("error.json"))["code"], "corrupt");
}

#[cfg(unix)]
#[test]
fn active_helper_metadata_maintenance_expires_ready_artifact_and_pins_unknown_files() {
    use std::os::unix::fs::PermissionsExt;

    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    fs::set_permissions(&bridge, fs::Permissions::from_mode(0o700)).unwrap();
    let scope = VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap();
    let artifact_owner = StoreOwner::new(
        INSTANCE,
        SESSION,
        PROJECT,
        format!("{INSTANCE}-{}", "a".repeat(32)),
    )
    .unwrap();
    let store = ArtifactStore::open_with(
        &bridge,
        scope,
        StoreConfig {
            retention_ms: 1,
            ..StoreConfig::default()
        },
        Arc::new(SystemClock),
    )
    .unwrap();
    let artifact = store
        .commit(
            &artifact_owner,
            json!({"kind": "binary", "media_type": "application/octet-stream"}),
            b"x",
        )
        .unwrap();
    let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
    drop(store);
    std::thread::sleep(Duration::from_millis(20));

    let artifacts_root = bridge.join("instances").join(INSTANCE).join("artifacts-v1");
    let artifact_directory = artifacts_root.join(&artifact_id);
    let unknown = artifacts_root.join("unknown.keep");
    fs::write(&unknown, b"pinned").unwrap();
    assert_eq!(
        artifact_state(&artifact_directory).as_deref(),
        Some("ready")
    );

    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_secs(2),
        heartbeat_interval: Duration::from_millis(50),
        poll_interval: Duration::from_millis(10),
        maintenance_interval: Duration::from_millis(50),
        ..WorkerConfig::default()
    };
    let bridge_clone = bridge.clone();
    let worker = std::thread::spawn(move || run_with_config(&bridge_clone, JOB, &config));
    wait_ready(&directory);

    let deadline = std::time::Instant::now() + Duration::from_secs(2);
    loop {
        match artifact_state(&artifact_directory) {
            None => break,
            Some(state) if state != "ready" => break,
            Some(_) if std::time::Instant::now() >= deadline => {
                panic!("active helper maintenance did not expire the ready artifact")
            }
            Some(_) => std::thread::sleep(Duration::from_millis(20)),
        }
    }
    assert!(
        unknown.is_file(),
        "metadata maintenance removed an unknown pinned file"
    );

    write_cancel(&directory, &owner());
    let error = worker.join().unwrap().unwrap_err();
    assert_eq!(
        error.code, "cancelled",
        "worker returned {}: {}",
        error.code, error.message
    );
    assert!(
        unknown.is_file(),
        "unknown pinned file disappeared after shutdown"
    );

    // The owned maintenance thread must stop with the helper.  A ready artifact
    // created after helper exit stays ready beyond the injected cadence.
    let scope = VerifiedScope::new(INSTANCE, SESSION, PROJECT).unwrap();
    let owner = StoreOwner::new(
        INSTANCE,
        SESSION,
        PROJECT,
        format!("{INSTANCE}-{}", "b".repeat(32)),
    )
    .unwrap();
    let store = ArtifactStore::open_with(
        &bridge,
        scope,
        StoreConfig {
            retention_ms: 1,
            ..StoreConfig::default()
        },
        Arc::new(SystemClock),
    )
    .unwrap();
    let later = store
        .commit(
            &owner,
            json!({"kind": "binary", "media_type": "application/octet-stream"}),
            b"y",
        )
        .unwrap();
    let later_directory = artifacts_root.join(later["artifact_id"].as_str().unwrap());
    drop(store);
    std::thread::sleep(Duration::from_millis(20));
    assert_eq!(artifact_state(&later_directory).as_deref(), Some("ready"));
    std::thread::sleep(Duration::from_millis(150));
    assert_eq!(
        artifact_state(&later_directory).as_deref(),
        Some("ready"),
        "maintenance continued after the helper exited"
    );
}

#[test]
fn secure_lock_platform_contract_is_explicit_and_matches_supported_targets() {
    assert_eq!(
        analysis_worker::secure_lock_supported(),
        cfg!(any(unix, windows))
    );
    #[cfg(not(any(unix, windows)))]
    {
        let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
        let directory = job_dir(&bridge);
        let error = run(&bridge, JOB).unwrap_err();
        assert_eq!(error.code, "worker_unavailable");
        assert!(!directory.join("finished.json").exists());
    }
}

#[test]
fn exclusive_job_lock_rejects_a_second_worker() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_millis(600),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let bridge_clone = bridge.clone();
    let first = std::thread::spawn(move || run_with_config(&bridge_clone, JOB, &config));
    let ready = directory.join("ready.json");
    let start = std::time::Instant::now();
    while !ready.exists() && start.elapsed() < Duration::from_secs(2) {
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(ready.exists(), "first worker never published ready.json");
    let second = run(&bridge, JOB).unwrap_err();
    assert_eq!(second.code, "worker_unavailable");
    assert_eq!(first.join().unwrap().unwrap_err().code, "deadline");
}

#[cfg(unix)]
#[test]
fn symlinked_request_is_denied_without_touching_the_target() {
    use std::os::unix::fs::symlink;

    let (temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let target = temp.path().join("outside-request.json");
    let target_bytes = serde_json::to_vec(&capture("artifact", 8, 48_000, 1, 1)).unwrap();
    fs::write(&target, &target_bytes).unwrap();
    fs::remove_file(directory.join("request.json")).unwrap();
    symlink(&target, directory.join("request.json")).unwrap();

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "path_denied");
    assert_eq!(fs::read(&target).unwrap(), target_bytes);
}

#[test]
fn fixed_argv_round_trips_spaces_and_unicode_and_rejects_unknown_arguments() {
    let bridge = if cfg!(windows) {
        PathBuf::from(r"C:\Bridge with spaces\分析")
    } else {
        PathBuf::from("/tmp/Bridge with spaces/分析")
    };
    let argv = fixed_argv(&bridge, JOB);
    let parsed = parse_argv(argv.clone()).unwrap();
    assert_eq!(parsed.bridge_dir, bridge);
    assert_eq!(parsed.job_id, JOB);
    assert!(!parsed.supervised);
    let mut supervised = argv.clone();
    supervised.push(OsString::from("--supervised"));
    let parsed = parse_argv(supervised.clone()).unwrap();
    assert!(parsed.supervised);
    assert!(parsed.inherited_lock.is_none());
    supervised.push(OsString::from("--supervised"));
    assert!(parse_argv(supervised).is_err());
    let mut inherited = argv.clone();
    inherited.extend([OsString::from("--lock-fd"), OsString::from("3")]);
    let parsed = parse_argv(inherited).unwrap();
    assert!(parsed.supervised);
    assert_eq!(parsed.inherited_lock, Some(3));

    let mut arbitrary = argv;
    arbitrary.push(OsString::from("--command"));
    arbitrary.push(OsString::from("rm"));
    assert!(parse_argv(arbitrary).is_err());
    assert!(parse_argv([OsString::from("other")]).is_err());
    assert!(
        parse_argv([
            OsString::from("artifact-worker"),
            OsString::from("--bridge-dir"),
            OsString::from("relative"),
            OsString::from("--job-id"),
            OsString::from(JOB),
        ])
        .is_err()
    );
    assert!(
        parse_argv([
            OsString::from("artifact-worker"),
            OsString::from("--bridge-dir"),
            OsString::from("/tmp"),
            OsString::from("--job-id"),
            OsString::from("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"),
        ])
        .is_err()
    );
}

#[cfg(windows)]
fn make_junction(link: &Path, target: &Path) {
    let status = std::process::Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .arg(link)
        .arg(target)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .unwrap();
    assert!(status.success(), "could not create a test junction");
}

#[cfg(windows)]
#[test]
fn windows_reparse_point_in_the_job_path_is_denied() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let instance = bridge.join("instances").join(INSTANCE);
    let artifact_root = instance.join("artifact-workers-v1");
    let target = instance.join("artifact-workers-v1.real");
    fs::rename(&artifact_root, &target).unwrap();
    make_junction(&artifact_root, &target);
    analysis_worker::windows_test_support::secure_directory(&instance).unwrap();

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "path_denied", "{}", error.message);
    assert!(!job_dir(&bridge).join("finished.json").exists());
}

#[cfg(windows)]
#[test]
fn windows_broadened_job_acl_is_denied() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let status = std::process::Command::new("icacls")
        .arg(&directory)
        .arg("/grant")
        .arg("*S-1-1-0:(OI)(CI)F")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .unwrap();
    assert!(status.success(), "could not broaden the test job ACL");

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "path_denied", "{}", error.message);
    assert!(!directory.join("finished.json").exists());
}

#[cfg(windows)]
#[test]
fn windows_hardlinked_request_is_denied() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let target = directory.join("target.json");
    fs::write(
        &target,
        serde_json::to_vec(&capture("artifact", 4, 48_000, 1, 1)).unwrap(),
    )
    .unwrap();
    fs::remove_file(directory.join("request.json")).unwrap();
    fs::hard_link(&target, directory.join("request.json")).unwrap();

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "path_denied", "{}", error.message);
    assert!(!directory.join("finished.json").exists());
}

#[cfg(windows)]
#[test]
fn windows_worker_checks_the_trustee_of_a_callback_read_ace() {
    for current_user in [true, false] {
        let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
        let directory = job_dir(&bridge);
        analysis_worker::windows_test_support::add_callback_read_ace(
            &directory.join("request.json"),
            current_user,
        )
        .unwrap();
        write_block(&directory, 0, &[0.25, -0.5]);
        write_sealed(&directory, 2, 1);
        if current_user {
            assert_eq!(run(&bridge, JOB).unwrap().frames, 2);
        } else {
            let error = run(&bridge, JOB).unwrap_err();
            assert_eq!(error.code, "path_denied");
            assert!(!directory.join("ready.json").exists());
        }
    }
}

#[cfg(windows)]
fn sentinel_stream_path(file: &Path) -> PathBuf {
    let mut path = file.as_os_str().to_os_string();
    path.push(":sentinel");
    path.into()
}

#[cfg(windows)]
#[test]
fn windows_worker_refuses_to_read_or_delete_files_with_alternate_streams() {
    for name in ["request.json", "cancel.json", "input.part", "block-99.part"] {
        let (temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
        let directory = job_dir(&bridge);
        let file = directory.join(name);
        let sentinel = temp.path().join("outside-job.txt");
        fs::write(&sentinel, b"outside file").unwrap();
        fs::write(sentinel_stream_path(&sentinel), b"outside stream").unwrap();

        match name {
            "request.json" => {}
            "cancel.json" => write_cancel(&directory, &owner()),
            "input.part" => fs::write(&file, b"previous capture").unwrap(),
            "block-99.part" => {
                fs::write(&file, b"unconsumed staging").unwrap();
                write_cancel(&directory, &owner());
            }
            _ => unreachable!(),
        }
        let unnamed = fs::read(&file).unwrap();
        fs::write(sentinel_stream_path(&file), b"unexpected stream").unwrap();

        let error = run(&bridge, JOB).unwrap_err();
        if name == "block-99.part" {
            assert_eq!(error.code, "cancelled");
            assert!(error.message.contains("staging cleanup failed"), "{error}");
        } else {
            assert_eq!(error.code, "path_denied", "{name}: {error}");
        }
        assert!(error.message.contains("stream"), "{name}: {error}");
        assert!(!directory.join("finished.json").exists(), "{name}");
        assert_eq!(fs::read(&file).unwrap(), unnamed, "{name}");
        assert_eq!(
            fs::read(sentinel_stream_path(&file)).unwrap(),
            b"unexpected stream",
            "{name}"
        );
        assert_eq!(fs::read(&sentinel).unwrap(), b"outside file");
        assert_eq!(
            fs::read(sentinel_stream_path(&sentinel)).unwrap(),
            b"outside stream"
        );
    }
}

#[cfg(windows)]
#[test]
fn windows_symlinked_request_is_denied_when_the_host_allows_symlinks() {
    let (temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let target = temp.path().join("outside-request.json");
    let target_bytes = serde_json::to_vec(&capture("artifact", 4, 48_000, 1, 1)).unwrap();
    fs::write(&target, &target_bytes).unwrap();
    fs::remove_file(directory.join("request.json")).unwrap();
    if let Err(error) = std::os::windows::fs::symlink_file(&target, directory.join("request.json"))
    {
        eprintln!("skipping Windows symlink fixture: {error}");
        return;
    }

    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "path_denied", "{}", error.message);
    assert_eq!(fs::read(&target).unwrap(), target_bytes);
}

#[cfg(windows)]
#[test]
fn windows_lock_contention_reports_worker_unavailable() {
    use std::fs::OpenOptions;
    use std::os::windows::fs::OpenOptionsExt;

    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let _held = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .share_mode(0)
        .attributes(0x80)
        .open(directory.join(".worker.lock"))
        .unwrap();
    let error = run(&bridge, JOB).unwrap_err();
    assert_eq!(error.code, "worker_unavailable", "{}", error.message);
}

#[cfg(windows)]
#[test]
fn windows_directory_swap_during_worker_is_denied_and_sentinel_stays_empty() {
    let (_temp, bridge) = setup(&capture("artifact", 8, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let config = WorkerConfig {
        deadline: Duration::from_secs(5),
        heartbeat_interval: Duration::from_millis(20),
        poll_interval: Duration::from_millis(10),
        ..WorkerConfig::default()
    };
    let bridge_clone = bridge.clone();
    let worker = std::thread::spawn(move || run_with_config(&bridge_clone, JOB, &config));
    wait_ready(&directory);

    let moved = directory.with_extension("moved");
    assert!(
        fs::rename(&directory, &moved).is_err(),
        "a worker-held job directory was renamed or substituted"
    );
    let sentinel = directory.with_extension("sentinel");
    fs::create_dir_all(&sentinel).unwrap();
    fs::write(sentinel.join("finished.json"), b"sentinel").unwrap();

    write_block(&directory, 0, &[0.0; 8]);
    write_sealed(&directory, 8, 1);
    let outcome = worker.join().unwrap().unwrap();
    assert_eq!(outcome.frames, 8);
    assert!(directory.join("finished.json").is_file());
    assert!(!sentinel.join("ready.json").exists());
    assert!(!sentinel.join("progress.json").exists());
    assert_eq!(
        fs::read(sentinel.join("finished.json")).unwrap(),
        b"sentinel"
    );
    assert!(!moved.exists());
}

#[cfg(windows)]
#[test]
fn windows_handle_bound_io_follows_a_moved_job_directory() {
    let (_temp, bridge) = setup(&capture("artifact", 4, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let job =
        analysis_worker::windows_test_support::TestJob::open_allow_delete(&bridge, INSTANCE, JOB)
            .unwrap();
    let moved = directory.with_extension("moved");
    fs::rename(&directory, &moved).unwrap();

    // Substitute the old path with an attacker-controlled sentinel.  The
    // opened handles must continue to refer to the moved job directory.
    fs::create_dir_all(&directory).unwrap();
    fs::write(directory.join("request.json"), b"malicious").unwrap();
    job.atomic_write("sentinel-probe.json", b"safe").unwrap();

    assert_eq!(
        fs::read(moved.join("sentinel-probe.json")).unwrap(),
        b"safe"
    );
    assert!(!directory.join("sentinel-probe.json").exists());
    assert_eq!(
        fs::canonicalize(job.current_job_dir().unwrap()).unwrap(),
        fs::canonicalize(&moved).unwrap()
    );
    let read = job.read_job("request.json", 16 * 1024).unwrap().unwrap();
    assert_ne!(read, b"malicious");
    assert_eq!(read, fs::read(moved.join("request.json")).unwrap());
}

#[cfg(windows)]
#[test]
fn windows_first_publication_leaves_a_late_destination_and_its_stream_intact() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let job =
        analysis_worker::windows_test_support::TestJob::open_allow_delete(&bridge, INSTANCE, JOB)
            .unwrap();
    let destination = directory.join("ready.json");
    let stream = sentinel_stream_path(&destination);
    assert!(!destination.exists());
    job.atomic_write_before_commit("ready.json", b"worker output", || {
        fs::write(&destination, b"contested output").unwrap();
        fs::write(&stream, b"contested stream").unwrap();
    })
    .unwrap_err();
    assert_eq!(fs::read(destination).unwrap(), b"contested output");
    assert_eq!(fs::read(stream).unwrap(), b"contested stream");
    assert_eq!(
        fs::read(directory.join(".ready.json.tmp")).unwrap(),
        b"worker output"
    );
}

#[cfg(windows)]
#[test]
fn windows_progress_update_refuses_substituted_destination() {
    let (_temp, bridge) = setup(&capture("artifact", 2, 48_000, 1, 1));
    let directory = job_dir(&bridge);
    let job =
        analysis_worker::windows_test_support::TestJob::open_allow_delete(&bridge, INSTANCE, JOB)
            .unwrap();
    let destination = directory.join("progress.json");
    let previous = directory.join("moved-progress.json");
    let stream = sentinel_stream_path(&destination);
    job.atomic_write("progress.json", b"owned progress")
        .unwrap();
    let error = job
        .atomic_write_before_commit("progress.json", b"updated progress", || {
            fs::rename(&destination, &previous).unwrap();
            fs::write(&destination, b"contested progress").unwrap();
            fs::write(&stream, b"contested stream").unwrap();
        })
        .unwrap_err();
    assert!(error.contains("substituted"), "{error}");
    assert_eq!(fs::read(previous).unwrap(), b"owned progress");
    assert_eq!(fs::read(destination).unwrap(), b"contested progress");
    assert_eq!(fs::read(stream).unwrap(), b"contested stream");
}

#[test]
fn replace_file_never_deletes_an_existing_destination_on_failure() {
    let directory = std::env::temp_dir().join(format!(
        "mcp-reaper-replace-{}-{}",
        std::process::id(),
        TEMP_COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    fs::create_dir_all(&directory).unwrap();
    let destination = directory.join("destination.json");
    fs::write(&destination, b"previous").unwrap();
    let error =
        analysis_worker::replace_file_for_tests(&directory.join("missing-source"), &destination)
            .unwrap_err();
    assert_eq!(error.code, "io");
    assert_eq!(fs::read(&destination).unwrap(), b"previous");
    let _ = fs::remove_dir_all(&directory);
}

#[test]
fn error_codes_are_schema_codes() {
    let allowed = [
        "invalid_request",
        "unavailable",
        "range",
        "limit",
        "quota",
        "path_denied",
        "source_changed",
        "worker_unavailable",
        "worker_lost",
        "deadline",
        "cancelled",
        "io",
        "corrupt",
        "unsupported_format",
    ];
    for code in allowed {
        let error = WorkerError::new(code, "message");
        assert_eq!(error.code, code);
    }
    let long = WorkerError::new("corrupt", "x".repeat(900));
    assert_eq!(long.message.chars().count(), 512);
}
