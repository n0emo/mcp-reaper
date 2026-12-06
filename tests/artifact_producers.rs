#![cfg(unix)]

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const WAIT: Duration = Duration::from_secs(8);

fn unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
}

fn write_json(path: &Path, value: &Value) {
    let temp = path.with_extension("test-write");
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&temp)
        .unwrap();
    serde_json::to_writer(&mut file, value).unwrap();
    drop(file);
    fs::rename(temp, path).unwrap();
}

fn read_json(path: &Path) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

fn lua() -> PathBuf {
    let configured = std::env::var_os("LUA").map(PathBuf::from);
    configured
        .into_iter()
        .chain(["lua5.5", "lua5.4", "lua5.3", "lua"].map(PathBuf::from))
        .find(|path| {
            Command::new(path)
                .arg("-v")
                .output()
                .is_ok_and(|out| out.status.success())
        })
        .expect("artifact producer tests require Lua")
}

fn sha256(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn packed(records: &[(i32, u8, &[u8])]) -> Vec<u8> {
    let mut raw = Vec::new();
    for (delta, flags, message) in records {
        raw.extend(delta.to_le_bytes());
        raw.push(*flags);
        raw.extend((message.len() as u32).to_le_bytes());
        raw.extend(*message);
    }
    raw
}

fn wave() -> Vec<u8> {
    let mut bytes = b"RIFF".to_vec();
    bytes.extend(42_u32.to_le_bytes());
    bytes.extend(b"WAVEfmt ");
    for value in [16_u32, 0x0001_0001, 48_000, 96_000, 0x0010_0002] {
        bytes.extend(value.to_le_bytes());
    }
    bytes.extend(b"data");
    bytes.extend(6_u32.to_le_bytes());
    bytes.extend([0, 0, 0xfe, 0xff, 0xff, 0]);
    bytes
}

struct Fixture {
    root: PathBuf,
    data: PathBuf,
    spool: PathBuf,
    child: Child,
    control_id: u64,
}

impl Fixture {
    fn new(label: &str, midi: &[u8], render: &[u8]) -> Self {
        let root = std::env::temp_dir().canonicalize().unwrap().join(format!(
            "mcp-reaper-producer-{}-{label}-{}",
            std::process::id(),
            unix_ms()
        ));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let data = root.join("fixture");
        DirBuilder::new().mode(0o700).create(&data).unwrap();
        fs::write(data.join("packed-midi"), midi).unwrap();
        fs::create_dir(data.join("render parent")).unwrap();
        let mut renders = serde_json::Map::new();
        for (name, filename) in [
            ("valid", "verified ' render.wav"),
            ("changed", "changed.wav"),
            ("component", "render parent/output.wav"),
            ("fifo", "fifo.wav"),
        ] {
            let path = data.join(filename);
            fs::write(&path, render).unwrap();
            renders.insert(
                name.to_owned(),
                json!({"path": path, "bytes": render.len(), "sha256": sha256(render)}),
            );
        }
        let host = if cfg!(target_os = "macos") {
            "macOS-fixture"
        } else {
            "Linux-fixture"
        };
        write_json(
            &data.join("configuration.json"),
            &json!({"host": host, "renders": renders}),
        );
        let spool = root.join("spool");
        let script = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/artifact-producers/bridge.lua");
        let child = Command::new(lua())
            .arg(script)
            .arg(&spool)
            .arg(&data)
            .stdin(Stdio::null())
            .stderr(Stdio::inherit())
            .spawn()
            .unwrap();
        let mut fixture = Self {
            root,
            data,
            spool,
            child,
            control_id: 0,
        };
        let until = Instant::now() + WAIT;
        while !fixture.data.join("observed.json").is_file() {
            assert!(
                fixture.child.try_wait().unwrap().is_none(),
                "Lua fixture exited at startup"
            );
            assert!(Instant::now() < until, "Lua fixture startup timed out");
            thread::sleep(Duration::from_millis(10));
        }
        fixture
    }

    fn observed(&self) -> Value {
        read_json(&self.data.join("observed.json"))
    }

    fn control(&mut self, mut value: Value) {
        self.control_id += 1;
        value["id"] = json!(self.control_id);
        write_json(&self.data.join("control.json"), &value);
        let until = Instant::now() + WAIT;
        while self.observed()["control_id"] != self.control_id {
            assert!(Instant::now() < until, "fixture did not observe {value}");
            thread::sleep(Duration::from_millis(10));
        }
    }

    fn request(&self, scope: &Scope, id: &str) -> PathBuf {
        self.spool
            .join("instances")
            .join(&scope.instance)
            .join("artifact-requests-v1")
            .join(format!("{id}.json"))
    }

    fn job(&self, scope: &Scope, id: &str) -> PathBuf {
        self.spool
            .join("instances")
            .join(&scope.instance)
            .join("jobs")
            .join(format!("{id}.json"))
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::write(self.data.join("stop"), b"stop");
        let until = Instant::now() + Duration::from_secs(2);
        while self.child.try_wait().ok().flatten().is_none() {
            if Instant::now() >= until {
                let _ = self.child.kill();
                let _ = self.child.wait();
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        let _ = fs::remove_dir_all(&self.root);
    }
}

struct Mcp {
    child: Child,
    stdin: ChildStdin,
    responses: Receiver<Value>,
    request: u64,
}

impl Mcp {
    fn new(fixture: &Fixture) -> Self {
        let mut child = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
            .arg("--bridge-dir")
            .arg(&fixture.spool)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .unwrap();
        let stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (sender, responses) = mpsc::channel();
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                let value =
                    serde_json::from_str(&line).expect("compiled MCP returned invalid JSON");
                if sender.send(value).is_err() {
                    break;
                }
            }
        });
        Self {
            child,
            stdin,
            responses,
            request: 0,
        }
    }

    fn call(&mut self, name: &str, arguments: Value) -> Value {
        self.request += 1;
        writeln!(
            self.stdin,
            "{}",
            json!({"jsonrpc":"2.0", "id":self.request, "method":"tools/call",
                "params":{"name": name, "arguments":arguments}})
        )
        .unwrap();
        self.stdin.flush().unwrap();
        let response = self
            .responses
            .recv_timeout(WAIT)
            .unwrap_or_else(|_| panic!("MCP {name} timed out"));
        assert_eq!(response["id"], self.request);
        assert!(response.get("error").is_none(), "{name}: {response}");
        response["result"].clone()
    }

    fn good(&mut self, name: &str, arguments: Value) -> Value {
        let result = self.call(name, arguments);
        assert_ne!(result["isError"], true, "{name}: {result}");
        result["structuredContent"].clone()
    }

    fn denied(&mut self, name: &str, arguments: Value, code: &str) {
        let result = self.call(name, arguments);
        assert_eq!(result["isError"], true, "{name}: {result}");
        assert_eq!(
            result["structuredContent"]["error"]["code"], code,
            "{result}"
        );
    }

    fn wait_job(&mut self, scope: &Scope, job_id: &str) -> Value {
        let until = Instant::now() + WAIT;
        loop {
            let result = self.good("get_job", json!({"target":scope.target(), "job_id":job_id}));
            if !matches!(
                result["job"]["state"].as_str(),
                Some("queued" | "running" | "cancelling")
            ) {
                return result["job"].clone();
            }
            assert!(Instant::now() < until, "job did not terminate: {result}");
            thread::sleep(Duration::from_millis(15));
        }
    }

    fn read_all(&mut self, scope: &Scope, job: &Value, bytes: &[u8], chunk: usize, kind: &str) {
        assert_eq!(job["state"], "completed", "{job}");
        let artifact = &job["artifact"];
        assert_eq!(artifact["format"]["kind"], kind, "{job}");
        assert_eq!(artifact["sha256"], sha256(bytes));
        assert_eq!(artifact["byte_count"], bytes.len());
        let mut request = scope.lease_args(artifact["artifact_id"].as_str().unwrap());
        let opened = self.good("open_artifact", request.clone());
        assert_eq!(opened["artifact"], *artifact);
        request["lease_id"] = opened["lease_id"].clone();
        let renewed = self.good("renew_artifact", request.clone());
        assert_eq!(renewed["lease_id"], request["lease_id"]);
        let mut actual = Vec::new();
        loop {
            let mut range = request.clone();
            range["offset_bytes"] = json!(actual.len());
            range["limit_bytes"] = json!(chunk);
            let row = self.good("read_artifact", range);
            assert_eq!(row["offset_bytes"], actual.len());
            assert_eq!(row["total_bytes"], bytes.len());
            let hex = row["data_hex"].as_str().unwrap();
            let count = (bytes.len() - actual.len()).min(chunk);
            assert_eq!(hex.len(), 2 * count, "{row}");
            for pair in hex.as_bytes().chunks_exact(2) {
                actual.push(u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap());
            }
            assert_eq!(row["eof"], actual.len() == bytes.len());
            if row["eof"] == true {
                break;
            }
        }
        assert_eq!(actual, bytes);
        assert_eq!(self.good("release_artifact", request)["released"], true);
    }
}

