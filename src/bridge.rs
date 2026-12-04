use std::env;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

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
}

impl Bridge {
    pub fn new(directory: Option<PathBuf>, timeout: Duration) -> Self {
        let directory = directory.or_else(default_directory);
        Self {
            directory,
            timeout,
            sequence: std::cell::Cell::new(0),
        }
    }

    pub fn request(&self, body: &str, mutating: bool) -> Result<String, String> {
        let directory = self.directory.as_deref().ok_or_else(|| {
            format!("Set {BRIDGE_DIR_ENV} or {HOME_ENV} to locate the REAPER bridge.")
        })?;
        let context = format!("REAPER bridge at {}", directory.display());
        let files = self
            .submit(directory, body)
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
