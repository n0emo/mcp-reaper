//! Conservative process-identity evidence for abandoned artifact generations.
//!
//! The bridge registry supplies the exact process identity it captured.  This
//! module only answers whether that identity is still alive.  It never signals
//! a process and never treats a stale heartbeat, a changed session or a bare
//! PID as death.
//!
//! Supported capture kinds are Linux `/proc` start ticks, POSIX `ps` start
//! text, and the Windows process creation `FILETIME`.  Windows identity is read
//! from a handle returned by `OpenProcess` for the exact PID, so a later PID
//! reuse is rejected by the creation timestamp rather than by the PID alone.

use serde_json::Value;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProcessState {
    Alive,
    Dead,
    Unknown,
}

/// The process-start encodings the authoritative probe understands.
pub const START_KINDS: [&str; 3] = [
    "linux-proc-start",
    "posix-ps-start",
    "windows-creation-handle",
];

/// True when `kind` is a process-start encoding this build can evaluate.
pub fn known_start_kind(kind: &str) -> bool {
    START_KINDS.contains(&kind)
}

/// Probe a registry manifest carrying `process_id`, `process_start` and a
/// `process_start_kind`-style field. Invalid or missing identity is `Unknown`,
/// never `Dead`.
#[cfg(test)]
pub fn probe(manifest: &Value) -> ProcessState {
    probe_until(manifest, Instant::now() + Duration::from_millis(100))
}

pub fn probe_until(manifest: &Value, deadline: Instant) -> ProcessState {
    if Instant::now() >= deadline {
        return ProcessState::Unknown;
    }
    let Some(pid) = manifest["process_id"]
        .as_str()
        .filter(|pid| !pid.is_empty() && pid.bytes().all(|byte| byte.is_ascii_digit()))
        .and_then(|pid| pid.parse::<u32>().ok())
        .filter(|pid| *pid != 0)
    else {
        return ProcessState::Unknown;
    };
    let Some(started) = manifest["process_start"]
        .as_str()
        .filter(|started| !started.is_empty() && started.len() <= 256)
    else {
        return ProcessState::Unknown;
    };
    let kind = [
        "process_start_kind",
        "process_start_type",
        "process_identity_kind",
        "process_kind",
        "process_start_source",
    ]
    .iter()
    .find_map(|field| manifest[*field].as_str());
    match kind {
        Some("linux-proc-start") => probe_linux(pid, started),
        Some("posix-ps-start") => probe_posix_ps(pid, started, deadline),
        Some("windows-creation-handle") => probe_windows(pid, started),
        _ => ProcessState::Unknown,
    }
}

fn normalized_start(value: &str) -> String {
    value.split_whitespace().collect::<Vec<_>>().join(" ")
}

#[cfg(target_os = "linux")]
fn probe_linux(pid: u32, expected_start: &str) -> ProcessState {
    let Ok(pid) = libc::pid_t::try_from(pid) else {
        return ProcessState::Unknown;
    };
    linux_state(
        expected_start,
        std::fs::read_to_string(format!("/proc/{pid}/stat")),
    )
}

#[cfg(not(target_os = "linux"))]
fn probe_linux(_pid: u32, _expected_start: &str) -> ProcessState {
    ProcessState::Unknown
}

fn linux_state(expected_start: &str, result: std::io::Result<String>) -> ProcessState {
    let Ok(stat) = result else {
        return match result.err().map(|error| error.kind()) {
            Some(std::io::ErrorKind::NotFound) => ProcessState::Dead,
            _ => ProcessState::Unknown,
        };
    };
    let Some(rest) = stat.rsplit_once(')').map(|(_, rest)| rest.trim_start()) else {
        return ProcessState::Unknown;
    };
    let Some(started) = rest.split_whitespace().nth(19) else {
        return ProcessState::Unknown;
    };
    if started == expected_start {
        ProcessState::Alive
    } else {
        ProcessState::Dead
    }
}

