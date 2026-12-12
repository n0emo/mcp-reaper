#![cfg(unix)]

//! Focused stdio regressions for the per-call `execute_lua` wait timeout and
//! manifest-only `list_instances` stale filtering.
//!
//! These tests use the compiled server, disposable private directories and a
//! fake bridge worker. They never launch or modify REAPER.

use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

static SEQUENCE: AtomicU64 = AtomicU64::new(0);

#[test]
fn execute_lua_per_call_timeout_extends_a_shorter_global_wait_and_is_not_sent_to_reaper() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let arguments = json!({
        "source": "return 1",
        "timeout_ms": 1000
    });
    let worker = thread::spawn({
        let spool = spool.clone();
        move || {
            let request = reply_to_request_after(
                &spool,
                "execution_json\n",
                Duration::from_millis(250),
                &json!({
                    "status": "ok",
                    "started": true,
                    "values": [1],
                    "log": "",
                    "log_truncated": false
                })
                .to_string(),
            );
            let envelope: Value = serde_json::from_str(request.lines().nth(1).unwrap()).unwrap();
            assert_eq!(envelope["tool"], "execute_lua");
            assert_eq!(envelope["arguments"], json!({"source": "return 1"}));
            assert!(
                envelope["arguments"].get("timeout_ms").is_none(),
                "timeout_ms is an MCP wait, not a Lua argument: {envelope}"
            );
        }
    });
    let started = Instant::now();
    let replies = run_server(&spool, "100", &[tool_call(1, "execute_lua", &arguments)]);
    worker.join().unwrap();
    assert!(
        started.elapsed() >= Duration::from_millis(200),
        "the per-call wait did not extend the shorter global timeout"
    );
    assert_eq!(replies[0]["result"]["structuredContent"]["status"], "ok");
    assert!(fs::read_dir(&spool).unwrap().next().is_none());
}

#[test]
fn execute_lua_timeout_is_honestly_ambiguous_and_points_to_start_lua_job() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let started = Instant::now();
    let replies = run_server(
        &spool,
        "100",
        &[tool_call(
            1,
            "execute_lua",
            &json!({"source": "reaper.Main_OnCommand(40044, 0)", "timeout_ms": 150}),
        )],
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "the bounded per-call wait was not honoured"
    );
    assert_eq!(replies[0]["result"]["isError"], true, "{replies:?}");
    let text = replies[0]["result"]["content"][0]["text"].as_str().unwrap();
    assert!(text.contains("timed out waiting for REAPER"), "{text}");
    assert!(text.contains("Lua execution outcome is unknown"), "{text}");
    assert!(text.contains("may still be running"), "{text}");
    assert!(text.contains("start_lua_job"), "{text}");
    assert!(!text.contains("The edit may have been applied"), "{text}");
    assert!(fs::read_dir(&spool).unwrap().next().is_none());
}

#[test]
fn execute_lua_rejects_unbounded_or_non_integer_wait_values_without_dispatch() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let invalid = [
        json!({"source": "return 1", "timeout_ms": 0}),
        json!({"source": "return 1", "timeout_ms": 60001}),
        json!({"source": "return 1", "timeout_ms": "1000"}),
        json!({"source": "return 1", "timeout_ms": 1.5}),
    ];
    let requests: Vec<_> = invalid
        .iter()
        .enumerate()
        .map(|(index, arguments)| tool_call(index + 1, "execute_lua", arguments))
        .collect();
    for reply in run_server(&spool, "50", &requests) {
        assert_eq!(reply["result"]["isError"], true, "{reply}");
        assert!(
            reply["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .starts_with("Invalid arguments"),
            "{reply}"
        );
    }
    if spool.exists() {
        assert!(
            fs::read_dir(&spool).unwrap().next().is_none(),
            "an invalid wait submitted a request"
        );
    }
}

