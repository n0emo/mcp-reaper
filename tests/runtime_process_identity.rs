//! Compare the registry process-identity field contract with the real Rust probe.

#[path = "../src/process_identity.rs"]
mod process_identity;

use process_identity::{ProcessState, known_start_kind};
use serde_json::json;

#[test]
fn registry_process_start_kind_is_accepted_by_the_authoritative_probe() {
    let pid = std::process::id();
    let Some((kind, started)) = process_identity::capture_for_tests(pid) else {
        eprintln!("skipped: process identity capture is unavailable on this host");
        return;
    };
    assert!(
        known_start_kind(kind),
        "capture produced an unknown start kind: {kind}"
    );
    assert!(!started.is_empty() && started.len() <= 256, "{started}");
    let preferred = json!({
        "process_id": pid.to_string(),
        "process_start": started,
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&preferred), ProcessState::Alive);

    let alias = json!({
        "process_id": pid.to_string(),
        "process_start": started,
        "process_identity_kind": kind,
    });
    assert_eq!(process_identity::probe(&alias), ProcessState::Alive);

    let mismatched_start = if kind == "windows-creation-handle" {
        let value = started.parse::<u64>().expect("decimal Windows FILETIME");
        value.saturating_add(1).to_string()
    } else {
        format!("{started}-reused")
    };
    let mismatched = json!({
        "process_id": pid.to_string(),
        "process_start": mismatched_start,
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&mismatched), ProcessState::Dead);

    let unknown = json!({
        "process_id": pid.to_string(),
        "process_start": started,
    });
    assert_eq!(process_identity::probe(&unknown), ProcessState::Unknown);
}

#[cfg(windows)]
#[test]
fn windows_capture_uses_creation_filetime_and_rejects_reuse() {
    let pid = std::process::id();
    let (kind, started) = process_identity::capture_for_tests(pid)
        .expect("Windows creation FILETIME capture must be available");
    assert_eq!(kind, "windows-creation-handle");
    assert!(
        started.bytes().all(|byte| byte.is_ascii_digit()) && started.parse::<u64>().unwrap() > 0,
        "Windows creation identity is not a decimal FILETIME: {started}"
    );
    let current = json!({
        "process_id": pid.to_string(),
        "process_start": started,
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&current), ProcessState::Alive);

    let reused = json!({
        "process_id": pid.to_string(),
        "process_start": "1",
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&reused), ProcessState::Dead);

    let malformed = json!({
        "process_id": pid.to_string(),
        "process_start": "not-a-filetime",
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&malformed), ProcessState::Unknown);
}

#[cfg(windows)]
#[test]
fn windows_exited_child_with_still_active_code_is_dead() {
    use std::io::{Read, Write};
    use std::process::{Command, Stdio};

    const CHILD: &str = "MCP_REAPER_TEST_EXIT_259";
    if std::env::var_os(CHILD).is_some() {
        std::io::stdin().read_exact(&mut [0]).unwrap();
        std::process::exit(259);
    }

    let mut child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "windows_exited_child_with_still_active_code_is_dead",
        ])
        .env(CHILD, "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .unwrap();
    let pid = child.id();
    let (kind, started) =
        process_identity::capture_for_tests(pid).expect("capture the live Windows child");
    let live = json!({
        "process_id": pid.to_string(),
        "process_start": started,
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&live), ProcessState::Alive);

    child.stdin.take().unwrap().write_all(b"x").unwrap();
    assert_eq!(child.wait().unwrap().code(), Some(259));
    // Rust's Child still holds the handle, so this is not a test of the
    // OpenProcess error for a PID whose object has already been destroyed.
    assert_eq!(
        process_identity::capture_for_tests(pid),
        Some((kind, started))
    );
    assert_eq!(process_identity::probe(&live), ProcessState::Dead);
}

#[test]
fn malformed_or_zero_registry_pids_are_unknown() {
    for kind in process_identity::START_KINDS {
        for pid in ["0", "000", "", "-1", "+1", " 1", "1.5", "4294967296"] {
            let manifest = json!({
                "process_id": pid,
                "process_start": "1",
                "process_start_kind": kind,
            });
            assert_eq!(
                process_identity::probe(&manifest),
                ProcessState::Unknown,
                "{manifest}"
            );
        }
    }
}

#[test]
fn lua_runtime_store_captures_and_publishes_the_same_identity() {
    use std::path::PathBuf;
    use std::process::Command;

    let Some(lua) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let spool = std::env::temp_dir().join(format!(
        "mcp-reaper-runtime-identity-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&spool).unwrap();
    let exited = Command::new(&lua)
        .args(["-e", "os.exit(0)"])
        .spawn()
        .unwrap();
    let exited_pid = exited.id().to_string();
    // Reap the child and release the process handle before probing its PID.
    assert!(exited.wait_with_output().unwrap().status.success());
    let output = Command::new(&lua)
        .arg("tests/fixtures/runtime-process-identity.lua")
        .current_dir(&root)
        .env("MCP_REAPER_ROOT", &root)
        .env("MCP_REAPER_TEST_SPOOL", &spool)
        .env("MCP_REAPER_TEST_EXITED_PID", exited_pid)
        .output()
        .unwrap();
    let _ = std::fs::remove_dir_all(&spool);
    assert!(
        output.status.success(),
        "Lua runtime identity contract failed:\n{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}

fn lua_binary() -> Option<std::path::PathBuf> {
    use std::process::Command;

    if let Some(value) = std::env::var_os("MCP_REAPER_LUA") {
        let path = std::path::PathBuf::from(value);
        if path.is_file() {
            return Some(path);
        }
    }
    for name in ["lua", "lua5.4", "lua54", "lua5.3", "luajit"] {
        if Command::new(name).arg("-v").output().is_ok() {
            return Some(std::path::PathBuf::from(name));
        }
    }
    None
}
