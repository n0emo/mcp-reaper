#![cfg(windows)]

//! Native Windows qualification for the persistent `bridge-fs` helper.
//!
//! These tests use a real child process as the exact host, a real helper
//! process from this package, and the documented pinned file mailbox. They
//! cover framing/torn/oversize, replay and generation fencing, path traversal,
//! hardlink/ADS/reparse rejection, durable write/read identity, worker locks,
//! staging discard, streaming, resource bounds and bounded drain/host death.

#[path = "../src/build_identity.rs"]
mod build_identity;
#[path = "../src/process_identity.rs"]
mod process_identity;

use std::ffi::c_void;
use std::fs::{self, File, OpenOptions};
use std::os::windows::fs::{FileExt, OpenOptionsExt};
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use artifacts::windows_bridge_fs as bfs;
use serde_json::{Value, json};

const INSTANCE: &str = "11111111111111111111111111111111";
const SESSION: &str = "22222222222222222222222222222222";
const SESSION_B: &str = "33333333333333333333333333333333";
const PROJECT: &str = "44444444444444444444444444444444";
const JOB: &str = "11111111111111111111111111111111-55555555555555555555555555555555";
const ARTIFACT: &str = "art1_66666666666666666666666666666666";
const NONCE: &str = "77777777777777777777777777777777";
const FOREIGN: &str = "99999999999999999999999999999999";
const FOREIGN_JOB: &str = "99999999999999999999999999999999-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const FOREIGN_SCRIPT: &str = "99999999999999999999999999999999-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

const MAGIC: &[u8; 8] = b"MCPBFS1\n";
const HEADER: usize = 256;
const REQUEST_CAP: usize = 2 * 1024 * 1024;
const RESPONSE_CAP: usize = 4 * 1024 * 1024;

fn random_hex32() -> String {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).unwrap();
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
}

struct Header {
    seq: u64,
    body_len: u64,
    body_crc: u32,
    kind: u8,
    status: u8,
    nonce: [u8; 32],
    request_id: [u8; 32],
}

fn encode_header(header: &Header) -> [u8; HEADER] {
    let mut out = [0u8; HEADER];
    out[..8].copy_from_slice(MAGIC);
    out[8..12].copy_from_slice(&1u32.to_le_bytes());
    out[12..16].copy_from_slice(&(HEADER as u32).to_le_bytes());
    out[16..24].copy_from_slice(&header.seq.to_le_bytes());
    out[24..32].copy_from_slice(&header.body_len.to_le_bytes());
    out[32..36].copy_from_slice(&header.body_crc.to_le_bytes());
    out[40] = header.kind;
    out[41] = header.status;
    out[48..80].copy_from_slice(&header.nonce);
    out[80..112].copy_from_slice(&header.request_id);
    let crc = bfs::crc32(&out);
    out[36..40].copy_from_slice(&crc.to_le_bytes());
    out
}

fn decode_header(raw: &[u8; HEADER]) -> Option<Header> {
    if &raw[..8] != MAGIC || u32::from_le_bytes(raw[8..12].try_into().ok()?) != 1 {
        return None;
    }
    let mut check = *raw;
    check[36..40].fill(0);
    if bfs::crc32(&check) != u32::from_le_bytes(raw[36..40].try_into().ok()?) {
        return None;
    }
    let mut nonce = [0u8; 32];
    nonce.copy_from_slice(&raw[48..80]);
    let mut request_id = [0u8; 32];
    request_id.copy_from_slice(&raw[80..112]);
    Some(Header {
        seq: u64::from_le_bytes(raw[16..24].try_into().ok()?),
        body_len: u64::from_le_bytes(raw[24..32].try_into().ok()?),
        body_crc: u32::from_le_bytes(raw[32..36].try_into().ok()?),
        kind: raw[40],
        status: raw[41],
        nonce,
        request_id,
    })
}

fn read_at(file: &File, offset: u64, length: usize) -> std::io::Result<Vec<u8>> {
    let mut buffer = vec![0u8; length];
    let mut done = 0;
    while done < length {
        let read = file.seek_read(&mut buffer[done..], offset + done as u64)?;
        if read == 0 {
            return Err(std::io::Error::from(std::io::ErrorKind::UnexpectedEof));
        }
        done += read;
    }
    Ok(buffer)
}

fn write_at(file: &File, offset: u64, bytes: &[u8]) -> std::io::Result<()> {
    let mut done = 0;
    while done < bytes.len() {
        let written = file.seek_write(&bytes[done..], offset + done as u64)?;
        if written == 0 {
            return Err(std::io::Error::from(std::io::ErrorKind::WriteZero));
        }
        done += written;
    }
    Ok(())
}

fn submit_frame(
    file: &File,
    seq: u64,
    request_id: &str,
    nonce: &str,
    body: &[u8],
) -> std::io::Result<()> {
    let header = Header {
        seq,
        body_len: body.len() as u64,
        body_crc: bfs::crc32(body),
        kind: 1,
        status: 0,
        nonce: nonce.as_bytes().try_into().unwrap(),
        request_id: request_id.as_bytes().try_into().unwrap(),
    };
    write_at(file, HEADER as u64, body)?;
    file.sync_all()?;
    write_at(file, 0, &encode_header(&header))?;
    file.sync_all()
}

fn collect_response(file: &File, seq: u64, timeout: Duration) -> Option<(Header, Vec<u8>)> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        let Ok(raw) = read_at(file, 0, HEADER) else {
            std::thread::sleep(Duration::from_millis(1));
            continue;
        };
        let raw: [u8; HEADER] = raw.try_into().ok()?;
        if let Some(header) = decode_header(&raw) {
            if header.kind == 2 && header.seq == seq && header.body_len <= RESPONSE_CAP as u64 {
                let Ok(body) = read_at(file, HEADER as u64, header.body_len as usize) else {
                    std::thread::sleep(Duration::from_millis(1));
                    continue;
                };
                if bfs::crc32(&body) == header.body_crc {
                    let Ok(again) = read_at(file, 0, HEADER) else {
                        continue;
                    };
                    if again == raw {
                        return Some((header, body));
                    }
                }
            }
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    None
}

struct Harness {
    root: PathBuf,
    bridge: PathBuf,
    instance: PathBuf,
    mailbox: PathBuf,
    request_path: PathBuf,
    response_path: PathBuf,
    request: File,
    response: File,
    host: Child,
    helper: Child,
    helper_pid: u32,
    host_pid: u32,
    host_creation: String,
    seq: u64,
}

