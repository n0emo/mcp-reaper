//! Conservative process-identity evidence for abandoned artifact generations.
//!
//! The bridge registry supplies the exact process identity it captured.  This
//! module only answers whether that identity is still alive.  It never signals
//! a process and never treats a heartbeat, a changed session or a reused PID
//! as death.

use serde_json::Value;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProcessState {
    Alive,
    Dead,
    Unknown,
}

/// Probe a registry manifest carrying `process_id`, `process_start` and a
/// `process_start_kind`-style field. Invalid or missing identity is `Unknown`,
/// never `Dead`.
pub fn probe(manifest: &Value) -> ProcessState {
    let Some(pid) = manifest["process_id"]
        .as_str()
        .filter(|pid| !pid.is_empty() && pid.bytes().all(|byte| byte.is_ascii_digit()))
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
    let state = match kind {
        Some("linux-proc-start") => probe_linux(pid, started),
        Some("posix-ps-start") => probe_posix_ps(pid, started),
        _ => ProcessState::Unknown,
    };
    state
}

fn normalized_start(value: &str) -> String {
    value.split_whitespace().collect::<Vec<_>>().join(" ")
}

#[cfg(target_os = "linux")]
fn probe_linux(pid: &str, expected_start: &str) -> ProcessState {
    linux_state(
        expected_start,
        std::fs::read_to_string(format!("/proc/{pid}/stat")),
    )
}

#[cfg(not(target_os = "linux"))]
fn probe_linux(_pid: &str, _expected_start: &str) -> ProcessState {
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
fn probe_posix_ps(pid: &str, expected_start: &str) -> ProcessState {
    use std::process::Command;

    let output = Command::new("ps")
        .args(["-p", pid, "-o", "lstart="])
        .env("LC_ALL", "C")
        .env("TZ", "UTC")
        .output()
        .map(|output| PsOutput {
            code: output.status.code(),
            stdout: output.stdout,
            stderr: output.stderr,
        });
    ps_state(expected_start, output.map_err(|_| ()))
}

#[cfg(not(unix))]
fn probe_posix_ps(_pid: &str, _expected_start: &str) -> ProcessState {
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

#[cfg(test)]
pub(crate) fn capture_for_tests(pid: u32) -> Option<(&'static str, String)> {
    #[cfg(target_os = "linux")]
    {
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let rest = stat.rsplit_once(')')?.1.trim_start();
        let started = rest.split_whitespace().nth(19)?.to_owned();
        return Some(("linux-proc-start", started));
    }
    #[cfg(not(target_os = "linux"))]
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
    use std::process::{Command, Stdio};
    use std::time::Duration;

    #[cfg(unix)]
    fn identity(pid: u32) -> Option<(&'static str, String)> {
        capture_for_tests(pid)
    }

    #[cfg(unix)]
    #[test]
    fn live_child_is_alive_then_dead_and_a_mismatched_start_is_dead() {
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
}
