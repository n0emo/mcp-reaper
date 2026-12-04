use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const TRACK_GUID: &str = "{D49FCA96-4D05-4EDF-9811-48B52D059C16}";
const ITEM_GUID: &str = "{A4911C1C-7BF8-489C-B1E4-D8ACE7820321}";

#[test]
fn lists_tools_and_round_trips_inspection_and_edits() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");

    let worker = {
        let spool = spool.clone();
        thread::spawn(move || {
            reply_to_request(&spool, "get_project_name\n", "夜のセッション.rpp\n");
            reply_to_request(&spool, "get_project_name\n", "");
            reply_to_request(
                &spool,
                "inspect_tracks\n",
                &json!({"tracks": [{"track_guid": TRACK_GUID, "name": "ピアノ \"1\"", "index": 1}]})
                    .to_string(),
            );
            reply_to_request(
                &spool,
                &format!("create_midi_item\n{TRACK_GUID}\t2\t4\n"),
                &json!({"item_guid": ITEM_GUID, "track_guid": TRACK_GUID, "start_seconds": 2, "length_seconds": 4})
                    .to_string(),
            );
            reply_to_request(
                &spool,
                &format!("create_midi_notes\n{ITEM_GUID}\n60\t99\t16\t0e0\t5e-1\n"),
                &json!({"item_guid": ITEM_GUID, "inserted_count": 1}).to_string(),
            );
        })
    };

    let responses = run_server(
        &spool,
        "3000",
        &[
            json!({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "tests", "version": "1"}
                }
            }),
            json!({ "jsonrpc": "2.0", "method": "notifications/initialized" }),
            json!({ "jsonrpc": "2.0", "id": 2, "method": "tools/list" }),
            json!({ "jsonrpc": "2.0", "id": "name", "method": "tools/call",
                "params": { "name": "get_project_name", "arguments": {} } }),
            json!({ "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": { "name": "get_project_name" } }),
            json!({ "jsonrpc": "2.0", "id": 5, "method": "ping" }),
            json!({ "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": { "name": "inspect_tracks" } }),
            json!({ "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": { "name": "create_midi_item",
                    "arguments": { "track_guid": TRACK_GUID, "start_seconds": 2, "length_seconds": 4 } } }),
            json!({ "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": { "name": "create_midi_notes", "arguments": { "item_guid": ITEM_GUID, "notes": [
                    { "pitch": 60, "velocity": 99, "channel": 16, "start_beat": 0, "duration_beats": 0.5 }
                ] } } }),
        ],
    );
    worker.join().unwrap();

    assert_eq!(responses.len(), 8);
    assert_eq!(responses[0]["result"]["protocolVersion"], "2025-11-25");
    assert_eq!(
        responses[0]["result"]["capabilities"],
        json!({ "tools": {} })
    );
    let tools = responses[1]["result"]["tools"].as_array().unwrap();
    let names: Vec<_> = tools
        .iter()
        .map(|tool| tool["name"].as_str().unwrap())
        .collect();
    assert_eq!(
        names,
        [
            "get_project_name",
            "inspect_tracks",
            "create_midi_item",
            "create_midi_notes"
        ]
    );
    assert_eq!(tools[0]["inputSchema"]["properties"], json!({}));
    assert_eq!(tools[1]["annotations"]["readOnlyHint"], true);
    assert_eq!(tools[2]["annotations"]["readOnlyHint"], false);
    assert_eq!(tools[3]["annotations"]["idempotentHint"], false);
    assert_eq!(responses[2]["id"], "name");
    let result = &responses[2]["result"];
    let text: Value = serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(text, result["structuredContent"]);
    assert_eq!(text["name"], "夜のセッション.rpp\n");
    assert_eq!(responses[3]["result"]["structuredContent"]["name"], "");
    assert_eq!(responses[4]["result"], json!({}));
    let tracks = &responses[5]["result"]["structuredContent"]["tracks"];
    assert_eq!(tracks[0]["name"], "ピアノ \"1\"");
    assert_eq!(tracks[0]["track_guid"], TRACK_GUID);
    assert_eq!(
        responses[6]["result"]["structuredContent"]["item_guid"],
        ITEM_GUID
    );
    assert_eq!(
        responses[7]["result"]["structuredContent"]["inserted_count"],
        1
    );
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn reports_invalid_calls_and_cleans_up_a_timeout() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let responses = run_server(
        &spool,
        "75",
        &[
            json!({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "tests", "version": "1"}
                }
            }),
            json!({ "jsonrpc": "2.0", "method": "notifications/initialized" }),
            json!({ "jsonrpc": "2.0", "id": 2, "method": "no/such/method" }),
            json!({ "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": { "name": "no_such_tool" } }),
            json!({ "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": { "name": "get_project_name", "arguments": { "extra": true } } }),
            json!({ "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": { "name": "get_project_name", "arguments": [] } }),
            json!({ "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": { "name": "create_midi_notes", "arguments": { "item_guid": ITEM_GUID, "notes": [
                    { "pitch": 60, "velocity": 99, "channel": 1, "start_beat": 0, "duration_beats": 1 },
                    { "pitch": 61, "velocity": 0, "channel": 1, "start_beat": 0, "duration_beats": 1 }
                ] } } }),
            json!({ "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": { "name": "create_midi_item",
                    "arguments": { "track_guid": TRACK_GUID, "start_seconds": 0, "length_seconds": 2 } } }),
        ],
    );

    assert_eq!(responses.len(), 7);
    assert_eq!(responses[0]["result"]["protocolVersion"], "2025-06-18");
    assert_eq!(responses[1]["error"]["code"], -32601);
    assert_eq!(responses[2]["error"]["code"], -32602);
    assert_eq!(responses[3]["result"]["isError"], true);
    assert_eq!(
        responses[3]["result"]["content"][0]["text"],
        "get_project_name takes no arguments"
    );
    assert_eq!(responses[4]["error"]["code"], -32602);
    let invalid = &responses[5]["result"];
    assert_eq!(invalid["isError"], true);
    assert_eq!(
        invalid["content"][0]["text"],
        "Note 2: velocity must be an integer from 1 to 127"
    );
    let failure = &responses[6]["result"];
    assert_eq!(failure["isError"], true);
    let message = failure["content"][0]["text"].as_str().unwrap();
    assert!(message.contains("timed out waiting for REAPER"));
    assert!(message.contains("The edit may have been applied"));
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

