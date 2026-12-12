#![cfg(windows)]

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const INSTANCE: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const SESSION: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const PROJECT: &str = "cccccccccccccccccccccccccccccccc";
const JOB: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-dddddddddddddddddddddddddddddddd";
const REQUEST: &str = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
const ARTIFACT: &str = "art1_ffffffffffffffffffffffffffffffff";
const SHA: &str = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824";

struct Fixture {
    spool: PathBuf,
    instance: PathBuf,
    now: u64,
}

impl Fixture {
    fn new() -> Self {
        let spool = std::env::temp_dir().join(format!(
            "mcp-artifact-stdio-{}-{}",
            std::process::id(),
            u128::from_le_bytes({
                let mut random = [0; 16];
                getrandom::fill(&mut random).unwrap();
                random
            })
        ));
        assert!(!spool.exists());
        let fresh = run_server(&spool, &[call(1, "list_instances", json!({}))], &[]);
        assert_eq!(success(&fresh[0])["instances"], json!([]));
        assert!(spool.is_dir());
        let instances = spool.join("instances");
        let instance = instances.join(INSTANCE);
        // Model the producer's inheritable user/SYSTEM DACL: a producer can
        // create new directories and journals without repairing Core's spool.
        fs::create_dir(&instances).unwrap();
        fs::create_dir(&instance).unwrap();
        fs::create_dir(instance.join("jobs")).unwrap();
        fs::create_dir(instance.join("artifact-requests-v1")).unwrap();
        fs::create_dir(instance.join("artifacts-v1")).unwrap();
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_millis() as u64;
        write_json(
            &instances.join(format!("{INSTANCE}.json")),
            &json!({
                "instance_id": INSTANCE, "session_id": SESSION, "heartbeat_unix_ms": now,
                "reaper_version": "7.86", "bridge_version": "0.1.5"
            }),
        );
        Self {
            spool,
            instance,
            now,
        }
    }

    fn journal(&self) -> PathBuf {
        self.instance.join("jobs").join(format!("{JOB}.json"))
    }

    fn projection(&self) -> PathBuf {
        self.instance
            .join("jobs")
            .join(format!("{JOB}.mcp-artifact.json"))
    }

    fn request_path(&self) -> PathBuf {
        self.instance
            .join("artifact-requests-v1")
            .join(format!("{REQUEST}.json"))
    }

    fn completed_with_request_link(&self) -> (Value, Value) {
        let link = json!({
            "version": 1, "request_id": REQUEST, "job_id": JOB, "launch_id": "1".repeat(32),
            "source_kind": "midi", "artifact_id": ARTIFACT, "canonical": "{}"
        });
        let mut job = self.job("completed");
        job["artifact_export_request"] = link.clone();
        let mut request = link;
        request["instance_id"] = json!(INSTANCE);
        request["session_id"] = json!(SESSION);
        request["project_id"] = json!(PROJECT);
        request["state"] = json!("job");
        (job, request)
    }

    fn job(&self, state: &str) -> Value {
        json!({
            "job_id": JOB, "instance_id": INSTANCE, "session_id": SESSION, "project_id": PROJECT,
            "state": state, "log": "", "log_truncated": false, "wire_version": 1,
            "created_unix_ms": self.now,
            "artifact_producer": {"version": 1, "kind": "export", "artifact_ids": [ARTIFACT]}
        })
    }

    fn stage(&self, id: &str) -> PathBuf {
        let directory = self.instance.join("artifacts-v1").join(id);
        fs::create_dir(&directory).unwrap();
        fs::write(directory.join("payload"), b"hello").unwrap();
        write_json(
            &directory.join("staged.json"),
            &json!({
                "version": 1, "state": "staging", "artifact_id": id, "created_unix_ms": self.now,
                "owner": {
                    "instance_id": INSTANCE, "session_id": SESSION, "project_id": PROJECT, "job_id": JOB
                },
                "reserved_bytes": 5, "byte_count": 5, "expected_sha256": SHA,
                "format": {"kind": "binary", "media_type": "application/octet-stream"}
            }),
        );
        directory
    }