#[test]
fn list_instances_hides_stale_manifests_by_default_and_never_contacts_or_deletes_them() {
    let temp = TemporaryDirectory::new();
    let root = temp.0.join("spool");
    private_directory(&root);
    let instances = root.join("instances");
    private_directory(&instances);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;

    write_manifest(&instances, "live", "session-live", now, None);
    write_manifest(
        &instances,
        "stopped",
        "session-stopped",
        0,
        Some("/definitely-not-the-private-spool"),
    );
    write_manifest(
        &instances,
        "expired",
        "session-expired",
        now.saturating_sub(60_000),
        None,
    );
    // A future-dated heartbeat is not evidence of a usable instance either.
    write_manifest(
        &instances,
        "future",
        "session-future",
        now.saturating_add(60_000),
        None,
    );
    let retained_jobs = instances.join("stopped/jobs");
    private_directory(&retained_jobs);
    fs::write(retained_jobs.join("retained-job.json"), b"keep").unwrap();
    let retained_artifacts = instances.join("stopped/artifacts-v1");
    private_directory(&retained_artifacts);
    fs::write(retained_artifacts.join("retained-artifact.bin"), b"keep").unwrap();

    let started = Instant::now();
    let replies = run_server(
        &root,
        "50",
        &[
            tool_call(1, "list_instances", &json!({})),
            tool_call(2, "list_instances", &json!({"include_stale": true})),
        ],
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "list_instances must remain manifest-only and must not probe each registration"
    );

    let live = &replies[0]["result"]["structuredContent"];
    let live_instances = live["instances"].as_array().unwrap();
    assert_eq!(live_instances.len(), 1, "{live}");
    assert_eq!(live_instances[0]["instance_id"], "live");
    assert_eq!(live_instances[0]["available"], true);
    assert_eq!(live["selected_instance_id"], "live");

    let all = &replies[1]["result"]["structuredContent"];
    let all_instances = all["instances"].as_array().unwrap();
    assert_eq!(all_instances.len(), 4, "{all}");
    for id in ["stopped", "expired", "future"] {
        let instance = all_instances
            .iter()
            .find(|instance| instance["instance_id"] == id)
            .unwrap();
        assert_eq!(instance["available"], false, "{instance}");
        assert_eq!(
            instance["spool_directory"],
            instances.join(id).to_string_lossy().as_ref(),
            "manifest paths must never redirect the local spool: {instance}"
        );
    }

    assert_eq!(
        fs::read(retained_jobs.join("retained-job.json")).unwrap(),
        b"keep",
        "listing instances must not remove retained jobs"
    );
    assert_eq!(
        fs::read(retained_artifacts.join("retained-artifact.bin")).unwrap(),
        b"keep",
        "listing instances must not remove retained artifacts"
    );
    for id in ["live", "stopped", "expired", "future"] {
        assert!(
            !has_extension(&instances.join(id), "req"),
            "list_instances contacted the {id} registration"
        );
    }
}

#[test]
fn list_instances_rejects_non_boolean_stale_option() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let replies = run_server(
        &spool,
        "50",
        &[tool_call(
            1,
            "list_instances",
            &json!({"include_stale": "yes"}),
        )],
    );
    assert_eq!(replies[0]["result"]["isError"], true, "{replies:?}");
    assert!(
        replies[0]["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
            .starts_with("Invalid arguments")
    );
}