impl Drop for Mcp {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct Scope {
    instance: String,
    session: String,
    project: String,
    revision: String,
}

impl Scope {
    fn query(mcp: &mut Mcp) -> Self {
        let result = mcp.good("list_projects", json!({}));
        let string = |value: &Value| value.as_str().unwrap().to_owned();
        Self {
            instance: string(&result["instance_id"]),
            session: string(&result["session_id"]),
            project: string(&result["projects"][0]["project_id"]),
            revision: string(&result["projects"][0]["revision"]),
        }
    }

    fn target(&self) -> Value {
        json!({"instance_id": self.instance, "project_id": self.project})
    }

    fn export(&self, id: &str, source: Value) -> Value {
        json!({"target": self.target(), "expected_session_id": self.session,
            "expected_revision": self.revision, "request_id": id, "source": source})
    }

    fn lease_args(&self, artifact_id: &str) -> Value {
        json!({"target":self.target(), "expected_session_id":self.session, "artifact_id":artifact_id})
    }
}

#[test]
fn generalized_producers_round_trip_through_compiled_leases() {
    let sys_ex = [0xf0, 0, 0x7d, 0, 0xf7].repeat(14_001);
    let midi = packed(&[
        (0, 1, &[0x90, 60, 100]),
        (24, 0, &sys_ex),
        (-12, 2, &[0xb0, 12, 0]),
        (120, 0, &[]),
    ]);
    let wav = wave();
    let mut fixture = Fixture::new("bytes", &midi, &wav);
    let mut mcp = Mcp::new(&fixture);
    let scope = Scope::query(&mut mcp);
    let take = fixture.observed()["take_guid"].clone();
    let start_midi =
        |scope: &Scope, id: &str| scope.export(id, json!({"kind":"midi", "take_guid":take}));
    let started = mcp.good("start_artifact_export", start_midi(&scope, &"1".repeat(32)));
    let job = mcp.wait_job(&scope, started["job_id"].as_str().unwrap());
    mcp.read_all(&scope, &job, &midi, 16_381, "reaper_packed_midi");
    assert_eq!(job["artifact"]["format"]["record_count"], 4);
    assert_eq!(
        fixture.observed()["reads"],
        1,
        "MIDI export made another native snapshot"
    );

    let mut changed = wav.clone();
    changed[45] ^= 0x10;
    fs::write(fixture.data.join("changed.wav"), &changed).unwrap();
    fs::rename(
        fixture.data.join("render parent"),
        fixture.data.join("kept parent"),
    )
    .unwrap();
    symlink(
        fixture.data.join("kept parent"),
        fixture.data.join("render parent"),
    )
    .unwrap();
    fs::rename(
        fixture.data.join("fifo.wav"),
        fixture.data.join("kept FIFO original"),
    )
    .unwrap();
    let fifo = std::ffi::CString::new(fixture.data.join("fifo.wav").as_os_str().as_encoded_bytes())
        .unwrap();
    assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);

