use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const TRACK_GUID: &str = "{D49FCA96-4D05-4EDF-9811-48B52D059C16}";
const ITEM_GUID: &str = "{A4911C1C-7BF8-489C-B1E4-D8ACE7820321}";
const TAKE_GUID: &str = "{31B38869-A542-4621-BFDB-278A9C5E6CCA}";
const REVISION: &str = "midi-revision-1";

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
        responses[0]["result"]["serverInfo"]["version"],
        env!("CARGO_PKG_VERSION")
    );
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
        &names[..11],
        [
            "get_project_name",
            "inspect_tracks",
            "create_midi_item",
            "create_midi_notes",
            "list_midi_takes",
            "get_midi_take",
            "convert_midi_positions",
            "list_midi_events",
            "edit_midi_events",
            "get_midi_raw",
            "replace_midi_raw"
        ]
    );
    let midi_tools: Vec<Value> =
        serde_json::from_str(include_str!("../schemas/midi-tools.json")).unwrap();
    let without_target = |descriptors: &[Value]| -> Vec<Value> {
        descriptors
            .iter()
            .cloned()
            .map(|mut descriptor| {
                descriptor["inputSchema"]["properties"]
                    .as_object_mut()
                    .unwrap()
                    .remove("target");
                descriptor
            })
            .collect()
    };
    assert_eq!(without_target(&tools[4..11]), midi_tools);
    let track_tools: Vec<Value> =
        serde_json::from_str(include_str!("../schemas/track-tools.json")).unwrap();
    assert_eq!(
        without_target(&tools[11..11 + track_tools.len()]),
        track_tools
    );
    let execution_tools: Vec<Value> =
        serde_json::from_str(include_str!("../schemas/execution-tools.json")).unwrap();
    let execution_start = 11 + track_tools.len();
    assert_eq!(
        without_target(&tools[execution_start..execution_start + execution_tools.len()]),
        execution_tools
    );
    // Every published schema is embedded without drift, including shared target injection.
    let mut canonical = midi_tools;
    canonical.extend(track_tools);
    canonical.extend(execution_tools);
    for source in [
        include_str!("../schemas/runtime-tools.json"),
        include_str!("../schemas/v013-tools.json"),
        include_str!("../schemas/workflow-tools.json"),
        include_str!("../schemas/discovery-tools.json"),
        include_str!("../schemas/native-script-tools.json"),
        include_str!("../schemas/v015-tools.json"),
    ] {
        canonical.extend(serde_json::from_str::<Vec<Value>>(source).unwrap());
    }
    assert_eq!(without_target(&tools[4..]), without_target(&canonical));
    let unique: std::collections::HashSet<_> = names.iter().collect();
    assert_eq!(unique.len(), names.len(), "duplicate public tool names");
    for tool in tools {
        assert!(tool["inputSchema"]["properties"]["target"].is_object());
        assert!(tool["annotations"]["readOnlyHint"].is_boolean());
    }
    assert!(tools[0]["inputSchema"]["properties"]["target"].is_object());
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