#[cfg(unix)]
fn probe_posix_ps(pid: u32, expected_start: &str, deadline: Instant) -> ProcessState {
    use std::io::Read;
    use std::os::fd::AsRawFd;
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};

    let Ok(pid) = libc::pid_t::try_from(pid) else {
        return ProcessState::Unknown;
    };
    let deadline = deadline.min(Instant::now() + Duration::from_millis(50));
    let Ok(mut child) = Command::new("ps")
        .args(["-p", &pid.to_string(), "-o", "lstart="])
        .env("LC_ALL", "C")
        .env("TZ", "UTC")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0)
        .spawn()
    else {
        return ProcessState::Unknown;
    };
    let result = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(1));
            }
            _ => {
                // Both pipes may be held by a descendant. Terminate the
                // probe's own group and reap its direct child.
                unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
                let _ = child.wait();
                return ProcessState::Unknown;
            }
        }
    };
    fn read_pipe(pipe: impl Read + AsRawFd) -> Result<Vec<u8>, ()> {
        if unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
            return Err(());
        }
        let mut data = Vec::new();
        // A descendant keeping the pipe open cannot supply death evidence.
        pipe.take(1025).read_to_end(&mut data).map_err(|_| ())?;
        (data.len() <= 1024).then_some(data).ok_or(())
    }
    let output = (|| {
        Ok(PsOutput {
            code: result.code(),
            stdout: read_pipe(child.stdout.take().ok_or(())?)?,
            stderr: read_pipe(child.stderr.take().ok_or(())?)?,
        })
    })();
    ps_state(expected_start, output)
}

#[cfg(not(unix))]
fn probe_posix_ps(_pid: u32, _expected_start: &str, _deadline: Instant) -> ProcessState {
    ProcessState::Unknown
}

struct PsOutput {
    code: Option<i32>,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

fn ps_state(expected_start: &str, result: Result<PsOutput, ()>) -> ProcessState {
    let Ok(output) = result else {
        return ProcessState::Unknown;
    };
    let Ok(stdout) = String::from_utf8(output.stdout.clone()) else {
        return ProcessState::Unknown;
    };
    let Ok(stderr) = String::from_utf8(output.stderr.clone()) else {
        return ProcessState::Unknown;
    };
    let started = normalized_start(&stdout);
    if output.code == Some(1) && started.is_empty() && stderr.trim().is_empty() {
        return ProcessState::Dead;
    }
    if output.code != Some(0) || started.is_empty() {
        return ProcessState::Unknown;
    }
    if started == normalized_start(expected_start) {
        ProcessState::Alive
    } else {
        ProcessState::Dead
    }
}

/// Parse the decimal Windows creation `FILETIME` written by the bridge.
#[cfg(windows)]
fn parse_windows_filetime(value: &str) -> Option<u64> {
    if value.is_empty() || value.len() > 20 || !value.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    value.parse::<u64>().ok().filter(|value| *value > 0)
}

#[cfg(target_os = "windows")]
fn probe_windows(pid: u32, expected_start: &str) -> ProcessState {
    let Some(expected) = parse_windows_filetime(expected_start) else {
        return ProcessState::Unknown;
    };
    windows::probe(pid, expected)
}

#[cfg(not(target_os = "windows"))]
fn probe_windows(_pid: u32, _expected_start: &str) -> ProcessState {
    ProcessState::Unknown
}

#[cfg(target_os = "windows")]
mod windows {
    use super::ProcessState;
    use std::ffi::c_void;

    type Handle = *mut c_void;
    type Bool = i32;

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct FileTime {
        low: u32,
        high: u32,
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn OpenProcess(desired_access: u32, inherit_handle: Bool, process_id: u32) -> Handle;
        fn GetProcessTimes(
            handle: Handle,
            creation: *mut FileTime,
            exit: *mut FileTime,
            kernel: *mut FileTime,
            user: *mut FileTime,
        ) -> Bool;
        fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
        fn CloseHandle(handle: Handle) -> Bool;
    }

    // Query limited information is enough for GetProcessTimes and works against
    // processes that do not grant full query access.
    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const SYNCHRONIZE: u32 = 0x0010_0000;
    const WAIT_OBJECT_0: u32 = 0;
    const WAIT_TIMEOUT: u32 = 258;
    const ERROR_INVALID_PARAMETER: i32 = 87;

    struct OwnedHandle(Handle);

