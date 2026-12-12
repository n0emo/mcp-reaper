//! Linux capture ring. The bridge pins one open description before capturing.
//! Each slot has a one-byte commit marker, LE sequence and byte count, then PCM.
//! Only the producer writes data. The consumer acknowledges after append/hash.
use super::{MAX_LEGACY_SCALARS_PER_BLOCK, WorkerError, WorkerResult, io_error};
use serde_json::{Value, json};
use std::fs::{File, Permissions};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{FileExt, MetadataExt, PermissionsExt};
use std::path::PathBuf;

const HEADER: u64 = 64;
const SLOT: u64 = 1 + 8 + 4 + MAX_LEGACY_SCALARS_PER_BLOCK * 8;
const EMPTY: u8 = 0;
const READY: u8 = 1;
const ACK: u8 = 2;

pub(super) struct Ring {
    file: File,
    token: String,
    disk_path: Option<PathBuf>,
}

fn offset(sequence: u64) -> u64 {
    HEADER + (sequence % 2) * SLOT
}

fn failure(error: io::Error) -> WorkerError {
    io_error("Could not access a private PCM slot", error)
}

impl Ring {
    pub(super) fn launch(paths: &super::JobPaths) -> WorkerResult<Option<Self>> {
        let Some(value) = std::env::var_os("MCP_REAPER_PCM_V1") else {
            return Ok(None);
        };
        let (tag, token) = value
            .to_str()
            .and_then(|v| v.split_once(':'))
            .filter(|(tag, token)| super::is_hex32(tag) && super::is_lower_hex(token, 64))
            .ok_or_else(|| WorkerError::new("corrupt", "Invalid supervisor PCM credentials."))?;
        let instance = paths
            .job_dir
            .parent()
            .and_then(|p| p.parent())
            .ok_or_else(|| WorkerError::new("path_denied", "Missing worker instance."))?;
        let disk_path = instance.join(format!("pcm-{tag}.disk"));
        // Setup is the only fallback point. Never reinterpret an offer or
        // change transports based on data present in the job directory.
        let file = match Self::memfd() {
            Ok(file) if Self::has_fdinfo(&file).map_err(failure)? => file,
            Ok(_) => return Self::reserve_disk(disk_path, token.to_owned()).map(Some),
            Err(error)
                if matches!(
                    error.raw_os_error(),
                    Some(libc::ENOSYS | libc::EINVAL | libc::EOPNOTSUPP | libc::EPERM)
                ) =>
            {
                return Self::reserve_disk(disk_path, token.to_owned()).map(Some);
            }
            Err(error) => return Err(failure(error)),
        };
        Self::initialize(file, None, token.to_owned())
            .map(Some)
            .map_err(failure)
    }

    fn has_fdinfo(file: &File) -> io::Result<bool> {
        let info = match std::fs::read_to_string(format!("/proc/self/fdinfo/{}", file.as_raw_fd()))
        {
            Ok(info) => info,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
            Err(error) => return Err(error),
        };
        let Some(ino) = info.lines().find_map(|line| line.strip_prefix("ino:")) else {
            return Ok(false);
        };
        if ino.trim().parse::<u64>().ok() != Some(file.metadata()?.ino()) {
            return Err(io::Error::other("PCM descriptor inode mismatch"));
        }
        Ok(true)
    }