    fn dispatch_start(&self, env: &[(&str, &str)]) -> Value {
        let arguments = json!({
            "target": target(), "expected_session_id": SESSION, "request_id": REQUEST,
            "expected_revision": "project-revision", "deadline_seconds": 600,
            "source": {"kind": "midi", "take_guid": "{31B38869-A542-4621-BFDB-278A9C5E6CCA}"}
        });
        let mut wire_arguments = arguments.clone();
        wire_arguments.as_object_mut().unwrap().remove("target");
        thread::scope(|scope| {
            scope.spawn(|| {
                reply(
                    &self.instance,
                    json!({"tool": "start_artifact_export", "arguments": wire_arguments, "target": target()}),
                    || {
                        let queued = self.job("queued");
                        write_json(&self.journal(), &queued);
                        write_json(
                            &self.instance.join("artifact-requests-v1").join(format!("{REQUEST}.json")),
                            &json!({
                                "version": 1, "request_id": REQUEST, "instance_id": INSTANCE,
                                "session_id": SESSION, "project_id": PROJECT, "job_id": JOB,
                                "state": "job"
                            }),
                        );
                        json!({"job": queued})
                    },
                );
            });
            run_server(
                &self.spool,
                &[call(1, "start_artifact_export", arguments)],
                env,
            )
            .remove(0)["result"]
                .clone()
        })
    }

    fn reply_projects(&self) {
        reply(
            &self.instance,
            json!({"tool": "list_projects", "arguments": {}}),
            || {
                json!({
                    "instance_id": INSTANCE, "session_id": SESSION,
                    "projects": [{"project_id": PROJECT, "index": 0, "active": true,
                        "name": "fixture.rpp", "path": "", "revision": "project-revision"}]
                })
            },
        );
    }

    fn get_job(&self, job: &Value, env: &[(&str, &str)]) -> Value {
        let mut public = job.clone();
        let fields = public.as_object_mut().unwrap();
        fields.remove("created_unix_ms");
        fields.remove("artifact_export_request");
        thread::scope(|scope| {
            scope.spawn(|| {
                reply(
                    &self.instance,
                    json!({"tool": "get_job", "arguments": {"job_id": JOB}}),
                    || json!({"job": public}),
                );
                self.reply_projects();
            });
            let replies = run_server(
                &self.spool,
                &[call(1, "get_job", json!({"job_id": JOB}))],
                env,
            );
            success(&replies[0])["job"].clone()
        })
    }

    fn local_calls(&self, calls: &[Value]) -> Vec<Value> {
        thread::scope(|scope| {
            scope.spawn(|| {
                for _ in calls {
                    // Reconciliation and local dispatch each verify the project.
                    self.reply_projects();
                    self.reply_projects();
                }
            });
            run_server(&self.spool, calls, &[])
        })
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.spool);
    }
}

fn target() -> Value {
    json!({"instance_id": INSTANCE, "project_id": PROJECT})
}

fn call(id: u32, name: &str, arguments: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})
}

fn write_json(path: &Path, value: &Value) {
    fs::write(path, serde_json::to_vec(value).unwrap()).unwrap();
}

fn run_server(spool: &Path, requests: &[Value], env: &[(&str, &str)]) -> Vec<Value> {
    let mut server = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(spool)
        .args(["--timeout-ms", "5000"])
        .envs(env.iter().copied())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = server.stdin.take().unwrap();
    for request in requests {
        writeln!(input, "{request}").unwrap();
    }
    drop(input);
    let output = server.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let responses: Vec<Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(responses.len(), requests.len(), "{responses:?}");
    responses
}

fn reply(instance: &Path, request: Value, response: impl FnOnce() -> Value) {
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        if let Some(path) = fs::read_dir(instance)
            .unwrap()
            .filter_map(Result::ok)
            .map(|entry| entry.path())
            .find(|path| path.extension().is_some_and(|ext| ext == "req"))
        {
            let claimed = path.with_extension("run");
            fs::rename(&path, &claimed).unwrap();
            let wire = fs::read_to_string(&claimed).unwrap();
            let (namespace, message) = wire.split_once('\n').unwrap();
            assert_eq!(namespace, "v013_json");
            assert_eq!(serde_json::from_str::<Value>(message).unwrap(), request);
            fs::write(path.with_extension("reply"), format!("ok\n{}", response())).unwrap();
            fs::rename(path.with_extension("reply"), path.with_extension("res")).unwrap();
            let _ = fs::remove_file(claimed);
            return;
        }
        assert!(
            Instant::now() < deadline,
            "Missing bridge request: {request}"
        );
        thread::sleep(Duration::from_millis(5));
    }
}