    impl OwnedHandle {
        fn open(pid: u32) -> Result<Self, ProcessState> {
            let handle =
                unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, 0, pid) };
            if handle.is_null() {
                let code = std::io::Error::last_os_error().raw_os_error();
                return Err(if code == Some(ERROR_INVALID_PARAMETER) {
                    // The PID does not identify a live process object.
                    ProcessState::Dead
                } else {
                    // Access denied and unexpected failures are never death.
                    ProcessState::Unknown
                });
            }
            Ok(Self(handle))
        }
    }

    impl Drop for OwnedHandle {
        fn drop(&mut self) {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }

    fn creation_time(handle: Handle) -> Option<u64> {
        let mut creation = FileTime::default();
        let mut exit = FileTime::default();
        let mut kernel = FileTime::default();
        let mut user = FileTime::default();
        let ok =
            unsafe { GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) };
        if ok == 0 {
            return None;
        }
        Some(((creation.high as u64) << 32) | u64::from(creation.low))
    }

    pub(super) fn probe(pid: u32, expected: u64) -> ProcessState {
        let handle = match OwnedHandle::open(pid) {
            Ok(handle) => handle,
            Err(state) => return state,
        };
        let Some(creation) = creation_time(handle.0) else {
            return ProcessState::Unknown;
        };
        if creation != expected {
            // The PID now belongs to a different process (or never matched).
            return ProcessState::Dead;
        }
        // A process object is signaled at exit, regardless of its exit code.
        // A real exit code of 259 is indistinguishable from STILL_ACTIVE
        // when querying the exit code alone.
        match unsafe { WaitForSingleObject(handle.0, 0) } {
            WAIT_OBJECT_0 => ProcessState::Dead,
            WAIT_TIMEOUT => ProcessState::Alive,
            _ => ProcessState::Unknown,
        }
    }

    #[cfg(test)]
    pub(crate) fn capture(pid: u32) -> Option<u64> {
        let handle = OwnedHandle::open(pid).ok()?;
        creation_time(handle.0)
    }
}

