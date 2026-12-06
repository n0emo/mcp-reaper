use std::env;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const POLL_INTERVAL: Duration = Duration::from_millis(20);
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
        let directory = self.root()?;
        let instances = read_instances(directory)?;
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

    fn destination(&self, target: Option<&Value>) -> Result<PathBuf, String> {
        let root = self.root()?;
        let instances = read_instances(root)?;
        let selected = target
            .and_then(|v| v["instance_id"].as_str())
            .or(self.instance.as_deref());
        if let Some(id) = selected {
            if !valid_instance_id(id) {
                return Err("Invalid REAPER instance_id.".into());
            }
            if !instances
                .iter()
                .any(|v| v["instance_id"] == id && v["available"] == true)
            {
                return Err(format!(
                    "REAPER instance {id} is unavailable. Call list_instances again."
                ));
            }
            return Ok(root.join("instances").join(id));
        }
        let available: Vec<_> = instances
            .iter()
            .filter(|v| v["available"] == true)
            .collect();
        match available.as_slice() {
            [instance] => Ok(root.join("instances").join(instance["instance_id"].as_str().unwrap())),
            [] if instances.is_empty() && !root.join("instances").exists() => Ok(root.to_owned()),
            [] => Err("No REAPER bridge instance has a current heartbeat. Start the bridge and call list_instances.".into()),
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
        let directory = self.destination(target)?;
        let context = format!("REAPER bridge at {}", directory.display());
        let files = self
            .submit(&directory, body)
            .map_err(|error| format!("{context}: {error}"))?;
        match self.wait_for_response(&files) {
            Ok(BridgeReply::Success(body)) => Ok(body),
            Ok(BridgeReply::Rejected(message)) => Err(format!("{context}: {message}")),
            Err(error) if mutating => Err(format!("{context}: {error}{EDIT_OUTCOME_UNCERTAIN}")),
            Err(error) => Err(format!("{context}: {error}")),
        }
    }

    fn submit(&self, directory: &Path, body: &str) -> io::Result<RequestFiles> {
        prepare_directory(directory)?;

        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let sequence = self.sequence.get();
        self.sequence.set(sequence.wrapping_add(1));
        // The prefix keeps an older bridge from claiming requests during a live upgrade.
        let base = directory.join(format!("v2-{}-{timestamp}-{sequence}", process::id()));

        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options.open(base.with_extension("tmp"))?;
        let files = RequestFiles(base);
        file.write_all(body.as_bytes())?;
        drop(file);
        fs::rename(files.path("tmp"), files.path("req"))?;
        Ok(files)
    }

    fn wait_for_response(&self, files: &RequestFiles) -> io::Result<BridgeReply> {
        let response = files.path("res");
        let started = Instant::now();
        loop {
            match File::open(&response) {
                Ok(file) => return parse_response(file),
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(error) => return Err(error),
            }
            let remaining = self.timeout.saturating_sub(started.elapsed());
            if remaining.is_zero() {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "timed out waiting for REAPER. Check that the bridge ReaScript is running and uses the same directory.",
                ));
            }
            thread::sleep(remaining.min(POLL_INTERVAL));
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

fn read_instances(root: &Path) -> Result<Vec<Value>, String> {
    prepare_directory(root).map_err(|e| format!("REAPER bridge at {}: {e}", root.display()))?;
    let path = root.join("instances");
    if !path.exists() {
        return Ok(Vec::new());
    }
    prepare_directory(&path).map_err(|e| format!("REAPER instance registry: {e}"))?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;
    let mut instances = Vec::new();
    for entry in fs::read_dir(path).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let path = entry.path();
        if path.extension().and_then(|v| v.to_str()) != Some("json") {
            continue;
        }
        let id = path
            .file_stem()
            .and_then(|v| v.to_str())
            .unwrap_or_default();
        if !valid_instance_id(id) {
            continue;
        }
        let metadata = fs::symlink_metadata(&path).map_err(|e| e.to_string())?;
        if !metadata.is_file() || metadata.len() > 16384 {
            continue;
        }
        let content = fs::read(&path).map_err(|e| e.to_string())?;
        let Ok(value) = serde_json::from_slice::<Value>(&content) else {
            continue;
        };
        if value["instance_id"] != id {
            continue;
        }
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
        let spool = root.join("instances").join(id);
        // Paths are derived locally: a manifest cannot redirect requests outside the private spool.
        instances.push(json!({"instance_id": id, "session_id": session,
            "spool_directory": spool.to_string_lossy(), "heartbeat_unix_ms": heartbeat,
            "reaper_version": version, "bridge_version": bridge_version,
            "available": heartbeat > 0 && heartbeat <= now.saturating_add(5000) && now.saturating_sub(heartbeat) < 10000}));
    }
    instances.sort_by(|a, b| a["instance_id"].as_str().cmp(&b["instance_id"].as_str()));
    Ok(instances)
}

fn default_directory() -> Option<PathBuf> {
    if let Some(directory) = env::var_os(BRIDGE_DIR_ENV).filter(|path| !path.is_empty()) {
        return Some(PathBuf::from(directory));
    }

    let home = env::var_os(HOME_ENV).filter(|path| !path.is_empty())?;
    Some(PathBuf::from(home).join(".mcp-reaper").join("bridge"))
}

fn prepare_directory(path: &Path) -> io::Result<()> {
    let mut builder = DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)?;

    let metadata = fs::symlink_metadata(path)?;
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

enum BridgeReply {
    Success(String),
    Rejected(String),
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

struct RequestFiles(PathBuf);

impl RequestFiles {
    fn path(&self, extension: &str) -> PathBuf {
        self.0.with_extension(extension)
    }
}

impl Drop for RequestFiles {
    fn drop(&mut self) {
        for extension in ["tmp", "req", "run", "res"] {
            let _ = fs::remove_file(self.path(extension));
        }
    }
}