fn success(reply: &Value) -> &Value {
    let result = &reply["result"];
    assert!(result["isError"].is_null(), "{reply}");
    assert!(result["structuredContent"].is_object(), "{reply}");
    &result["structuredContent"]
}

#[test]
fn export_projects_completed_job_and_serves_lease_ranges_through_mcp() {
    let fixture = Fixture::new();
    let started = fixture.dispatch_start(&[]);
    assert!(started["isError"].is_null(), "{started}");
    assert_eq!(started["structuredContent"], json!({"job_id": JOB}));

    let staged = fixture.stage(ARTIFACT);
    let completed = fixture.job("completed");
    write_json(&fixture.journal(), &completed);
    let journal = fs::read(fixture.journal()).unwrap();
    let mut bridge_job = completed.clone();
    bridge_job
        .as_object_mut()
        .unwrap()
        .remove("created_unix_ms");
    bridge_job["artifact"] = json!({"artifact_id": "untrusted bridge result"});
    let job_calls = thread::scope(|scope| {
        scope.spawn(|| {
            reply(
                &fixture.instance,
                json!({"tool": "get_job", "arguments": {"job_id": JOB}}),
                || json!({"job": bridge_job}),
            );
            fixture.reply_projects();
            reply(
                &fixture.instance,
                json!({"tool": "list_jobs", "arguments": {}}),
                || json!({"jobs": [bridge_job]}),
            );
            fixture.reply_projects();
        });
        run_server(
            &fixture.spool,
            &[
                call(1, "get_job", json!({"job_id": JOB})),
                call(2, "list_jobs", json!({})),
            ],
            &[],
        )
    });
    let job = &success(&job_calls[0])["job"];
    let descriptor = &job["artifact"];
    assert_eq!(job["state"], "completed", "{job}");
    assert_eq!(descriptor["artifact_id"], ARTIFACT);
    assert_eq!(descriptor["sha256"], SHA);
    assert!(job["artifact_producer"].is_null(), "{job}");
    assert_eq!(&success(&job_calls[1])["jobs"][0]["artifact"], descriptor);
    let projection: Value =
        serde_json::from_slice(&fs::read(fixture.projection()).unwrap()).unwrap();
    assert_eq!(projection["artifact"], *descriptor);
    assert_eq!(fs::read(fixture.journal()).unwrap(), journal);
    assert!(staged.join("record.json").is_file());
    assert!(!staged.join("staged.json").exists());

    let mut arguments = json!({
        "target": target(), "expected_session_id": SESSION, "artifact_id": ARTIFACT
    });
    let opened = fixture.local_calls(&[call(1, "open_artifact", arguments.clone())]);
    let opened = success(&opened[0]);
    assert_eq!(&opened["artifact"], descriptor);
    arguments["lease_id"] = opened["lease_id"].clone();
    let mut range = arguments.clone();
    range["offset_bytes"] = json!(1);
    range["limit_bytes"] = json!(4);
    let replies = fixture.local_calls(&[
        call(1, "renew_artifact", arguments.clone()),
        call(2, "read_artifact", range),
        call(3, "release_artifact", arguments.clone()),
    ]);
    assert_eq!(success(&replies[0])["lease_id"], opened["lease_id"]);
    assert_eq!(success(&replies[1])["data_hex"], "656c6c6f");
    assert_eq!(success(&replies[1])["eof"], true);
    assert_eq!(success(&replies[2])["released"], true);
}

#[cfg(debug_assertions)]
#[test]
fn export_reports_uncertain_durability_then_reconciles_the_original_job() {
    let fixture = Fixture::new();
    let failed = fixture.dispatch_start(&[("MCP_REAPER_TEST_FSYNC_FAIL", "artifact-request")]);
    assert_eq!(failed["isError"], true, "{failed}");
    let rejection = &failed["structuredContent"];
    assert_eq!(rejection["operation"], "start_artifact_export");
    assert_eq!(rejection["error"]["code"], "io");
    assert!(
        rejection["error"]["message"]
            .as_str()
            .unwrap()
            .contains(JOB)
    );
    let retried = fixture.dispatch_start(&[]);
    assert_eq!(retried["structuredContent"], json!({"job_id": JOB}));
}