    let renders = fixture.observed()["render_ids"].clone();
    for (index, (name, failure)) in [
        ("valid", None),
        ("changed", Some("source_changed")),
        ("component", Some("path_denied")),
        ("fifo", Some("path_denied")),
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("{:032x}", index + 10);
        let began = Instant::now();
        let started = mcp.good(
            "start_artifact_export",
            scope.export(
                &id,
                json!({
                    "kind":"render", "render_id": renders[name],
                }),
            ),
        );
        let job = mcp.wait_job(&scope, started["job_id"].as_str().unwrap());
        assert!(began.elapsed() < Duration::from_secs(4), "{name}: {job}");
        if let Some(code) = failure {
            assert_eq!(job["state"], "failed", "{name}: {job}");
            assert_eq!(job["artifact_error"]["code"], code, "{name}: {job}");
            let request = read_json(&fixture.request(&scope, &id));
            mcp.denied(
                "open_artifact",
                scope.lease_args(request["artifact_id"].as_str().unwrap()),
                "unavailable",
            );
        } else {
            mcp.read_all(&scope, &job, &wav, 17, "rendered_audio");
        }
    }
    assert_eq!(
        fs::read(fixture.data.join("verified ' render.wav")).unwrap(),
        wav
    );
    assert_eq!(fs::read(fixture.data.join("changed.wav")).unwrap(), changed);
    assert_eq!(
        fs::read(fixture.data.join("kept parent/output.wav")).unwrap(),
        wav
    );
    assert_eq!(
        fs::read(fixture.data.join("kept FIFO original")).unwrap(),
        wav
    );

