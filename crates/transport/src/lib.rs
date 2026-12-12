use std::collections::BTreeSet;
use std::env;
#[cfg(not(windows))]
use std::fs::DirBuilder;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

#[cfg(target_os = "linux")]
mod linux_ipc;

struct Destination {
    spool: PathBuf,
    disk_prefix: String,
    #[cfg(target_os = "linux")]
    ipc: Option<linux_ipc::Endpoint>,
}

struct Registration {
    public: Value,
    destination: Destination,
}

// Keep the initial wait below a POSIX defer turn. Back off for long calls.
const POLL_INTERVAL: Duration = Duration::from_millis(if cfg!(windows) { 20 } else { 4 });
const MAX_RESPONSE_BYTES: u64 = 4 * 1024 * 1024;
const BRIDGE_DIR_ENV: &str = "MCP_REAPER_BRIDGE_DIR";
const HOME_ENV: &str = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
pub const EDIT_OUTCOME_UNCERTAIN: &str =
    " The edit may have been applied. Check the project before retrying.";

pub struct Bridge {
    directory: Option<PathBuf>,
    timeout: Duration,
    sequence: std::cell::Cell<u64>,
    instance: Option<String>,
}

impl Bridge {
    pub fn new(directory: Option<PathBuf>, timeout: Duration) -> Self {
        let directory = directory
            .or_else(default_directory)
            .map(|path| std::path::absolute(&path).unwrap_or(path));
        Self {
            directory,
            timeout,
            sequence: std::cell::Cell::new(0),
            instance: None,
        }
    }

    pub fn with_instance(mut self, instance: Option<String>) -> Self {
        self.instance = instance;
        self
    }

    pub fn directory(&self) -> Option<&Path> {
        self.directory.as_deref()
    }

    pub fn list_instances(&self) -> Result<Value, String> {
        self.list_instances_filtered(false)
    }

    /// Read the manifest-only registry. Stale registrations are excluded unless
    /// the caller explicitly asks for them; this method never contacts REAPER or
    /// any path named by a manifest.
    pub fn list_instances_filtered(&self, include_stale: bool) -> Result<Value, String> {
        let directory = self.root()?;
        let mut instances: Vec<_> = read_instances(directory, None)?
            .into_iter()
            .map(|entry| entry.public)
            .collect();
        if !include_stale {
            instances.retain(|instance| instance["available"] == true);
        }
        let selected = self.instance.clone().or_else(|| {
            let available: Vec<_> = instances
                .iter()
                .filter(|v| v["available"] == true)
                .collect();
            (available.len() == 1).then(|| available[0]["instance_id"].as_str().unwrap().to_owned())
        });
        Ok(json!({"instances": instances, "selected_instance_id": selected}))
    }

    pub fn inventory_directory(&self, target: Option<&Value>) -> Result<PathBuf, String> {
        self.destination(target)?;
        Ok(self.root()?.join("inventory"))
    }

    fn root(&self) -> Result<&Path, String> {
        self.directory.as_deref().ok_or_else(|| {
            format!("Set {BRIDGE_DIR_ENV} or {HOME_ENV} to locate the REAPER bridge.")
        })
    }

    fn destination(&self, target: Option<&Value>) -> Result<Destination, String> {
        let root = self.root()?;
        let selected = target
            .and_then(|v| v["instance_id"].as_str())
            .or(self.instance.as_deref());
        let instances = read_instances(root, selected)?;
        let legacy = selected.is_none() && instances.is_empty() && !root.join("instances").exists();
        let mut available = instances
            .into_iter()
            .filter(|v| v.public["available"] == true);
        if let Some(id) = selected {
            return available.next().map(|v| v.destination).ok_or_else(|| {
                format!("REAPER instance {id} is unavailable. Call list_instances again.")
            });
        }
        match (available.next(), available.next()) {
            (Some(instance), None) => Ok(instance.destination),
            (None, _) if legacy => Ok(Destination {
                spool: root.to_owned(),
                disk_prefix: "v2".into(),
                #[cfg(target_os = "linux")]
                ipc: None,
            }),
            (None, _) => Err("No REAPER bridge instance has a current heartbeat. Start the bridge and call list_instances.".into()),
            _ => Err("Multiple REAPER instances are available. Supply target.instance_id or --instance; call list_instances to discover them.".into()),
        }
    }

    pub fn request(&self, body: &str, mutating: bool) -> Result<String, String> {
        self.request_target(body, mutating, None)
    }

    pub fn request_target(
        &self,
        body: &str,
        mutating: bool,
        target: Option<&Value>,
    ) -> Result<String, String> {
        self.request_target_with_timeout(body, mutating, target, None)
    }

