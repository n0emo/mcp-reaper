//! Native persistent bridge filesystem helper backend (Windows).
//!
//! This child module of `artifacts_windows` reuses the reviewed handle-relative
//! primitives of the Windows artifact store: volume-root walking with reparse
//! rejection, protected private DACLs, handle-relative opens/renames/unlinks,
//! file-identity stamps, no-ADS/single-link checks and non-blocking kernel
//! locks.  It does not duplicate the Windows FFI and it never opens a caller
//! supplied path.
//!
//! The protocol and lifecycle are fixed by `docs/plans/windows-bridge-fs.md`.
//! The helper owns one private mailbox directory per REAPER bridge session,
//! publishes a ready record, and serves closed typed filesystem operations
//! from pinned request/response slots.  It has no autonomous heartbeat: an
//! acknowledged Lua tick is the only thing that can refresh the helper
//! heartbeat record.

#![allow(dead_code)]

use super::*;

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::os::windows::fs::FileExt;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

pub const PROTOCOL: u32 = 1;
pub const HEADER_BYTES: usize = 256;
pub const REQUEST_BODY_CAP: usize = 2 * 1024 * 1024;
pub const RESPONSE_BODY_CAP: usize = 4 * 1024 * 1024;
pub const REQUEST_SLOT: &str = "request.slot";
pub const RESPONSE_SLOT: &str = "response.slot";
pub const HELPER_LOCK: &str = "helper.lock";
pub const READY_NAME: &str = "ready.json";
pub const HEARTBEAT_NAME: &str = "heartbeat.json";
pub const DRAINED_NAME: &str = "drained.json";
const MAGIC: &[u8; 8] = b"MCPBFS1\n";
const HELPER_MAGIC: u32 = 1;
const HEADER_CRC_OFFSET: usize = 36;
const MAX_READ_REFS: usize = 16;
const MAX_WRITE_ENTRIES: usize = 8;
const MAX_READ_BYTES: usize = 1024 * 1024;
const MAX_READ_ONE: usize = 256 * 1024;
const MAX_WRITE_BYTES: usize = 512 * 1024;
const MAX_INVENTORY: usize = 512;
const MAX_STREAMS: usize = 16;
const MAX_STREAM_BYTES: u64 = 1024 * 1024 * 1024;
const MAX_STREAM_CHUNK: usize = 64 * 1024;
const MAX_WORKER_ENTRIES: usize = 4096;
const MAX_REPLAY: usize = 512;
const MAX_REPLAY_RESULT: usize = 64 * 1024;
const MAX_CONTROL: u64 = 16 * 1024;
const MAX_JSON_RECORD: u64 = 2 * 1024 * 1024;
const WAIT_OBJECT_0: u32 = 0;
const WAIT_TIMEOUT: u32 = 258;
const PROCESS_QUERY_LIMITED_INFORMATION: Dword = 0x1000;
const SE_KERNEL_OBJECT: Dword = 6;

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct HostFileTime {
    low: Dword,
    high: Dword,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn OpenProcess(access: Dword, inherit: Bool, process_id: Dword) -> Handle;
    fn GetProcessTimes(
        process: Handle,
        creation: *mut HostFileTime,
        exit: *mut HostFileTime,
        kernel: *mut HostFileTime,
        user: *mut HostFileTime,
    ) -> Bool;
    fn WaitForSingleObject(handle: Handle, milliseconds: Dword) -> Dword;
    fn GetCurrentProcessId() -> Dword;
}

/// A bounded helper error. Messages never contain absolute paths or raw
/// security descriptors.
#[derive(Clone, Debug)]
pub struct BridgeFsError {
    pub code: &'static str,
    pub message: String,
    pub exit: u8,
}

impl BridgeFsError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            exit: 5,
        }
    }

    fn usage(message: impl Into<String>) -> Self {
        Self {
            code: "invalid_request",
            message: message.into(),
            exit: 2,
        }
    }

    fn bind(message: impl Into<String>) -> Self {
        Self {
            code: "unsafe_destination",
            message: message.into(),
            exit: 3,
        }
    }

    fn busy(message: impl Into<String>) -> Self {
        Self {
            code: "busy",
            message: message.into(),
            exit: 4,
        }
    }

    fn io(message: impl Into<String>) -> Self {
        Self::new("io", message)
    }

    fn stale(message: impl Into<String>) -> Self {
        Self::new("stale_generation", message)
    }

    fn contested(message: impl Into<String>) -> Self {
        Self::new("contested", message)
    }

    pub fn to_value(&self) -> Value {
        json!({"code": self.code, "message": self.message})
    }
}

impl std::fmt::Display for BridgeFsError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "{}: {}", self.code, self.message)
    }
}

/// Exact invocation state after CLI validation.
#[derive(Clone, Debug)]
pub struct BridgeFsConfig {
    pub bridge_dir: PathBuf,
    pub instance_id: String,
    pub session_id: String,
    pub reaper_pid: u32,
    pub reaper_start_filetime: u64,
    pub nonce: String,
    pub build_generation: Value,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SlotHeader {
    seq: u64,
    body_len: u64,
    body_crc: u32,
    kind: u8,
    status: u8,
    nonce: [u8; 32],
    request_id: [u8; 32],
}

impl SlotHeader {
    fn encode(&self) -> [u8; HEADER_BYTES] {
        let mut out = [0u8; HEADER_BYTES];
        out[0..8].copy_from_slice(MAGIC);
        out[8..12].copy_from_slice(&PROTOCOL.to_le_bytes());
        out[12..16].copy_from_slice(&(HEADER_BYTES as u32).to_le_bytes());
        out[16..24].copy_from_slice(&self.seq.to_le_bytes());
        out[24..32].copy_from_slice(&self.body_len.to_le_bytes());
        out[32..36].copy_from_slice(&self.body_crc.to_le_bytes());
        out[40] = self.kind;
        out[41] = self.status;
        out[48..80].copy_from_slice(&self.nonce);
        out[80..112].copy_from_slice(&self.request_id);
        let crc = crc32(&out);
        out[HEADER_CRC_OFFSET..HEADER_CRC_OFFSET + 4].copy_from_slice(&crc.to_le_bytes());
        out
    }

    fn decode(bytes: &[u8; HEADER_BYTES]) -> Option<Self> {
        if &bytes[0..8] != MAGIC {
            return None;
        }
        if u32::from_le_bytes(bytes[8..12].try_into().ok()?) != PROTOCOL
            || u32::from_le_bytes(bytes[12..16].try_into().ok()?) != HEADER_BYTES as u32
        {
            return None;
        }
        let mut check = *bytes;
        check[HEADER_CRC_OFFSET..HEADER_CRC_OFFSET + 4].fill(0);
        let expected = u32::from_le_bytes(
            bytes[HEADER_CRC_OFFSET..HEADER_CRC_OFFSET + 4]
                .try_into()
                .ok()?,
        );
        if crc32(&check) != expected {
            return None;
        }
        let kind = bytes[40];
        let status = bytes[41];
        if !matches!(kind, 1 | 2) || !matches!(status, 0..=5) {
            return None;
        }
        if bytes[42..48].iter().any(|byte| *byte != 0) || bytes[112..].iter().any(|b| *b != 0) {
            return None;
        }
        let mut nonce = [0u8; 32];
        nonce.copy_from_slice(&bytes[48..80]);
        let mut request_id = [0u8; 32];
        request_id.copy_from_slice(&bytes[80..112]);
        Some(Self {
            seq: u64::from_le_bytes(bytes[16..24].try_into().ok()?),
            body_len: u64::from_le_bytes(bytes[24..32].try_into().ok()?),
            body_crc: u32::from_le_bytes(bytes[32..36].try_into().ok()?),
            kind,
            status,
            nonce,
            request_id,
        })
    }
}

/// CRC-32 (IEEE, reflected). Kept public so the Lua peer fixture and native
/// tests can use the exact same primitive.
pub fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = 0xffff_ffffu32;
    for byte in bytes {
        crc ^= u32::from(*byte);
        for _ in 0..8 {
            crc = if crc & 1 != 0 {
                (crc >> 1) ^ 0xedb8_8320
            } else {
                crc >> 1
            };
        }
    }
    !crc
}

fn read_exact_at(file: &StdFile, mut buffer: &mut [u8], mut offset: u64) -> io::Result<()> {
    while !buffer.is_empty() {
        let read = file.seek_read(buffer, offset)?;
        if read == 0 {
            return Err(io::Error::from(io::ErrorKind::UnexpectedEof));
        }
        offset += read as u64;
        buffer = &mut buffer[read..];
    }
    Ok(())
}

fn write_all_at(file: &StdFile, mut buffer: &[u8], mut offset: u64) -> io::Result<()> {
    while !buffer.is_empty() {
        let written = file.seek_write(buffer, offset)?;
        if written == 0 {
            return Err(io::Error::from(io::ErrorKind::WriteZero));
        }
        offset += written as u64;
        buffer = &buffer[written..];
    }
    Ok(())
}

fn commit_slot(file: &StdFile, header: &SlotHeader, body: &[u8]) -> io::Result<()> {
    if body.len() as u64 != header.body_len || crc32(body) != header.body_crc {
        return Err(io::Error::from(io::ErrorKind::InvalidInput));
    }
    write_all_at(file, body, HEADER_BYTES as u64)?;
    file.sync_all()?;
    let bytes = header.encode();
    write_all_at(file, &bytes, 0)?;
    file.sync_all()
}

fn read_slot_frame(
    file: &StdFile,
    expected_kind: u8,
    capacity: usize,
) -> io::Result<Option<(SlotHeader, Vec<u8>)>> {
    let mut raw = [0u8; HEADER_BYTES];
    read_exact_at(file, &mut raw, 0)?;
    let Some(header) = SlotHeader::decode(&raw) else {
        return Ok(None);
    };
    if header.kind != expected_kind || header.body_len > capacity as u64 {
        return Ok(None);
    }
    let mut body = vec![0u8; header.body_len as usize];
    read_exact_at(file, &mut body, HEADER_BYTES as u64)?;
    if crc32(&body) != header.body_crc {
        return Ok(None);
    }
    let mut again = [0u8; HEADER_BYTES];
    read_exact_at(file, &mut again, 0)?;
    if again != raw {
        return Ok(None);
    }
    Ok(Some((header, body)))
}

fn hex_lower(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(out, "{byte:02x}");
    }
    out
}

fn decode_hex(value: &str) -> Option<Vec<u8>> {
    if value.len() % 2 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(value.len() / 2);
    let bytes = value.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        let high = (bytes[index] as char).to_digit(16)?;
        let low = (bytes[index + 1] as char).to_digit(16)?;
        out.push(((high as u8) << 4) | low as u8);
        index += 2;
    }
    Some(out)
}

fn valid_hex32(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn valid_artifact_id(value: &str) -> bool {
    value.len() == 37 && value.starts_with("art1_") && valid_hex32(&value[5..])
}

fn valid_job_id(value: &str, instance: &str) -> bool {
    value.len() == 65
        && value.starts_with(instance)
        && value.as_bytes()[32] == b'-'
        && valid_hex32(&value[33..])
}

fn valid_edit_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
}

fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis().min(u128::from(u64::MAX)) as u64)
        .unwrap_or(0)
}

fn sha256_hex(bytes: &[u8]) -> [u8; 32] {
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(bytes);
    let mut out = [0u8; 32];
    out.copy_from_slice(&digest);
    out
}

fn map_artifact(error: ArtifactError) -> BridgeFsError {
    let code = match error.code() {
        "invalid_request" => "invalid_request",
        "unavailable" => "busy",
        "denied" => "unsafe_destination",
        "range" => "contested",
        "corrupt" => "contested",
        "limit" | "quota" => "too_large",
        _ => "io",
    };
    BridgeFsError::new(code, error.message().to_owned())
}

fn map_io(error: io::Error) -> BridgeFsError {
    match error.kind() {
        io::ErrorKind::NotFound => BridgeFsError::new("not_found", "Record is absent."),
        io::ErrorKind::AlreadyExists => {
            BridgeFsError::new("already_exists", "Record already exists.")
        }
        io::ErrorKind::PermissionDenied => {
            BridgeFsError::bind("Record is not in a verified private directory.")
        }
        io::ErrorKind::InvalidData | io::ErrorKind::IsADirectory => {
            BridgeFsError::contested("Record has an unsupported type.")
        }
        _ if error.raw_os_error() == Some(ERROR_SHARING_VIOLATION) => {
            BridgeFsError::busy("Record is temporarily busy.")
        }
        _ if error.raw_os_error() == Some(ERROR_LOCK_VIOLATION) => {
            BridgeFsError::busy("Record lock is held.")
        }
        _ => BridgeFsError::io("Private filesystem operation failed."),
    }
}

fn identity(stamp: &FileStamp) -> String {
    format!(
        "bfs1:{:016x}:{:016x}:{:016x}:{:016x}:{:016x}",
        stamp.id.volume, stamp.id.index, stamp.size, stamp.created, stamp.modified
    )
}