#[test]
fn round_trips_midi_json_requests_and_results() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let identity = json!({
        "track_guid": TRACK_GUID, "item_guid": ITEM_GUID, "take_guid": TAKE_GUID,
        "name": "夜\n\"take\"", "active": false, "start_seconds": 2.5,
        "length_seconds": 2.0, "loop_source": true
    });
    let mut metadata = identity.clone();
    metadata.as_object_mut().unwrap().extend(
        json!({
            "source_start_offset_seconds": 0.125, "playrate": 1.5, "source_end_ppq": 3840,
            "revision": REVISION, "note_count": 6, "channel_count": 2, "text_sysex_count": 1
        })
        .as_object()
        .unwrap()
        .clone(),
    );
    let calls = [
        (
            "list_midi_takes",
            json!({"track_guid": TRACK_GUID, "item_guid": ITEM_GUID, "offset": 0, "limit": 1}),
            json!({"takes": [identity], "total": 2}),
        ),
        ("get_midi_take", json!({"take_guid": TAKE_GUID}), metadata),
        (
            "convert_midi_positions",
            json!({"take_guid": TAKE_GUID, "unit": "item_qn", "positions": [-0.125, 0.25]}),
            json!({"take_guid": TAKE_GUID, "positions": [
                {"ppq": -59.5, "project_qn": 2.875, "project_seconds": 2.375, "item_qn": -0.125},
                {"ppq": 300.5, "project_qn": 3.25, "project_seconds": 2.75, "item_qn": 0.25}
            ]}),
        ),
        (
            "list_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "note", "offset": 3, "limit": 1}),
            json!({"take_guid": TAKE_GUID, "revision": REVISION, "kind": "note", "total": 6, "events": [
                {"index": 3, "start_ppq": 120, "end_ppq": 345, "channel": 16, "pitch": 60,
                 "velocity": 90, "selected": false, "muted": true}
            ]}),
        ),
        (
            "list_midi_events",
            json!({"take_guid": TAKE_GUID, "kind": "channel"}),
            json!({"take_guid": TAKE_GUID, "revision": REVISION, "kind": "channel", "total": 1, "events": [
                {"index": 0, "ppq": 10, "status": 176, "channel": 1, "data1": 1, "data2": 30,
                 "shape": 5, "tension": -0.5, "selected": true, "muted": false}
            ]}),
        ),
        (
            "list_midi_events",
            json!({"take_guid": TAKE_GUID, "kind": "text_sysex"}),
            json!({"take_guid": TAKE_GUID, "revision": REVISION, "kind": "text_sysex", "total": 1, "events": [
                {"index": 0, "ppq": 0, "type": -2, "data_hex": "ff000a80", "selected": true, "muted": false}
            ]}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "note",
                "insert": [{"start_ppq": 10, "end_ppq": 100, "channel": 16, "pitch": 64, "velocity": 127,
                            "selected": false, "muted": false}],
                "update": [{"index": 0, "start_ppq": 101, "end_ppq": 345, "channel": 1, "pitch": 70,
                            "velocity": 1, "selected": true, "muted": false}], "delete": [3, 5]
            }),
            json!({"take_guid": TAKE_GUID, "revision": "new-revision", "inserted_count": 1, "updated_count": 1, "deleted_count": 2}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": "new-revision", "kind": "text_sysex",
                "insert": [{"ppq": 512, "type": -1, "data_hex": "000aF7ff", "selected": true, "muted": false}]}),
            json!({"take_guid": TAKE_GUID, "revision": "text-revision", "inserted_count": 1, "updated_count": 0, "deleted_count": 0}),
        ),
        (
            "get_midi_raw",
            json!({"take_guid": TAKE_GUID}),
            json!({"take_guid": TAKE_GUID, "revision": "text-revision", "byte_count": 9, "data_hex": "000f00000000000000"}),
        ),
        (
            "replace_midi_raw",
            json!({"take_guid": TAKE_GUID, "expected_revision": "text-revision", "data_hex": "000F00000000000000"}),
            json!({"take_guid": TAKE_GUID, "revision": "text-revision", "byte_count": 9}),
        ),
    ];
    let requests: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(index, (name, arguments, _))| tool_call(index, name, arguments))
        .collect();
    let worker = thread::spawn({
        let spool = spool.clone();
        let calls = calls.clone();
        move || {
            for (name, arguments, output) in calls {
                reply_to_request(&spool, &midi_request(name, &arguments), &output.to_string());
            }
        }
    });

    let responses = run_server(&spool, "3000", &requests);
    worker.join().unwrap();
    assert_eq!(responses.len(), calls.len());
    for (index, ((name, _, output), response)) in calls.iter().zip(responses).enumerate() {
        assert_eq!(response["id"], index);
        assert_eq!(
            &response["result"]["structuredContent"], output,
            "{name}: {response}"
        );
        let text = response["result"]["content"][0]["text"].as_str().unwrap();
        assert_eq!(&serde_json::from_str::<Value>(text).unwrap(), output);
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn rejects_midi_arguments_before_writing_a_request() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let calls = [
        ("list_midi_takes", json!({"limit": 257})),
        (
            "get_midi_take",
            json!({"take_guid": format!("{TAKE_GUID}\n")}),
        ),
        (
            "convert_midi_positions",
            json!({"take_guid": TAKE_GUID, "unit": "ppq", "positions": []}),
        ),
        (
            "list_midi_events",
            json!({"take_guid": TAKE_GUID, "kind": "text_sysex", "expected_revision": ""}),
        ),
        (
            "get_midi_raw",
            json!({"take_guid": TAKE_GUID, "extra": true}),
        ),
        (
            "replace_midi_raw",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "data_hex": "000f0000000000000"}),
        ),
        (
            "replace_midi_raw",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "data_hex": "00".repeat(262145)}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "note", "insert": [], "delete": []}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "note", "delete": [1, 1.0]}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "channel", "insert": [
                {"ppq": 12, "status": 192, "channel": 1, "data1": 17, "data2": 1,
                 "shape": 0, "tension": 0, "selected": false, "muted": false}
            ]}),
        ),
        (
            "edit_midi_events",
            json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "text_sysex", "insert": [
                {"ppq": 12, "type": -2, "data_hex": "ff", "selected": false, "muted": false}
            ]}),
        ),
    ];
    let requests: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(index, (name, arguments))| tool_call(index, name, arguments))
        .collect();
    let responses = run_server(&spool, "100", &requests);
    assert_eq!(responses.len(), calls.len());
    for ((name, _), response) in calls.iter().zip(responses) {
        assert_eq!(response["result"]["isError"], true, "{name}: {response}");
        let message = response["result"]["content"][0]["text"].as_str().unwrap();
        assert!(
            message.starts_with("Invalid arguments"),
            "{name}: {message}"
        );
        assert!(
            message.len() < 1024,
            "{name}: validation echoed the request"
        );
    }
    assert!(!spool.exists());
}