impl Harness {
    fn new(label: &str) -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let root = std::env::temp_dir().join(format!(
            "mcp-reaper-bridge-fs-{}-{}-{}-{}",
            std::process::id(),
            label,
            sequence,
            now_ms()
        ));
        fs::create_dir(&root).unwrap();
        let bridge = root.join("bridge");
        artifacts::windows_metadata::prepare_bridge_directory(&bridge).unwrap();
        let instances = bridge.join("instances");
        artifacts::windows_metadata::prepare_bridge_directory(&instances).unwrap();
        let instance = instances.join(INSTANCE);
        artifacts::windows_metadata::prepare_bridge_directory(&instance).unwrap();
        for tree in [
            "jobs",
            "artifacts-v1",
            "artifact-workers-v1",
            "artifact-requests-v1",
            "edit-requests",
            "native-scripts",
            "callback-observations",
            "render-workers-v1",
            "retired-generations-v1",
        ] {
            artifacts::windows_metadata::prepare_bridge_directory(&instance.join(tree)).unwrap();
        }
        let host = Command::new("powershell.exe")
            .args(["-NoProfile", "-Command", "Start-Sleep -Seconds 120"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let host_pid = host.id();
        let (_, host_creation) = process_identity::capture_for_tests(host_pid)
            .expect("capture fake host creation FILETIME");
        let harness = Self {
            root,
            bridge,
            instance,
            mailbox: PathBuf::new(),
            request_path: PathBuf::new(),
            response_path: PathBuf::new(),
            request: File::open(std::env::current_exe().unwrap()).unwrap(),
            response: File::open(std::env::current_exe().unwrap()).unwrap(),
            host,
            helper: Command::new("cmd")
                .args(["/C", "exit", "1"])
                .spawn()
                .unwrap(),
            helper_pid: 0,
            host_pid,
            host_creation,
            seq: 0,
        };
        harness.publish_manifest(SESSION);
        harness
    }

    fn publish_manifest(&self, session: &str) {
        let path = self
            .bridge
            .join("instances")
            .join(format!("{INSTANCE}.json"));
        let value = json!({
            "instance_id": INSTANCE,
            "session_id": session,
            "heartbeat_unix_ms": now_ms(),
            "reaper_version": "7.86",
            "bridge_version": "0.1.5",
            "artifact_worker_protocol": 1,
            "process_id": self.host_pid.to_string(),
            "process_start": self.host_creation,
            "process_start_kind": "windows-creation-handle",
        });
        publish_json(&path, &value);
    }

    fn start_helper(&mut self) {
        let helper = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
            .args([
                "bridge-fs",
                "--protocol",
                "1",
                "--bridge-dir",
                self.bridge.to_str().unwrap(),
                "--instance-id",
                INSTANCE,
                "--session-id",
                SESSION,
                "--reaper-pid",
                &self.host_pid.to_string(),
                "--reaper-start-filetime",
                &self.host_creation,
                "--nonce",
                NONCE,
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::inherit())
            .spawn()
            .unwrap();
        self.helper_pid = helper.id();
        self.helper = helper;
        self.mailbox = self.instance.join("bridge-fs-v1").join(SESSION);
        let ready = self.mailbox.join("ready.json");
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline {
            if ready.is_file() {
                break;
            }
            if let Some(status) = self.helper.try_wait().unwrap() {
                panic!("bridge-fs helper exited before ready: {status}");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            ready.is_file(),
            "bridge-fs helper did not publish ready.json"
        );
        self.request_path = self.mailbox.join("request.slot");
        self.response_path = self.mailbox.join("response.slot");
        self.request = OpenOptions::new()
            .read(true)
            .write(true)
            .share_mode(0x3)
            .open(&self.request_path)
            .unwrap();
        self.response = OpenOptions::new()
            .read(true)
            .write(true)
            .share_mode(0x3)
            .open(&self.response_path)
            .unwrap();
    }

    fn body(&self, seq: u64, request_id: &str, op: &str, extra: Value) -> Value {
        let mut value = json!({
            "protocol": 1,
            "nonce": NONCE,
            "session_id": SESSION,
            "seq": seq,
            "request_id": request_id,
            "op": op,
            "generation": {
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "host_pid": self.host_pid,
                "host_creation_filetime": self.host_creation,
            },
        });
        if let Some(object) = extra.as_object() {
            for (key, entry) in object {
                value[key] = entry.clone();
            }
        }
        value
    }

    fn exchange_raw(&mut self, body: Value) -> (Header, Value) {
        self.seq += 1;
        let seq = self.seq;
        let request_id = random_hex32();
        let mut body = body;
        body["seq"] = json!(seq);
        body["request_id"] = json!(request_id);
        let bytes = serde_json::to_vec(&body).unwrap();
        submit_frame(&self.request, seq, &request_id, NONCE, &bytes).unwrap();
        let (header, response) = collect_response(&self.response, seq, Duration::from_secs(10))
            .unwrap_or_else(|| panic!("no bridge-fs response for seq {seq}"));
        let value: Value = serde_json::from_slice(&response).unwrap();
        assert_eq!(value["seq"], json!(seq));
        assert_eq!(value["request_id"], json!(request_id));
        assert_eq!(header.status, status_byte(&value["status"]));
        (header, value)
    }

    fn exchange(&mut self, op: &str, extra: Value) -> Value {
        let seq = self.seq + 1;
        let request_id = random_hex32();
        let body = self.body(seq, &request_id, op, extra);
        self.exchange_raw(body).1
    }

    fn call(&mut self, op: &str, extra: Value) -> Value {
        let value = self.exchange(op, extra);
        assert!(value["status"] == "applied", "unexpected status: {value}");
        value["result"].clone()
    }

    fn owner(&self) -> Value {
        json!({
            "instance_id": INSTANCE,
            "session_id": SESSION,
            "project_id": PROJECT,
            "job_id": JOB,
        })
    }

    fn write_job(&mut self, mode: &str, data: &[u8], expected: Option<&str>) -> Value {
        let mut entry = json!({
            "ref": {"kind": "job_record", "job_id": JOB},
            "mode": mode,
            "data_hex": data.iter().map(|byte| format!("{byte:02x}")).collect::<String>(),
        });
        if let Some(expected) = expected {
            entry["expected_identity"] = json!(expected);
        }
        self.exchange(
            "write_batch",
            json!({"owner": self.owner(), "entries": [entry]}),
        )
    }

    fn read_job(&mut self, expected: Option<&str>) -> Value {
        let mut entry = json!({
            "ref": {"kind": "job_record", "job_id": JOB},
            "max_bytes": 262144,
        });
        if let Some(expected) = expected {
            entry["expected_identity"] = json!(expected);
        }
        self.exchange("read_batch", json!({"refs": [entry]}))
    }

    fn wait_helper_exit(&mut self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if self.helper.try_wait().unwrap().is_some() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        false
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        let _ = self.helper.kill();
        let _ = self.helper.wait();
        let _ = self.host.kill();
        let _ = self.host.wait();
        for _ in 0..20 {
            if fs::remove_dir_all(&self.root).is_ok() {
                return;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

fn status_byte(value: &Value) -> u8 {
    match value.as_str().unwrap() {
        "applied" => 0,
        "absent" => 1,
        "contested" => 2,
        "busy" => 3,
        "error" => 4,
        "draining" => 5,
        other => panic!("unknown status {other}"),
    }
}

fn publish_json(path: &Path, value: &Value) {
    let bytes = serde_json::to_vec(value).unwrap();
    publish_bytes(path, &bytes);
}

fn publish_bytes(path: &Path, bytes: &[u8]) {
    let temporary = format!(
        ".{}.{}.tmp",
        path.file_name().unwrap().to_str().unwrap(),
        random_hex32()
    );
    artifacts::windows_metadata::publish_metadata_file(path, &temporary, bytes, || Ok(())).unwrap();
}

fn write_private_file(path: &Path, bytes: &[u8]) {
    publish_bytes(path, bytes);
}

fn make_private_dir(path: &Path) {
    if !path.exists() {
        artifacts::windows_metadata::prepare_bridge_directory(path).unwrap();
    }
}

fn write_job_owner(path: &Path) {
    publish_json(
        path,
        &json!({
            "protocol": 1,
            "version": 1,
            "event": "capture",
            "owner": {
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "project_id": PROJECT,
                "job_id": JOB,
            }
        }),
    );
}

fn write_render_residue(
    harness: &Harness,
    artifact_id: &str,
    token: &str,
    active: bool,
    unrelated: bool,
) {
    let directory = harness.instance.join("artifacts-v1").join(artifact_id);
    make_private_dir(&directory);
    write_private_file(
        &directory.join("reservation.json"),
        &serde_json::to_vec(&json!({
            "version": 1,
            "state": "reserving",
            "artifact_id": artifact_id,
            "owner": harness.owner(),
            "job_id": JOB,
            "created_unix_ms": now_ms(),
            "reserved_bytes": 7,
            "expected_bytes": 7,
            "producer_kind": "render_copy",
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
        }))
        .unwrap(),
    );
    write_private_file(&directory.join("payload.part"), b"payload");
    write_private_file(
        &directory.join(".render-copy.ps1"),
        b"# private render helper",
    );
    write_private_file(
        &directory.join(format!("staged.json.{token}.tmp")),
        &serde_json::to_vec(&json!({
            "version": 1, "token": token, "result": "copied"
        }))
        .unwrap(),
    );
    if active {
        write_private_file(
            &directory.join(".render-copy-active"),
            &serde_json::to_vec(&json!({
                "version": 1, "token": token, "owner": harness.owner()
            }))
            .unwrap(),
        );
    }
    if unrelated {
        write_private_file(&directory.join("unrelated.bin"), b"keep");
    }
}

#[test]
fn foreign_instance_records_are_readable_but_never_writable() {
    let mut harness = Harness::new("foreign-instance");
    let foreign_root = harness.bridge.join("instances").join(FOREIGN);
    make_private_dir(&foreign_root);
    for tree in ["jobs", "native-scripts", "callback-observations"] {
        make_private_dir(&foreign_root.join(tree));
    }
    write_private_file(
        &foreign_root
            .join("jobs")
            .join(format!("{FOREIGN_JOB}.json")),
        b"foreign-job",
    );
    write_private_file(
        &foreign_root
            .join("jobs")
            .join(format!("{FOREIGN_JOB}.mcp-artifact.json")),
        b"foreign-sidecar",
    );
    write_private_file(
        &foreign_root
            .join("native-scripts")
            .join(format!("{FOREIGN_SCRIPT}.json")),
        b"foreign-native",
    );
    write_private_file(
        &foreign_root
            .join("callback-observations")
            .join(format!("{FOREIGN_SCRIPT}.json")),
        b"foreign-callback",
    );
    harness.start_helper();
    let reads = harness.call(
        "read_batch",
        json!({"refs": [
            {"ref": {"kind": "job_record", "job_id": FOREIGN_JOB, "instance_id": FOREIGN}},
            {"ref": {"kind": "job_sidecar", "job_id": FOREIGN_JOB, "instance_id": FOREIGN}},
            {"ref": {"kind": "native_script", "script_id": FOREIGN_SCRIPT, "instance_id": FOREIGN}},
            {"ref": {"kind": "native_callback", "script_id": FOREIGN_SCRIPT, "instance_id": FOREIGN}},
            {"ref": {"kind": "inventory", "tree": "jobs", "instance_id": FOREIGN}},
            {"ref": {"kind": "inventory", "tree": "native-scripts", "instance_id": FOREIGN}},
            {"ref": {"kind": "inventory", "tree": "callback-observations", "instance_id": FOREIGN}},
            {"ref": {"kind": "inventory", "tree": "instances"}}
        ]}),
    );
    for index in 0..8 {
        assert_eq!(reads["reads"][index]["status"], "ok", "{reads}");
    }
    assert!(
        reads["reads"][4]["entries"]
            .as_array()
            .unwrap()
            .iter()
            .any(|entry| entry["name"] == format!("{FOREIGN_JOB}.json"))
    );
    assert!(
        reads["reads"][7]["entries"]
            .as_array()
            .unwrap()
            .iter()
            .any(|entry| entry["name"] == FOREIGN)
    );

    // Wrong ID prefix and malformed IDs never cross the foreign instance.
    let wrong_prefix = harness.exchange(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "job_record", "job_id": JOB, "instance_id": FOREIGN}
        }]}),
    );
    assert_eq!(wrong_prefix["status"], "contested");
    assert_eq!(
        wrong_prefix["result"]["reads"][0]["error"]["code"],
        "invalid_request"
    );
    let malformed = harness.exchange(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "native_script", "script_id": "bad", "instance_id": FOREIGN}
        }]}),
    );
    assert_eq!(malformed["status"], "contested");

    // A foreign write attempt is rejected before touching the record.
    let original = fs::read(
        foreign_root
            .join("jobs")
            .join(format!("{FOREIGN_JOB}.json")),
    )
    .unwrap();
    let foreign_write = harness.exchange(
        "write_batch",
        json!({
            "owner": harness.owner(),
            "entries": [{
                "ref": {
                    "kind": "job_record", "job_id": FOREIGN_JOB,
                    "instance_id": FOREIGN
                },
                "mode": "replace", "data_hex": "00"
            }]
        }),
    );
    assert_eq!(foreign_write["status"], "error");
    assert_eq!(
        fs::read(
            foreign_root
                .join("jobs")
                .join(format!("{FOREIGN_JOB}.json"))
        )
        .unwrap(),
        original
    );

    // A reparse-point foreign instance is rejected without following it.
    let outside = harness.root.join("foreign-outside");
    fs::create_dir(&outside).unwrap();
    fs::write(outside.join("sentinel"), b"sentinel").unwrap();
    let linked_instance = harness
        .bridge
        .join("instances")
        .join("88888888888888888888888888888888");
    let linked_job = format!("88888888888888888888888888888888-{}", "c".repeat(32));
    let junction = Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .arg(&linked_instance)
        .arg(&outside)
        .status()
        .unwrap()
        .success();
    if junction {
        let denied = harness.exchange(
            "read_batch",
            json!({"refs": [{
                "ref": {
                    "kind": "job_record", "job_id": linked_job,
                    "instance_id": "88888888888888888888888888888888"
                }
            }]}),
        );
        assert_eq!(denied["status"], "contested");
        assert_eq!(fs::read(outside.join("sentinel")).unwrap(), b"sentinel");
        fs::remove_dir(&linked_instance).unwrap();
    }

    // A foreign instance with a broad DACL is rejected without repair.
    let broad_instance = harness
        .bridge
        .join("instances")
        .join("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
    let broad_jobs = broad_instance.join("jobs");
    fs::create_dir_all(&broad_jobs).unwrap();
    let broad_job = format!("{}-{}", "a".repeat(32), "d".repeat(32));
    let broad_file = broad_jobs.join(format!("{broad_job}.json"));
    fs::write(&broad_file, b"broad-sentinel").unwrap();
    let acl = Command::new("icacls")
        .arg(&broad_instance)
        .args(["/grant", "*S-1-5-32-545:(OI)(CI)R"])
        .status()
        .unwrap();
    assert!(acl.success(), "could not seed a broad foreign DACL");
    let denied_acl = harness.exchange(
        "read_batch",
        json!({"refs": [{
            "ref": {
                "kind": "job_record", "job_id": broad_job,
                "instance_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            }
        }]}),
    );
    assert_eq!(denied_acl["status"], "contested");
    assert_eq!(fs::read(&broad_file).unwrap(), b"broad-sentinel");
}

#[test]
fn render_copy_helper_residue_is_reclaimed_only_with_terminal_proof() {
    let harness = Harness::new("render-residue");
    let terminal_id = "art1_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let active_id = "art1_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    let unrelated_id = "art1_cccccccccccccccccccccccccccccccc";
    let terminal_token = "1".repeat(32);
    let active_token = "2".repeat(32);
    let unrelated_token = "3".repeat(32);
    write_render_residue(&harness, terminal_id, &terminal_token, false, false);
    write_render_residue(&harness, active_id, &active_token, true, false);
    write_render_residue(&harness, unrelated_id, &unrelated_token, false, true);
    let owner = artifacts::Owner::new(INSTANCE, SESSION, PROJECT, JOB).unwrap();
    let mut evidence = artifacts::MaintenanceEvidence::default();
    for id in [terminal_id, active_id, unrelated_id] {
        evidence.terminal_artifacts.insert(
            (INSTANCE.to_owned(), id.to_owned()),
            artifacts::MaintenanceOwnerEvidence {
                owner: owner.clone(),
                reason: artifacts::RetireReason::Cancelled,
            },
        );
    }
    let report = artifacts::maintain_with_clock(
        &harness.bridge,
        &evidence,
        Arc::new(artifacts::ManualClock::new(now_ms())),
    )
    .unwrap();
    assert!(
        !harness
            .instance
            .join("artifacts-v1")
            .join(terminal_id)
            .exists(),
        "settled render residue must be reclaimed: {report:?}"
    );
    assert!(
        harness
            .instance
            .join("artifacts-v1")
            .join(active_id)
            .is_dir(),
        "an active render copy must pin the artifact"
    );
    assert!(
        harness
            .instance
            .join("artifacts-v1")
            .join(unrelated_id)
            .is_dir(),
        "unrelated residue must pin the artifact"
    );
    assert!(report.pending_reasons.contains_key(active_id));
    assert!(report.pending_reasons.contains_key(unrelated_id));
    assert!(report.staging_cleaned >= 1);
}

#[test]
fn built_binary_has_exactly_one_valid_bridge_manifest_marker() {
    let data = fs::read(env!("CARGO_BIN_EXE_mcp-reaper")).unwrap();
    let marker = b"MCP_REAPER_BRIDGE_MANIFEST_V1\n";
    let positions: Vec<usize> = data
        .windows(marker.len())
        .enumerate()
        .filter_map(|(index, window)| (window == marker).then_some(index))
        .collect();
    assert_eq!(
        positions.len(),
        1,
        "the built executable must contain exactly one bridge manifest marker"
    );
    let start = positions[0] + marker.len();
    let framed = &data[start..start + 65];
    assert!(
        framed[..64]
            .iter()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(byte))
            && framed[64] == b'\n',
        "embedded bridge manifest must be 64 lowercase hex bytes followed by LF"
    );
    let digest = std::str::from_utf8(&framed[..64]).unwrap();
    assert_eq!(build_identity::bridge_manifest_sha256(), Some(digest));
    assert_eq!(
        build_identity::identity().unwrap()["version"],
        env!("CARGO_PKG_VERSION")
    );
}