fn same_owner(actual: &Value, owner: &OwnerKey) -> bool {
    actual.get("instance_id").and_then(Value::as_str) == Some(&owner.instance)
        && actual.get("session_id").and_then(Value::as_str) == Some(&owner.session)
        && actual.get("project_id").and_then(Value::as_str) == Some(&owner.project)
        && actual.get("job_id").and_then(Value::as_str) == Some(&owner.job)
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct OwnerKey {
    instance: String,
    session: String,
    project: String,
    job: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Status {
    Applied,
    Absent,
    Contested,
    Busy,
    Error,
    Draining,
}

impl Status {
    fn byte(self) -> u8 {
        match self {
            Status::Applied => 0,
            Status::Absent => 1,
            Status::Contested => 2,
            Status::Busy => 3,
            Status::Error => 4,
            Status::Draining => 5,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Status::Applied => "applied",
            Status::Absent => "absent",
            Status::Contested => "contested",
            Status::Busy => "busy",
            Status::Error => "error",
            Status::Draining => "draining",
        }
    }

    fn from_name(value: &str) -> Option<Self> {
        Some(match value {
            "applied" => Status::Applied,
            "absent" => Status::Absent,
            "contested" => Status::Contested,
            "busy" => Status::Busy,
            "error" => Status::Error,
            "draining" => Status::Draining,
            _ => return None,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Tree {
    Jobs,
    Artifacts,
    ArtifactWorkers,
    ArtifactRequests,
    EditRequests,
    NativeScripts,
    CallbackObservations,
    RenderWorkers,
    RetiredGenerations,
}

impl Tree {
    fn name(self) -> &'static str {
        match self {
            Tree::Jobs => "jobs",
            Tree::Artifacts => "artifacts-v1",
            Tree::ArtifactWorkers => "artifact-workers-v1",
            Tree::ArtifactRequests => "artifact-requests-v1",
            Tree::EditRequests => "edit-requests",
            Tree::NativeScripts => "native-scripts",
            Tree::CallbackObservations => "callback-observations",
            Tree::RenderWorkers => "render-workers-v1",
            Tree::RetiredGenerations => "retired-generations-v1",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        Some(match value {
            "jobs" => Tree::Jobs,
            "artifacts-v1" => Tree::Artifacts,
            "artifact-workers-v1" => Tree::ArtifactWorkers,
            "artifact-requests-v1" => Tree::ArtifactRequests,
            "edit-requests" => Tree::EditRequests,
            "native-scripts" => Tree::NativeScripts,
            "callback-observations" => Tree::CallbackObservations,
            "render-workers-v1" => Tree::RenderWorkers,
            "retired-generations-v1" => Tree::RetiredGenerations,
            _ => return None,
        })
    }
}

#[derive(Clone, Debug)]
struct ResolvedRef {
    tree: Tree,
    instance: Option<String>,
    child: Option<String>,
    name: String,
    writable: bool,
}

struct Resolved {
    ref_: ResolvedRef,
    dir: Option<File>,
}

struct HostHandle {
    handle: Handle,
    pid: u32,
    creation: u64,
}

impl HostHandle {
    fn open(pid: u32, expected: u64) -> Result<Self, BridgeFsError> {
        let handle = unsafe {
            OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | READ_CONTROL | SYNCHRONIZE,
                0,
                pid,
            )
        };
        if handle.is_null() {
            return Err(BridgeFsError::bind(
                "The exact host process is unavailable; no helper was started.",
            ));
        }
        let result = (|| {
            let mut creation = HostFileTime::default();
            let mut exit = HostFileTime::default();
            let mut kernel = HostFileTime::default();
            let mut user = HostFileTime::default();
            if unsafe { GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) }
                == 0
            {
                return Err(BridgeFsError::bind(
                    "The host process creation time cannot be verified.",
                ));
            }
            let creation = ((creation.high as u64) << 32) | u64::from(creation.low);
            if creation != expected || creation == 0 {
                return Err(BridgeFsError::bind(
                    "The host process creation identity does not match.",
                ));
            }
            verify_kernel_owner(handle)?;
            Ok(Self {
                handle,
                pid,
                creation,
            })
        })();
        if result.is_err() {
            unsafe {
                CloseHandle(handle);
            }
        }
        result
    }

    fn alive(&self) -> bool {
        matches!(unsafe { WaitForSingleObject(self.handle, 0) }, WAIT_TIMEOUT)
    }
}

impl Drop for HostHandle {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.handle);
        }
    }
}

fn verify_kernel_owner(handle: Handle) -> Result<(), BridgeFsError> {
    let user =
        current_user_sid().map_err(|_| BridgeFsError::bind("Current user SID unavailable."))?;
    let mut owner: *mut c_void = std::ptr::null_mut();
    let mut group: *mut c_void = std::ptr::null_mut();
    let mut dacl: *mut c_void = std::ptr::null_mut();
    let mut sacl: *mut c_void = std::ptr::null_mut();
    let mut descriptor: *mut c_void = std::ptr::null_mut();
    let status = unsafe {
        GetSecurityInfo(
            handle,
            SE_KERNEL_OBJECT,
            OWNER_SECURITY_INFORMATION,
            &mut owner,
            &mut group,
            &mut dacl,
            &mut sacl,
            &mut descriptor,
        )
    };
    let result = if status != 0 || descriptor.is_null() || owner.is_null() {
        Err(BridgeFsError::bind(
            "The host process owner cannot be verified.",
        ))
    } else if unsafe { EqualSid(owner, user.as_ptr().cast_mut().cast()) } == 0 {
        Err(BridgeFsError::bind(
            "The host process is not owned by the current user.",
        ))
    } else {
        Ok(())
    };
    if !descriptor.is_null() {
        unsafe {
            LocalFree(descriptor);
        }
    }
    result
}

struct WorkerLock(Option<StdFile>);

impl Drop for WorkerLock {
    fn drop(&mut self) {
        if let Some(file) = self.0.take() {
            let mut overlapped = Overlapped {
                internal: 0,
                internal_high: 0,
                offset: 0,
                offset_high: 0,
                event: std::ptr::null_mut(),
            };
            let _ = unsafe {
                UnlockFileEx(file.as_raw_handle(), 0, u32::MAX, u32::MAX, &mut overlapped)
            };
        }
    }
}

impl WorkerLock {
    fn file(&self) -> &StdFile {
        self.0.as_ref().expect("worker lock")
    }
}

#[derive(Clone)]
struct ReplayEntry {
    digest: [u8; 32],
    status: Status,
    result: Option<Value>,
    error: Option<BridgeFsError>,
}

struct StreamState {
    dir: File,
    part: StdFile,
    part_name: String,
    final_name: String,
    owner: OwnerKey,
    offset: u64,
    stream_id: String,
    replace: bool,
    expected: Option<String>,
}

struct Service {
    config: BridgeFsConfig,
    instance: File,
    instances: File,
    session_dir: File,
    request: StdFile,
    response: StdFile,
    _helper_lock: StdFile,
    host: HostHandle,
    last_seq: u64,
    last_tick_seq: u64,
    replay: BTreeMap<String, ReplayEntry>,
    replay_order: VecDeque<String>,
    streams: HashMap<String, StreamState>,
    draining: bool,
    started_unix_ms: u64,
    ready: Value,
}

impl Service {
    fn open(config: BridgeFsConfig) -> Result<Self, BridgeFsError> {
        validate_config(&config)?;
        let bridge = walk_directory(&config.bridge_dir, false, DIRECTORY_WRITE)
            .map_err(|_| BridgeFsError::bind("The bridge root is unavailable or unsafe."))?;
        verify_private_acl(bridge.file.as_raw_handle())
            .map_err(|_| BridgeFsError::bind("The bridge root DACL is not private."))?;
        let instances =
            open_existing_child_directory(&bridge, "instances", true).map_err(|_| {
                BridgeFsError::bind("The instances directory is unavailable or unsafe.")
            })?;
        let instance = open_existing_child_directory(&instances, &config.instance_id, true)
            .map_err(|_| BridgeFsError::bind("The bridge instance directory is unsafe."))?;
        let root = open_child_directory(&instance, "bridge-fs-v1", true)
            .map_err(|_| BridgeFsError::bind("The bridge-fs directory cannot be secured."))?;
        let session_dir = open_child_directory(&root, &config.session_id, true).map_err(|_| {
            BridgeFsError::bind("The bridge-fs session directory cannot be secured.")
        })?;

        let helper_lock =
            open_or_create_lock_file(&session_dir, HELPER_LOCK).map_err(map_artifact)?;
        try_exclusive_lock(&helper_lock).map_err(|error| {
            if error.code() == "unavailable" {
                BridgeFsError::busy("Another bridge-fs helper owns this session.")
            } else {
                map_artifact(error)
            }
        })?;
        // A drained session is retired. A supervisor restart must use a new
        // bridge session rather than resurrect this mailbox.
        match read_regular_at(&session_dir, DRAINED_NAME, MAX_CONTROL) {
            Ok(Some(_)) => {
                return Err(BridgeFsError::busy(
                    "This bridge-fs session has already been drained.",
                ));
            }
            Ok(None) => {}
            Err(error) => return Err(map_artifact(error)),
        }

        let host = HostHandle::open(config.reaper_pid, config.reaper_start_filetime)?;
        let request = open_or_create_slot(&session_dir, REQUEST_SLOT, REQUEST_BODY_CAP)?;
        let response = open_or_create_slot(&session_dir, RESPONSE_SLOT, RESPONSE_BODY_CAP)?;
        reset_slot(&request)?;
        reset_slot(&response)?;

        let started_unix_ms = now_unix_ms();
        let helper_pid = unsafe { GetCurrentProcessId() };
        let ready = json!({
            "schema": "mcp-reaper-bridge-fs-ready-v1",
            "protocol": PROTOCOL,
            "nonce": config.nonce.clone(),
            "instance_id": config.instance_id.clone(),
            "session_id": config.session_id.clone(),
            "build_generation": config.build_generation.clone(),
            "host": {
                "process_id": config.reaper_pid,
                "creation_filetime": config.reaper_start_filetime.to_string(),
                "process_start_kind": "windows-creation-handle",
            },
            "helper": {
                "process_id": helper_pid,
                "started_unix_ms": started_unix_ms,
            },
            "mailbox": {
                "relative": format!("instances/{}/bridge-fs-v1/{}", config.instance_id, config.session_id),
                "request": REQUEST_SLOT,
                "response": RESPONSE_SLOT,
                "header_bytes": HEADER_BYTES,
                "request_capacity": REQUEST_BODY_CAP,
                "response_capacity": RESPONSE_BODY_CAP,
            },
        });
        let mut service = Self {
            config,
            instance,
            instances,
            session_dir,
            request,
            response,
            _helper_lock: helper_lock,
            host,
            last_seq: 0,
            last_tick_seq: 0,
            replay: BTreeMap::new(),
            replay_order: VecDeque::new(),
            streams: HashMap::new(),
            draining: false,
            started_unix_ms,
            ready,
        };
        service.write_ready()?;
        Ok(service)
    }

    fn write_ready(&mut self) -> Result<(), BridgeFsError> {
        let value = self.ready.clone();
        self.write_control(READY_NAME, &value)
    }

    fn write_control(&self, name: &'static str, value: &Value) -> Result<(), BridgeFsError> {
        let bytes = serde_json::to_vec(value)
            .map_err(|_| BridgeFsError::io("Control record serialization failed."))?;
        if bytes.len() as u64 > MAX_CONTROL {
            return Err(BridgeFsError::new(
                "too_large",
                "Control record exceeds 16 KiB.",
            ));
        }
        let temporary = format!("{name}.{}.tmp", self.config.session_id);
        clear_private_temporary(&self.session_dir, &temporary, MAX_CONTROL)
            .map_err(map_artifact)?;
        persist_bytes(&self.session_dir, &temporary, name, &bytes, true).map_err(map_io)?;
        sync_directory(&self.session_dir).map_err(map_artifact)
    }

    fn ready_value(&self) -> Value {
        self.ready.clone()
    }

    fn read_manifest(&self) -> Result<Option<Value>, BridgeFsError> {
        let name = format!("{}.json", self.config.instance_id);
        let read = read_regular_at(&self.instances, &name, MAX_CONTROL);
        let (bytes, _) = match read {
            Ok(Some(value)) => value,
            Ok(None) => return Ok(None),
            Err(error) => return Err(map_artifact(error)),
        };
        serde_json::from_slice::<Value>(&bytes)
            .map(Some)
            .map_err(|_| BridgeFsError::contested("Instance manifest is malformed."))
    }

    fn read_retirement(&self) -> Result<Option<Value>, BridgeFsError> {
        let dir =
            match open_existing_child_directory(&self.instance, "retired-generations-v1", true) {
                Ok(dir) => dir,
                Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
                Err(error) => return Err(map_io(error)),
            };
        let name = format!("{}.json", self.config.session_id);
        match read_regular_at(&dir, &name, MAX_CONTROL) {
            Ok(Some((bytes, _))) => serde_json::from_slice::<Value>(&bytes)
                .map(Some)
                .map_err(|_| BridgeFsError::contested("Retirement proof is malformed.")),
            Ok(None) => Ok(None),
            Err(error) => Err(map_artifact(error)),
        }
    }

    /// Verify the exact host generation. Called before every mutation. A
    /// stopping (`heartbeat_unix_ms == 0`) generation rejects new mutations but
    /// remains drainable.
    fn fence(&self, allow_stopping: bool) -> Result<(), BridgeFsError> {
        if !self.host.alive() {
            return Err(BridgeFsError::new(
                "host_gone",
                "The exact host process ended.",
            ));
        }
        if self.host.pid != self.config.reaper_pid
            || self.host.creation != self.config.reaper_start_filetime
        {
            return Err(BridgeFsError::stale(
                "The held host creation identity no longer matches.",
            ));
        }
        if let Some(proof) = self.read_retirement()? {
            if proof.get("instance_id").and_then(Value::as_str) == Some(&self.config.instance_id)
                && proof.get("session_id").and_then(Value::as_str) == Some(&self.config.session_id)
                && proof.get("writes_stopped").and_then(Value::as_bool) == Some(true)
            {
                return Err(BridgeFsError::stale(
                    "This bridge generation has been retired.",
                ));
            }
            return Err(BridgeFsError::contested(
                "A contested retirement record pins this generation.",
            ));
        }
        let Some(manifest) = self.read_manifest()? else {
            return Err(BridgeFsError::stale("The instance manifest is absent."));
        };
        if manifest.get("instance_id").and_then(Value::as_str) != Some(&self.config.instance_id)
            || manifest.get("session_id").and_then(Value::as_str) != Some(&self.config.session_id)
            || manifest.get("process_start_kind").and_then(Value::as_str)
                != Some("windows-creation-handle")
            || manifest.get("process_start").and_then(Value::as_str)
                != Some(&self.config.reaper_start_filetime.to_string())
            || manifest
                .get("process_id")
                .and_then(Value::as_str)
                .and_then(|value| value.parse::<u32>().ok())
                != Some(self.config.reaper_pid)
        {
            return Err(BridgeFsError::stale(
                "The instance manifest names a different generation.",
            ));
        }
        let heartbeat = manifest
            .get("heartbeat_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| BridgeFsError::contested("Instance heartbeat is malformed."))?;
        if heartbeat == 0 && !allow_stopping {
            return Err(BridgeFsError::new(
                "draining",
                "The bridge generation is stopping; no new writes are accepted.",
            ));
        }
        Ok(())
    }

    fn generation_exit_check(&self) -> Result<(), BridgeFsError> {
        if !self.host.alive() {
            return Err(BridgeFsError::new(
                "host_gone",
                "The exact host process ended.",
            ));
        }
        match self.read_retirement() {
            Ok(Some(_)) => return Err(BridgeFsError::stale("This generation retired.")),
            Ok(None) => {}
            Err(error) if error.code == "not_found" => {}
            Err(error) => return Err(error),
        }
        let Some(manifest) = self.read_manifest()? else {
            return Err(BridgeFsError::stale("The instance manifest is absent."));
        };
        if manifest.get("session_id").and_then(Value::as_str) != Some(&self.config.session_id)
            || manifest
                .get("process_id")
                .and_then(Value::as_str)
                .and_then(|value| value.parse::<u32>().ok())
                != Some(self.config.reaper_pid)
            || manifest.get("process_start").and_then(Value::as_str)
                != Some(&self.config.reaper_start_filetime.to_string())
        {
            return Err(BridgeFsError::stale(
                "The active instance generation changed.",
            ));
        }
        Ok(())
    }

    fn parse_owner(&self, value: &Value) -> Result<OwnerKey, BridgeFsError> {
        let object = value
            .as_object()
            .ok_or_else(|| BridgeFsError::usage("owner must be an object."))?;
        let field = |name: &str| {
            object
                .get(name)
                .and_then(Value::as_str)
                .ok_or_else(|| BridgeFsError::usage(format!("owner.{name} is required.")))
        };
        let owner = OwnerKey {
            instance: field("instance_id")?.to_owned(),
            session: field("session_id")?.to_owned(),
            project: field("project_id")?.to_owned(),
            job: field("job_id")?.to_owned(),
        };
        if owner.instance != self.config.instance_id
            || owner.session != self.config.session_id
            || !valid_hex32(&owner.project)
            || !valid_job_id(&owner.job, &self.config.instance_id)
        {
            return Err(BridgeFsError::contested(
                "owner is not the bound instance/session generation.",
            ));
        }
        Ok(owner)
    }

    fn resolve_ref(&self, value: &Value, for_write: bool) -> Result<ResolvedRef, BridgeFsError> {
        let object = value
            .as_object()
            .ok_or_else(|| BridgeFsError::usage("ref must be an object."))?;
        let kind = object
            .get("kind")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("ref.kind is required."))?;
        let requested_instance = match object.get("instance_id") {
            Some(value) => Some(
                value
                    .as_str()
                    .filter(|value| valid_hex32(value))
                    .ok_or_else(|| BridgeFsError::usage("Invalid ref.instance_id."))?,
            ),
            None => None,
        };
        if for_write && requested_instance.is_some() {
            return Err(BridgeFsError::usage(
                "Foreign instance references are read-only.",
            ));
        }
        if requested_instance.is_some()
            && !matches!(
                kind,
                "job_record" | "job_sidecar" | "native_script" | "native_callback" | "inventory"
            )
        {
            return Err(BridgeFsError::usage(
                "This reference kind does not accept an instance scope.",
            ));
        }
        let instance = requested_instance.map(str::to_owned);
        let expected_instance = instance
            .as_deref()
            .unwrap_or(self.config.instance_id.as_str());
        let required = |name: &str| {
            object
                .get(name)
                .and_then(Value::as_str)
                .ok_or_else(|| BridgeFsError::usage(format!("ref.{name} is required.")))
        };
        let optional_bool = |name: &str| object.get(name).and_then(Value::as_bool).unwrap_or(false);
        let reject_extra = |allowed: &[&str]| -> Result<(), BridgeFsError> {
            for key in object.keys() {
                if !allowed.contains(&key.as_str()) {
                    return Err(BridgeFsError::usage(format!("unknown ref member {key:?}.")));
                }
            }
            Ok(())
        };
        let (tree, child, name, writable) = match kind {
            "job_record" => {
                reject_extra(&["kind", "job_id", "backup", "instance_id"])?;
                let job = required("job_id")?;
                if !valid_job_id(job, expected_instance) {
                    return Err(BridgeFsError::usage("Invalid job ID."));
                }
                let name = if optional_bool("backup") {
                    format!("{job}.json.previous")
                } else {
                    format!("{job}.json")
                };
                (Tree::Jobs, None, name, true)
            }
            "job_sidecar" => {
                reject_extra(&["kind", "job_id", "instance_id"])?;
                let job = required("job_id")?;
                if !valid_job_id(job, expected_instance) {
                    return Err(BridgeFsError::usage("Invalid job ID."));
                }
                (Tree::Jobs, None, format!("{job}.mcp-artifact.json"), true)
            }
            "artifact_file" => {
                reject_extra(&["kind", "artifact_id", "name"])?;
                let id = required("artifact_id")?;
                if !valid_artifact_id(id) {
                    return Err(BridgeFsError::usage("Invalid artifact ID."));
                }
                let (file, writable) = match required("name")? {
                    "record" => ("record.json", true),
                    "record_temp" => ("record.json.tmp", true),
                    "staged" => ("staged.json", true),
                    "reservation" => ("reservation.json", true),
                    "payload" => ("payload", true),
                    "payload_part" => ("payload.part", true),
                    "render_copy_active" => (".render-copy-active", false),
                    "render_copy_script" => (".render-copy.ps1", false),
                    other => {
                        return Err(BridgeFsError::usage(format!(
                            "Unknown artifact file name {other:?}."
                        )));
                    }
                };
                if for_write && !writable {
                    return Err(BridgeFsError::usage(
                        "This artifact control file is read-only to the protocol.",
                    ));
                }
                (
                    Tree::Artifacts,
                    Some(id.to_owned()),
                    file.to_owned(),
                    writable,
                )
            }
            "artifact_request" => {
                reject_extra(&["kind", "request_id"])?;
                let id = required("request_id")?;
                if !valid_hex32(id) {
                    return Err(BridgeFsError::usage("Invalid artifact request ID."));
                }
                (Tree::ArtifactRequests, None, format!("{id}.json"), true)
            }
            "edit_request" => {
                reject_extra(&["kind", "request_id", "phase", "backup"])?;
                let id = required("request_id")?;
                if !valid_edit_id(id) {
                    return Err(BridgeFsError::usage("Invalid edit request ID."));
                }
                let phase = required("phase")?;
                if !matches!(phase, "started" | "outcome" | "retiring") {
                    return Err(BridgeFsError::usage("Invalid edit request phase."));
                }
                let suffix = if optional_bool("backup") {
                    ".previous"
                } else {
                    ""
                };
                (
                    Tree::EditRequests,
                    None,
                    format!("edit-{}.{}.json{suffix}", id.to_ascii_lowercase(), phase),
                    true,
                )
            }
            "native_script" | "native_callback" => {
                reject_extra(&["kind", "script_id", "backup", "instance_id"])?;
                let script = required("script_id")?;
                if !valid_job_id(script, expected_instance) {
                    return Err(BridgeFsError::usage("Invalid native script ID."));
                }
                let tree = if kind == "native_script" {
                    Tree::NativeScripts
                } else {
                    Tree::CallbackObservations
                };
                let suffix = if optional_bool("backup") {
                    ".json.previous"
                } else {
                    ".json"
                };
                (tree, None, format!("{script}{suffix}"), true)
            }
            "worker_pcm_block" => {
                reject_extra(&["kind", "job_id", "block"])?;
                let job = required("job_id")?;
                if !valid_job_id(job, &self.config.instance_id) {
                    return Err(BridgeFsError::usage("Invalid worker job ID."));
                }
                let block = object
                    .get("block")
                    .and_then(Value::as_u64)
                    .ok_or_else(|| BridgeFsError::usage("ref.block is required."))?;
                if block > 999_999 {
                    return Err(BridgeFsError::usage("ref.block is out of range."));
                }
                (
                    Tree::ArtifactWorkers,
                    Some(job.to_owned()),
                    format!("block-{block}.part"),
                    true,
                )
            }
            "worker_control" => {
                reject_extra(&["kind", "job_id", "name"])?;
                let job = required("job_id")?;
                if !valid_job_id(job, &self.config.instance_id) {
                    return Err(BridgeFsError::usage("Invalid worker job ID."));
                }
                let (file, writable) = match required("name")? {
                    "request" => ("request.json", true),
                    "ready" => ("ready.json", true),
                    "sealed" => ("sealed.json", true),
                    "progress" => ("progress.json", true),
                    "cancel" => ("cancel.json", true),
                    "finished" => ("finished.json", true),
                    "error" => ("error.json", true),
                    "worker_cleanup" => ("worker-cleanup.json", true),
                    "worker_exit" => ("worker.exit", false),
                    other => {
                        return Err(BridgeFsError::usage(format!(
                            "Unknown worker control name {other:?}."
                        )));
                    }
                };
                if for_write && !writable {
                    return Err(BridgeFsError::usage(
                        "This worker control file is read-only to the protocol.",
                    ));
                }
                (
                    Tree::ArtifactWorkers,
                    Some(job.to_owned()),
                    file.to_owned(),
                    writable,
                )
            }
            "render_worker" => {
                reject_extra(&["kind", "token"])?;
                let token = required("token")?;
                if token.len() != 43
                    || !token.starts_with("mcp-render-")
                    || !valid_hex32(&token[11..])
                {
                    return Err(BridgeFsError::usage("Invalid render worker token."));
                }
                (Tree::RenderWorkers, None, format!("{token}.json"), true)
            }
            "retired_generation" => {
                reject_extra(&["kind", "session_id"])?;
                let session = required("session_id")?;
                if !valid_hex32(session) {
                    return Err(BridgeFsError::usage("Invalid retired generation ID."));
                }
                (
                    Tree::RetiredGenerations,
                    None,
                    format!("{session}.json"),
                    false,
                )
            }
            "instance_manifest" => {
                return Err(BridgeFsError::usage(
                    "instance_manifest is read-only and only valid in read_batch.",
                ));
            }
            "inventory" => {
                reject_extra(&["kind", "tree", "artifact_id", "job_id", "instance_id"])?;
                let tree = Tree::parse(required("tree")?)
                    .ok_or_else(|| BridgeFsError::usage("Unknown inventory tree."))?;
                if instance.is_some()
                    && !matches!(
                        tree,
                        Tree::Jobs | Tree::NativeScripts | Tree::CallbackObservations
                    )
                {
                    return Err(BridgeFsError::usage(
                        "This inventory tree does not accept an instance scope.",
                    ));
                }
                let child = match (tree, object.get("artifact_id"), object.get("job_id")) {
                    (Tree::Artifacts, Some(value), None) => {
                        let id = value
                            .as_str()
                            .filter(|value| valid_artifact_id(value))
                            .ok_or_else(|| {
                                BridgeFsError::usage("Invalid inventory artifact ID.")
                            })?;
                        Some(id.to_owned())
                    }
                    (Tree::ArtifactWorkers, None, Some(value)) => {
                        let job = value
                            .as_str()
                            .filter(|value| valid_job_id(value, &self.config.instance_id))
                            .ok_or_else(|| BridgeFsError::usage("Invalid inventory job ID."))?;
                        Some(job.to_owned())
                    }
                    (_, None, None) => None,
                    _ => {
                        return Err(BridgeFsError::usage(
                            "Inventory child does not match its tree.",
                        ));
                    }
                };
                return Ok(ResolvedRef {
                    tree,
                    instance,
                    child,
                    name: String::new(),
                    writable: false,
                });
            }
            other => {
                return Err(BridgeFsError::usage(format!(
                    "Unknown reference kind {other:?}."
                )));
            }
        };
        if !simple_name(&name) {
            return Err(BridgeFsError::usage(
                "Reference resolves to an invalid file name.",
            ));
        }
        Ok(ResolvedRef {
            tree,
            instance,
            child,
            name,
            writable,
        })
    }

    fn open_tree_in(
        &self,
        instance: &File,
        ref_: &ResolvedRef,
    ) -> Result<Option<File>, BridgeFsError> {
        let tree = match open_existing_child_directory(instance, ref_.tree.name(), true) {
            Ok(tree) => tree,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(map_io(error)),
        };
        match &ref_.child {
            Some(child) => match open_existing_child_directory(&tree, child, true) {
                Ok(directory) => Ok(Some(directory)),
                Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
                Err(error) => Err(map_io(error)),
            },
            None => Ok(Some(tree)),
        }
    }

    fn open_resolved(&self, ref_: &ResolvedRef) -> Result<Option<File>, BridgeFsError> {
        if let Some(instance_id) = ref_.instance.as_deref() {
            if instance_id != self.config.instance_id {
                let foreign =
                    match open_existing_child_directory(&self.instances, instance_id, true) {
                        Ok(foreign) => foreign,
                        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
                        Err(error) => return Err(map_io(error)),
                    };
                return self.open_tree_in(&foreign, ref_);
            }
        }
        self.open_tree_in(&self.instance, ref_)
    }

    fn read_instances_inventory(&self, max_bytes: u64) -> Result<Value, BridgeFsError> {
        let limit = usize::try_from(max_bytes)
            .unwrap_or(MAX_INVENTORY)
            .clamp(1, MAX_INVENTORY);
        let names = list_directory(&self.instances).map_err(map_artifact)?;
        let mut entries = Vec::new();
        for raw in names {
            let Ok(name) = String::from_utf8(raw) else {
                continue;
            };
            if !valid_hex32(&name) {
                continue;
            }
            let stamp = match stat_at(&self.instances, &name) {
                Ok(stamp) if is_directory_stamp(&stamp) => stamp,
                Ok(_) => continue,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) => return Err(map_io(error)),
            };
            entries.push(json!({
                "name": name,
                "kind": "directory",
                "size": Value::Null,
                "identity": identity(&stamp),
            }));
            if entries.len() > limit {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "too_large", "message": "Instance inventory exceeds the requested bound."}
                }));
            }
        }
        Ok(json!({"status": "ok", "entries": entries}))
    }

    fn read_instance_manifest(
        &self,
        value: &Value,
        offset: u64,
        max_bytes: u64,
        expected: Option<&str>,
    ) -> Result<Value, BridgeFsError> {
        let object = value
            .as_object()
            .ok_or_else(|| BridgeFsError::usage("instance_manifest ref must be an object."))?;
        for key in object.keys() {
            if !matches!(key.as_str(), "kind" | "instance_id") {
                return Err(BridgeFsError::usage(
                    "Unknown instance_manifest reference member.",
                ));
            }
        }
        let instance = object
            .get("instance_id")
            .and_then(Value::as_str)
            .unwrap_or(&self.config.instance_id);
        if !valid_hex32(instance) {
            return Err(BridgeFsError::usage(
                "Invalid instance_manifest instance ID.",
            ));
        }
        let name = format!("{instance}.json");
        self.read_named_slice(&self.instances, &name, offset, max_bytes, expected)
    }

    fn read_named_slice(
        &self,
        directory: &File,
        name: &str,
        offset: u64,
        max_bytes: u64,
        expected: Option<&str>,
    ) -> Result<Value, BridgeFsError> {
        let opened = match open_stable_file(directory, name, None, false) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Ok(json!({"status": "absent"}));
            }
            Err(error) => return Err(map_io(error)),
        };
        let stamp = opened.stamp().map_err(map_artifact)?;
        if let Some(expected) = expected
            && expected != identity(&stamp)
        {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "identity_conflict", "message": "File identity changed before the read."}
            }));
        }
        if offset > stamp.size {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "invalid_request", "message": "Read offset is beyond the file."}
            }));
        }
        let length = (stamp.size - offset).min(max_bytes);
        let mut bytes = vec![0u8; length as usize];
        if length > 0 {
            opened.read_exact_at(&mut bytes, offset).map_err(map_io)?;
        }
        let after = stat_at(directory, name).map_err(map_io)?;
        if !same_file_entry(&stamp, &after) || stamp != opened.stamp().map_err(map_artifact)? {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "contested", "message": "File changed while it was read."}
            }));
        }
        Ok(json!({
            "status": "ok",
            "bytes_hex": hex_lower(&bytes),
            "offset": offset,
            "size": stamp.size,
            "identity": identity(&stamp),
        }))
    }

    fn read_ref(
        &self,
        value: &Value,
        offset: u64,
        max_bytes: u64,
        expected: Option<&str>,
    ) -> Result<Value, BridgeFsError> {
        if value.get("kind").and_then(Value::as_str) == Some("instance_manifest") {
            return self.read_instance_manifest(value, offset, max_bytes, expected);
        }
        if value.get("kind").and_then(Value::as_str) == Some("inventory")
            && value.get("tree").and_then(Value::as_str) == Some("instances")
        {
            let object = value
                .as_object()
                .ok_or_else(|| BridgeFsError::usage("inventory ref must be an object."))?;
            for key in object.keys() {
                if !matches!(key.as_str(), "kind" | "tree") {
                    return Err(BridgeFsError::usage(
                        "The instances inventory accepts only kind and tree.",
                    ));
                }
            }
            return self.read_instances_inventory(max_bytes);
        }
        let ref_ = self.resolve_ref(value, false)?;
        if ref_.name.is_empty() {
            let limit = usize::try_from(max_bytes)
                .unwrap_or(MAX_INVENTORY)
                .clamp(1, MAX_INVENTORY);
            let Some(directory) = self.open_resolved(&ref_)? else {
                return Ok(json!({"status": "absent"}));
            };
            let names = list_directory(&directory).map_err(map_artifact)?;
            if names.len() > limit {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "too_large", "message": "Inventory exceeds the requested bound."}
                }));
            }
            let mut entries = Vec::with_capacity(names.len());
            for raw in names {
                let Ok(name) = String::from_utf8(raw) else {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "contested", "message": "Inventory contains a non-UTF-8 entry."}
                    }));
                };
                if !simple_name(&name) {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "contested", "message": "Inventory contains an unsafe entry."}
                    }));
                }
                let stamp = stat_at(&directory, &name).map_err(map_io)?;
                entries.push(json!({
                    "name": name,
                    "kind": if is_directory_stamp(&stamp) { "directory" } else { "file" },
                    "size": if is_directory_stamp(&stamp) { Value::Null } else { json!(stamp.size) },
                    "identity": identity(&stamp),
                }));
            }
            return Ok(json!({"status": "ok", "entries": entries}));
        }
        let Some(directory) = self.open_resolved(&ref_)? else {
            return Ok(json!({"status": "absent"}));
        };
        self.read_named_slice(&directory, &ref_.name, offset, max_bytes, expected)
    }

    fn read_batch(&self, request: &Value) -> Result<(Status, Value), BridgeFsError> {
        let refs = request
            .get("refs")
            .and_then(Value::as_array)
            .ok_or_else(|| BridgeFsError::usage("refs must be an array."))?;
        if refs.is_empty() || refs.len() > MAX_READ_REFS {
            return Err(BridgeFsError::new(
                "too_large",
                "A read batch requires 1..=16 references.",
            ));
        }
        let inventory_limit = request
            .get("inventory_limit")
            .and_then(Value::as_u64)
            .unwrap_or(MAX_INVENTORY as u64);
        if inventory_limit == 0 || inventory_limit as usize > MAX_INVENTORY {
            return Err(BridgeFsError::usage("Inventory limit is out of bounds."));
        }
        let mut rows = Vec::with_capacity(refs.len());
        let mut overall = Status::Applied;
        let mut any_ok = false;
        let mut any_contested = false;
        let mut total = 0usize;
        for entry in refs {
            let object = entry
                .as_object()
                .ok_or_else(|| BridgeFsError::usage("read ref entry must be an object."))?;
            for key in object.keys() {
                if !matches!(
                    key.as_str(),
                    "ref" | "offset" | "max_bytes" | "expected_identity"
                ) {
                    return Err(BridgeFsError::usage(format!(
                        "Unknown read ref member {key:?}."
                    )));
                }
            }
            let reference = object
                .get("ref")
                .ok_or_else(|| BridgeFsError::usage("read ref.ref is required."))?;
            let offset = object.get("offset").and_then(Value::as_u64).unwrap_or(0);
            let is_inventory = reference.get("kind").and_then(Value::as_str) == Some("inventory");
            let max_bytes =
                object
                    .get("max_bytes")
                    .and_then(Value::as_u64)
                    .unwrap_or(if is_inventory {
                        inventory_limit
                    } else {
                        MAX_READ_ONE as u64
                    });
            if max_bytes == 0 || max_bytes as usize > MAX_READ_ONE {
                return Err(BridgeFsError::new(
                    "too_large",
                    "A read slice must be 1..=262144 bytes.",
                ));
            }
            let expected = object.get("expected_identity").and_then(Value::as_str);
            let row = match self.read_ref(reference, offset, max_bytes, expected) {
                Ok(row) => row,
                Err(error) => {
                    let status = status_for_error(&error);
                    json!({"status": status.name(), "error": error.to_value()})
                }
            };
            let status = match row.get("status").and_then(Value::as_str) {
                Some("ok") => Status::Applied,
                Some(value) => Status::from_name(value).unwrap_or(Status::Error),
                None => Status::Error,
            };
            match status {
                Status::Applied => any_ok = true,
                Status::Contested | Status::Error => any_contested = true,
                _ => {}
            }
            if let Some(bytes) = row.get("bytes_hex").and_then(Value::as_str) {
                total = total.saturating_add(bytes.len() / 2);
                if total > MAX_READ_BYTES {
                    return Err(BridgeFsError::new(
                        "too_large",
                        "Read batch exceeds the 1 MiB decoded byte cap.",
                    ));
                }
            }
            rows.push(row);
        }
        if any_contested {
            overall = Status::Contested;
        } else if !any_ok {
            overall = Status::Absent;
        }
        Ok((overall, json!({"reads": rows})))
    }

    fn write_batch(&mut self, request: &Value) -> Result<(Status, Value), BridgeFsError> {
        self.fence(false)?;
        let owner = self.parse_owner(
            request
                .get("owner")
                .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
        )?;
        let entries = request
            .get("entries")
            .and_then(Value::as_array)
            .ok_or_else(|| BridgeFsError::usage("entries must be an array."))?;
        if entries.is_empty() || entries.len() > MAX_WRITE_ENTRIES {
            return Err(BridgeFsError::new(
                "too_large",
                "A write batch requires 1..=8 entries.",
            ));
        }
        // Validate and bound the complete batch before the first mutation.
        // Per-entry I/O can still fail after earlier durable acks, but a
        // malformed or oversized request never partially applies.
        let mut prepared = Vec::with_capacity(entries.len());
        let mut total = 0usize;
        for entry in entries {
            let object = entry
                .as_object()
                .ok_or_else(|| BridgeFsError::usage("write entry must be an object."))?;
            for key in object.keys() {
                if !matches!(
                    key.as_str(),
                    "ref" | "mode" | "data_hex" | "expected_identity"
                ) {
                    return Err(BridgeFsError::usage(format!(
                        "Unknown write entry member {key:?}."
                    )));
                }
            }
            let reference = object
                .get("ref")
                .cloned()
                .ok_or_else(|| BridgeFsError::usage("write entry.ref is required."))?;
            let mode = object
                .get("mode")
                .and_then(Value::as_str)
                .ok_or_else(|| BridgeFsError::usage("write entry.mode is required."))?;
            if !matches!(mode, "create_new" | "replace") {
                return Err(BridgeFsError::usage(
                    "write mode must be create_new or replace.",
                ));
            }
            let data = object
                .get("data_hex")
                .and_then(Value::as_str)
                .and_then(decode_hex)
                .ok_or_else(|| BridgeFsError::usage("write entry.data_hex is invalid."))?;
            total = total.saturating_add(data.len());
            if data.len() > MAX_READ_ONE {
                return Err(BridgeFsError::new(
                    "too_large",
                    "One write entry exceeds 262144 bytes.",
                ));
            }
            if total > MAX_WRITE_BYTES {
                return Err(BridgeFsError::new(
                    "too_large",
                    "Write batch exceeds the 512 KiB cap.",
                ));
            }
            let resolved = self.resolve_ref(&reference, true)?;
            if resolved.name.is_empty() {
                return Err(BridgeFsError::usage(
                    "An inventory reference is not writable.",
                ));
            }
            if let Some(job) = ref_job_id(&resolved) {
                if job != owner.job {
                    return Err(BridgeFsError::contested(
                        "The write owner does not own this job reference.",
                    ));
                }
            }
            prepared.push((
                reference,
                mode.to_owned(),
                data,
                object
                    .get("expected_identity")
                    .and_then(Value::as_str)
                    .map(str::to_owned),
            ));
        }
        let mut rows = Vec::with_capacity(prepared.len());
        let mut overall = Status::Applied;
        for (reference, mode, data, expected) in &prepared {
            let row = match self.write_one(&owner, reference, mode, data, expected.as_deref()) {
                Ok(row) => row,
                Err(error) => {
                    let status = status_for_error(&error);
                    json!({"status": status.name(), "error": error.to_value()})
                }
            };
            let status = row
                .get("status")
                .and_then(Value::as_str)
                .and_then(Status::from_name)
                .unwrap_or(Status::Error);
            if status != Status::Applied {
                overall = if status == Status::Busy {
                    Status::Busy
                } else if overall == Status::Applied {
                    status
                } else {
                    overall
                };
            }
            rows.push(row);
        }
        Ok((overall, json!({"writes": rows, "directory_synced": true})))
    }

    fn write_one(
        &self,
        owner: &OwnerKey,
        reference: &Value,
        mode: &str,
        data: &[u8],
        expected: Option<&str>,
    ) -> Result<Value, BridgeFsError> {
        // Narrow the generation window between batch admission and this
        // individual durable publication.
        self.fence(false)?;
        let ref_ = self.resolve_ref(reference, true)?;
        if ref_.name.is_empty() {
            return Err(BridgeFsError::usage(
                "An inventory reference is not writable.",
            ));
        }
        if let Some(job_id) = ref_job_id(&ref_) {
            if job_id != owner.job {
                return Err(BridgeFsError::contested(
                    "The write owner does not own this job reference.",
                ));
            }
        }
        let Some(directory) = self.open_resolved(&ref_)? else {
            return Ok(json!({"status": "absent"}));
        };
        let target = &ref_.name;
        let existing = match stat_at(&directory, target) {
            Ok(stamp) => Some(stamp),
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(error) => return Err(map_io(error)),
        };
        if let Some(expected) = expected {
            match existing {
                Some(stamp) if identity(&stamp) == expected => {}
                _ => {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "identity_conflict", "message": "Write target identity changed."}
                    }));
                }
            }
        }
        if mode == "create_new" && existing.is_some() {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "already_exists", "message": "create_new target already exists."}
            }));
        }
        let temporary = format!(".{}.{}.tmp", target, self.config.session_id);
        clear_private_temporary(&directory, &temporary, MAX_JSON_RECORD).map_err(map_artifact)?;
        let replace = mode == "replace";
        persist_bytes(&directory, &temporary, target, data, replace).map_err(map_io)?;
        sync_directory(&directory).map_err(map_artifact)?;
        let stamp = stat_at(&directory, target).map_err(map_io)?;
        Ok(json!({
            "status": "applied",
            "identity": identity(&stamp),
            "size": stamp.size,
            "durable": true,
        }))
    }

    fn reserve_dir(&mut self, request: &Value) -> Result<Value, BridgeFsError> {
        self.fence(false)?;
        let reference = request
            .get("ref")
            .and_then(Value::as_object)
            .ok_or_else(|| BridgeFsError::usage("ref is required."))?;
        let kind = reference
            .get("kind")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("ref.kind is required."))?;
        let mode = request
            .get("mode")
            .and_then(Value::as_str)
            .unwrap_or("create_new");
        if !matches!(mode, "create_new" | "ensure") {
            return Err(BridgeFsError::usage(
                "reserve_dir mode must be create_new or ensure.",
            ));
        }
        match kind {
            "tree" => {
                if mode != "ensure" {
                    return Err(BridgeFsError::usage(
                        "Tree reservation only supports ensure.",
                    ));
                }
                for key in reference.keys() {
                    if !matches!(key.as_str(), "kind" | "tree") {
                        return Err(BridgeFsError::usage("Unknown tree reservation member."));
                    }
                }
                let tree = reference
                    .get("tree")
                    .and_then(Value::as_str)
                    .and_then(Tree::parse)
                    .ok_or_else(|| BridgeFsError::usage("Unknown reservation tree."))?;
                let existed =
                    open_existing_child_directory(&self.instance, tree.name(), true).is_ok();
                let directory =
                    open_child_directory(&self.instance, tree.name(), true).map_err(map_io)?;
                if !existed {
                    sync_directory(&self.instance).map_err(map_artifact)?;
                }
                let stamp = directory.stamp().map_err(map_artifact)?;
                Ok(json!({
                    "status": "applied",
                    "created": !existed,
                    "identity": identity(&stamp),
                }))
            }
            "render_dir" => {
                // Use the generation's existing directory handle. Opening a
                // second read-only chain conflicts with our live writer.
                if mode != "create_new" || reference.len() != 2 {
                    return Err(BridgeFsError::usage(
                        "Invalid render directory reservation.",
                    ));
                }
                let token = reference
                    .get("token")
                    .and_then(Value::as_str)
                    .filter(|s| s.strip_prefix("mcp-render-").is_some_and(valid_hex32))
                    .ok_or_else(|| BridgeFsError::usage("Invalid render worker token."))?;
                self.parse_owner(
                    request
                        .get("owner")
                        .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
                )?;
                let name = format!("{token}.transaction");
                let directory = match create_child_directory_new(&self.instance, &name, true) {
                    Ok(directory) => directory,
                    Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                        return Ok(json!({
                            "status": "contested",
                            "error": {"code": "already_exists", "message": "Directory already exists."}
                        }));
                    }
                    Err(error) => return Err(map_io(error)),
                };
                sync_directory(&self.instance).map_err(map_artifact)?;
                let stamp = directory.stamp().map_err(map_artifact)?;
                Ok(json!({"status": "applied", "created": true, "identity": identity(&stamp)}))
            }
            "artifact_dir" | "worker_dir" => {
                for key in reference.keys() {
                    if !matches!(key.as_str(), "kind" | "artifact_id" | "job_id") {
                        return Err(BridgeFsError::usage(
                            "Unknown directory reservation member.",
                        ));
                    }
                }
                let owner = self.parse_owner(
                    request
                        .get("owner")
                        .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
                )?;
                let (parent_name, child) = if kind == "artifact_dir" {
                    let id = reference
                        .get("artifact_id")
                        .and_then(Value::as_str)
                        .filter(|value| valid_artifact_id(value))
                        .ok_or_else(|| BridgeFsError::usage("Invalid artifact directory ID."))?;
                    ("artifacts-v1", id.to_owned())
                } else {
                    let job = reference
                        .get("job_id")
                        .and_then(Value::as_str)
                        .filter(|value| valid_job_id(value, &self.config.instance_id))
                        .ok_or_else(|| BridgeFsError::usage("Invalid worker directory job ID."))?;
                    if job != owner.job {
                        return Err(BridgeFsError::contested(
                            "The directory owner does not own this worker job.",
                        ));
                    }
                    ("artifact-workers-v1", job.to_owned())
                };
                let parent = match open_existing_child_directory(&self.instance, parent_name, true)
                {
                    Ok(parent) => parent,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        return Ok(json!({"status": "absent"}));
                    }
                    Err(error) => return Err(map_io(error)),
                };
                let (directory, created) = if mode == "ensure" {
                    match open_existing_child_directory(&parent, &child, true) {
                        Ok(directory) => (directory, false),
                        Err(error) if error.kind() == io::ErrorKind::NotFound => (
                            create_child_directory_new(&parent, &child, true).map_err(map_io)?,
                            true,
                        ),
                        Err(error) => return Err(map_io(error)),
                    }
                } else {
                    match create_child_directory_new(&parent, &child, true) {
                        Ok(directory) => (directory, true),
                        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                            return Ok(json!({
                                "status": "contested",
                                "error": {"code": "already_exists", "message": "Directory already exists."}
                            }));
                        }
                        Err(error) => return Err(map_io(error)),
                    }
                };
                if created {
                    sync_directory(&parent).map_err(map_artifact)?;
                }
                let stamp = directory.stamp().map_err(map_artifact)?;
                Ok(json!({
                    "status": "applied",
                    "created": created,
                    "identity": identity(&stamp),
                }))
            }
            other => Err(BridgeFsError::usage(format!(
                "Unknown directory reservation kind {other:?}."
            ))),
        }
    }

    fn stream(&mut self, request: &Value) -> Result<Value, BridgeFsError> {
        self.fence(false)?;
        let owner = self.parse_owner(
            request
                .get("owner")
                .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
        )?;
        let stream_id = request
            .get("stream_id")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("stream_id is required."))?;
        if !valid_hex32(stream_id) {
            return Err(BridgeFsError::usage("Invalid stream ID."));
        }
        let action = request
            .get("action")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("stream action is required."))?;
        match action {
            "create" => {
                if self.streams.len() >= MAX_STREAMS {
                    return Err(BridgeFsError::busy("Too many open streams."));
                }
                if self.streams.contains_key(stream_id) {
                    return Err(BridgeFsError::contested("Stream ID is already open."));
                }
                let ref_ = self.resolve_ref(
                    request
                        .get("ref")
                        .ok_or_else(|| BridgeFsError::usage("stream ref is required."))?,
                    true,
                )?;
                let mode = request
                    .get("mode")
                    .and_then(Value::as_str)
                    .unwrap_or("replace");
                if !matches!(mode, "replace" | "create_new") {
                    return Err(BridgeFsError::usage(
                        "stream mode must be replace or create_new.",
                    ));
                }
                let (part_name, final_name, replace) = match ref_.tree {
                    Tree::ArtifactWorkers
                        if ref_.name.starts_with("block-") && ref_.name.ends_with(".part") =>
                    {
                        (
                            ref_.name.clone(),
                            format!("{}.pcm", &ref_.name[..ref_.name.len() - 5]),
                            false,
                        )
                    }
                    Tree::Artifacts if ref_.name == "payload.part" => {
                        ("payload.part".to_owned(), "payload".to_owned(), false)
                    }
                    _ if ref_.writable && !ref_.name.is_empty() => (
                        format!("{}.{}.tmp", ref_.name, self.config.session_id),
                        ref_.name.clone(),
                        mode == "replace",
                    ),
                    _ => {
                        return Err(BridgeFsError::usage(
                            "Streams are only supported for writable typed file destinations.",
                        ));
                    }
                };
                let child = ref_.child.as_deref();
                if ref_.tree == Tree::ArtifactWorkers && child != Some(owner.job.as_str()) {
                    return Err(BridgeFsError::contested(
                        "The stream owner does not own the worker job.",
                    ));
                }
                if let Some(job) = ref_job_id(&ref_) {
                    if job != owner.job {
                        return Err(BridgeFsError::contested(
                            "The stream owner does not own this job reference.",
                        ));
                    }
                }
                let expected = request
                    .get("expected_identity")
                    .and_then(Value::as_str)
                    .map(str::to_owned);
                let Some(directory) = self.open_resolved(&ref_)? else {
                    return Ok(json!({"status": "absent"}));
                };
                let existing = match stat_at(&directory, &final_name) {
                    Ok(stamp) => Some(stamp),
                    Err(error) if error.kind() == io::ErrorKind::NotFound => None,
                    Err(error) => return Err(map_io(error)),
                };
                if !replace && existing.is_some() {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "already_exists", "message": "Sealed stream target exists."}
                    }));
                }
                if let Some(expected) = &expected {
                    match existing {
                        Some(stamp) if &identity(&stamp) == expected => {}
                        _ => {
                            return Ok(json!({
                                "status": "contested",
                                "error": {"code": "identity_conflict", "message": "Stream target identity changed."}
                            }));
                        }
                    }
                }
                let part = match create_private_file_with_share(
                    &directory,
                    &part_name,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                ) {
                    Ok(file) => file,
                    Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                        return Ok(json!({
                            "status": "contested",
                            "error": {"code": "already_exists", "message": "Stream part already exists."}
                        }));
                    }
                    Err(error) => return Err(map_io(error)),
                };
                part.sync_all().map_err(map_io)?;
                self.streams.insert(
                    stream_id.to_owned(),
                    StreamState {
                        dir: directory,
                        part,
                        part_name,
                        final_name,
                        owner,
                        offset: 0,
                        stream_id: stream_id.to_owned(),
                        replace,
                        expected,
                    },
                );
                Ok(json!({
                    "status": "applied",
                    "stream_id": stream_id,
                    "offset": 0,
                    "durable": false,
                }))
            }
            "append" => {
                let offset = request
                    .get("offset")
                    .and_then(Value::as_u64)
                    .ok_or_else(|| BridgeFsError::usage("stream offset is required."))?;
                let data = request
                    .get("data_hex")
                    .and_then(Value::as_str)
                    .and_then(decode_hex)
                    .ok_or_else(|| BridgeFsError::usage("stream data_hex is invalid."))?;
                if data.is_empty() || data.len() > MAX_STREAM_CHUNK {
                    return Err(BridgeFsError::new(
                        "too_large",
                        "A stream append requires 1..=65536 bytes.",
                    ));
                }
                let Some(stream) = self.streams.get(stream_id) else {
                    return Err(BridgeFsError::new("not_found", "Stream is not open."));
                };
                if stream.owner != owner {
                    return Err(BridgeFsError::contested("Stream owner changed."));
                }
                if offset != stream.offset {
                    return Err(BridgeFsError::contested(
                        "Stream append offset is not current.",
                    ));
                }
                if stream.offset.saturating_add(data.len() as u64) > MAX_STREAM_BYTES {
                    return Err(BridgeFsError::new("too_large", "Stream exceeds 1 GiB."));
                }
                let stream = self.streams.get_mut(stream_id).expect("stream");
                write_all_at(&stream.part, &data, stream.offset).map_err(map_io)?;
                stream.offset += data.len() as u64;
                Ok(json!({
                    "status": "applied",
                    "stream_id": stream_id,
                    "offset": stream.offset,
                    "durable": false,
                }))
            }
            "seal" => {
                let expected_bytes = request.get("expected_bytes").and_then(Value::as_u64);
                let Some(stream) = self.streams.get(stream_id) else {
                    return Err(BridgeFsError::new("not_found", "Stream is not open."));
                };
                if stream.owner != owner {
                    return Err(BridgeFsError::contested("Stream owner changed."));
                }
                if let Some(expected) = expected_bytes
                    && expected != stream.offset
                {
                    return Err(BridgeFsError::contested(
                        "Sealed byte count does not match.",
                    ));
                }
                let current = match stat_at(&stream.dir, &stream.final_name) {
                    Ok(stamp) => Some(stamp),
                    Err(error) if error.kind() == io::ErrorKind::NotFound => None,
                    Err(error) => return Err(map_io(error)),
                };
                if !stream.replace && current.is_some() {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "already_exists", "message": "Sealed stream target appeared."}
                    }));
                }
                if let Some(expected) = &stream.expected {
                    match current {
                        Some(stamp) if &identity(&stamp) == expected => {}
                        _ => {
                            return Ok(json!({
                                "status": "contested",
                                "error": {"code": "identity_conflict", "message": "Stream target identity changed before seal."}
                            }));
                        }
                    }
                }
                let replace = stream.replace;
                let stream = self.streams.remove(stream_id).expect("stream");
                stream.part.sync_all().map_err(map_io)?;
                if let Err(error) =
                    rename_handle(&stream.dir, &stream.part, &stream.final_name, replace)
                {
                    self.streams.insert(stream_id.to_owned(), stream);
                    return Err(map_io(error));
                }
                stream.part.sync_all().map_err(map_io)?;
                sync_directory(&stream.dir).map_err(map_artifact)?;
                let stamp = stat_at(&stream.dir, &stream.final_name).map_err(map_io)?;
                Ok(json!({
                    "status": "applied",
                    "stream_id": stream.stream_id,
                    "offset": stream.offset,
                    "identity": identity(&stamp),
                    "size": stamp.size,
                    "durable": true,
                }))
            }
            "abort" => {
                let Some(stream) = self.streams.remove(stream_id) else {
                    return Ok(json!({"status": "absent"}));
                };
                if stream.owner != owner {
                    self.streams.insert(stream_id.to_owned(), stream);
                    return Err(BridgeFsError::contested("Stream owner changed."));
                }
                delete_handle(&stream.part).map_err(map_io)?;
                Ok(json!({"status": "applied", "stream_id": stream_id, "aborted": true}))
            }
            other => Err(BridgeFsError::usage(format!(
                "Unknown stream action {other:?}."
            ))),
        }
    }

    fn settle_worker(&mut self, request: &Value) -> Result<Value, BridgeFsError> {
        self.fence(false)?;
        let job = request
            .get("job_id")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("job_id is required."))?;
        if !valid_job_id(job, &self.config.instance_id) {
            return Err(BridgeFsError::usage("Invalid worker job ID."));
        }
        let owner = self.parse_owner(
            request
                .get("owner")
                .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
        )?;
        if owner.job != job {
            return Err(BridgeFsError::contested(
                "The worker owner job does not match.",
            ));
        }
        let action = request
            .get("action")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("action is required."))?;
        if !matches!(action, "probe" | "cleanup") {
            return Err(BridgeFsError::usage(
                "worker action must be probe or cleanup.",
            ));
        }
        let unlaunched = request
            .get("unlaunched")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let parent =
            match open_existing_child_directory(&self.instance, "artifact-workers-v1", true) {
                Ok(parent) => parent,
                Err(error) if error.kind() == io::ErrorKind::NotFound => {
                    return Ok(json!({"status": "absent"}));
                }
                Err(error) => return Err(map_io(error)),
            };
        let directory = match open_existing_child_directory(&parent, job, true) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Ok(json!({"status": "absent"}));
            }
            Err(error) => return Err(map_io(error)),
        };
        let names = list_directory(&directory).map_err(map_artifact)?;
        if names.len() > MAX_WORKER_ENTRIES {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "too_large", "message": "Worker directory exceeds the entry cap."}
            }));
        }
        if action == "probe" {
            let mut entries = Vec::new();
            for raw in names {
                let name = String::from_utf8(raw)
                    .map_err(|_| BridgeFsError::contested("Worker entry is not UTF-8."))?;
                let stamp = stat_at(&directory, &name).map_err(map_io)?;
                entries.push(json!({
                    "name": name,
                    "kind": if is_directory_stamp(&stamp) { "directory" } else { "file" },
                    "size": if is_directory_stamp(&stamp) { Value::Null } else { json!(stamp.size) },
                    "identity": identity(&stamp),
                }));
            }
            let lock = match open_regular_file(&directory, ".worker.lock", None, true) {
                Ok(file) => {
                    let file = file.into_std();
                    match try_exclusive_lock(&file) {
                        Ok(()) => "free",
                        Err(error) if error.code() == "unavailable" => "held",
                        Err(_) => "contested",
                    }
                }
                Err(error) if error.kind() == io::ErrorKind::NotFound => "absent",
                Err(_) => "contested",
            };
            return Ok(json!({"status": "applied", "entries": entries, "lock": lock}));
        }
        let mut stamps = BTreeMap::new();
        for raw in names {
            let Ok(name) = String::from_utf8(raw) else {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Worker entry is not UTF-8."}
                }));
            };
            if name == ".worker.lock" {
                continue;
            }
            if !known_worker_entry(&name) {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Unknown worker entry retained."}
                }));
            }
            let stamp = stat_at(&directory, &name).map_err(map_io)?;
            if is_directory_stamp(&stamp) {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Worker subdirectory retained."}
                }));
            }
            stamps.insert(name, stamp);
        }
        let request_record = match read_regular_at(&directory, "request.json", MAX_CONTROL) {
            Ok(value) => value.map(|(bytes, _)| bytes),
            Err(error) => return Err(map_artifact(error)),
        };
        let request_ok = match request_record {
            Some(bytes) => {
                let value: Value = serde_json::from_slice(&bytes)
                    .map_err(|_| BridgeFsError::contested("Worker request is malformed."))?;
                value.get("protocol").and_then(Value::as_u64) == Some(1)
                    && value.get("event").and_then(Value::as_str) == Some("capture")
                    && value
                        .get("owner")
                        .is_some_and(|actual| same_owner(actual, &owner))
            }
            None => false,
        };
        let marker = match read_regular_at(&directory, "worker-cleanup.json", MAX_CONTROL) {
            Ok(value) => value.map(|(bytes, _)| bytes),
            Err(error) => return Err(map_artifact(error)),
        };
        let marker_ok = match marker {
            Some(bytes) => {
                let value: Value = serde_json::from_slice(&bytes)
                    .map_err(|_| BridgeFsError::contested("Worker cleanup proof is malformed."))?;
                value.get("protocol").and_then(Value::as_u64) == Some(1)
                    && value.get("event").and_then(Value::as_str) == Some("cleanup_confirmed")
                    && value
                        .get("owner")
                        .is_some_and(|actual| same_owner(actual, &owner))
            }
            None => false,
        };
        if !request_ok && !marker_ok {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "contested", "message": "Worker owner proof is missing or contested."}
            }));
        }
        if unlaunched {
            if marker_ok
                || stamps.contains_key("worker.exit")
                || stamps.contains_key("worker.exit.part")
                || stamps.contains_key("worker.pid")
                || stamps.contains_key("worker.pid.part")
                || stamps.contains_key("worker.exec")
            {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Unlaunched worker has launch evidence."}
                }));
            }
        } else if !marker_ok {
            let Some(exit_bytes) = read_regular_at(&directory, "worker.exit", 16)
                .map_err(map_artifact)?
                .map(|(bytes, _)| bytes)
            else {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Owned worker exit is not confirmed."}
                }));
            };
            let valid = exit_bytes.ends_with(b"\n")
                && exit_bytes.len() >= 2
                && exit_bytes.len() <= 4
                && exit_bytes[..exit_bytes.len() - 1]
                    .iter()
                    .all(|byte| byte.is_ascii_digit())
                && String::from_utf8_lossy(&exit_bytes[..exit_bytes.len() - 1])
                    .parse::<u16>()
                    .is_ok_and(|code| code <= 255);
            if !valid {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Owned worker exit is malformed."}
                }));
            }
        }
        let lock_file = open_worker_lock_for_delete(&directory)?;
        let lock = match try_exclusive_lock(&lock_file) {
            Ok(()) => WorkerLock(Some(lock_file)),
            Err(error) if error.code() == "unavailable" => {
                return Ok(json!({
                    "status": "busy",
                    "error": {"code": "busy", "message": "The worker kernel lock is still held."}
                }));
            }
            Err(error) => return Err(map_artifact(error)),
        };
        // Revalidate the captured entries before the first destructive step.
        for (name, stamp) in &stamps {
            match stat_at(&directory, name) {
                Ok(current) if same_file_entry(stamp, &current) => {}
                _ => {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "contested", "message": "Worker directory changed during cleanup."}
                    }));
                }
            }
        }
        for (name, stamp) in &stamps {
            if name == "request.json" || name == "worker.exit" || name == "worker-cleanup.json" {
                continue;
            }
            unlink_at(&directory, name, Some(stamp)).map_err(map_artifact)?;
        }
        for name in ["worker.exit", "request.json", "worker-cleanup.json"] {
            if let Some(stamp) = stamps.get(name) {
                unlink_at(&directory, name, Some(stamp)).map_err(map_artifact)?;
            }
        }
        // Mark the still-locked kernel lock file for deletion while the exact
        // lock is held, then release it and remove the now-empty directory.
        delete_handle(lock.file()).map_err(map_io)?;
        drop(lock);
        let dir_stamp = directory.stamp().map_err(map_artifact)?;
        remove_directory_at(&parent, job, Some(&dir_stamp)).map_err(map_artifact)?;
        sync_directory(&parent).map_err(map_artifact)?;
        Ok(json!({"status": "applied", "removed": true}))
    }

    fn discard_staging(&mut self, request: &Value) -> Result<Value, BridgeFsError> {
        self.fence(false)?;
        let artifact = request
            .get("artifact_id")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("artifact_id is required."))?;
        if !valid_artifact_id(artifact) {
            return Err(BridgeFsError::usage("Invalid artifact ID."));
        }
        let owner = self.parse_owner(
            request
                .get("owner")
                .ok_or_else(|| BridgeFsError::usage("owner is required."))?,
        )?;
        let parent = match open_existing_child_directory(&self.instance, "artifacts-v1", true) {
            Ok(parent) => parent,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Ok(json!({"status": "absent"}));
            }
            Err(error) => return Err(map_io(error)),
        };
        let directory = match open_existing_child_directory(&parent, artifact, true) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Ok(json!({"status": "absent"}));
            }
            Err(error) => return Err(map_io(error)),
        };
        let names = list_directory(&directory).map_err(map_artifact)?;
        if names.len() > 32 {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "too_large", "message": "Artifact staging exceeds the entry cap."}
            }));
        }
        let mut known = Vec::new();
        let mut proof = false;
        let mut render_proof = false;
        let mut render_script = false;
        for raw in names {
            let Ok(name) = String::from_utf8(raw) else {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Artifact staging entry is not UTF-8."}
                }));
            };
            if name == "record.json" || name == "record.json.tmp" {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Artifact is published or has metadata evidence; retained."}
                }));
            }
            if name == ".render-copy-active" {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "An active render copy pins the artifact staging directory."}
                }));
            }
            let is_proof = name == "staged.json" || name == "reservation.json";
            let is_temp = name
                .strip_prefix("staged.json.")
                .or_else(|| name.strip_prefix("reservation.json."))
                .is_some_and(|suffix| {
                    suffix.len() == 36 && suffix.ends_with(".tmp") && valid_hex32(&suffix[..32])
                });
            if name == ".render-copy.ps1" {
                render_script = true;
            } else if !is_proof && !is_temp && !matches!(name.as_str(), "payload" | "payload.part")
            {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Unknown artifact staging entry retained."}
                }));
            }
            if is_proof {
                let bytes = read_regular_at(&directory, &name, MAX_CONTROL)
                    .map_err(map_artifact)?
                    .map(|(bytes, _)| bytes)
                    .ok_or_else(|| {
                        BridgeFsError::contested("Artifact staging proof disappeared.")
                    })?;
                let value: Value = serde_json::from_slice(&bytes).map_err(|_| {
                    BridgeFsError::contested("Artifact staging proof is malformed.")
                })?;
                if value.get("version").and_then(Value::as_u64) != Some(1)
                    || value.get("artifact_id").and_then(Value::as_str) != Some(artifact)
                    || value
                        .get("owner")
                        .is_none_or(|value| !same_owner(value, &owner))
                {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "contested", "message": "Artifact staging owner is contested."}
                    }));
                }
                if value.get("producer_kind").and_then(Value::as_str) == Some("render_copy") {
                    render_proof = true;
                }
                proof = true;
            }
            let stamp = stat_at(&directory, &name).map_err(map_io)?;
            known.push((name, stamp));
        }
        if render_script {
            if !render_proof {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Render copy helper residue has no render_copy reservation."}
                }));
            }
            let mut terminal = false;
            for (name, stamp) in &known {
                let Some(token) = name
                    .strip_prefix("staged.json.")
                    .and_then(|suffix| suffix.strip_suffix(".tmp"))
                else {
                    continue;
                };
                if !valid_hex32(token) {
                    continue;
                }
                let bytes = read_regular_at(&directory, name, MAX_CONTROL)
                    .map_err(map_artifact)?
                    .map(|(bytes, read_stamp)| (bytes, read_stamp))
                    .ok_or_else(|| BridgeFsError::contested("Render copy result disappeared."))?;
                if !same_file_entry(stamp, &bytes.1) {
                    return Ok(json!({
                        "status": "contested",
                        "error": {"code": "contested", "message": "Render copy result changed during cleanup."}
                    }));
                }
                let value: Value = serde_json::from_slice(&bytes.0)
                    .map_err(|_| BridgeFsError::contested("Render copy result is malformed."))?;
                if value.get("version").and_then(Value::as_u64) == Some(1)
                    && value.get("token").and_then(Value::as_str) == Some(token)
                    && matches!(
                        value.get("result").and_then(Value::as_str),
                        Some(
                            "copied"
                                | "path_denied"
                                | "source_changed"
                                | "cancelled"
                                | "deadline"
                                | "io"
                        )
                    )
                {
                    terminal = true;
                }
            }
            if !terminal {
                return Ok(json!({
                    "status": "contested",
                    "error": {"code": "contested", "message": "Render copy helper residue has no terminal result proof."}
                }));
            }
        }
        if !proof && !known.is_empty() {
            return Ok(json!({
                "status": "contested",
                "error": {"code": "contested", "message": "No exact unpublished artifact owner proof."}
            }));
        }
        for (name, stamp) in &known {
            unlink_at(&directory, name, Some(stamp)).map_err(map_artifact)?;
        }
        let dir_stamp = directory.stamp().map_err(map_artifact)?;
        remove_directory_at(&parent, artifact, Some(&dir_stamp)).map_err(map_artifact)?;
        sync_directory(&parent).map_err(map_artifact)?;
        Ok(json!({"status": "applied", "removed": true}))
    }

    fn update_instance_heartbeat(&self, tick_unix_ms: u64) -> Result<String, BridgeFsError> {
        let name = format!("{}.json", self.config.instance_id);
        let Some((bytes, _stamp)) =
            read_regular_at(&self.instances, &name, MAX_CONTROL).map_err(map_artifact)?
        else {
            return Err(BridgeFsError::stale(
                "The bound instance manifest is absent.",
            ));
        };
        let mut manifest: Value = serde_json::from_slice(&bytes)
            .map_err(|_| BridgeFsError::contested("The instance manifest is malformed."))?;
        let object = manifest
            .as_object_mut()
            .ok_or_else(|| BridgeFsError::contested("The instance manifest is not an object."))?;
        let filetime = self.config.reaper_start_filetime.to_string();
        let exact = object.get("instance_id").and_then(Value::as_str)
            == Some(self.config.instance_id.as_str())
            && object.get("session_id").and_then(Value::as_str)
                == Some(self.config.session_id.as_str())
            && object.get("process_id").and_then(Value::as_str)
                == Some(self.config.reaper_pid.to_string().as_str())
            && object.get("process_start").and_then(Value::as_str) == Some(filetime.as_str())
            && object.get("process_start_kind").and_then(Value::as_str)
                == Some("windows-creation-handle");
        if !exact {
            return Err(BridgeFsError::stale(
                "The instance manifest names a different generation.",
            ));
        }
        let current = object
            .get("heartbeat_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| BridgeFsError::contested("Instance heartbeat is malformed."))?;
        if tick_unix_ms > 0 {
            if current == 0 {
                return Err(BridgeFsError::new(
                    "draining",
                    "A stopping generation cannot be resurrected.",
                ));
            }
            if tick_unix_ms < current {
                return Err(BridgeFsError::contested(
                    "The acknowledged tick would move the heartbeat backwards.",
                ));
            }
        }
        object.insert("heartbeat_unix_ms".to_owned(), json!(tick_unix_ms));
        let bytes = serde_json::to_vec(&manifest)
            .map_err(|_| BridgeFsError::io("Instance manifest serialization failed."))?;
        if bytes.len() as u64 > MAX_CONTROL {
            return Err(BridgeFsError::new(
                "too_large",
                "The instance manifest exceeds 16 KiB.",
            ));
        }
        let temporary = format!(
            ".{}.bridge-fs.{}.tmp",
            self.config.instance_id, self.config.session_id
        );
        clear_private_temporary(&self.instances, &temporary, MAX_CONTROL).map_err(map_artifact)?;
        persist_bytes(&self.instances, &temporary, &name, &bytes, true).map_err(map_io)?;
        sync_directory(&self.instances).map_err(map_artifact)?;
        let stamp = stat_at(&self.instances, &name).map_err(map_io)?;
        Ok(identity(&stamp))
    }

    fn tick(&mut self, request: &Value) -> Result<(Status, Value), BridgeFsError> {
        let tick_unix_ms = request
            .get("tick_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| BridgeFsError::usage("tick_unix_ms is required."))?;
        let tick_seq = request
            .get("tick_seq")
            .and_then(Value::as_u64)
            .ok_or_else(|| BridgeFsError::usage("tick_seq is required."))?;
        let now = now_unix_ms();
        if tick_unix_ms > 0 && tick_unix_ms > now.saturating_add(60_000) {
            return Err(BridgeFsError::new(
                "invalid_request",
                "The Lua tick time is not plausible.",
            ));
        }
        if tick_seq <= self.last_tick_seq {
            return Err(BridgeFsError::contested("The Lua tick sequence is stale."));
        }
        // A zero tick is the explicit Lua stopping heartbeat. Every positive
        // tick is generation-fenced and must be durably reflected in the bound
        // primary instance manifest before the helper acknowledges it.
        self.fence(tick_unix_ms == 0)?;
        let manifest_identity = self.update_instance_heartbeat(tick_unix_ms)?;
        let value = json!({
            "schema": "mcp-reaper-bridge-fs-ack-v1",
            "protocol": PROTOCOL,
            "nonce": self.config.nonce,
            "instance_id": self.config.instance_id,
            "session_id": self.config.session_id,
            "acknowledged_unix_ms": tick_unix_ms,
            "acknowledged_tick_seq": tick_seq,
            "helper_unix_ms": now,
            "stopping": tick_unix_ms == 0,
            "manifest_identity": manifest_identity.clone(),
            "host": {
                "process_id": self.config.reaper_pid,
                "creation_filetime": self.config.reaper_start_filetime.to_string(),
            },
        });
        self.write_control(HEARTBEAT_NAME, &value)?;
        self.last_tick_seq = tick_seq;
        Ok((
            Status::Applied,
            json!({
                "acknowledged_unix_ms": tick_unix_ms,
                "tick_seq": tick_seq,
                "stopping": tick_unix_ms == 0,
                "manifest_identity": manifest_identity,
            }),
        ))
    }

    fn write_retirement_proof(&self, reason: &str) -> Result<(), BridgeFsError> {
        if !matches!(reason, "shutdown" | "bridge_replaced") {
            return Err(BridgeFsError::usage(
                "retire_generation_reason must be shutdown or bridge_replaced.",
            ));
        }
        let directory =
            open_child_directory(&self.instance, "retired-generations-v1", true).map_err(map_io)?;
        let name = format!("{}.json", self.config.session_id);
        let value = json!({
            "version": 1,
            "instance_id": self.config.instance_id,
            "session_id": self.config.session_id,
            "process_id": self.config.reaper_pid.to_string(),
            "process_start": self.config.reaper_start_filetime.to_string(),
            "process_start_kind": "windows-creation-handle",
            "retired_unix_ms": now_unix_ms(),
            "writes_stopped": true,
            "reason": reason,
        });
        let bytes = serde_json::to_vec(&value)
            .map_err(|_| BridgeFsError::io("Retirement proof serialization failed."))?;
        let matches_existing = |bytes: &[u8]| -> Result<bool, BridgeFsError> {
            let existing: Value = serde_json::from_slice(bytes)
                .map_err(|_| BridgeFsError::contested("Retirement proof is malformed."))?;
            Ok(existing.get("version").and_then(Value::as_u64) == Some(1)
                && existing.get("instance_id").and_then(Value::as_str)
                    == Some(&self.config.instance_id)
                && existing.get("session_id").and_then(Value::as_str)
                    == Some(&self.config.session_id)
                && existing.get("process_id").and_then(Value::as_str)
                    == Some(&self.config.reaper_pid.to_string())
                && existing.get("process_start").and_then(Value::as_str)
                    == Some(&self.config.reaper_start_filetime.to_string())
                && existing.get("process_start_kind").and_then(Value::as_str)
                    == Some("windows-creation-handle")
                && existing.get("writes_stopped").and_then(Value::as_bool) == Some(true)
                && existing.get("reason").and_then(Value::as_str) == Some(reason))
        };
        if let Some((existing, _)) =
            read_regular_at(&directory, &name, MAX_CONTROL).map_err(map_artifact)?
        {
            return if matches_existing(&existing)? {
                Ok(())
            } else {
                Err(BridgeFsError::contested(
                    "An existing retirement proof is contested.",
                ))
            };
        }
        let temporary = format!("{}.bridge-fs.tmp", self.config.session_id);
        clear_private_temporary(&directory, &temporary, MAX_CONTROL).map_err(map_artifact)?;
        match persist_bytes(&directory, &temporary, &name, &bytes, false) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                let (existing, _) = read_regular_at(&directory, &name, MAX_CONTROL)
                    .map_err(map_artifact)?
                    .ok_or_else(|| {
                        BridgeFsError::contested("Retirement proof publication raced.")
                    })?;
                if !matches_existing(&existing)? {
                    return Err(BridgeFsError::contested(
                        "A racing retirement proof is contested.",
                    ));
                }
            }
            Err(error) => return Err(map_io(error)),
        }
        sync_directory(&directory).map_err(map_artifact)
    }

    fn drain(&mut self, request: &Value) -> Result<(Status, Value), BridgeFsError> {
        self.fence(true)?;
        let reason = request
            .get("reason")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("drain reason is required."))?;
        if !matches!(reason, "shutdown" | "reload") {
            return Err(BridgeFsError::usage("Invalid drain reason."));
        }
        let retire_reason = request
            .get("retire_generation_reason")
            .and_then(Value::as_str);
        if let Some(retire_reason) = retire_reason {
            // A retirement proof may only follow a durable stopping heartbeat.
            let manifest = self
                .read_manifest()?
                .ok_or_else(|| BridgeFsError::stale("The instance manifest is absent."))?;
            if manifest.get("heartbeat_unix_ms").and_then(Value::as_u64) != Some(0) {
                return Err(BridgeFsError::contested(
                    "A retirement proof requires the stopping heartbeat.",
                ));
            }
            self.write_retirement_proof(retire_reason)?;
        }
        let value = json!({
            "schema": "mcp-reaper-bridge-fs-drained-v1",
            "protocol": PROTOCOL,
            "nonce": self.config.nonce,
            "instance_id": self.config.instance_id,
            "session_id": self.config.session_id,
            "reason": reason,
            "writes_stopped": true,
            "drained_unix_ms": now_unix_ms(),
            "host": {
                "process_id": self.config.reaper_pid,
                "creation_filetime": self.config.reaper_start_filetime.to_string(),
            },
        });
        self.write_control(DRAINED_NAME, &value)?;
        self.draining = true;
        Ok((
            Status::Draining,
            json!({
                "drained": true,
                "writes_stopped": true,
                "retired": retire_reason.is_some(),
                "retirement_reason": retire_reason,
            }),
        ))
    }

    fn status(&self) -> (Status, Value) {
        let manifest_ok = self.fence(true).is_ok();
        (
            Status::Applied,
            json!({
                "ready": self.ready,
                "host_alive": self.host.alive(),
                "generation_ok": manifest_ok,
                "last_seq": self.last_seq,
                "last_tick_seq": self.last_tick_seq,
                "open_streams": self.streams.len(),
                "writes_stopped": self.draining,
                "mailbox": {
                    "request_capacity": REQUEST_BODY_CAP,
                    "response_capacity": RESPONSE_BODY_CAP,
                    "header_bytes": HEADER_BYTES,
                },
            }),
        )
    }

    fn dispatch(&mut self, request: &Value) -> Result<(Status, Value), BridgeFsError> {
        let op = request
            .get("op")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("op is required."))?;
        match op {
            "status" => Ok(self.status()),
            "read_batch" => self.read_batch(request),
            "write_batch" => self.write_batch(request),
            "reserve_dir" => self
                .reserve_dir(request)
                .map(|value| (row_status(&value), value)),
            "stream" => self
                .stream(request)
                .map(|value| (row_status(&value), value)),
            "settle_worker" => self
                .settle_worker(request)
                .map(|value| (row_status(&value), value)),
            "discard_staging" => self
                .discard_staging(request)
                .map(|value| (row_status(&value), value)),
            "tick" => self.tick(request),
            "drain" => self.drain(request),
            other => Err(BridgeFsError::usage(format!(
                "Unknown operation {other:?}."
            ))),
        }
    }

    fn validate_envelope(
        &self,
        header: &SlotHeader,
        request: &Value,
    ) -> Result<[u8; 32], BridgeFsError> {
        let protocol = request.get("protocol").and_then(Value::as_u64);
        if protocol != Some(u64::from(PROTOCOL)) {
            return Err(BridgeFsError::usage("Unsupported protocol."));
        }
        if request.get("nonce").and_then(Value::as_str) != Some(&self.config.nonce) {
            return Err(BridgeFsError::contested(
                "The request nonce does not match.",
            ));
        }
        if request.get("session_id").and_then(Value::as_str) != Some(&self.config.session_id) {
            return Err(BridgeFsError::contested(
                "The request names another bridge session.",
            ));
        }
        if request.get("seq").and_then(Value::as_u64) != Some(header.seq) {
            return Err(BridgeFsError::contested(
                "The request sequence does not match the header.",
            ));
        }
        let request_id = request
            .get("request_id")
            .and_then(Value::as_str)
            .ok_or_else(|| BridgeFsError::usage("request_id is required."))?;
        if !valid_hex32(request_id) || request_id.as_bytes() != header.request_id {
            return Err(BridgeFsError::contested(
                "The request ID does not match the header.",
            ));
        }
        let generation = request
            .get("generation")
            .and_then(Value::as_object)
            .ok_or_else(|| BridgeFsError::usage("generation is required."))?;
        let filetime = self.config.reaper_start_filetime.to_string();
        if generation.get("instance_id").and_then(Value::as_str) != Some(&self.config.instance_id)
            || generation.get("session_id").and_then(Value::as_str) != Some(&self.config.session_id)
            || generation.get("host_pid").and_then(Value::as_u64)
                != Some(u64::from(self.config.reaper_pid))
            || generation
                .get("host_creation_filetime")
                .and_then(Value::as_str)
                != Some(filetime.as_str())
        {
            return Err(BridgeFsError::contested(
                "The request generation does not match this helper.",
            ));
        }
        let Some(object) = request.as_object() else {
            return Err(BridgeFsError::usage("Request must be an object."));
        };
        let mut canonical = object.clone();
        canonical.remove("seq");
        let encoded = serde_json::to_vec(&canonical)
            .map_err(|_| BridgeFsError::usage("Request canonicalization failed."))?;
        Ok(sha256_hex(&encoded))
    }

    fn respond(
        &self,
        header: &SlotHeader,
        status: Status,
        result: &Value,
        error: Option<&BridgeFsError>,
    ) -> Result<(), BridgeFsError> {
        let mut status = status;
        let mut error_value = error.map(BridgeFsError::to_value);
        let mut value = json!({
            "protocol": PROTOCOL,
            "nonce": self.config.nonce,
            "session_id": self.config.session_id,
            "seq": header.seq,
            "request_id": String::from_utf8_lossy(&header.request_id),
            "status": status.name(),
            "result": result,
        });
        if let Some(error) = &error_value {
            value["error"] = error.clone();
        }
        let mut body = serde_json::to_vec(&value)
            .map_err(|_| BridgeFsError::io("Response serialization failed."))?;
        if body.len() > RESPONSE_BODY_CAP {
            status = Status::Error;
            error_value = Some(json!({
                "code": "too_large",
                "message": "Response exceeds the 4 MiB cap.",
            }));
            let fallback = json!({
                "protocol": PROTOCOL,
                "nonce": self.config.nonce,
                "session_id": self.config.session_id,
                "seq": header.seq,
                "request_id": String::from_utf8_lossy(&header.request_id),
                "status": "error",
                "result": {},
                "error": error_value,
            });
            body = serde_json::to_vec(&fallback)
                .map_err(|_| BridgeFsError::io("Response serialization failed."))?;
        }
        let response = SlotHeader {
            seq: header.seq,
            body_len: body.len() as u64,
            body_crc: crc32(&body),
            kind: 2,
            status: status.byte(),
            nonce: header.nonce,
            request_id: header.request_id,
        };
        commit_slot(&self.response, &response, &body).map_err(map_io)
    }

    /// Process one acceptable frame. Returns true when the helper should exit
    /// after the response has been committed.
    fn handle_frame(&mut self, header: SlotHeader, body: &[u8]) -> Result<bool, BridgeFsError> {
        let request: Value = match serde_json::from_slice(body) {
            Ok(value) => value,
            Err(_) => {
                self.last_seq = header.seq;
                self.respond(
                    &header,
                    Status::Error,
                    &json!({}),
                    Some(&BridgeFsError::usage("Request body is not valid JSON.")),
                )?;
                return Ok(false);
            }
        };
        let digest = match self.validate_envelope(&header, &request) {
            Ok(digest) => digest,
            Err(error) => {
                self.last_seq = header.seq;
                let status = status_for_error(&error);
                self.respond(&header, status, &json!({}), Some(&error))?;
                return Ok(false);
            }
        };
        let request_id = String::from_utf8_lossy(&header.request_id).into_owned();
        // A mutation must prove the current generation under the fence. Reads
        // and replay are also generation-bound; only drain/status may observe a
        // stopping generation. This check precedes replay so an old helper
        // cannot acknowledge even a previously applied request after the
        // generation changed.
        let op = request.get("op").and_then(Value::as_str).unwrap_or("");
        let preflight = if op == "drain" || op == "status" || op == "tick" {
            self.fence(true)
        } else {
            self.fence(false)
        };
        if let Err(error) = preflight {
            self.last_seq = header.seq;
            if error.code == "stale_generation" || error.code == "host_gone" {
                self.respond(&header, Status::Contested, &json!({}), Some(&error))?;
                return Ok(true);
            }
            self.respond(&header, status_for_error(&error), &json!({}), Some(&error))?;
            return Ok(false);
        }
        if let Some(replay) = self.replay.get(&request_id).cloned() {
            if replay.digest != digest {
                self.last_seq = header.seq;
                let error = BridgeFsError::new(
                    "request_id_conflict",
                    "The request ID was reused with a different payload.",
                );
                self.respond(&header, Status::Contested, &json!({}), Some(&error))?;
                return Ok(false);
            }
            if let Some(result) = replay.result {
                self.last_seq = header.seq;
                self.respond(&header, replay.status, &result, replay.error.as_ref())?;
                return Ok(false);
            }
            // A large diagnostic result is deliberately not retained. The
            // request ID/digest is still pinned, so a changed payload remains
            // a conflict; the same payload re-executes idempotently.
        }
        let outcome = self.dispatch(&request);
        self.last_seq = header.seq;
        let (status, result, error) = match outcome {
            Ok((status, result)) => (status, result, None),
            Err(error) => (status_for_error(&error), json!({}), Some(error)),
        };
        if matches!(
            status,
            Status::Applied | Status::Absent | Status::Contested | Status::Draining
        ) {
            let result_is_bounded = serde_json::to_vec(&result)
                .map(|bytes| bytes.len() <= MAX_REPLAY_RESULT)
                .unwrap_or(false);
            while self.replay.len() >= MAX_REPLAY {
                match self.replay_order.pop_front() {
                    Some(oldest) => {
                        self.replay.remove(&oldest);
                    }
                    None => {
                        if let Some(oldest) = self.replay.keys().next().cloned() {
                            self.replay.remove(&oldest);
                        }
                    }
                }
            }
            self.replay_order.retain(|id| id != &request_id);
            self.replay_order.push_back(request_id.clone());
            self.replay.insert(
                request_id,
                ReplayEntry {
                    digest,
                    status,
                    result: result_is_bounded.then(|| result.clone()),
                    error: error.clone(),
                },
            );
        }
        self.respond(&header, status, &result, error.as_ref())?;
        Ok(self.draining)
    }

    fn serve(&mut self, ready: &mut dyn FnMut(&Value)) -> Result<(), BridgeFsError> {
        ready(&self.ready);
        let mut last_life = Instant::now();
        loop {
            if self.draining {
                return Ok(());
            }
            if !self.host.alive() {
                return Ok(());
            }
            if last_life.elapsed() >= Duration::from_millis(100) {
                match self.generation_exit_check() {
                    Ok(()) => {}
                    Err(error) if error.code == "stale_generation" => return Ok(()),
                    Err(_) => {}
                }
                last_life = Instant::now();
            }
            if let Some((header, body)) =
                read_slot_frame(&self.request, 1, REQUEST_BODY_CAP).map_err(map_io)?
            {
                if header.nonce != self.config.nonce.as_bytes() {
                    std::thread::sleep(Duration::from_millis(2));
                    continue;
                }
                if header.seq <= self.last_seq {
                    std::thread::sleep(Duration::from_millis(2));
                    continue;
                }
                if self.handle_frame(header, &body)? {
                    return Ok(());
                }
                continue;
            }
            std::thread::sleep(Duration::from_millis(2));
        }
    }
}