    /// Submit one request with an optional bounded per-call wait override.
    /// `None` preserves the bridge's configured default timeout.
    pub fn request_target_with_timeout(
        &self,
        body: &str,
        mutating: bool,
        target: Option<&Value>,
        timeout: Option<Duration>,
    ) -> Result<String, String> {
        let destination = self.destination(target)?;
        let context = format!("REAPER bridge at {}", destination.spool.display());
        let files = self
            .submit(&destination, body)
            .map_err(|error| format!("{context}: {error}"))?;
        let timeout = timeout.unwrap_or(self.timeout);
        match self.wait_for_response(&files, timeout) {
            Ok(BridgeReply::Success(body)) => Ok(body),
            Ok(BridgeReply::Rejected(message)) => Err(format!("{context}: {message}")),
            Err(error) if mutating => Err(format!("{context}: {error}{EDIT_OUTCOME_UNCERTAIN}")),
            Err(error) => Err(format!("{context}: {error}")),
        }
    }

    fn submit(&self, destination: &Destination, body: &str) -> io::Result<RequestFiles> {
        prepare_directory(&destination.spool)?;
        // The atomic .req rename is the last fallible step. Only a failure
        // before publication can fall back; never replay a timeout or edit.
        #[cfg(target_os = "linux")]
        if let Some(endpoint) = &destination.ipc
            && let Some(directory) = endpoint.open(&destination.spool)
            && let Ok(mut files) = self.publish(&directory.pinned_path(), "v2", body)
        {
            files.directory = Some(directory);
            return Ok(files);
        }
        self.publish(&destination.spool, &destination.disk_prefix, body)
    }

    fn publish(&self, directory: &Path, prefix: &str, body: &str) -> io::Result<RequestFiles> {
        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let sequence = self.sequence.get();
        self.sequence.set(sequence.wrapping_add(1));
        // The prefix keeps an older bridge from claiming requests during a live upgrade.
        let base = directory.join(format!("{prefix}-{}-{timestamp}-{sequence}", process::id()));

        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options.open(base.with_extension("tmp"))?;
        let files = RequestFiles {
            base,
            #[cfg(target_os = "linux")]
            directory: None,
        };
        file.write_all(body.as_bytes())?;
        drop(file);
        fs::rename(files.path("tmp"), files.path("req"))?;
        Ok(files)
    }

    fn wait_for_response(
        &self,
        files: &RequestFiles,
        timeout: Duration,
    ) -> io::Result<BridgeReply> {
        let response = files.path("res");
        let started = Instant::now();
        loop {
            match open_response(&response) {
                Ok(file) => return parse_response(file),
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(error) => return Err(error),
            }
            let remaining = timeout.saturating_sub(started.elapsed());
            if remaining.is_zero() {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "timed out waiting for REAPER. Check that the bridge ReaScript is running and uses the same directory.",
                ));
            }
            let interval = if started.elapsed() < Duration::from_millis(100) {
                POLL_INTERVAL
            } else {
                Duration::from_millis(20)
            };
            thread::sleep(remaining.min(interval));
        }
    }
}

