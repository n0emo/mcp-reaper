//! Compare the registry process-identity field contract with the real Rust probe.

#[path = "../src/process_identity.rs"]
mod process_identity;

use process_identity::ProcessState;
use serde_json::json;

#[test]
fn registry_process_start_kind_is_accepted_by_the_authoritative_probe() {
    let pid = std::process::id();
    let Some((kind, started)) = process_identity::capture_for_tests(pid) else {
        eprintln!("skipped: process identity capture is unavailable on this host");
        return;
    };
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

    let mismatched = json!({
        "process_id": pid.to_string(),
        "process_start": format!("{started}-reused"),
        "process_start_kind": kind,
    });
    assert_eq!(process_identity::probe(&mismatched), ProcessState::Dead);

    let unknown = json!({
        "process_id": pid.to_string(),
        "process_start": started,
    });
    assert_eq!(process_identity::probe(&unknown), ProcessState::Unknown);
}