fn open_worker_lock_for_delete(directory: &File) -> Result<StdFile, BridgeFsError> {
    match nt_open_at(
        directory,
        ".worker.lock",
        GENERIC_READ | GENERIC_WRITE | DELETE | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE,
        0,
    ) {
        Ok(raw) => Ok(file_from_handle(raw, true, None)
            .map_err(map_io)?
            .into_std()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            create_private_file_with_share(directory, ".worker.lock", SHARE_ALL).map_err(map_io)
        }
        Err(error) => Err(map_io(error)),
    }
}

fn open_or_create_slot(
    directory: &File,
    name: &str,
    capacity: usize,
) -> Result<StdFile, BridgeFsError> {
    let size = (HEADER_BYTES + capacity) as u64;
    let open = || {
        nt_open_at_with(
            directory,
            name,
            GENERIC_READ | GENERIC_WRITE | READ_CONTROL | SYNCHRONIZE,
            FILE_OPEN,
            FILE_NON_DIRECTORY_FILE,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
        )
    };
    let raw = match open() {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            with_private_security(false, |security| {
                nt_open_at_with(
                    directory,
                    name,
                    GENERIC_READ | GENERIC_WRITE | READ_CONTROL | SYNCHRONIZE,
                    FILE_CREATE,
                    FILE_NON_DIRECTORY_FILE,
                    FILE_ATTRIBUTE_NORMAL,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    Some(security),
                )
            })
            .map_err(map_io)?
        }
        Err(error) => return Err(map_io(error)),
    };
    let file = file_from_handle(raw, true, None).map_err(map_io)?;
    if file.metadata().map_err(map_io)?.file_size() == 0 {
        file.file.set_len(size).map_err(map_io)?;
        file.file.sync_all().map_err(map_io)?;
    }
    let file = file.into_std();
    if file.metadata().map_err(map_io)?.file_size() != size {
        return Err(BridgeFsError::bind("Mailbox slot has an unexpected size."));
    }
    Ok(file)
}