    fn memfd() -> io::Result<File> {
        // Use the syscall directly to avoid raising the minimum glibc version.
        // SAFETY: the name is NUL terminated and the new fd has a single owner.
        let fd = unsafe {
            libc::syscall(
                libc::SYS_memfd_create,
                c"mcp-reaper-pcm".as_ptr(),
                libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let file = unsafe { File::from_raw_fd(fd as i32) };
        if fd < 3 {
            return Err(io::Error::other("PCM requires a non-standard descriptor"));
        }
        file.set_permissions(Permissions::from_mode(0o600))?;
        file.set_len(HEADER + 2 * SLOT)?;
        let seals = libc::F_SEAL_GROW | libc::F_SEAL_SHRINK | libc::F_SEAL_SEAL;
        // SAFETY: file owns the live descriptor and F_ADD_SEALS takes an int.
        if unsafe { libc::fcntl(file.as_raw_fd(), libc::F_ADD_SEALS, seals) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(file)
    }

    fn reserve_disk(path: PathBuf, token: String) -> WorkerResult<Self> {
        let file = super::open_new_private(&path)?;
        Self::initialize(file, Some(path), token).map_err(failure)
    }

    fn initialize(file: File, disk_path: Option<PathBuf>, token: String) -> io::Result<Self> {
        // Arm cleanup only after create_new succeeds, including setup errors.
        let ring = Self {
            file,
            token,
            disk_path,
        };
        if ring.disk_path.is_some() {
            ring.file.set_len(HEADER + 2 * SLOT)?;
        }
        ring.file.write_all_at(ring.token.as_bytes(), 0)?;
        Ok(ring)
    }

    fn detach_disk(&self) -> io::Result<()> {
        let Some(path) = &self.disk_path else {
            return Ok(());
        };
        let pinned = self.file.metadata()?;
        // Never revisit a consumed name, even if it has since been reused.
        if pinned.nlink() == 0 {
            return Ok(());
        }
        let named = std::fs::symlink_metadata(path)?;
        if !named.is_file()
            || named.nlink() != 1
            || named.dev() != pinned.dev()
            || named.ino() != pinned.ino()
            || named.mode() & 0o077 != 0
            || named.uid() != unsafe { libc::geteuid() }
        {
            return Err(io::Error::other("PCM reservation identity changed"));
        }
        std::fs::remove_file(path)
    }

    pub(super) fn offer(&self) -> Value {
        if self.disk_path.is_some() {
            json!({"kind":"disk"})
        } else {
            json!({"kind":"memfd","fd": self.file.as_raw_fd()})
        }
    }

    pub(super) fn read(&self, sequence: u64, limit: u64) -> WorkerResult<Option<Vec<u8>>> {
        let base = offset(sequence);
        let mut state = [0];
        self.file.read_exact_at(&mut state, base).map_err(failure)?;
        match state[0] {
            EMPTY if sequence < 2 => return Ok(None),
            ACK if sequence >= 2 => return Ok(None),
            READY => (),
            _ => return Err(WorkerError::new("corrupt", "Invalid PCM slot state.")),
        }
        let mut header = [0; 12];
        self.file
            .read_exact_at(&mut header, base + 1)
            .map_err(failure)?;
        let number = u64::from_le_bytes(header[..8].try_into().unwrap());
        let len = u32::from_le_bytes(header[8..].try_into().unwrap());
        if number != sequence || len == 0 || u64::from(len) > limit.min(SLOT - 13) {
            return Err(WorkerError::new(
                "corrupt",
                "Invalid PCM slot sequence or length.",
            ));
        }
        let mut bytes = vec![0; len as usize];
        self.file
            .read_exact_at(&mut bytes, base + 13)
            .map_err(failure)?;
        Ok(Some(bytes))
    }

    pub(super) fn acknowledge(&self, sequence: u64) -> WorkerResult<()> {
        if sequence == 0 {
            self.detach_disk().map_err(failure)?;
        }
        self.file
            .write_all_at(&[ACK], offset(sequence))
            .map_err(failure)
    }

    // The producer has closed its handle before sealing. Neither a pending
    // publication nor an uncommitted next generation may remain in a slot.
    pub(super) fn check_seal(&self, next: u64) -> WorkerResult<()> {
        let mut token = [0; HEADER as usize];
        self.file.read_exact_at(&mut token, 0).map_err(failure)?;
        if token != self.token.as_bytes()
            || self.file.metadata().map_err(failure)?.len() != HEADER + 2 * SLOT
        {
            return Err(WorkerError::new("corrupt", "PCM identity changed."));
        }
        for sequence in [next, next + 1] {
            let mut header = [0; 13];
            self.file
                .read_exact_at(&mut header, offset(sequence))
                .map_err(failure)?;
            let valid = match sequence.checked_sub(2) {
                None => header == [0; 13],
                Some(previous) => header[0] == ACK && header[1..9] == previous.to_le_bytes(),
            };
            if !valid {
                return Err(WorkerError::new("corrupt", "Unexpected PCM at seal."));
            }
        }
        Ok(())
    }
}

impl Drop for Ring {
    fn drop(&mut self) {
        let _ = self.detach_disk();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{BlockQueue, JobPaths, LOCK, acquire_unix_job_lock};
    use std::fs::{self, OpenOptions};
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};

    #[test]
    fn analysis_worker_memfd_is_private_bounded_and_sequence_checked() {
        let ring = Ring::initialize(Ring::memfd().unwrap(), None, "a".repeat(64)).unwrap();
        let offer = ring.offer();
        let path = format!("/proc/{}/fd/{}", std::process::id(), offer["fd"]);
        let producer = OpenOptions::new()
            .read(true)
            .write(true)
            .open(path)
            .unwrap();
        let meta = producer.metadata().unwrap();
        assert_eq!(meta.mode() & 0o777, 0o600);
        assert_eq!(meta.len(), 131_162);
        assert!(producer.set_len(meta.len() + 1).is_err());
        assert!(producer.set_len(meta.len() - 1).is_err());
        let mut token = [0; 64];
        producer.read_exact_at(&mut token, 0).unwrap();
        assert_eq!(token.as_slice(), ring.token.as_bytes());
        for sequence in 0..6 {
            let base = offset(sequence);
            ring.check_seal(sequence).unwrap();
            producer
                .write_all_at(&sequence.to_le_bytes(), base + 1)
                .unwrap();
            producer
                .write_all_at(&8u32.to_le_bytes(), base + 9)
                .unwrap();
            assert!(ring.check_seal(sequence).is_err());
            producer
                .write_all_at(&[sequence as u8; 8], base + 13)
                .unwrap();
            assert!(ring.read(sequence, 8).unwrap().is_none());
            producer.write_all_at(&[READY], base).unwrap();
            assert!(ring.read(sequence, 7).is_err());
            assert!(ring.read(sequence + 2, 8).is_err());
            assert_eq!(
                ring.read(sequence, 8).unwrap().unwrap(),
                [sequence as u8; 8]
            );
            ring.acknowledge(sequence).unwrap();
            let mut state = [0];
            producer.read_exact_at(&mut state, base).unwrap();
            assert_eq!(state, [ACK]);
        }
        producer.write_all_at(&[3], offset(6)).unwrap();
        assert!(ring.read(6, 8).is_err());
    }

    #[test]
    fn analysis_worker_disk_cleanup_requires_the_created_inode() {
        let dir = std::env::temp_dir().join(format!("pcm-cleanup-{}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let path = dir.join("slot.disk");
        let saved = dir.join("saved");
        let reserve = || Ring::reserve_disk(path.clone(), "a".repeat(64));
        fs::write(&path, b"occupied").unwrap();
        assert!(reserve().is_err());
        assert_eq!(fs::read(&path).unwrap(), b"occupied");
        fs::remove_file(&path).unwrap();

        let ring = reserve().unwrap();
        fs::rename(&path, &saved).unwrap();
        fs::write(&path, b"replacement").unwrap();
        assert!(ring.acknowledge(0).is_err());
        drop(ring);
        assert_eq!(fs::read(&path).unwrap(), b"replacement");
        fs::remove_file(&path).unwrap();
        fs::remove_file(&saved).unwrap();

        let ring = reserve().unwrap();
        ring.acknowledge(0).unwrap();
        assert!(!path.exists());
        fs::write(&path, b"reused after detach").unwrap();
        drop(ring);
        assert_eq!(fs::read(&path).unwrap(), b"reused after detach");
        fs::remove_file(&path).unwrap();
        drop(reserve().unwrap());
        assert!(!path.exists());
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn analysis_worker_supervisor_authenticates_the_open_slot() {
        // Exercise the shipped verifier against a real memfd, a regular file
        // with the same header and size, and a forged job-selected credential.
        let lua = include_str!("../../../bridge/mcp_reaper_analysis_worker.lua");
        let (_, program) = lua.split_once("local supervisor_program = [==[").unwrap();
        let (prefix, _) = program.split_once("sub run_job {").unwrap();
        let script = format!(
            "{prefix}\n{}",
            r#"
            my $dir = owned_directory('.', 1);
            $tag = 'b' x 32;
            sysopen(my $stage, './fallback.part', O_RDWR | O_EXCL | O_CREAT, 0600) or die;
            syswrite($stage, $tag) == 32 or die;
            $stage_id = join(':', (stat($stage))[0,1]);
            my $slot = pin_pcm($dir, getppid(), {}, './fallback', 'a' x 64);
            die 'missing slot' unless $slot;
        "#
        );
        let dir = std::env::temp_dir().join(format!("pcm-pin-{}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let disk_path = dir.join("fallback.disk");
        let memfd = Ring::initialize(Ring::memfd().unwrap(), None, "a".repeat(64)).unwrap();
        let disk = Ring::reserve_disk(disk_path.clone(), "a".repeat(64)).unwrap();
        let verify = |offer: Value, accepted: bool| {
            let ready = json!({"protocol":1, "event":"ready", "owner":{}, "pcm_v1":offer});
            fs::write(dir.join("ready.json"), ready.to_string()).unwrap();
            let output = std::process::Command::new("/usr/bin/perl")
                .args(["-e", &script])
                .current_dir(&dir)
                .output()
                .unwrap();
            assert_eq!(
                output.status.success(),
                accepted,
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            fs::remove_file(dir.join("fallback.part")).unwrap();
            let receipt = dir.join("fallback.json");
            assert_eq!(receipt.exists(), accepted);
            if accepted {
                let value: Value = serde_json::from_slice(&fs::read(&receipt).unwrap()).unwrap();
                assert_eq!(value["token"], memfd.token);
                assert_eq!(value["kind"], ready["pcm_v1"]["kind"]);
                fs::remove_file(receipt).unwrap();
            }
        };
        verify(memfd.offer(), true);
        verify(disk.offer(), true);
        verify(json!({"kind":"memfd","fd":disk.file.as_raw_fd()}), false);
        verify(json!({"kind":"disk","token":memfd.token}), false);
        for ring in [&disk, &memfd] {
            ring.file.write_all_at(&[b'b'; 64], 0).unwrap();
            verify(ring.offer(), false);
        }
        fs::remove_file(dir.join("ready.json")).unwrap();
        drop(disk);
        assert!(!disk_path.exists());
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn analysis_worker_pcm_rejects_mixed_transports_and_changed_offers() {
        for disk in [false, true] {
            let dir = std::env::temp_dir().join(format!("pcm-{}-{disk}", std::process::id()));
            fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
            let paths = JobPaths {
                _lock: acquire_unix_job_lock(&dir, None).unwrap(),
                job_dir: dir.clone(),
                manifest: dir.join("manifest"),
            };
            let file = if disk {
                crate::open_new_private(&dir.join("slot")).unwrap()
            } else {
                Ring::memfd().unwrap()
            };
            let ring =
                Ring::initialize(file, disk.then(|| dir.join("slot")), "a".repeat(64)).unwrap();
            assert!(ring.offer().get("token").is_none());
            let queue = BlockQueue {
                paths: &paths,
                limit: 8,
                reservations: 0,
                ring: Some(ring),
            };
            fs::write(dir.join("ready.json"), b"original").unwrap();
            queue.check_transport(b"original").unwrap();
            assert!(queue.check_transport(b"forged").is_err());
            for name in ["block-0.pcm", "block-1.part", "block-7.pcm"] {
                fs::write(dir.join(name), [7; 8]).unwrap();
                assert!(queue.read(0).unwrap().is_none());
                assert!(queue.check_transport(b"original").is_err());
                fs::remove_file(dir.join(name)).unwrap();
            }
            drop(queue);
            drop(paths);
            assert!(!dir.join("slot").exists());
            fs::remove_file(dir.join("ready.json")).unwrap();
            fs::remove_file(dir.join(LOCK)).unwrap();
            fs::remove_dir(dir).unwrap();
        }
    }
}
