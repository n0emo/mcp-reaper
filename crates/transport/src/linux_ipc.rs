//! A private tmpfs queue for a single bridge generation. No manifest paths.
use std::fs::{self, File, OpenOptions};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use serde_json::Value;

#[cfg(test)]
mod tests;

pub(super) struct Endpoint {
    name: String,
    pid: u32,
    start: u64,
    identity: (u64, u64),
}

impl Endpoint {
    // Discovery only decodes the advertisement. Probe just the selected live
    // host when submitting, never historical instances during list_instances.
    pub(super) fn advertised(manifest: &Value, id: &str, session: &str) -> Option<Self> {
        let valid = |s: &str| {
            s.len() == 32
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
        };
        if manifest["request_transport"] != "linux-shm-v1"
            || manifest["process_start_kind"] != "linux-proc-start"
            || !valid(id)
            || !valid(session)
        {
            return None;
        }
        Some(Self {
            name: format!("mcp-reaper-v1-{id}-{session}"),
            pid: manifest["process_id"].as_str()?.parse().ok()?,
            start: manifest["process_start"].as_str()?.parse().ok()?,
            identity: (
                manifest["request_queue_dev"].as_str()?.parse().ok()?,
                manifest["request_queue_ino"].as_str()?.parse().ok()?,
            ),
        })
    }

    pub(super) fn open(&self, spool: &Path) -> Option<Queue> {
        let stat = fs::read_to_string(format!("/proc/{}/stat", self.pid)).ok()?;
        // Field 2 (comm) may contain spaces and closing parentheses.
        let mut fields = stat.rsplit_once(')')?.1.split_whitespace();
        if matches!(fields.next()?, "Z" | "X" | "x")
            || fields.nth(18)?.parse::<u64>().ok()? != self.start
        {
            return None;
        }
        let parent = Path::new("/dev/shm");
        let metadata = fs::symlink_metadata(parent).ok()?;
        if !metadata.is_dir() || metadata.uid() != 0 || metadata.mode() & 0o1000 == 0 {
            return None;
        }
        // A copied live manifest in another spool must not reach the original
        // host. Match the bridge's lstat of the actual instance directory.
        let disk = fs::symlink_metadata(spool).ok()?;
        if !disk.is_dir() {
            return None;
        }
        let name = format!("{}-{}-{}", self.name, disk.dev(), disk.ino());
        Queue::open(parent.join(name), self.identity)
    }
}

fn private_tmpfs(path: &Path) -> Option<File> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)
        .ok()?;
    let metadata = file.metadata().ok()?;
    // SAFETY: geteuid has no preconditions.
    if metadata.uid() != unsafe { libc::geteuid() } || metadata.mode() & 0o7777 != 0o700 {
        return None;
    }
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: the descriptor stays open and fstatfs initializes stat on success.
    let kind = unsafe {
        if libc::fstatfs(file.as_raw_fd(), stat.as_mut_ptr()) != 0 {
            return None;
        }
        stat.assume_init().f_type
    };
    // f_type is signed on glibc and unsigned on musl.
    (i128::from(kind) == i128::from(libc::TMPFS_MAGIC)).then_some(file)
}

pub(super) struct Queue {
    directory: File,
    path: PathBuf,
}

impl Queue {
    fn open(path: PathBuf, identity: (u64, u64)) -> Option<Self> {
        let directory = private_tmpfs(&path)?;
        let held = directory.metadata().ok()?;
        if (held.dev(), held.ino()) != identity {
            return None;
        }
        let active = format!("/proc/self/fd/{}/.active", directory.as_raw_fd());
        if !fs::symlink_metadata(active).ok()?.is_dir() {
            return None;
        }
        Some(Self { directory, path })
    }

    pub(super) fn pinned_path(&self) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}", self.directory.as_raw_fd()))
    }
}

impl Drop for Queue {
    fn drop(&mut self) {
        // RequestFiles has already withdrawn only its own files. The bridge
        // removes .active on retirement and tries rmdir itself. If a client
        // was still holding files, the last one out retries that empty rmdir.
        if !matches!(fs::symlink_metadata(self.pinned_path().join(".active")),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound)
        {
            return;
        }
        if let Ok(held) = self.directory.metadata()
            && let Ok(named) = fs::symlink_metadata(&self.path)
            && named.is_dir()
            && (named.dev(), named.ino()) == (held.dev(), held.ino())
        {
            let _ = fs::remove_dir(&self.path);
        }
    }
}