fn reset_slot(file: &StdFile) -> Result<(), BridgeFsError> {
    write_all_at(file, &[0u8; HEADER_BYTES], 0).map_err(map_io)?;
    file.sync_all().map_err(map_io)
}

fn known_worker_entry(name: &str) -> bool {
    matches!(
        name,
        "request.json"
            | "ready.json"
            | "sealed.json"
            | "progress.json"
            | "cancel.json"
            | "finished.json"
            | "error.json"
            | "worker-cleanup.json"
            | "worker.exit"
            | "worker.exit.part"
            | "input.part"
            | "waveform.part"
            | "worker.sh"
            | "worker.ps1"
            | "worker.pid"
            | "worker.pid.part"
            | "worker.log"
            | "worker.log.err"
            | "worker.exec"
            | ".ready.json.tmp"
            | ".progress.json.tmp"
            | ".error.json.tmp"
            | ".finished.json.tmp"
            | ".waveform.part.tmp"
            | ".worker.lock"
    ) || (name.starts_with("block-")
        && (name.ends_with(".pcm") || name.ends_with(".part"))
        && name.len() > 10
        && !name[6..name.len() - 4].is_empty()
        && name[6..name.len() - 4]
            .bytes()
            .all(|byte| byte.is_ascii_digit())
        && name[6..name.len() - 4].len() <= 6)
        || name.split_once(".json.").is_some_and(|(stem, suffix)| {
            matches!(
                stem,
                "request"
                    | "ready"
                    | "sealed"
                    | "progress"
                    | "cancel"
                    | "finished"
                    | "error"
                    | "worker-cleanup"
            ) && suffix.len() == 36
                && suffix.ends_with(".tmp")
                && valid_hex32(&suffix[..32])
        })
}