fn run_server(spool: &Path, timeout_ms: &str, requests: &[Value]) -> Vec<Value> {
    let mut server = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(spool)
        .args(["--timeout-ms", timeout_ms])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = server.stdin.take().unwrap();
    for request in requests {
        writeln!(input, "{request}").unwrap();
    }
    drop(input);

    let output = server.wait_with_output().unwrap();
    assert!(output.status.success());
    String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn reply_to_request(spool: &Path, expected: &str, body: &str) {
    let started = Instant::now();
    loop {
        if let Ok(files) = fs::read_dir(spool) {
            for file in files {
                let path = file.unwrap().path();
                if path.extension().is_some_and(|ext| ext == "req") {
                    let claimed = path.with_extension("run");
                    fs::rename(&path, &claimed).unwrap();
                    assert_eq!(fs::read_to_string(&claimed).unwrap(), expected);
                    fs::write(path.with_extension("reply"), format!("ok\n{body}")).unwrap();
                    fs::rename(path.with_extension("reply"), path.with_extension("res")).unwrap();
                    // The client may consume the response and remove the claim first.
                    let _ = fs::remove_file(claimed);
                    return;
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

struct TemporaryDirectory(PathBuf);

impl TemporaryDirectory {
    fn new() -> Self {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path =
            std::env::temp_dir().join(format!("mcp-reaper-test-{}-{nonce}", std::process::id()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}

impl Drop for TemporaryDirectory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