#[test]
fn open_artifact_reconciles_a_completed_job_before_any_status_read() {
    let fixture = Fixture::new();
    fs::remove_dir(fixture.request_path().parent().unwrap()).unwrap();
    let staged = fixture.stage(ARTIFACT);
    write_json(&fixture.journal(), &fixture.job("completed"));
    let arguments = json!({
        "target": target(), "expected_session_id": SESSION, "artifact_id": ARTIFACT
    });
    let opened = fixture.local_calls(&[call(1, "open_artifact", arguments)]);
    let artifact = &success(&opened[0])["artifact"];
    assert_eq!(artifact["artifact_id"], ARTIFACT);
    assert_eq!(artifact["sha256"], SHA);
    assert!(staged.join("record.json").is_file());
    assert!(!staged.join("staged.json").exists());
    assert!(!fixture.projection().exists());
}

#[test]
fn get_job_retries_a_busy_payload_without_destroying_staging() {
    let fixture = Fixture::new();
    let staged = fixture.stage(ARTIFACT);
    let job = fixture.job("completed");
    write_json(&fixture.journal(), &job);
    let writer = fs::OpenOptions::new()
        .write(true)
        .open(staged.join("payload"))
        .unwrap();
    let busy = fixture.get_job(&job, &[]);
    assert_eq!(busy["state"], "failed", "{busy}");
    assert_eq!(busy["artifact_error"]["code"], "unavailable", "{busy}");
    assert!(
        busy["artifact_error"]["message"]
            .as_str()
            .unwrap()
            .contains("Retry get_job")
    );
    assert!(staged.join("staged.json").is_file());
    assert!(!staged.join("record.json").exists());
    assert!(!fixture.projection().exists());
    drop(writer);

    let retried = fixture.get_job(&job, &[]);
    assert_eq!(retried["state"], "completed", "{retried}");
    assert_eq!(retried["artifact"]["artifact_id"], ARTIFACT);
    assert_eq!(retried["artifact"]["sha256"], SHA);
}

#[test]
fn get_job_retains_conflicting_producer_evidence() {
    let fixture = Fixture::new();
    let staged = fixture.stage(ARTIFACT);
    let manifest: Value =
        serde_json::from_slice(&fs::read(staged.join("staged.json")).unwrap()).unwrap();
    let mut reservation = manifest.clone();
    reservation["expected_sha256"] = json!("0".repeat(64));
    write_json(&staged.join("reservation.json"), &reservation);
    let job = fixture.job("completed");
    write_json(&fixture.journal(), &job);

    let failed = fixture.get_job(&job, &[]);
    assert_eq!(failed["artifact_error"]["code"], "corrupt", "{failed}");
    assert_eq!(
        fs::read(staged.join("staged.json")).unwrap(),
        serde_json::to_vec(&manifest).unwrap()
    );
    assert_eq!(
        fs::read(staged.join("reservation.json")).unwrap(),
        serde_json::to_vec(&reservation).unwrap()
    );
    assert_eq!(fs::read(staged.join("payload")).unwrap(), b"hello");
    assert!(!staged.join("record.json").exists());
    assert!(!fixture.projection().exists());
}

#[test]
fn get_job_records_a_verified_digest_mismatch_as_terminal() {
    let fixture = Fixture::new();
    let staged = fixture.stage(ARTIFACT);
    // Keep the correct length so commit reaches the digest comparison.
    fs::write(staged.join("payload"), b"wrong").unwrap();
    let job = fixture.job("completed");
    write_json(&fixture.journal(), &job);

    let failed = fixture.get_job(&job, &[]);
    assert_eq!(failed["state"], "failed", "{failed}");
    assert_eq!(
        failed["artifact_error"]["code"], "source_changed",
        "{failed}"
    );
    assert!(!staged.exists());
    let sidecar: Value = serde_json::from_slice(&fs::read(fixture.projection()).unwrap()).unwrap();
    assert_eq!(sidecar["state"], "failed");
    assert_eq!(sidecar["artifact_error"]["code"], "source_changed");
}