#[cfg(test)]
pub(crate) fn capture_for_tests(pid: u32) -> Option<(&'static str, String)> {
    #[cfg(target_os = "linux")]
    {
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let rest = stat.rsplit_once(')')?.1.trim_start();
        let started = rest.split_whitespace().nth(19)?.to_owned();
        return Some(("linux-proc-start", started));
    }
    #[cfg(target_os = "windows")]
    {
        return windows::capture(pid)
            .map(|created| ("windows-creation-handle", created.to_string()));
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows")))]
    {
        use std::process::Command;
        let output = Command::new("ps")
            .args(["-p", &pid.to_string(), "-o", "lstart="])
            .env("LC_ALL", "C")
            .env("TZ", "UTC")
            .output()
            .ok()?;
        let started = String::from_utf8_lossy(&output.stdout).trim().to_owned();
        (!started.is_empty()).then_some(("posix-ps-start", started))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn identity(pid: u32) -> Option<(&'static str, String)> {
        capture_for_tests(pid)
    }

    #[cfg(unix)]
    #[test]
    fn live_child_is_alive_then_dead_and_a_mismatched_start_is_dead() {
        use std::process::{Command, Stdio};
        use std::time::Duration;

        let mut child = Command::new("sleep")
            .arg("30")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let pid = child.id();
        let (kind, started) = identity(pid).expect("capture child process identity");
        let live = json!({
            "process_id": pid.to_string(),
            "process_start": started,
            "process_start_kind": kind
        });
        assert_eq!(probe(&live), ProcessState::Alive);

        let mismatched = json!({
            "process_id": pid.to_string(),
            "process_start": "definitely-not-the-same-start",
            "process_start_kind": kind
        });
        assert_eq!(probe(&mismatched), ProcessState::Dead);

        child.kill().unwrap();
        child.wait().unwrap();
        std::thread::sleep(Duration::from_millis(50));
        assert_eq!(probe(&live), ProcessState::Dead);
    }

    #[cfg(windows)]
    #[test]
    fn live_child_is_alive_then_dead_and_a_mismatched_start_is_dead() {
        use std::process::{Command, Stdio};
        use std::time::Duration;

        let mut child = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >NUL"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let pid = child.id();
        let (kind, started) = identity(pid).expect("capture Windows child process identity");
        assert_eq!(kind, "windows-creation-handle");
        let live = json!({
            "process_id": pid.to_string(),
            "process_start": started,
            "process_start_kind": kind
        });
        assert_eq!(probe(&live), ProcessState::Alive);

        let mismatched = json!({
            "process_id": pid.to_string(),
            "process_start": "1",
            "process_start_kind": kind
        });
        assert_eq!(probe(&mismatched), ProcessState::Dead);

        child.kill().unwrap();
        child.wait().unwrap();
        std::thread::sleep(Duration::from_millis(100));
        assert_eq!(probe(&live), ProcessState::Dead);
    }

    #[cfg(windows)]
    #[test]
    fn windows_creation_filetime_requires_a_decimal_identity() {
        assert_eq!(parse_windows_filetime("0"), None);
        assert_eq!(parse_windows_filetime(""), None);
        assert_eq!(parse_windows_filetime("+1"), None);
        assert_eq!(parse_windows_filetime("1.5"), None);
        assert_eq!(parse_windows_filetime(&"9".repeat(21)), None);
        assert_eq!(
            parse_windows_filetime("134410436408499281"),
            Some(134410436408499281)
        );
    }

    #[test]
    fn linux_probe_distinguishes_absence_from_other_failures() {
        use std::io::{Error, ErrorKind};
        assert_eq!(
            linux_state("999", Err(Error::from(ErrorKind::NotFound))),
            ProcessState::Dead
        );
        for kind in [
            ErrorKind::PermissionDenied,
            ErrorKind::InvalidData,
            ErrorKind::Other,
        ] {
            assert_eq!(
                linux_state("999", Err(Error::from(kind))),
                ProcessState::Unknown,
                "{kind:?}"
            );
        }
        assert_eq!(
            linux_state("999", Ok("malformed".into())),
            ProcessState::Unknown
        );
        let stat = format!("123 (cmd) S {}999", "0 ".repeat(18));
        assert_eq!(linux_state("999", Ok(stat)), ProcessState::Alive);
        let stat = format!("123 (cmd) S {}998", "0 ".repeat(18));
        assert_eq!(linux_state("999", Ok(stat)), ProcessState::Dead);
    }

    #[test]
    fn ps_absence_requires_code_one_and_empty_both_streams() {
        assert_eq!(
            ps_state(
                "Sun Dec  6 10:00:00 2026",
                Ok(PsOutput {
                    code: Some(1),
                    stdout: vec![],
                    stderr: vec![]
                })
            ),
            ProcessState::Dead
        );
        for output in [
            PsOutput {
                code: Some(1),
                stdout: vec![],
                stderr: b"permission".to_vec(),
            },
            PsOutput {
                code: Some(2),
                stdout: vec![],
                stderr: vec![],
            },
            PsOutput {
                code: Some(0),
                stdout: vec![],
                stderr: vec![],
            },
            PsOutput {
                code: Some(0),
                stdout: vec![0xff],
                stderr: vec![],
            },
        ] {
            assert_eq!(
                ps_state("Sun Dec  6 10:00:00 2026", Ok(output)),
                ProcessState::Unknown
            );
        }
        assert_eq!(
            ps_state(
                "Sun Dec  6 10:00:00 2026",
                Ok(PsOutput {
                    code: Some(0),
                    stdout: b"Sun Dec  6 10:00:00 2026\n".to_vec(),
                    stderr: vec![]
                })
            ),
            ProcessState::Alive
        );
        assert_eq!(
            ps_state(
                "Sun Dec  6 10:00:00 2026",
                Ok(PsOutput {
                    code: Some(0),
                    stdout: b"Sun Dec  6 11:00:00 2026\n".to_vec(),
                    stderr: vec![]
                })
            ),
            ProcessState::Dead
        );
    }

    #[test]
    fn missing_or_unknown_identity_is_pending() {
        for manifest in [
            json!({}),
            json!({"process_id": "not-a-pid", "process_start": "x", "process_start_kind": "posix-ps-start"}),
            json!({"process_id": "1", "process_start": "x"}),
            json!({"process_id": "1", "process_start": "x", "process_start_kind": "other"}),
        ] {
            assert_eq!(probe(&manifest), ProcessState::Unknown);
        }
    }

    #[test]
    fn start_kind_contract_covers_the_capture_formats() {
        for kind in START_KINDS {
            assert!(known_start_kind(kind), "{kind}");
        }
        assert!(!known_start_kind("windows-start"));
        assert!(!known_start_kind(""));
    }
}