    let started = mcp.good(
        "start_lua_job",
        json!({"target": scope.target(), "source": r#"
        local bytes = ("\0\255z"):rep(24001) .. "end\0"
        local writer = mcp.artifact_begin(#bytes)
        mcp.artifact_append(writer, bytes:sub(1, 65536))
        mcp.yield()
        mcp.artifact_append(writer, bytes:sub(65537))
        return mcp.artifact_finish(writer)
    "#}),
    );
    let binary = mcp.wait_job(&scope, started["job"]["job_id"].as_str().unwrap());
    let mut expected = [0, 255, b'z'].repeat(24001);
    expected.extend(b"end\0");
    mcp.read_all(&scope, &binary, &expected, 32_767, "binary");

    fixture.control(json!({"capture_source_swap":true}));
    let scope = Scope::query(&mut mcp);
    mcp.denied(
        "start_artifact_export",
        start_midi(&scope, &"2".repeat(32)),
        "source_changed",
    );
    fixture.control(json!({"capture_change":true}));
    let scope = Scope::query(&mut mcp);
    mcp.denied(
        "start_artifact_export",
        start_midi(&scope, &"3".repeat(32)),
        "source_changed",
    );
    let oversized = fixture.data.join("oversized-midi");
    fs::File::create(&oversized)
        .unwrap()
        .set_len(16 * 1024 * 1024 + 1)
        .unwrap();
    fixture.control(json!({"midi_path":oversized}));
    let scope = Scope::query(&mut mcp);
    mcp.denied(
        "start_artifact_export",
        start_midi(&scope, &"4".repeat(32)),
        "limit",
    );
    assert_eq!(fixture.observed()["reads"], 4);
    assert_eq!(
        fixture.observed()["starts"],
        5,
        "a rejected source dispatched a job"
    );
}

#[test]
fn request_keys_survive_reconnect_reload_and_uncertain_launch_evidence() {
    let midi = packed(&[(0, 1, &[0x90, 60, 100]), (960, 0, &[])]);
    let mut fixture = Fixture::new("replay", &midi, &wave());
    let mut mcp = Mcp::new(&fixture);
    let scope = Scope::query(&mut mcp);
    let take = fixture.observed()["take_guid"].clone();
    let id = "e".repeat(32);
    let input = scope.export(&id, json!({"kind":"midi", "take_guid":take}));
    fixture.control(json!({"paused":true}));
    let started = mcp.good("start_artifact_export", input.clone());
    let job_id = started["job_id"].as_str().unwrap();
    let key_file = fixture.request(&scope, &id);
    let job_file = fixture.job(&scope, job_id);
    let old = unix_ms() - 3 * 24 * 60 * 60 * 1000;
    let original_key = read_json(&key_file);
    let mut key = original_key.clone();
    key["created_unix_ms"] = json!(old);
    write_json(&key_file, &key);

    drop(mcp);
    let mut mcp = Mcp::new(&fixture);
    assert_eq!(
        mcp.good("start_artifact_export", input.clone())["job_id"],
        job_id
    );
    let mut conflict = input.clone();
    conflict["expected_revision"] = json!("a different revision");
    mcp.denied("start_artifact_export", conflict.clone(), "invalid_request");
    fs::write(&key_file, b"{truncated").unwrap();
    mcp.denied("start_artifact_export", input.clone(), "unavailable");
    assert_eq!(fs::read(&key_file).unwrap(), b"{truncated");
    write_json(&key_file, &key);

    let mut queued = read_json(&job_file);
    let original_queued = queued.clone();
    queued["artifact_export_request"]["canonical"] = json!("foreign arguments");
    write_json(&job_file, &queued);
    mcp.denied("start_artifact_export", input.clone(), "unavailable");
    fs::OpenOptions::new()
        .write(true)
        .open(&job_file)
        .unwrap()
        .set_len(2 * 1024 * 1024 + 1)
        .unwrap();
    mcp.denied("start_artifact_export", input.clone(), "unavailable");
    write_json(&job_file, &original_queued);
    assert_eq!(fixture.observed()["starts"], 1);
    assert_eq!(fixture.observed()["reads"], 1);

    write_json(&key_file, &original_key);
    fixture.control(json!({}));
    let completed = mcp.wait_job(&scope, job_id);
    assert_eq!(completed["state"], "completed", "{completed}");
    let mut key = read_json(&key_file);
    assert!(key["terminal_unix_ms"].is_u64(), "{key}");
    key["created_unix_ms"] = json!(old);
    write_json(&key_file, &key);
    assert_eq!(
        mcp.good("start_artifact_export", input.clone())["job_id"],
        job_id
    );
    mcp.denied("start_artifact_export", conflict, "invalid_request");
    assert_eq!(fixture.observed()["starts"], 1);

    let forgotten = mcp.good(
        "forget_job",
        json!({"target":scope.target(),"job_id":job_id}),
    );
    assert_eq!(forgotten["forgotten"], true);
    let mut retained = read_json(&key_file);
    assert!(retained["terminal_unix_ms"].is_u64(), "{retained}");
    mcp.denied("start_artifact_export", input.clone(), "unavailable");
    assert_eq!(fixture.observed()["starts"], 1);
    retained["terminal_unix_ms"] = json!(old + 1_000);
    write_json(&key_file, &retained);
    let restarted = mcp.good("start_artifact_export", input.clone());
    assert_ne!(restarted["job_id"], job_id);
    assert_eq!(fixture.observed()["starts"], 2);

    fs::write(&key_file, b"{uncertain").unwrap();
    fixture.control(json!({"reload":true}));
    let reloaded = Scope::query(&mut mcp);
    assert_ne!(reloaded.session, scope.session);
    mcp.denied(
        "start_artifact_export",
        reloaded.export(&id, input["source"].clone()),
        "unavailable",
    );
    assert_eq!(fixture.observed()["starts"], 2);
}