#[test]
fn transports_raw_midi_at_the_size_limit() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let get = json!({"take_guid": TAKE_GUID});
    let raw_hex = "f1".repeat(262144);
    let replace =
        json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "data_hex": raw_hex});
    let raw_response = json!({"take_guid": TAKE_GUID, "revision": REVISION, "byte_count": 262144, "data_hex": raw_hex});
    let replace_response =
        json!({"take_guid": TAKE_GUID, "revision": "next", "byte_count": 262144});
    let worker = thread::spawn({
        let (spool, get, replace) = (spool.clone(), get.clone(), replace.clone());
        let (raw_response, replace_response) = (raw_response.clone(), replace_response.clone());
        move || {
            reply_to_request(
                &spool,
                &midi_request("get_midi_raw", &get),
                &raw_response.to_string(),
            );
            reply_to_request(
                &spool,
                &midi_request("replace_midi_raw", &replace),
                &replace_response.to_string(),
            );
        }
    });
    let responses = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "get_midi_raw", &get),
            tool_call(2, "replace_midi_raw", &replace),
        ],
    );
    worker.join().unwrap();
    assert!(responses[0]["result"]["structuredContent"] == raw_response);
    assert_eq!(
        responses[1]["result"]["structuredContent"],
        replace_response
    );
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn reports_midi_bridge_errors_and_distinguishes_write_timeouts() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let edit = json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "kind": "note", "delete": [0]});
    let worker = thread::spawn({
        let (spool, edit) = (spool.clone(), edit.clone());
        move || {
            send_bridge_response(
                &spool,
                &midi_request("edit_midi_events", &edit),
                "error\nMIDI take revision changed",
            );
            reply_to_request(&spool, &midi_request("edit_midi_events", &edit), "{}");
            send_bridge_response(
                &spool,
                &midi_request("edit_midi_events", &edit),
                "incomplete reply",
            );
        }
    });
    let responses = run_server(
        &spool,
        "250",
        &[
            tool_call(1, "edit_midi_events", &edit),
            tool_call(2, "edit_midi_events", &edit),
            tool_call(3, "edit_midi_events", &edit),
            tool_call(4, "get_midi_take", &json!({"take_guid": TAKE_GUID})),
            tool_call(5, "edit_midi_events", &edit),
            tool_call(
                6,
                "replace_midi_raw",
                &json!({"take_guid": TAKE_GUID, "expected_revision": REVISION, "data_hex": "000f00000000000000"}),
            ),
        ],
    );
    worker.join().unwrap();
    let errors: Vec<_> = responses
        .iter()
        .map(|response| {
            assert_eq!(response["result"]["isError"], true, "{response}");
            response["result"]["content"][0]["text"].as_str().unwrap()
        })
        .collect();
    assert!(errors[0].contains("MIDI take revision changed"));
    assert!(!errors[0].contains("The edit may have been applied"));
    assert!(errors[1].contains("Invalid result from the REAPER bridge"));
    assert!(errors[1].contains("The edit may have been applied"));
    assert!(errors[2].contains("invalid bridge response"));
    assert!(errors[2].contains("The edit may have been applied"));
    assert!(errors[3].contains("timed out waiting for REAPER"));
    assert!(!errors[3].contains("The edit may have been applied"));
    for message in &errors[4..] {
        assert!(message.contains("timed out waiting for REAPER"));
        assert!(message.contains("The edit may have been applied"));
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn track_schemas_route_calls_and_guard_writes() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let calls = [
        (
            "list_tracks",
            json!({"include_master": true}),
            json!({"tracks": [], "total": 0, "revision": "track-1"}),
        ),
        (
            "list_track_fx",
            json!({"track_guid": TRACK_GUID, "chain": "input"}),
            json!({"effects": [], "total": 0, "revision": "track-1"}),
        ),
        (
            "list_track_envelope_points",
            json!({"track_guid": TRACK_GUID, "envelope_guid": ITEM_GUID}),
            json!({"points": [], "total": 0, "revision": "track-1"}),
        ),
        (
            "delete_track_route",
            json!({"track_guid": TRACK_GUID, "category": "send", "index": 0,
                                     "expected_revision": "track-1"}),
            json!({"revision": "track-2"}),
        ),
    ];
    let worker = thread::spawn({
        let spool = spool.clone();
        let calls = calls.clone();
        move || {
            for (name, arguments, result) in calls {
                let request = format!(
                    "track_json\n{}\n",
                    json!({"tool": name, "arguments": arguments})
                );
                reply_to_request(&spool, &request, &result.to_string());
            }
        }
    });
    let requests: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(i, (name, args, _))| tool_call(i, name, args))
        .collect();
    let responses = run_server(&spool, "3000", &requests);
    worker.join().unwrap();
    for ((name, _, result), response) in calls.iter().zip(responses) {
        assert_eq!(
            &response["result"]["structuredContent"], result,
            "{name}: {response}"
        );
    }
    let invalid = [
        tool_call(0, "delete_track", &json!({"track_guid": TRACK_GUID})),
        tool_call(
            1,
            "set_track",
            &json!({"track_guid": TRACK_GUID, "expected_revision": "x", "properties": {"channels": 3}}),
        ),
        tool_call(
            2,
            "set_track_fx",
            &json!({"track_guid": TRACK_GUID, "fx_guid": ITEM_GUID, "expected_revision": "x"}),
        ),
        tool_call(
            3,
            "set_track_fx_parameters",
            &json!({"track_guid": TRACK_GUID, "fx_guid": ITEM_GUID,
            "expected_revision": "x", "parameters": [{"index": 0, "normalized": 1.1}]}),
        ),
        tool_call(
            4,
            "list_track_routes",
            &json!({"track_guid": TRACK_GUID, "category": "unknown"}),
        ),
    ];
    for response in run_server(&spool, "50", &invalid) {
        assert_eq!(response["result"]["isError"], true, "{response}");
        assert!(
            response["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .starts_with("Invalid arguments")
        );
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn returns_lua_execution_outcomes_and_rejects_bad_limits() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let arguments = json!({"source": "return args, nil", "args": {"empty": [], "missing": null}, "instruction_limit": 1000});
    let output = json!({"status": "ok", "started": true, "values": [{"empty": [], "missing": null}, null],
                        "log": "", "log_truncated": false, "revision": "track-1"});
    let worker = thread::spawn({
        let (spool, arguments, output) = (spool.clone(), arguments.clone(), output.clone());
        move || {
            reply_to_request(
                &spool,
                &format!(
                    "execution_json\n{}\n",
                    json!({"tool": "execute_lua", "arguments": arguments})
                ),
                &output.to_string(),
            )
        }
    });
    let replies = run_server(&spool, "3000", &[tool_call(1, "execute_lua", &arguments)]);
    worker.join().unwrap();
    assert_eq!(replies[0]["result"]["structuredContent"], output);
    let invalid = [
        json!({"source": ""}),
        json!({"source": "return 1", "instruction_limit": 999}),
        json!({"source": "return 1", "source_name": "bad\nlabel"}),
        json!({"source": "return 1", "unexpected": true}),
    ];
    let requests: Vec<_> = invalid
        .iter()
        .enumerate()
        .map(|(i, args)| tool_call(i, "execute_lua", args))
        .collect();
    for reply in run_server(&spool, "100", &requests) {
        assert_eq!(reply["result"]["isError"], true, "{reply}");
        assert!(
            reply["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .starts_with("Invalid arguments")
        );
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn discovers_instances_routes_explicit_targets_and_rejects_ambiguity() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    for (id, heartbeat) in [("alpha", heartbeat), ("beta", heartbeat), ("stopped", 0)] {
        private_directory(&spool.join("instances").join(id));
        fs::write(
            spool.join("instances").join(format!("{id}.json")),
            json!({
                "instance_id": id, "session_id": format!("session-{id}"),
                "spool_directory": "/never-follow-a-manifest-path", "heartbeat_unix_ms": heartbeat,
                "reaper_version": "7.86", "bridge_version": "0.1.3"
            })
            .to_string(),
        )
        .unwrap();
    }
    let target = json!({"instance_id":"beta", "project_id":"project-two"});
    let worker = thread::spawn({
        let destination = spool.join("instances/beta");
        let target = target.clone();
        move || {
            reply_to_request(
                &destination,
                &format!(
                    "v013_json\n{}\n",
                    json!({
                        "tool":"legacy_dispatch", "arguments":{"request":"get_project_name\n"}, "target":target
                    })
                ),
                "Second.rpp",
            )
        }
    });
    let responses = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "list_instances", &json!({})),
            tool_call(2, "get_project_name", &json!({})),
            tool_call(3, "get_project_name", &json!({"target":target})),
            tool_call(
                4,
                "get_project_name",
                &json!({"target":{"instance_id":"stopped"}}),
            ),
            tool_call(
                5,
                "get_project_name",
                &json!({"target":{"instance_id":"../alpha"}}),
            ),
        ],
    );
    worker.join().unwrap();
    let discovery = &responses[0]["result"]["structuredContent"];
    assert_eq!(discovery["instances"].as_array().unwrap().len(), 3);
    assert_eq!(discovery["selected_instance_id"], Value::Null);
    assert_eq!(discovery["instances"][2]["available"], false);
    assert!(
        responses[1]["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("Multiple REAPER instances")
    );
    assert_eq!(
        responses[2]["result"]["structuredContent"]["name"],
        "Second.rpp"
    );
    assert!(
        responses[3]["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("unavailable")
    );
    assert!(
        responses[4]["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
            .starts_with("Invalid target")
    );
}

#[test]
fn all_published_tool_contracts_compile_and_names_are_unique() {
    let temp = TemporaryDirectory::new();
    let replies = run_server(
        &temp.0.join("spool"),
        "100",
        &[json!({
            "jsonrpc":"2.0","id":1,"method":"tools/list"
        })],
    );
    let tools = replies[0]["result"]["tools"].as_array().unwrap();
    let mut names = std::collections::BTreeSet::new();
    for tool in tools {
        let name = tool["name"].as_str().unwrap();
        assert!(names.insert(name), "Duplicate MCP tool {name}");
        jsonschema::draft202012::new(&tool["inputSchema"]).unwrap();
        jsonschema::draft202012::new(&tool["outputSchema"]).unwrap();
        assert!(
            tool["inputSchema"]["properties"]["target"].is_object(),
            "{name} missing target"
        );
        assert!(
            tool["annotations"]["readOnlyHint"].is_boolean(),
            "{name} missing effect annotation"
        );
    }
    for required in [
        "list_instances",
        "list_projects",
        "resolve_resource",
        "execute_lua_typed",
        "start_lua_job",
        "cancel_job",
        "get_project_details",
        "list_project_markers",
        "list_items",
        "list_take_fx",
        "get_transport",
        "start_render",
        "start_audio_analysis",
        "get_ui_state",
    ] {
        assert!(
            names.contains(required),
            "Missing required domain tool {required}"
        );
    }
}

#[test]
fn discovery_and_native_script_contracts_route_and_reject_cross_state_handles() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let calls = [
        (
            "search_apis",
            json!({"query":"CountTracks", "limit":1}),
            json!({"revision":"catalog-1", "total":0, "offset":0, "entries":[], "next_offset":null}),
        ),
        (
            "call_api",
            json!({"name":"CountTracks", "args":[{"type":"integer","value":"0"}]}),
            json!({"status":"ok","started":true,"wire_version":1,
                "values":[{"type":"integer","value":"2"}],"log":"","log_truncated":false,
                "instance_id":"instance-1","session_id":"session-1","project_id":"project-1"}),
        ),
        ("list_native_scripts", json!({}), json!({"scripts":[]})),
        (
            "forget_native_script",
            json!({"script_id":"retained-script"}),
            json!({"forgotten":true}),
        ),
    ];
    let worker = thread::spawn({
        let spool = spool.clone();
        let calls = calls.clone();
        move || {
            for (name, arguments, result) in calls {
                let request = format!(
                    "v013_json\n{}\n",
                    json!({"tool":name,"arguments":arguments})
                );
                reply_to_request(&spool, &request, &result.to_string());
            }
        }
    });
    let requests: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(i, (name, args, _))| tool_call(i, name, args))
        .collect();
    let responses = run_server(&spool, "3000", &requests);
    worker.join().unwrap();
    for ((name, _, expected), response) in calls.iter().zip(responses) {
        assert_eq!(
            &response["result"]["structuredContent"], expected,
            "{name}: {response}"
        );
    }
    let handle = json!({"type":"handle","value":{"session_id":"s","project_id":"p","id":"i","kind":"track"}});
    let invalid = [
        tool_call(0, "search_apis", &json!({"limit":257})),
        tool_call(1, "describe_api", &json!({})),
        tool_call(
            2,
            "call_api",
            &json!({"name":"CountTracks","args":[{"type":"integer","value":"1.0"}]}),
        ),
        tool_call(
            3,
            "start_native_script",
            &json!({"source":"return ...","args":[handle.clone()]}),
        ),
        tool_call(
            4,
            "start_native_script",
            &json!({"source":"return ...","args":[{"type":"table","id":"t",
            "entries":[{"key":{"type":"string","value":"nested"},"value":handle}]}]}),
        ),
        tool_call(5, "stop_native_script", &json!({})),
    ];
    for response in run_server(&spool, "50", &invalid) {
        assert_eq!(response["result"]["isError"], true, "{response}");
        assert!(
            response["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .starts_with("Invalid arguments"),
            "{response}"
        );
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn never_falls_back_to_an_unselected_legacy_bridge_when_a_registry_exists() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    fs::write(spool.join("instances/broken.json"), b"not-json").unwrap();
    let replies = run_server(
        &spool,
        "100",
        &[tool_call(1, "get_project_name", &json!({}))],
    );
    let message = replies[0]["result"]["content"][0]["text"].as_str().unwrap();
    assert!(
        message.contains("No REAPER bridge instance has a current heartbeat"),
        "{message}"
    );
    assert_eq!(fs::read_dir(spool).unwrap().count(), 1);
}

#[test]
fn automatically_routes_to_the_only_live_instance_and_preserves_schema_targets() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let destination = spool.join("instances/only");
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    fs::write(
        spool.join("instances/only.json"),
        json!({"instance_id":"only","session_id":"generation",
        "heartbeat_unix_ms":heartbeat,"reaper_version":"7.86","bridge_version":"0.1.3"})
        .to_string(),
    )
    .unwrap();
    let target = json!({"project_id":"unsaved-tab"});
    let output = json!({"tracks":[],"total":0,"revision":"rev"});
    let worker = thread::spawn({
        let output = output.clone();
        let target = target.clone();
        move || {
            reply_to_request(
                &destination,
                &format!(
                    "track_json\n{}\n",
                    json!({
                        "tool":"list_tracks","arguments":{},"target":target
                    })
                ),
                &output.to_string(),
            )
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "list_instances", &json!({})),
            tool_call(2, "list_tracks", &json!({"target":target})),
        ],
    );
    worker.join().unwrap();
    assert_eq!(
        replies[0]["result"]["structuredContent"]["selected_instance_id"],
        "only"
    );
    assert_eq!(replies[1]["result"]["structuredContent"], output);
}

#[test]
fn validates_edit_steps_before_dispatch_and_preserves_revision_domains() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let destination = spool.join("instances/original");
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances/original.json"),
        json!({
            "instance_id":"original","session_id":"generation","heartbeat_unix_ms":heartbeat,
            "reaper_version":"7.86","bridge_version":"0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let arguments = json!({"request_id":"compose-1","target":{"instance_id":"original"},"steps":[
        {"tool":"create_track","arguments":{"properties":{"name":"Grouped"}}},
        {"tool":"create_midi_item","arguments":{"track_guid":TRACK_GUID,"start_seconds":0,"length_seconds":2}},
        {"tool":"edit_midi_events","arguments":{"take_guid":TAKE_GUID,"kind":"note","expected_revision":REVISION,"delete":[0]}}
    ]});
    let mut normalized = arguments.clone();
    normalized["steps"][0]["namespace"] = json!("track_json");
    normalized["steps"][1]["namespace"] = json!("legacy");
    normalized["steps"][1]["legacy_request"] =
        json!(format!("create_midi_item\n{TRACK_GUID}\t0\t2\n"));
    normalized["steps"][2]["namespace"] = json!("midi_json");
    normalized.as_object_mut().unwrap().remove("target");
    let output =
        json!({"request_id":"compose-1","state":"completed","steps":[],"external_effects":[]});
    let worker = thread::spawn({
        let spool = destination.clone();
        let output = output.clone();
        move || {
            reply_to_request(
                &spool,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool":"apply_edit_request","arguments":normalized,"target":{"instance_id":"original"}})
                ),
                &output.to_string(),
            )
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[tool_call(1, "apply_edit_request", &arguments)],
    );
    worker.join().unwrap();
    assert_eq!(replies[0]["result"]["structuredContent"], output);

    let invalid = [
        json!({"tool":"create_track","arguments":{"properties":{"pan":2}}}),
        json!({"tool":"create_track","arguments":{"target":{"project_id":"other"}}}),
        json!({"tool":"get_project_name","arguments":{}}),
        json!({"tool":"apply_edit_request","arguments":{"request_id":"nested","steps":[]}}),
        json!({"tool":"missing_tool","arguments":{}}),
        json!({"tool":"edit_midi_events","arguments":{"take_guid":TAKE_GUID,"kind":"note","delete":[0]}}),
        json!({"tool":"create_midi_item","arguments":{"track_guid":TRACK_GUID,"start_seconds":0,"length_seconds":-1}}),
    ];
    let calls: Vec<_> = invalid
        .iter()
        .enumerate()
        .map(|(index, step)| {
            tool_call(
                index + 1,
                "apply_edit_request",
                &json!({"request_id":"invalid","target":{"instance_id":"original"},"steps":[step]}),
            )
        })
        .collect();
    let replies = run_server(&spool, "100", &calls);
    for reply in replies {
        assert_eq!(reply["result"]["isError"], true, "{reply}");
        assert!(
            reply["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .starts_with("Edit step 1:"),
            "{reply}"
        );
    }
    assert!(fs::read_dir(&destination).unwrap().next().is_none());
}

fn private_directory(path: &Path) {
    fs::create_dir(path).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
    }
}

fn tool_call(id: usize, name: &str, arguments: &Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {
        "name": name, "arguments": arguments
    }})
}

fn midi_request(name: &str, arguments: &Value) -> String {
    format!(
        "midi_json\n{}\n",
        json!({"tool": name, "arguments": arguments})
    )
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

fn reply_to_request(spool: &Path, expected: &str, body: &str) {
    send_bridge_response(spool, expected, &format!("ok\n{body}"));
}

fn send_bridge_response(spool: &Path, expected: &str, response: &str) {
    let started = Instant::now();
    loop {
        if let Ok(files) = fs::read_dir(spool) {
            for file in files {
                let path = file.unwrap().path();
                if path.extension().is_some_and(|ext| ext == "req") {
                    let claimed = path.with_extension("run");
                    fs::rename(&path, &claimed).unwrap();
                    assert_eq!(fs::read_to_string(&claimed).unwrap(), expected);
                    fs::write(path.with_extension("reply"), response).unwrap();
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
        static NEXT_ID: AtomicU64 = AtomicU64::new(0);
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "mcp-reaper-test-{}-{nonce}-{id}",
            std::process::id()
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}

impl Drop for TemporaryDirectory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