#[test]
fn discovery_bounds_process_probes_for_a_large_registry() {
    let temp = TemporaryDirectory::new();
    let root = temp.0.join("spool");
    let instances = root.join("instances");
    private_directory(&root);
    private_directory(&instances);
    let future = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
        + 60_000;
    for index in 0..40 {
        let id = format!("{index:032x}");
        let directory = instances.join(&id);
        private_directory(&directory);
        // Future-dated empty registrations are ineligible. A retained tree
        // still needs real owner-process evidence before maintenance acts.
        private_directory(&directory.join("jobs"));
        let path = instances.join(format!("{id}.json"));
        fs::write(
            &path,
            json!({
                "instance_id": id,
                "session_id": format!("{:032x}", index + 64),
                "spool_directory": directory.to_string_lossy(),
                "heartbeat_unix_ms": future,
                "reaper_version": "7.86",
                "bridge_version": "0.1.5",
                "process_id": "1",
                "process_start": "Thu Jan  1 00:00:00 1970",
                "process_start_kind": "posix-ps-start"
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    }

    let bin = temp.0.join("fake-bin");
    private_directory(&bin);
    let log = temp.0.join("ps-invocations");
    let ps = bin.join("ps");
    fs::write(
        &ps,
        format!(
            "#!/bin/sh\necho x >> '{}'\necho 'Thu Jan  1 00:00:00 1970'\n",
            log.display()
        ),
    )
    .unwrap();
    fs::set_permissions(&ps, fs::Permissions::from_mode(0o755)).unwrap();
    let path = format!("{}:/usr/bin:/bin", bin.display());
    let replies = run_server_with_env(
        &root,
        "50",
        &[tool_call(1, "list_instances", &json!({}))],
        &[("PATH", &path)],
    );
    let probes = fs::read_to_string(&log)
        .map(|log| log.lines().count())
        .unwrap_or(0);
    assert!(
        (1..=32).contains(&probes),
        "maintenance must probe retained owners within the count/time budgets, got {probes}"
    );
    assert_eq!(
        replies[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
}

#[test]
fn discovery_does_not_probe_process_identity_for_empty_historical_registrations() {
    let temp = TemporaryDirectory::new();
    let root = temp.0.join("spool");
    let instances = root.join("instances");
    private_directory(&root);
    private_directory(&instances);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    for (index, heartbeat) in [(0, 0), (1, now.saturating_sub(60_000))] {
        let id = format!("{index:032x}");
        let directory = instances.join(&id);
        private_directory(&directory);
        let path = instances.join(format!("{id}.json"));
        fs::write(
            &path,
            json!({
                "instance_id": id,
                "session_id": format!("{:032x}", index + 16),
                "spool_directory": directory.to_string_lossy(),
                "heartbeat_unix_ms": heartbeat,
                "reaper_version": "7.86",
                "bridge_version": "0.1.5",
                "process_id": "1",
                "process_start": "Thu Jan  1 00:00:00 1970",
                "process_start_kind": "posix-ps-start"
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    }

    let bin = temp.0.join("fake-bin");
    private_directory(&bin);
    let log = temp.0.join("ps-invocations");
    let ps = bin.join("ps");
    fs::write(
        &ps,
        format!(
            "#!/bin/sh\necho \"$@\" >> '{}'\nsleep 0.2\necho 'Thu Jan  1 00:00:00 1970'\n",
            log.display()
        ),
    )
    .unwrap();
    fs::set_permissions(&ps, fs::Permissions::from_mode(0o755)).unwrap();
    let path = format!("{}:/usr/bin:/bin", bin.display());
    let started = Instant::now();
    let replies = run_server_with_env(
        &root,
        "50",
        &[tool_call(1, "list_instances", &json!({}))],
        &[("PATH", &path)],
    );
    assert!(
        !log.exists(),
        "empty historical registrations must not spawn process-liveness probes"
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "discovery waited on process-liveness probes"
    );
    assert_eq!(
        replies[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
}

fn write_manifest(
    instances: &Path,
    id: &str,
    session: &str,
    heartbeat: u64,
    spoofed_spool: Option<&str>,
) {
    private_directory(&instances.join(id));
    let path = instances.join(format!("{id}.json"));
    let local_spool = instances.join(id).to_string_lossy().into_owned();
    fs::write(
        &path,
        json!({
            "instance_id": id,
            "session_id": session,
            "spool_directory": spoofed_spool.unwrap_or(&local_spool),
            "heartbeat_unix_ms": heartbeat,
            "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
}

fn has_extension(directory: &Path, extension: &str) -> bool {
    fs::read_dir(directory)
        .map(|entries| {
            entries.flatten().any(|entry| {
                entry
                    .path()
                    .extension()
                    .is_some_and(|value| value == extension)
            })
        })
        .unwrap_or(false)
}

fn tool_call(id: usize, name: &str, arguments: &Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {
        "name": name, "arguments": arguments
    }})
}

fn run_server(spool: &Path, timeout_ms: &str, requests: &[Value]) -> Vec<Value> {
    run_server_with_env(spool, timeout_ms, requests, &[])
}

fn run_server_with_env(
    spool: &Path,
    timeout_ms: &str,
    requests: &[Value],
    env: &[(&str, &str)],
) -> Vec<Value> {
    let mut server = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(spool)
        .args(["--timeout-ms", timeout_ms])
        .envs(env.iter().copied())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = server.stdin.take().unwrap();
    let output = thread::scope(|scope| {
        scope.spawn(move || {
            for request in requests {
                writeln!(input, "{request}").unwrap();
            }
        });
        server.wait_with_output().unwrap()
    });
    assert!(output.status.success());
    String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn reply_to_request_after(spool: &Path, prefix: &str, delay: Duration, body: &str) -> String {
    let started = Instant::now();
    loop {
        if let Ok(files) = fs::read_dir(spool) {
            for file in files {
                let path = file.unwrap().path();
                if path.extension().is_some_and(|extension| extension == "req") {
                    let claimed = path.with_extension("run");
                    fs::rename(&path, &claimed).unwrap();
                    let request = fs::read_to_string(&claimed).unwrap();
                    assert!(request.starts_with(prefix), "unexpected request: {request}");
                    thread::sleep(delay);
                    fs::write(path.with_extension("reply"), format!("ok\n{body}")).unwrap();
                    fs::rename(path.with_extension("reply"), path.with_extension("res")).unwrap();
                    let _ = fs::remove_file(claimed);
                    return request;
                }
            }
        }
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "missing request"
        );
        thread::sleep(Duration::from_millis(5));
    }
}

fn private_directory(path: &Path) {
    fs::create_dir_all(path).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

struct TemporaryDirectory(PathBuf);

impl TemporaryDirectory {
    fn new() -> Self {
        let sequence = SEQUENCE.fetch_add(1, Ordering::SeqCst);
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-lua-timeout-instances-{}-{nonce}-{sequence}",
            std::process::id()
        ));
        fs::create_dir(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        Self(path)
    }
}

impl Drop for TemporaryDirectory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