fn valid_instance_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn read_instances(root: &Path, selected: Option<&str>) -> Result<Vec<Registration>, String> {
    if selected.is_some_and(|id| !valid_instance_id(id)) {
        return Err("Invalid REAPER instance_id.".into());
    }
    prepare_directory(root).map_err(|e| format!("REAPER bridge at {}: {e}", root.display()))?;
    let registry = root.join("instances");
    match fs::symlink_metadata(&registry) {
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(error.to_string()),
    }
    prepare_directory(&registry).map_err(|e| format!("REAPER instance registry: {e}"))?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;
    let mut ids = BTreeSet::new();
    // Explicit targets still require a fresh heartbeat, but need no directory scan.
    if let Some(id) = selected {
        ids.insert(id.to_owned());
    } else {
        for entry in fs::read_dir(&registry).map_err(|e| e.to_string())? {
            let Ok(entry) = entry else {
                continue;
            };
            let Ok(name) = entry.file_name().into_string() else {
                continue;
            };
            #[cfg(windows)]
            let name = name.strip_suffix(".previous").unwrap_or(&name);
            #[cfg(not(windows))]
            let name = name.as_str();
            let Some(id) = name.strip_suffix(".json") else {
                continue;
            };
            if valid_instance_id(id) {
                ids.insert(id.to_owned());
            }
        }
    }
    let mut instances = Vec::new();
    for id in ids {
        let primary = registry.join(format!("{id}.json"));
        #[cfg(windows)]
        let manifest = read_replace_window_manifest(
            || read_instance_manifest(&primary, &id),
            || read_instance_manifest(&registry.join(format!("{id}.json.previous")), &id),
        );
        #[cfg(not(windows))]
        let manifest = read_instance_manifest(&primary, &id);
        let Ok(Some(value)) = manifest else {
            continue;
        };
        let Some(heartbeat) = value["heartbeat_unix_ms"].as_u64() else {
            continue;
        };
        let Some(session) = value["session_id"]
            .as_str()
            .filter(|v| v.len() <= 128 && !v.is_empty())
        else {
            continue;
        };
        let Some(version) = value["reaper_version"].as_str().filter(|v| v.len() <= 128) else {
            continue;
        };
        let Some(bridge_version) = value["bridge_version"].as_str().filter(|v| v.len() <= 128)
        else {
            continue;
        };
        // A reload can keep the instance ID and PID while retiring the old
        // queue. Bind disk fallback to the selected generation even if /proc
        // or shared memory is unavailable when submitting.
        let disk_prefix = if value["request_transport"] == "linux-shm-v1" {
            if session.len() != 32
                || !session
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            {
                continue;
            }
            format!("v3-{session}")
        } else {
            "v2".to_owned()
        };
        let spool = registry.join(&id);
        // Only local paths are authoritative, including for volatile delivery.
        let public = json!({"instance_id": id, "session_id": session,
            "spool_directory": spool.to_string_lossy(), "heartbeat_unix_ms": heartbeat,
            "reaper_version": version, "bridge_version": bridge_version,
            "available": heartbeat_is_fresh(heartbeat, now)});
        instances.push(Registration {
            public,
            destination: Destination {
                spool,
                disk_prefix,
                #[cfg(target_os = "linux")]
                ipc: linux_ipc::Endpoint::advertised(&value, &id, session),
            },
        });
    }
    // ids is a BTreeSet, so the public registry stays sorted by instance ID.
    Ok(instances)
}

pub fn heartbeat_is_fresh(heartbeat: u64, now: u64) -> bool {
    heartbeat > 0 && heartbeat <= now.saturating_add(5000) && now.saturating_sub(heartbeat) < 10_000
}

#[cfg(windows)]
fn read_replace_window_manifest(
    mut primary: impl FnMut() -> io::Result<Option<Value>>,
    previous: impl FnOnce() -> io::Result<Option<Value>>,
) -> io::Result<Option<Value>> {
    if let Some(value) = primary()? {
        return Ok(Some(value));
    }
    let backup = previous();
    // A replacement may have appeared while opening or validating the backup.
    // A present, invalid primary also overrides the replace-window fallback.
    match primary()? {
        Some(value) => Ok(Some(value)),
        None => backup,
    }
}

#[cfg(all(test, windows))]
#[test]
fn primary_published_during_backup_read_wins_the_replace_window() {
    let primary = std::cell::RefCell::new(None);
    let new = json!({"instance_id": "instance", "session_id": "new", "heartbeat_unix_ms": 0});
    let old = json!({"instance_id": "instance", "session_id": "old", "heartbeat_unix_ms": 1});
    let result = read_replace_window_manifest(
        || Ok(primary.borrow().clone()),
        || {
            primary.replace(Some(new.clone()));
            Ok(Some(old))
        },
    );
    assert_eq!(result.unwrap(), Some(new));
}

fn read_instance_manifest(path: &Path, id: &str) -> io::Result<Option<Value>> {
    const MANIFEST_LIMIT: u64 = 16_384;
    #[cfg(windows)]
    let content = {
        let mut last_error = None;
        let mut loaded = None;
        for attempt in 0..10 {
            match artifacts::windows_metadata::read_metadata_file(path, MANIFEST_LIMIT) {
                Ok(result) => {
                    loaded = Some(result);
                    break;
                }
                Err(error) => {
                    last_error = Some(error);
                    if attempt + 1 < 10 {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                }
            }
        }
        match loaded {
            Some(Some(content)) => content,
            Some(None) => return Ok(None),
            None => return Err(io::Error::other(last_error.unwrap())),
        }
    };
    #[cfg(not(windows))]
    let content = {
        let metadata = match fs::symlink_metadata(path) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
        };
        if !metadata.is_file() || metadata.len() > MANIFEST_LIMIT {
            return Err(io::Error::from(io::ErrorKind::InvalidData));
        }
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
        }
        let mut content = Vec::new();
        options
            .open(path)?
            .take(MANIFEST_LIMIT + 1)
            .read_to_end(&mut content)?;
        if content.len() as u64 > MANIFEST_LIMIT {
            return Err(io::Error::from(io::ErrorKind::InvalidData));
        }
        content
    };
    let value: Value = serde_json::from_slice(&content)?;
    if value["instance_id"] != id {
        return Err(io::Error::from(io::ErrorKind::InvalidData));
    }
    Ok(Some(value))
}