fn row_status(value: &Value) -> Status {
    match value.get("status").and_then(Value::as_str) {
        Some("ok") | Some("applied") => Status::Applied,
        Some(value) => Status::from_name(value).unwrap_or(Status::Error),
        None => Status::Error,
    }
}

fn ref_job_id(reference: &ResolvedRef) -> Option<String> {
    match reference.tree {
        Tree::ArtifactWorkers => reference.child.clone(),
        Tree::Jobs => reference
            .name
            .strip_suffix(".json.previous")
            .or_else(|| reference.name.strip_suffix(".mcp-artifact.json"))
            .or_else(|| reference.name.strip_suffix(".json"))
            .map(str::to_owned),
        _ => None,
    }
}

fn status_for_error(error: &BridgeFsError) -> Status {
    match error.code {
        "busy" | "draining" => Status::Busy,
        "not_found" => Status::Absent,
        "already_exists"
        | "identity_conflict"
        | "request_id_conflict"
        | "contested"
        | "unsafe_destination" => Status::Contested,
        "stale_generation" | "host_gone" => Status::Contested,
        _ => Status::Error,
    }
}

fn validate_config(config: &BridgeFsConfig) -> Result<(), BridgeFsError> {
    if !config.bridge_dir.is_absolute() {
        return Err(BridgeFsError::usage("--bridge-dir must be absolute."));
    }
    if !valid_hex32(&config.instance_id) {
        return Err(BridgeFsError::usage("Invalid --instance-id."));
    }
    if !valid_hex32(&config.session_id) {
        return Err(BridgeFsError::usage("Invalid --session-id."));
    }
    if !valid_hex32(&config.nonce) {
        return Err(BridgeFsError::usage("Invalid --nonce."));
    }
    if config.reaper_pid == 0 || config.reaper_pid > i32::MAX as u32 {
        return Err(BridgeFsError::usage("Invalid --reaper-pid."));
    }
    if config.reaper_start_filetime == 0 {
        return Err(BridgeFsError::usage("Invalid --reaper-start-filetime."));
    }
    Ok(())
}

/// Run the helper until exact host death, drain, or a stale generation. The
/// callback receives the ready record after it is durably published.
pub fn run(config: BridgeFsConfig, ready: &mut dyn FnMut(&Value)) -> Result<(), BridgeFsError> {
    let mut service = Service::open(config)?;
    service.serve(ready)
}

// Keep these imports live for the Windows-only child module when artifact
// store tests include it in a standalone test crate.
#[allow(unused_imports)]
use std::io::Write as _;
#[allow(unused_imports)]
use std::sync::atomic::AtomicBool as _;
#[allow(unused_imports)]
use std::sync::atomic::Ordering as _;