#[test]
fn get_job_requires_present_request_journals_to_be_readable_and_durable() {
    for mode in [
        "linked-missing",
        "linked-busy",
        "legacy-invalid",
        "legacy-directory-file",
    ] {
        let fixture = Fixture::new();
        let staged = fixture.stage(ARTIFACT);
        let (mut job, request) = fixture.completed_with_request_link();
        if mode.starts_with("legacy-") {
            job.as_object_mut()
                .unwrap()
                .remove("artifact_export_request");
        }
        write_json(&fixture.journal(), &job);
        let path = fixture.request_path();
        let requests = path.parent().unwrap();
        let mut held_writer = None;
        match mode {
            "linked-missing" => {}
            "linked-busy" => {
                write_json(&path, &request);
                held_writer = Some(fs::OpenOptions::new().write(true).open(&path).unwrap());
            }
            "legacy-invalid" => fs::write(&path, b"{").unwrap(),
            "legacy-directory-file" => {
                fs::remove_dir(requests).unwrap();
                fs::write(requests, b"not a directory").unwrap();
            }
            _ => unreachable!(),
        }
        let failed = fixture.get_job(&job, &[]);
        assert_eq!(failed["state"], "failed", "{mode}: {failed}");
        assert_eq!(failed["artifact_error"]["code"], "io", "{mode}: {failed}");
        assert!(
            failed["artifact_error"]["message"]
                .as_str()
                .unwrap()
                .contains("Retry get_job")
        );
        assert!(staged.join("staged.json").is_file());
        assert!(!staged.join("record.json").exists());
        assert!(!fixture.projection().exists());

        drop(held_writer);
        if mode == "legacy-directory-file" {
            fs::remove_file(requests).unwrap();
            fs::create_dir(requests).unwrap();
        }
        write_json(&path, &request);
        let repaired = fixture.get_job(&job, &[]);
        assert_eq!(repaired["state"], "completed", "{mode}: {repaired}");
        assert_eq!(repaired["artifact"]["sha256"], SHA);
    }
}

#[cfg(debug_assertions)]
#[test]
fn get_job_reports_unconfirmed_projection_and_retries_the_already_committed_payload() {
    let fixture = Fixture::new();
    let staged = fixture.stage(ARTIFACT);
    let job = fixture.job("completed");
    write_json(&fixture.journal(), &job);
    let fault = [(
        "MCP_REAPER_TEST_FSYNC_FAIL",
        "artifact-projection-directory",
    )];
    let failed = fixture.get_job(&job, &fault);
    let message = failed["artifact_error"]["message"].as_str().unwrap();
    assert_eq!(failed["state"], "failed", "{failed}");
    assert_eq!(failed["artifact_error"]["code"], "io");
    assert!(message.contains("payload is committed") && message.contains("Retry get_job"));
    assert!(failed["artifact"].is_null());
    let ready = fs::read(staged.join("record.json")).unwrap();
    assert!(!staged.join("staged.json").exists());
    // The sidecar reached the atomic visibility point, but another read with
    // the same failure still must not attest that it is durable.
    assert!(fixture.projection().is_file());
    let still_unconfirmed = fixture.get_job(&job, &fault);
    assert_eq!(still_unconfirmed["artifact_error"]["code"], "io");

    let repaired = fixture.get_job(&job, &[]);
    assert_eq!(repaired["state"], "completed", "{repaired}");
    assert_eq!(repaired["artifact"]["artifact_id"], ARTIFACT);
    assert_eq!(repaired["artifact"]["sha256"], SHA);
    assert_eq!(fs::read(staged.join("record.json")).unwrap(), ready);
}

#[test]
fn startup_maintenance_uses_the_canonical_terminal_job_membership() {
    let fixture = Fixture::new();
    let matched = fixture.stage(ARTIFACT);
    let unmatched = fixture.stage("art1_0123456789abcdef0123456789abcdef");
    write_json(&fixture.journal(), &fixture.job("cancelled"));
    let replies = run_server(
        &fixture.spool,
        &[json!({"jsonrpc": "2.0", "id": 1, "method": "ping"})],
        &[],
    );
    assert_eq!(replies[0]["result"], json!({}));
    assert!(
        !matched.exists(),
        "matched terminal staging remained on disk"
    );
    assert_eq!(fs::read(unmatched.join("payload")).unwrap(), b"hello");
    assert!(fixture.journal().is_file());
}