#[test]
fn mailbox_round_trip_replay_identity_tick_drain_and_latency() {
    let mut harness = Harness::new("roundtrip");
    harness.start_helper();
    assert!(
        !harness.mailbox.join("heartbeat.json").exists(),
        "a helper alone must not publish liveness"
    );
    let ready: Value =
        serde_json::from_slice(&fs::read(harness.mailbox.join("ready.json")).unwrap()).unwrap();
    assert_eq!(ready["protocol"], 1);
    assert_eq!(ready["nonce"], NONCE);
    assert_eq!(ready["session_id"], SESSION);
    assert_eq!(ready["host"]["creation_filetime"], harness.host_creation);
    assert_eq!(ready["mailbox"]["header_bytes"], 256);
    assert_eq!(
        ready["build_generation"]["source"]["sha256"]
            .as_str()
            .unwrap()
            .len(),
        64
    );
    assert_eq!(
        ready["build_generation"]["bridge_manifest_sha256"]
            .as_str()
            .unwrap()
            .len(),
        64
    );
    assert!(artifacts::windows_metadata::trusted_metadata_directory(
        &harness.mailbox
    ));
    let record = json!({
        "job_id": JOB, "instance_id": INSTANCE, "session_id": SESSION,
        "project_id": PROJECT, "state": "queued", "log": "", "log_truncated": false,
        "wire_version": 1, "created_unix_ms": now_ms(),
    });
    let bytes = serde_json::to_vec(&record).unwrap();

    // Reusing the same request ID and semantic payload must replay the ack
    // without re-running create_new (which would report already_exists).
    let seq = harness.seq + 1;
    let request_id = random_hex32();
    let body = harness.body(
        seq,
        &request_id,
        "write_batch",
        json!({
            "owner": harness.owner(),
            "entries": [{
                "ref": {"kind": "job_record", "job_id": JOB},
                "mode": "create_new",
                "data_hex": bytes.iter().map(|b| format!("{b:02x}")).collect::<String>(),
            }],
        }),
    );
    let first_bytes = serde_json::to_vec(&body).unwrap();
    submit_frame(&harness.request, seq, &request_id, NONCE, &first_bytes).unwrap();
    let (_, first) = collect_response(&harness.response, seq, Duration::from_secs(10)).unwrap();
    let first: Value = serde_json::from_slice(&first).unwrap();
    assert_eq!(first["status"], "applied");
    harness.seq = seq;
    let first_identity = first["result"]["writes"][0]["identity"]
        .as_str()
        .unwrap()
        .to_owned();
    assert_eq!(
        fs::read(harness.instance.join("jobs").join(format!("{JOB}.json"))).unwrap(),
        bytes
    );
    let seq2 = seq + 1;
    let mut replay_body = body.clone();
    replay_body["seq"] = json!(seq2);
    let replay_bytes = serde_json::to_vec(&replay_body).unwrap();
    submit_frame(&harness.request, seq2, &request_id, NONCE, &replay_bytes).unwrap();
    let (_, replay) = collect_response(&harness.response, seq2, Duration::from_secs(10)).unwrap();
    let replay: Value = serde_json::from_slice(&replay).unwrap();
    assert_eq!(replay["status"], "applied");
    assert_eq!(replay["result"], first["result"]);

    // Same ID with a changed payload is contested.
    let mut changed = body.clone();
    changed["seq"] = json!(seq2 + 1);
    changed["entries"][0]["data_hex"] = json!("00");
    harness.seq = seq2 + 1;
    let changed_bytes = serde_json::to_vec(&changed).unwrap();
    submit_frame(
        &harness.request,
        seq2 + 1,
        &request_id,
        NONCE,
        &changed_bytes,
    )
    .unwrap();
    let (_, changed) =
        collect_response(&harness.response, seq2 + 1, Duration::from_secs(10)).unwrap();
    let changed: Value = serde_json::from_slice(&changed).unwrap();
    assert_eq!(changed["status"], "contested");
    assert_eq!(changed["error"]["code"], "request_id_conflict");
    assert_eq!(
        fs::read(harness.instance.join("jobs").join(format!("{JOB}.json"))).unwrap(),
        bytes
    );

    let read = harness.read_job(Some(&first_identity));
    assert_eq!(read["status"], "applied");
    assert_eq!(read["result"]["reads"][0]["status"], "ok");
    let hex = read["result"]["reads"][0]["bytes_hex"].as_str().unwrap();
    assert_eq!(
        hex,
        bytes.iter().map(|b| format!("{b:02x}")).collect::<String>()
    );
    assert_eq!(read["result"]["reads"][0]["identity"], first_identity);

    // Inventory is typed and bounded; it never exposes a caller path.
    let inventory = harness.call(
        "read_batch",
        json!({"refs": [{"ref": {"kind": "inventory", "tree": "jobs"}}]}),
    );
    let entries = inventory["reads"][0]["entries"].as_array().unwrap();
    assert!(
        entries
            .iter()
            .any(|entry| { entry["name"] == format!("{JOB}.json") && entry["kind"] == "file" })
    );

    // Identity mismatch is contested and returns no bytes.
    let mismatch = harness.read_job(Some(
        "bfs1:0000000000000000:0000000000000000:0000000000000000:0000000000000000:0000000000000000",
    ));
    assert_eq!(mismatch["status"], "contested");
    assert!(mismatch["result"]["reads"][0].get("bytes_hex").is_none());

    // Private directory reservation is a closed typed operation. It creates
    // the directory with the private ACL and never accepts a path string.
    let reserved = harness.call(
        "reserve_dir",
        json!({
            "mode": "create_new",
            "ref": {"kind": "artifact_dir", "artifact_id": ARTIFACT},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(reserved["created"], true);
    let duplicate_dir = harness.exchange(
        "reserve_dir",
        json!({
            "mode": "create_new",
            "ref": {"kind": "artifact_dir", "artifact_id": ARTIFACT},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(duplicate_dir["status"], "contested");
    assert_eq!(duplicate_dir["result"]["error"]["code"], "already_exists");
    let ensured = harness.call(
        "reserve_dir",
        json!({
            "mode": "ensure",
            "ref": {"kind": "artifact_dir", "artifact_id": ARTIFACT},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(ensured["created"], false);
    let render = json!({
        "mode": "create_new",
        "ref": {"kind": "render_dir", "token": format!("mcp-render-{SESSION}")},
        "owner": harness.owner(),
    });
    for (field, invalid) in [
        ("/ref/token", json!("mcp-render-../jobs")),
        ("/owner/session_id", json!(SESSION_B)),
        ("/mode", json!("ensure")),
    ] {
        let mut bad = render.clone();
        *bad.pointer_mut(field).unwrap() = invalid;
        assert_ne!(harness.exchange("reserve_dir", bad)["status"], "applied");
    }
    assert_eq!(harness.call("reserve_dir", render.clone())["created"], true);
    assert_eq!(
        harness.exchange("reserve_dir", render)["status"],
        "contested"
    );
    let payload = harness.call(
        "write_batch",
        json!({
            "owner": harness.owner(),
            "entries": [{
                "ref": {"kind": "artifact_file", "artifact_id": ARTIFACT, "name": "payload"},
                "mode": "create_new",
                "data_hex": "6869",
            }],
        }),
    );
    assert_eq!(payload["writes"][0]["status"], "applied");
    let artifact_inventory = harness.call(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "inventory", "tree": "artifacts-v1", "artifact_id": ARTIFACT}
        }]}),
    );
    assert!(
        artifact_inventory["reads"][0]["entries"]
            .as_array()
            .unwrap()
            .iter()
            .any(|entry| entry["name"] == "payload")
    );

    // Native script backup and edit-journal refs are closed typed reads with
    // the same bounded identity semantics.
    let script_id = format!("{INSTANCE}-{}", "b".repeat(32));
    write_private_file(
        &harness
            .instance
            .join("native-scripts")
            .join(format!("{script_id}.json")),
        b"native-current",
    );
    write_private_file(
        &harness
            .instance
            .join("native-scripts")
            .join(format!("{script_id}.json.previous")),
        b"native-previous",
    );
    let native_reads = harness.call(
        "read_batch",
        json!({"refs": [
            {"ref": {"kind": "native_script", "script_id": script_id}},
            {"ref": {"kind": "native_script", "script_id": script_id, "backup": true}},
        ]}),
    );
    assert_eq!(native_reads["reads"][0]["status"], "ok");
    assert_eq!(native_reads["reads"][1]["status"], "ok");
    let edit_id = "edit_request-1";
    write_private_file(
        &harness.instance.join("edit-requests").join(format!(
            "edit-{}.started.json",
            edit_id.to_ascii_lowercase()
        )),
        b"edit-journal",
    );
    let edit_read = harness.call(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "edit_request", "request_id": edit_id, "phase": "started"}
        }]}),
    );
    assert_eq!(edit_read["reads"][0]["status"], "ok");

    // create_new on an existing file is a conflict, not an overwrite.
    let conflict = harness.write_job("create_new", b"replacement", None);
    assert_eq!(conflict["status"], "contested");
    assert_eq!(
        conflict["result"]["writes"][0]["error"]["code"],
        "already_exists"
    );
    assert_eq!(
        fs::read(harness.instance.join("jobs").join(format!("{JOB}.json"))).unwrap(),
        bytes
    );

    // Durable replace with expected identity.
    let replaced = harness.write_job("replace", b"replacement", Some(&first_identity));
    assert_eq!(replaced["status"], "applied");
    let second_identity = replaced["result"]["writes"][0]["identity"]
        .as_str()
        .unwrap();
    assert_ne!(second_identity, first_identity);
    assert_eq!(
        fs::read(harness.instance.join("jobs").join(format!("{JOB}.json"))).unwrap(),
        b"replacement"
    );

    // Tick is the only thing that updates the heartbeat.
    let tick_ms = now_ms();
    let tick = harness.call("tick", json!({"tick_unix_ms": tick_ms, "tick_seq": 1}));
    assert_eq!(tick["acknowledged_unix_ms"], tick_ms);
    assert!(tick["manifest_identity"].as_str().is_some());
    let heartbeat = harness.mailbox.join("heartbeat.json");
    let heartbeat: Value = serde_json::from_slice(&fs::read(heartbeat).unwrap()).unwrap();
    assert_eq!(heartbeat["acknowledged_unix_ms"], tick_ms);
    assert_eq!(heartbeat["acknowledged_tick_seq"], 1);
    let manifest_path = harness
        .bridge
        .join("instances")
        .join(format!("{INSTANCE}.json"));
    let manifest: Value = serde_json::from_slice(&fs::read(&manifest_path).unwrap()).unwrap();
    assert_eq!(manifest["heartbeat_unix_ms"], tick_ms);
    assert_eq!(manifest["session_id"], SESSION);
    assert_eq!(manifest["reaper_version"], "7.86");
    assert_eq!(manifest["process_id"], harness.host_pid.to_string());
    let manifest_read = harness.call(
        "read_batch",
        json!({"refs": [{"ref": {"kind": "instance_manifest"}}]}),
    );
    assert_eq!(manifest_read["reads"][0]["status"], "ok");
    let stale_tick = harness.exchange("tick", json!({"tick_unix_ms": tick_ms, "tick_seq": 1}));
    assert_eq!(stale_tick["status"], "contested");

    // The acknowledged stopping heartbeat is durable and fences new writes;
    // a later positive tick may not resurrect the generation.
    let stopping = harness.exchange("tick", json!({"tick_unix_ms": 0, "tick_seq": 2}));
    assert_eq!(stopping["status"], "applied", "{stopping}");
    let manifest: Value = serde_json::from_slice(&fs::read(&manifest_path).unwrap()).unwrap();
    assert_eq!(manifest["heartbeat_unix_ms"], 0);
    let resurrection =
        harness.exchange("tick", json!({"tick_unix_ms": tick_ms + 1, "tick_seq": 3}));
    assert_eq!(resurrection["status"], "busy");
    let after_stop = harness.write_job("replace", b"after-stop", None);
    assert_eq!(after_stop["status"], "busy");

    // Steady-state mailbox latency (real measurement, no hardcoded claim).
    let mut samples = Vec::new();
    for _ in 0..20 {
        let started = Instant::now();
        let status = harness.exchange("status", json!({}));
        assert_eq!(status["status"], "applied");
        samples.push(started.elapsed());
    }
    samples.sort();
    let median = samples[samples.len() / 2];
    let worst = samples[samples.len() - 1];
    eprintln!(
        "bridge-fs mailbox benchmark: median={}us p95={}us max={}us (n={})",
        median.as_micros(),
        samples[samples.len() * 95 / 100].as_micros(),
        worst.as_micros(),
        samples.len()
    );
    assert!(
        median < Duration::from_millis(250),
        "mailbox median latency regressed: {median:?}"
    );

    // Bounded drain: the stopping heartbeat permits one final instance-level
    // retirement proof, then a durable drained record and exit.
    let drained = harness.exchange(
        "drain",
        json!({"reason": "shutdown", "retire_generation_reason": "shutdown"}),
    );
    assert_eq!(drained["status"], "draining");
    assert_eq!(drained["result"]["retired"], true);
    assert!(harness.wait_helper_exit(Duration::from_secs(5)));
    let drained_record: Value =
        serde_json::from_slice(&fs::read(harness.mailbox.join("drained.json")).unwrap()).unwrap();
    assert_eq!(drained_record["writes_stopped"], true);
    assert_eq!(drained_record["session_id"], SESSION);
    let proof: Value = serde_json::from_slice(
        &fs::read(
            harness
                .instance
                .join("retired-generations-v1")
                .join(format!("{SESSION}.json")),
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(proof["version"], 1);
    assert_eq!(proof["instance_id"], INSTANCE);
    assert_eq!(proof["session_id"], SESSION);
    assert_eq!(proof["writes_stopped"], true);
    assert_eq!(proof["reason"], "shutdown");
    assert_eq!(proof["process_start"], harness.host_creation);
    let restart = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .args([
            "bridge-fs",
            "--protocol",
            "1",
            "--bridge-dir",
            harness.bridge.to_str().unwrap(),
            "--instance-id",
            INSTANCE,
            "--session-id",
            SESSION,
            "--reaper-pid",
            &harness.host_pid.to_string(),
            "--reaper-start-filetime",
            &harness.host_creation,
            "--nonce",
            NONCE,
        ])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(restart.status.code(), Some(4));
}

#[test]
fn torn_partial_oversize_and_foreign_nonce_are_not_processed() {
    let mut harness = Harness::new("framing");
    harness.start_helper();
    assert!(
        fs::rename(&harness.request_path, harness.mailbox.join("replaced.slot")).is_err(),
        "the helper's pinned slot must not be replaceable"
    );

    // Partial header then partial body with a valid commit header would be a
    // forgery; here a stale/torn header is ignored.
    let seq = harness.seq + 1;
    let request_id = random_hex32();
    let body = harness.body(seq, &request_id, "status", json!({}));
    let bytes = serde_json::to_vec(&body).unwrap();
    write_at(&harness.request, HEADER as u64, &bytes).unwrap();
    let torn_header = Header {
        seq,
        body_len: bytes.len() as u64 + 99,
        body_crc: bfs::crc32(&bytes),
        kind: 1,
        status: 0,
        nonce: NONCE.as_bytes().try_into().unwrap(),
        request_id: request_id.as_bytes().try_into().unwrap(),
    };
    write_at(&harness.request, 0, &encode_header(&torn_header)).unwrap();
    assert!(collect_response(&harness.response, seq, Duration::from_millis(350)).is_none());

    // Partial header write (no complete CRC-valid commit) is ignored.
    harness.seq = seq;
    let seq2 = seq + 1;
    let request_id2 = random_hex32();
    let body2 = harness.body(seq2, &request_id2, "status", json!({}));
    let bytes2 = serde_json::to_vec(&body2).unwrap();
    write_at(&harness.request, HEADER as u64, &bytes2).unwrap();
    write_at(&harness.request, 0, &[0u8; 100]).unwrap();
    assert!(collect_response(&harness.response, seq2, Duration::from_millis(300)).is_none());

    // Foreign nonce header is ignored rather than acknowledged.
    harness.seq = seq2;
    let seq3 = seq2 + 1;
    let request_id3 = random_hex32();
    let body3 = harness.body(seq3, &request_id3, "status", json!({}));
    let bytes3 = serde_json::to_vec(&body3).unwrap();
    submit_frame(
        &harness.request,
        seq3,
        &request_id3,
        "88888888888888888888888888888888",
        &bytes3,
    )
    .unwrap();
    assert!(collect_response(&harness.response, seq3, Duration::from_millis(300)).is_none());

    // Oversize committed body length is ignored before allocation.
    harness.seq = seq3;
    let seq4 = seq3 + 1;
    let request_id4 = random_hex32();
    let oversize = Header {
        seq: seq4,
        body_len: REQUEST_CAP as u64 + 1,
        body_crc: 1,
        kind: 1,
        status: 0,
        nonce: NONCE.as_bytes().try_into().unwrap(),
        request_id: request_id4.as_bytes().try_into().unwrap(),
    };
    write_at(&harness.request, 0, &encode_header(&oversize)).unwrap();
    assert!(collect_response(&harness.response, seq4, Duration::from_millis(300)).is_none());

    // The slot still works after every rejected publication.
    harness.seq = seq4;
    let status = harness.exchange("status", json!({}));
    assert_eq!(status["status"], "applied");

    // Foreign session and traversal names are rejected by the envelope/ref
    // validator, including after a valid header.
    let mut foreign = harness.body(
        harness.seq + 1,
        &random_hex32(),
        "read_batch",
        json!({
            "refs": [{"ref": {"kind": "job_record", "job_id": JOB}}]
        }),
    );
    foreign["session_id"] = json!(SESSION_B);
    let rejected = harness.exchange_raw(foreign).1;
    assert_eq!(rejected["status"], "contested");
    let traversal = harness.exchange(
        "read_batch",
        json!({"refs": [{"ref": {"kind": "artifact_file", "artifact_id": ARTIFACT, "name": "../../sentinel"}}]}),
    );
    assert_eq!(traversal["status"], "contested");
    assert_eq!(
        traversal["result"]["reads"][0]["error"]["code"],
        "invalid_request"
    );
}

#[test]
fn unsafe_files_links_ads_reparse_and_contested_staging_are_rejected() {
    let mut harness = Harness::new("unsafe");
    harness.start_helper();

    // A hardlinked record has more than one link and is not accepted.
    let jobs = harness.instance.join("jobs");
    let sentinel = jobs.join("sentinel.bin");
    write_private_file(&sentinel, b"sentinel");
    let linked = jobs.join(format!("{JOB}.json"));
    fs::hard_link(&sentinel, &linked).unwrap();
    let hardlink = harness.read_job(None);
    assert_eq!(hardlink["status"], "contested");
    assert_eq!(fs::read(&sentinel).unwrap(), b"sentinel");
    fs::remove_file(&linked).unwrap();

    // An alternate data stream on a normal record is rejected.
    let record = json!({
        "job_id": JOB, "instance_id": INSTANCE, "session_id": SESSION,
        "project_id": PROJECT, "state": "queued", "log": "", "log_truncated": false,
        "wire_version": 1, "created_unix_ms": now_ms(),
    });
    let bytes = serde_json::to_vec(&record).unwrap();
    assert_eq!(
        harness.write_job("create_new", &bytes, None)["status"],
        "applied"
    );
    let ads = format!("{}:hidden", linked.display());
    fs::write(&ads, b"ads").unwrap();
    let with_ads = harness.read_job(None);
    assert_eq!(with_ads["status"], "contested");
    let _ = fs::remove_file(&ads);
    fs::remove_file(&linked).unwrap();

    // A junction inside the artifact tree must be rejected, not followed.
    let artifacts = harness.instance.join("artifacts-v1");
    let target = harness.root.join("junction-target");
    fs::create_dir(&target).unwrap();
    let junction = artifacts.join(ARTIFACT);
    let created = Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .arg(&junction)
        .arg(&target)
        .status()
        .unwrap()
        .success();
    if created {
        let reparse = harness.exchange(
            "read_batch",
            json!({"refs": [{"ref": {"kind": "artifact_file", "artifact_id": ARTIFACT, "name": "payload"}}]}),
        );
        assert_eq!(reparse["status"], "contested");
        fs::remove_dir(&junction).unwrap();
    }

    // Contested staging with an unknown entry is retained, not generically
    // deleted. A matching unpublished staging set is discarded.
    let staging = artifacts.join(ARTIFACT);
    make_private_dir(&staging);
    write_private_file(&staging.join("payload"), b"hello");
    write_private_file(&staging.join("unknown.bin"), b"keep");
    write_private_file(
        &staging.join("staged.json"),
        &serde_json::to_vec(&json!({
            "version": 1, "state": "staging", "artifact_id": ARTIFACT,
            "owner": harness.owner(), "reserved_bytes": 5, "byte_count": 5,
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
        }))
        .unwrap(),
    );
    let contested = harness.exchange(
        "discard_staging",
        json!({"artifact_id": ARTIFACT, "owner": harness.owner()}),
    );
    assert_eq!(contested["status"], "contested");
    assert!(staging.join("unknown.bin").is_file());

    fs::remove_file(staging.join("unknown.bin")).unwrap();
    let discarded = harness.exchange(
        "discard_staging",
        json!({"artifact_id": ARTIFACT, "owner": harness.owner()}),
    );
    assert_eq!(discarded["status"], "applied");
    assert!(!staging.exists());
    assert!(
        !harness
            .instance
            .join("artifacts-v1")
            .join("sentinel")
            .exists()
    );
}

#[test]
fn helper_discard_accepts_only_settled_render_copy_residue() {
    let mut harness = Harness::new("helper-render-residue");
    harness.start_helper();
    let terminal_id = "art1_dddddddddddddddddddddddddddddddd";
    let active_id = "art1_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
    let unrelated_id = "art1_ffffffffffffffffffffffffffffffff";
    write_render_residue(&harness, terminal_id, &"4".repeat(32), false, false);
    write_render_residue(&harness, active_id, &"5".repeat(32), true, false);
    write_render_residue(&harness, unrelated_id, &"6".repeat(32), false, true);
    let terminal = harness.exchange(
        "discard_staging",
        json!({"artifact_id": terminal_id, "owner": harness.owner()}),
    );
    assert_eq!(terminal["status"], "applied", "{terminal}");
    assert!(
        !harness
            .instance
            .join("artifacts-v1")
            .join(terminal_id)
            .exists()
    );
    for id in [active_id, unrelated_id] {
        let pinned = harness.exchange(
            "discard_staging",
            json!({"artifact_id": id, "owner": harness.owner()}),
        );
        assert_eq!(pinned["status"], "contested", "{pinned}");
        assert!(harness.instance.join("artifacts-v1").join(id).is_dir());
    }
}

#[test]
fn generation_fence_and_exact_host_death_stop_the_helper() {
    let mut harness = Harness::new("generation");
    harness.start_helper();
    let record = json!({
        "job_id": JOB, "instance_id": INSTANCE, "session_id": SESSION,
        "project_id": PROJECT, "state": "queued", "log": "", "log_truncated": false,
        "wire_version": 1, "created_unix_ms": now_ms(),
    });
    let bytes = serde_json::to_vec(&record).unwrap();
    assert_eq!(
        harness.write_job("create_new", &bytes, None)["status"],
        "applied"
    );

    // Replacing the active generation makes the old helper exit; a write with
    // the old generation must not create a new target.
    let newer_job = format!("{INSTANCE}-{}", "9".repeat(32));
    let newer_target = harness
        .instance
        .join("jobs")
        .join(format!("{newer_job}.json"));
    harness.publish_manifest(SESSION_B);
    let seq = harness.seq + 1;
    let request_id = random_hex32();
    let mut stale_write = harness.body(
        seq,
        &request_id,
        "write_batch",
        json!({
            "owner": {
                "instance_id": INSTANCE,
                "session_id": SESSION,
                "project_id": PROJECT,
                "job_id": newer_job,
            },
            "entries": [{
                "ref": {"kind": "job_record", "job_id": newer_job},
                "mode": "create_new",
                "data_hex": "00",
            }],
        }),
    );
    stale_write["generation"]["session_id"] = json!(SESSION);
    let _ = submit_frame(
        &harness.request,
        seq,
        &request_id,
        NONCE,
        &serde_json::to_vec(&stale_write).unwrap(),
    );
    let target = harness.instance.join("jobs").join(format!("{JOB}.json"));
    assert!(harness.wait_helper_exit(Duration::from_secs(5)));
    assert!(target.is_file(), "the old record must remain untouched");
    assert_eq!(fs::read(&target).unwrap(), bytes);
    assert!(
        !newer_target.exists(),
        "a stale helper must not write a new target"
    );

    // A fresh helper dies when the exact host process ends.
    let mut second = Harness::new("host-death");
    second.start_helper();
    assert_eq!(
        second.write_job("create_new", &bytes, None)["status"],
        "applied"
    );
    second.host.kill().unwrap();
    let _ = second.host.wait();
    assert!(second.wait_helper_exit(Duration::from_secs(5)));
}

#[test]
fn worker_lock_is_held_through_cleanup_and_released_cleanup_succeeds() {
    let mut harness = Harness::new("worker");
    harness.start_helper();
    let worker = harness.instance.join("artifact-workers-v1").join(JOB);
    make_private_dir(&worker);
    write_job_owner(&worker.join("request.json"));
    write_private_file(&worker.join("worker.exit"), b"0\n");
    let lock_path = worker.join(".worker.lock");
    write_private_file(&lock_path, b"");

    let held = OpenOptions::new()
        .read(true)
        .write(true)
        .share_mode(0x7)
        .open(&lock_path)
        .unwrap();
    lock_exclusive(&held);
    let busy = harness.exchange(
        "settle_worker",
        json!({"action": "cleanup", "job_id": JOB, "owner": harness.owner()}),
    );
    assert_eq!(busy["status"], "busy", "{busy}");
    assert!(worker.join("request.json").is_file());

    unlock(&held);
    drop(held);
    let cleaned = harness.exchange(
        "settle_worker",
        json!({"action": "cleanup", "job_id": JOB, "owner": harness.owner()}),
    );
    assert_eq!(cleaned["status"], "applied", "{cleaned}");
    assert!(!worker.exists());

    // A malformed proof is retained.
    make_private_dir(&worker);
    write_private_file(&worker.join("request.json"), b"{not json");
    let contested = harness.exchange(
        "settle_worker",
        json!({"action": "cleanup", "job_id": JOB, "owner": harness.owner()}),
    );
    assert_eq!(contested["status"], "contested");
    assert!(worker.join("request.json").is_file());
}

#[test]
fn streaming_append_seal_and_resource_bounds() {
    let mut harness = Harness::new("stream");
    harness.start_helper();
    let reserved = harness.call(
        "reserve_dir",
        json!({
            "mode": "create_new",
            "ref": {"kind": "worker_dir", "job_id": JOB},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(reserved["created"], true);
    let worker = harness.instance.join("artifact-workers-v1").join(JOB);
    assert!(worker.is_dir());

    let stream_id = random_hex32();
    let created = harness.exchange(
        "stream",
        json!({
            "stream_id": stream_id, "action": "create",
            "ref": {"kind": "worker_pcm_block", "job_id": JOB, "block": 3},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(created["status"], "applied", "{created}");
    let first = harness.exchange(
        "stream",
        json!({
            "stream_id": stream_id, "action": "append", "offset": 0,
            "ref": {"kind": "worker_pcm_block", "job_id": JOB, "block": 3},
            "owner": harness.owner(), "data_hex": "01020304",
        }),
    );
    assert_eq!(first["status"], "applied");
    let wrong_offset = harness.exchange(
        "stream",
        json!({
            "stream_id": stream_id, "action": "append", "offset": 0,
            "ref": {"kind": "worker_pcm_block", "job_id": JOB, "block": 3},
            "owner": harness.owner(), "data_hex": "05",
        }),
    );
    assert_eq!(wrong_offset["status"], "contested");
    let sealed = harness.exchange(
        "stream",
        json!({
            "stream_id": stream_id, "action": "seal", "expected_bytes": 4,
            "ref": {"kind": "worker_pcm_block", "job_id": JOB, "block": 3},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(sealed["status"], "applied", "{sealed}");
    assert_eq!(fs::read(worker.join("block-3.pcm")).unwrap(), [1, 2, 3, 4]);
    assert!(!worker.join("block-3.part").exists());

    // Metadata journals larger than one write_batch are streamed in bounded
    // chunks and sealed atomically. 300 KiB exceeds the 256 KiB per-read and
    // per-write-entry caps without exceeding the 2 MiB wire body cap.
    let metadata_stream = random_hex32();
    let chunk = vec![b'j'; 60 * 1024];
    let chunk_hex: String = chunk.iter().map(|byte| format!("{byte:02x}")).collect();
    let created = harness.exchange(
        "stream",
        json!({
            "stream_id": metadata_stream, "action": "create", "mode": "replace",
            "ref": {"kind": "job_record", "job_id": JOB},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(created["status"], "applied", "{created}");
    for index in 0..5 {
        let appended = harness.exchange(
            "stream",
            json!({
                "stream_id": metadata_stream, "action": "append",
                "offset": index * chunk.len(),
                "ref": {"kind": "job_record", "job_id": JOB},
                "owner": harness.owner(), "data_hex": chunk_hex,
            }),
        );
        assert_eq!(appended["status"], "applied", "{appended}");
    }
    let sealed = harness.exchange(
        "stream",
        json!({
            "stream_id": metadata_stream, "action": "seal",
            "expected_bytes": 5 * chunk.len(),
            "ref": {"kind": "job_record", "job_id": JOB},
            "owner": harness.owner(),
        }),
    );
    assert_eq!(sealed["status"], "applied", "{sealed}");
    let journal_size = (5 * chunk.len()) as u64;
    assert_eq!(
        fs::metadata(harness.instance.join("jobs").join(format!("{JOB}.json")))
            .unwrap()
            .len(),
        journal_size
    );
    let first_chunk = harness.call(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "job_record", "job_id": JOB},
            "offset": 0, "max_bytes": 262144
        }]}),
    );
    let second_chunk = harness.call(
        "read_batch",
        json!({"refs": [{
            "ref": {"kind": "job_record", "job_id": JOB},
            "offset": 262144, "max_bytes": 262144
        }]}),
    );
    assert_eq!(first_chunk["reads"][0]["size"], journal_size);
    assert_eq!(second_chunk["reads"][0]["size"], journal_size);
    assert_eq!(
        first_chunk["reads"][0]["identity"],
        second_chunk["reads"][0]["identity"]
    );

    let too_many = harness.exchange(
        "write_batch",
        json!({
            "owner": harness.owner(),
            "entries": (0..9).map(|_| json!({
                "ref": {"kind": "job_record", "job_id": JOB},
                "mode": "replace", "data_hex": "00"
            })).collect::<Vec<_>>(),
        }),
    );
    assert_eq!(too_many["status"], "error");
    assert_eq!(too_many["error"]["code"], "too_large");
    let too_many_reads = harness.exchange(
        "read_batch",
        json!({"refs": (0..17).map(|_| json!({
            "ref": {"kind": "job_record", "job_id": JOB}
        })).collect::<Vec<_>>()}),
    );
    assert_eq!(too_many_reads["status"], "error");
    assert_eq!(too_many_reads["error"]["code"], "too_large");

    // A malformed later entry is rejected before the first mutation.
    let unapplied_job = format!("{INSTANCE}-{}", "a".repeat(32));
    let invalid_batch = harness.exchange(
        "write_batch",
        json!({
            "owner": {
                "instance_id": INSTANCE, "session_id": SESSION,
                "project_id": PROJECT, "job_id": unapplied_job,
            },
            "entries": [
                {"ref": {"kind": "job_record", "job_id": unapplied_job},
                 "mode": "create_new", "data_hex": "00"},
                {"ref": {"kind": "unknown_ref"}, "mode": "create_new", "data_hex": "00"},
            ],
        }),
    );
    assert_eq!(invalid_batch["status"], "error");
    assert!(
        !harness
            .instance
            .join("jobs")
            .join(format!("{unapplied_job}.json"))
            .exists()
    );
}

#[test]
fn cli_rejects_missing_arguments_and_wrong_host_identity() {
    let missing = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .args(["bridge-fs", "--protocol", "1"])
        .output()
        .unwrap();
    assert_eq!(missing.status.code(), Some(2));
    let output = String::from_utf8_lossy(&missing.stderr);
    assert!(output.contains("--bridge-dir"), "{output}");

    let mut harness = Harness::new("wrong-host");
    harness.start_helper();
    let duplicate = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .args([
            "bridge-fs",
            "--protocol",
            "1",
            "--bridge-dir",
            harness.bridge.to_str().unwrap(),
            "--instance-id",
            INSTANCE,
            "--session-id",
            SESSION,
            "--reaper-pid",
            &harness.host_pid.to_string(),
            "--reaper-start-filetime",
            &harness.host_creation,
            "--nonce",
            NONCE,
        ])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(duplicate.status.code(), Some(4));
    let mut wrong_harness = Harness::new("wrong-host-identity");
    let wrong = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .args([
            "bridge-fs",
            "--protocol",
            "1",
            "--bridge-dir",
            wrong_harness.bridge.to_str().unwrap(),
            "--instance-id",
            INSTANCE,
            "--session-id",
            SESSION,
            "--reaper-pid",
            &wrong_harness.host_pid.to_string(),
            "--reaper-start-filetime",
            &(wrong_harness.host_creation.parse::<u64>().unwrap() + 1).to_string(),
            "--nonce",
            NONCE,
        ])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(wrong.status.code(), Some(3));
    assert!(
        !wrong_harness
            .instance
            .join("bridge-fs-v1")
            .join(SESSION)
            .join("ready.json")
            .exists()
    );
    let _ = wrong_harness.host.kill();
    let _ = wrong_harness.host.wait();
}

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: u32,
    offset_high: u32,
    event: *mut c_void,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn LockFileEx(
        file: *mut c_void,
        flags: u32,
        reserved: u32,
        low: u32,
        high: u32,
        overlapped: *mut Overlapped,
    ) -> i32;
    fn UnlockFileEx(
        file: *mut c_void,
        reserved: u32,
        low: u32,
        high: u32,
        overlapped: *mut Overlapped,
    ) -> i32;
}

fn overlapped() -> Overlapped {
    Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: std::ptr::null_mut(),
    }
}

fn lock_exclusive(file: &File) {
    let mut lock = overlapped();
    let ok = unsafe {
        LockFileEx(
            file.as_raw_handle(),
            0x2 | 0x1,
            0,
            u32::MAX,
            u32::MAX,
            &mut lock,
        )
    };
    assert_ne!(ok, 0);
}

fn unlock(file: &File) {
    let mut lock = overlapped();
    let ok = unsafe { UnlockFileEx(file.as_raw_handle(), 0, u32::MAX, u32::MAX, &mut lock) };
    assert_ne!(ok, 0);
}