fn default_directory() -> Option<PathBuf> {
    if let Some(directory) = env::var_os(BRIDGE_DIR_ENV).filter(|path| !path.is_empty()) {
        return Some(PathBuf::from(directory));
    }

    let home = env::var_os(HOME_ENV).filter(|path| !path.is_empty())?;
    Some(PathBuf::from(home).join(".mcp-reaper").join("bridge"))
}

#[cfg(windows)]
fn prepare_directory(path: &Path) -> io::Result<()> {
    artifacts::windows_metadata::prepare_bridge_directory(path)
}

#[cfg(not(windows))]
fn prepare_directory(path: &Path) -> io::Result<()> {
    // Recursive creation tries mkdir even when the directory already exists.
    // Keep repeated bridge calls off the filesystem's directory write path.
    #[cfg(unix)]
    match fs::symlink_metadata(path) {
        Ok(metadata) => return validate_directory(metadata),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }

    let mut builder = DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)?;
    validate_directory(fs::symlink_metadata(path)?)
}

#[cfg(not(windows))]
fn validate_directory(metadata: fs::Metadata) -> io::Result<()> {
    if !metadata.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            "expected a real bridge directory",
        ));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "bridge directory must be private (mode 0700)",
            ));
        }
    }
    Ok(())
}

#[cfg(all(test, unix))]
#[test]
fn prepare_directory_validates_existing_entries_before_creation() {
    use std::os::unix::fs::{PermissionsExt, symlink};

    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("instances/spool");
    prepare_directory(&path).unwrap();
    prepare_directory(&path).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(
        prepare_directory(&path).unwrap_err().kind(),
        io::ErrorKind::PermissionDenied
    );

    // mkdir on a dangling symlink would return AlreadyExists instead.
    let link = root.path().join("link");
    symlink(root.path().join("missing"), &link).unwrap();
    assert_eq!(
        prepare_directory(&link).unwrap_err().kind(),
        io::ErrorKind::NotADirectory
    );
}

enum BridgeReply {
    Success(String),
    Rejected(String),
}

fn open_response(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        // A FIFO can otherwise block open indefinitely, bypassing the timeout.
        options.custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW);
    }
    let file = options.open(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let metadata = file.metadata()?;
        if !metadata.is_file() || metadata.nlink() != 1 {
            return Err(io::Error::from(io::ErrorKind::InvalidData));
        }
    }
    Ok(file)
}

#[cfg(all(test, unix))]
#[test]
fn response_must_be_a_regular_single_link_file() {
    use std::os::unix::fs::symlink;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("reply.res");
    let other = dir.path().join("other");
    fs::write(&path, "ok\nvalue").unwrap();
    assert!(open_response(&path).is_ok());
    symlink(&path, &other).unwrap();
    assert!(open_response(&other).is_err());
    fs::remove_file(&other).unwrap();
    fs::hard_link(&path, &other).unwrap();
    assert!(open_response(&path).is_err());
    fs::remove_file(&other).unwrap();
    assert!(
        process::Command::new("mkfifo")
            .arg(&other)
            .status()
            .unwrap()
            .success()
    );
    assert!(open_response(&other).is_err());
}

fn parse_response(file: File) -> io::Result<BridgeReply> {
    let mut response = Vec::new();
    file.take(MAX_RESPONSE_BYTES + 1)
        .read_to_end(&mut response)?;
    if response.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "bridge response exceeds the size limit",
        ));
    }
    let response = String::from_utf8(response)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "bridge response is not UTF-8"))?;
    match response.split_once('\n') {
        Some(("ok", body)) => Ok(BridgeReply::Success(body.to_owned())),
        Some(("error", message)) => Ok(BridgeReply::Rejected(message.to_owned())),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid bridge response",
        )),
    }
}

struct RequestFiles {
    base: PathBuf,
    // Keep /proc/self/fd/N pinned through response validation and Drop.
    #[cfg(target_os = "linux")]
    directory: Option<linux_ipc::Queue>,
}

impl RequestFiles {
    fn path(&self, extension: &str) -> PathBuf {
        self.base.with_extension(extension)
    }
}

impl Drop for RequestFiles {
    fn drop(&mut self) {
        for extension in ["tmp", "req", "run", "reply", "res"] {
            let _ = fs::remove_file(self.path(extension));
        }
    }
}
