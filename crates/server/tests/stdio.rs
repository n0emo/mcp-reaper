use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
#[cfg(unix)]
use std::sync::atomic::AtomicBool;
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const TRACK_GUID: &str = "{D49FCA96-4D05-4EDF-9811-48B52D059C16}";
const ITEM_GUID: &str = "{A4911C1C-7BF8-489C-B1E4-D8ACE7820321}";
const TAKE_GUID: &str = "{31B38869-A542-4621-BFDB-278A9C5E6CCA}";
const REVISION: &str = "midi-revision-1";
const TOOL_TEXT_LIMIT: usize = 131_072;
const EDIT_OUTCOME_UNCERTAIN: &str =
    " The edit may have been applied. Check the project before retrying.";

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
        serde_json::from_str(include_str!("../../../schemas/midi-tools.json")).unwrap();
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
        serde_json::from_str(include_str!("../../../schemas/track-tools.json")).unwrap();
    assert_eq!(
        without_target(&tools[11..11 + track_tools.len()]),
        track_tools
    );
    let execution_tools: Vec<Value> =
        serde_json::from_str(include_str!("../../../schemas/execution-tools.json")).unwrap();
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
        include_str!("../../../schemas/runtime-tools.json"),
        include_str!("../../../schemas/v013-tools.json"),
        include_str!("../../../schemas/workflow-tools.json"),
        include_str!("../../../schemas/discovery-tools.json"),
        include_str!("../../../schemas/native-script-tools.json"),
        include_str!("../../../schemas/v015-tools.json"),
    ] {
        canonical.extend(serde_json::from_str::<Vec<Value>>(source).unwrap());
    }
    let artifact_names = [
        "start_artifact_export",
        "open_artifact",
        "renew_artifact",
        "read_artifact",
        "release_artifact",
    ];
    let preference_names = ["list_preferences", "get_preference", "set_preference"];
    let artifact_start = tools.len() - artifact_names.len();
    let preference_start = artifact_start - preference_names.len();
    assert_eq!(
        without_target(&tools[4..preference_start]),
        without_target(&canonical)
    );
    assert_eq!(&names[preference_start..artifact_start], preference_names);
    let preference_tools: Vec<Value> =
        serde_json::from_str(include_str!("../../../schemas/preference-tools.json")).unwrap();
    assert_eq!(
        &tools[preference_start..artifact_start],
        preference_tools.as_slice()
    );
    assert_eq!(&names[artifact_start..], artifact_names);
    let artifact_tools: Vec<Value> =
        serde_json::from_str(include_str!("../../../schemas/artifact-tools.json")).unwrap();
    assert_eq!(&tools[artifact_start..], artifact_tools.as_slice());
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
fn accepts_old_bridge_render_previews_without_completeness_fields() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let legacy = json!({
        "revision": "revision-1", "targets": ["/output/tone.wav"],
        "settings": {
            "settings_mask": 0, "bounds_flag": 0, "channels": 1, "sample_rate": 44100,
            "start_seconds": 0, "end_seconds": 1, "tail_flags": 0, "tail_ms": 0,
            "dither_flags": 0, "normalize_flags": 0, "normalize_target": 0, "brickwall_limit": 0,
            "directory": "/output", "pattern": "tone", "format": "evaw", "secondary_format": ""
        }
    });
    let get = json!({});
    let set = json!({"settings": {"pattern": "tone"}, "expected_revision": "revision-1"});
    thread::scope(|scope| {
        let responder = scope.spawn(|| {
            for (tool, arguments) in [("get_render_settings", &get), ("set_render_settings", &set)]
            {
                reply_to_request(
                    &spool,
                    &format!(
                        "v013_json\n{}\n",
                        json!({"tool": tool, "arguments": arguments})
                    ),
                    &legacy.to_string(),
                );
            }
        });
        let replies = run_server(
            &spool,
            "3000",
            &[
                tool_call(1, "get_render_settings", &get),
                tool_call(2, "set_render_settings", &set),
            ],
        );
        responder.join().unwrap();
        for reply in replies {
            assert_eq!(reply["result"]["structuredContent"], legacy, "{reply}");
        }
    });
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
            tool_call(1, "list_instances", &json!({"include_stale": true})),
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

#[test]
fn preserves_legacy_error_fields_and_failed_job_reads_as_successful_results() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let lua_arguments = json!({"source": "error('legacy')"});
    let lua_output = json!({
        "status": "runtime_error", "started": true, "values": [],
        "log": "", "log_truncated": false, "error": "legacy application error",
        "revision": "project-revision"
    });
    let job_output = json!({
        "job": {
            "job_id": "job-1", "instance_id": "instance-1", "session_id": "session-1",
            "project_id": "project-1", "state": "failed", "log": "",
            "log_truncated": false, "wire_version": 1,
            "error": "The observed job failed.", "cleanup_error": ""
        }
    });
    let worker = thread::spawn({
        let (spool, lua_arguments, lua_output, job_output) = (
            spool.clone(),
            lua_arguments.clone(),
            lua_output.clone(),
            job_output.clone(),
        );
        move || {
            reply_to_request(
                &spool,
                &format!(
                    "execution_json\n{}\n",
                    json!({"tool": "execute_lua", "arguments": lua_arguments})
                ),
                &lua_output.to_string(),
            );
            reply_to_request(
                &spool,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool": "get_job", "arguments": {"job_id": "job-1"}})
                ),
                &job_output.to_string(),
            );
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "execute_lua", &lua_arguments),
            tool_call(2, "get_job", &json!({"job_id": "job-1"})),
        ],
    );
    worker.join().unwrap();
    for (response, expected) in replies.iter().zip([&lua_output, &job_output]) {
        let result = &response["result"];
        assert!(result.get("isError").is_none(), "{response}");
        assert_eq!(&result["structuredContent"], expected);
        let text: Value =
            serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
        assert_eq!(&text, expected);
    }
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn typed_artifact_rejections_keep_the_domain_envelope() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let arguments = json!({
        "target": {
            "instance_id": "1".repeat(32),
            "project_id": "2".repeat(32)
        },
        "expected_session_id": "3".repeat(32),
        "artifact_id": format!("art1_{}", "4".repeat(32)),
        "lease_id": format!("lease1_{}", "5".repeat(32)),
        "offset_bytes": 0,
        "limit_bytes": 16
    });
    let replies = run_server(&spool, "100", &[tool_call(1, "read_artifact", &arguments)]);
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    assert_eq!(result["structuredContent"]["operation"], "read_artifact");
    assert_eq!(result["structuredContent"]["error"]["code"], "unavailable");
    assert_eq!(
        result["content"][0]["text"],
        result["structuredContent"]["error"]["message"]
    );

    // Schema-invalid artifact arguments stay on the generic tool-error route.
    let mut invalid = arguments.clone();
    invalid.as_object_mut().unwrap().remove("target");
    let replies = run_server(&spool, "100", &[tool_call(1, "read_artifact", &invalid)]);
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    assert!(result.get("structuredContent").is_none());
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .starts_with("Invalid arguments")
    );
}

#[test]
fn preference_rejections_and_uncertain_writes_use_typed_outcomes() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let destination = spool.join("instances/alpha");
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances/alpha.json"),
        json!({
            "instance_id": "alpha", "session_id": "session-alpha",
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let observation = json!({
        "key": "test_only.word",
        "revision": "observation-1",
        "value": {"type": "string", "value": "before"},
        "provider": "core",
        "read_source": "ini",
        "raw_text": "before",
        "raw_integer": null,
        "supported_modes": ["runtime"]
    });
    let uncertain = json!({
        "status": "uncertain",
        "scope": {
            "instance_id": "alpha", "session_id": "session-alpha",
            "profile_id": "profile-1", "registry_revision": "registry-1"
        },
        "key": "test_only.word",
        "mode": "runtime",
        "previous": observation,
        "requested": {"type": "string", "value": "after"},
        "observed": null,
        "host": {"provider": "core", "return_code": 0},
        "persistence": "not_requested",
        "activation": "unknown",
        "effective_state": "unknown",
        "possibly_changed": true,
        "error": {"code": "ambiguous_outcome", "message": "Read the value again."}
    });
    let get_arguments = json!({"target": {"instance_id": "alpha"}, "key": "test_only.word"});
    let set_arguments = json!({
        "target": {"instance_id": "alpha"}, "key": "test_only.word",
        "mode": "runtime", "value": {"type": "string", "value": "after"},
        "expected_revision": "observation-1"
    });
    let worker = thread::spawn({
        let (destination, uncertain) = (destination.clone(), uncertain.clone());
        move || {
            reply_to_request(
                &destination,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool": "get_preference", "arguments": {"key": "test_only.word"},
                        "target": {"instance_id": "alpha"}})
                ),
                &json!({"status": "rejected",
                    "error": {"code": "unknown_key", "message": "Unknown preference key."}})
                .to_string(),
            );
            reply_to_request(
                &destination,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool": "set_preference", "arguments": {
                        "key": "test_only.word", "mode": "runtime",
                        "value": {"type": "string", "value": "after"},
                        "expected_revision": "observation-1"
                    }, "target": {"instance_id": "alpha"}})
                ),
                &uncertain.to_string(),
            );
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "get_preference", &get_arguments),
            tool_call(2, "set_preference", &set_arguments),
        ],
    );
    worker.join().unwrap();

    let rejection = &replies[0]["result"];
    assert_eq!(rejection["isError"], true);
    assert_eq!(rejection["structuredContent"]["status"], "rejected");
    assert_eq!(
        rejection["structuredContent"]["error"]["code"],
        "unknown_key"
    );
    assert_eq!(
        rejection["content"][0]["text"],
        rejection["structuredContent"]["error"]["message"]
    );

    let uncertain_result = &replies[1]["result"];
    assert!(uncertain_result.get("isError").is_none());
    assert_eq!(uncertain_result["structuredContent"], uncertain);
    let text: Value =
        serde_json::from_str(uncertain_result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(text, uncertain);
}

#[cfg(unix)]
#[test]
fn artifact_export_start_normalizes_the_bridge_job_shape() {
    use std::os::unix::fs::PermissionsExt;

    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let instance_id = "a".repeat(32);
    let session_id = "b".repeat(32);
    let project_id = "c".repeat(32);
    let job_id = format!("{}-{}", instance_id, "e".repeat(32));
    let request_id = "f".repeat(32);
    let destination = spool.join("instances").join(&instance_id);
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances").join(format!("{instance_id}.json")),
        json!({
            "instance_id": instance_id, "session_id": session_id,
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let jobs = destination.join("jobs");
    private_directory(&jobs);
    fs::write(
        jobs.join(format!("{job_id}.json")),
        json!({
            "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
            "project_id": project_id, "state": "queued", "log": "",
            "log_truncated": false, "wire_version": 1
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        jobs.join(format!("{job_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let requests = destination.join("artifact-requests-v1");
    private_directory(&requests);
    fs::write(
        requests.join(format!("{request_id}.json")),
        json!({
            "version": 1, "request_id": request_id, "instance_id": instance_id,
            "session_id": session_id, "project_id": project_id, "job_id": job_id,
            "state": "job"
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        requests.join(format!("{request_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let target = json!({"instance_id": instance_id, "project_id": project_id});
    let arguments = json!({
        "target": target,
        "expected_session_id": session_id,
        "request_id": request_id,
        "expected_revision": "project-revision",
        "deadline_seconds": 600,
        "source": {"kind": "midi", "take_guid": TAKE_GUID}
    });
    let mut normalized = arguments.clone();
    normalized.as_object_mut().unwrap().remove("target");
    let job = json!({
        "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
        "project_id": project_id, "state": "queued", "log": "",
        "log_truncated": false, "wire_version": 1
    });
    let worker = thread::spawn({
        let destination = destination.clone();
        let normalized = normalized.clone();
        let target = target.clone();
        let job = job.clone();
        move || {
            reply_to_request(
                &destination,
                &format!(
                    "v013_json\n{}\n",
                    json!({"tool": "start_artifact_export", "arguments": normalized,
                        "target": target})
                ),
                &json!({"job": job}).to_string(),
            );
        }
    });
    let mut invalid_deadline = arguments.clone();
    invalid_deadline["deadline_seconds"] = json!(0);
    let mut excessive_deadline = arguments.clone();
    excessive_deadline["deadline_seconds"] = json!(600.01);
    let mut extra = arguments.clone();
    extra["undocumented"] = Value::Bool(true);
    let mut unscoped = arguments.clone();
    unscoped.as_object_mut().unwrap().remove("target");
    let calls = [
        invalid_deadline,
        excessive_deadline,
        extra,
        unscoped,
        arguments,
    ]
    .iter()
    .enumerate()
    .map(|(index, arguments)| tool_call(index + 1, "start_artifact_export", arguments))
    .collect::<Vec<_>>();
    let replies = run_server(&spool, "3000", &calls);
    worker.join().unwrap();
    assert_eq!(replies.len(), calls.len());
    for rejected in &replies[..4] {
        let result = &rejected["result"];
        assert_eq!(result["isError"], true, "{result}");
        assert!(result.get("structuredContent").is_none(), "{result}");
        assert!(
            result["content"][0]["text"]
                .as_str()
                .unwrap()
                .contains("Invalid arguments"),
            "{result}"
        );
    }
    let result = &replies[4]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    assert_eq!(result["structuredContent"], json!({"job_id": job_id}));
    assert!(
        destination
            .join("jobs")
            .join(format!("{job_id}.json"))
            .is_file(),
        "the accepted job journal must be present"
    );
    assert!(
        destination
            .join("artifact-requests-v1")
            .join(format!("{request_id}.json"))
            .is_file(),
        "the matching request journal must be present"
    );
}

#[cfg(unix)]
struct ArtifactStartFixture {
    spool: PathBuf,
    destination: PathBuf,
    target: Value,
    arguments: Value,
    job: Value,
    job_id: String,
    request_id: String,
}

#[cfg(unix)]
fn artifact_start_fixture(temp: &TemporaryDirectory) -> ArtifactStartFixture {
    use std::os::unix::fs::PermissionsExt;

    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let instance_id = "a".repeat(32);
    let session_id = "b".repeat(32);
    let project_id = "c".repeat(32);
    let job_id = format!("{}-{}", instance_id, "e".repeat(32));
    let request_id = "f".repeat(32);
    let destination = spool.join("instances").join(&instance_id);
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances").join(format!("{instance_id}.json")),
        json!({
            "instance_id": instance_id, "session_id": session_id,
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let jobs = destination.join("jobs");
    private_directory(&jobs);
    let job = json!({
        "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
        "project_id": project_id, "state": "queued", "log": "",
        "log_truncated": false, "wire_version": 1
    });
    fs::write(jobs.join(format!("{job_id}.json")), job.to_string()).unwrap();
    fs::set_permissions(
        jobs.join(format!("{job_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let requests = destination.join("artifact-requests-v1");
    private_directory(&requests);
    fs::write(
        requests.join(format!("{request_id}.json")),
        json!({
            "version": 1, "request_id": request_id, "instance_id": instance_id,
            "session_id": session_id, "project_id": project_id, "job_id": job_id,
            "state": "job"
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        requests.join(format!("{request_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let target = json!({"instance_id": instance_id, "project_id": project_id});
    let arguments = json!({
        "target": target,
        "expected_session_id": session_id,
        "request_id": request_id,
        "expected_revision": "project-revision",
        "source": {"kind": "midi", "take_guid": TAKE_GUID}
    });
    ArtifactStartFixture {
        spool,
        destination,
        target,
        arguments,
        job,
        job_id,
        request_id,
    }
}

#[cfg(unix)]
fn start_artifact_start_worker(fixture: &ArtifactStartFixture) -> std::thread::JoinHandle<()> {
    let mut normalized = fixture.arguments.clone();
    normalized.as_object_mut().unwrap().remove("target");
    let destination = fixture.destination.clone();
    let target = fixture.target.clone();
    let job = fixture.job.clone();
    thread::spawn(move || {
        reply_to_request(
            &destination,
            &format!(
                "v013_json\n{}\n",
                json!({"tool": "start_artifact_export", "arguments": normalized,
                    "target": target})
            ),
            &json!({"job": job}).to_string(),
        );
    })
}

#[cfg(unix)]
fn lua_binary() -> Option<PathBuf> {
    if let Some(value) = std::env::var_os("LUA") {
        let path = PathBuf::from(value);
        if Command::new(&path)
            .arg("-v")
            .output()
            .is_ok_and(|out| out.status.success())
        {
            return Some(path);
        }
    }
    for candidate in ["lua5.5", "lua5.4", "lua5.3", "lua"] {
        if Command::new(candidate)
            .arg("-v")
            .output()
            .is_ok_and(|out| out.status.success())
        {
            return Some(PathBuf::from(candidate));
        }
    }
    None
}

#[cfg(unix)]
const WRITE_JOB_LUA: &str = r#"
local bridge, root, instance, session, project, job, state, log_bytes, value_bytes, artifact_id = ...
local function check(value, message) if not value then error(message or "check failed", 0) end end
local json = dofile(bridge .. "/mcp_reaper_json.lua")
local store = assert(loadfile(bridge .. "/mcp_reaper_runtime_store.lua"))(
    json, check, root, instance, session, false)
local value = string.rep("v", tonumber(value_bytes))
local record = {
    job_id = job, instance_id = instance, session_id = session, project_id = project,
    state = state, log = string.rep("L", tonumber(log_bytes)), log_truncated = false,
    wire_version = 1, created_unix_ms = os.time() * 1000, updated_unix_ms = os.time() * 1000,
    values = json.array({ {type = "string", value = value} }),
    artifact_producer = {version = 1, kind = "export", artifact_ids = json.array({ artifact_id })},
}
local ok, written = pcall(function() return store.write_job(record) end)
print(json.encode({ok = ok and written == true}))
"#;

#[cfg(unix)]
fn write_lua_job(
    temp: &TemporaryDirectory,
    spool: &Path,
    instance_id: &str,
    session_id: &str,
    project_id: &str,
    job_id: &str,
    state: &str,
    log_bytes: usize,
    value_bytes: usize,
    artifact_id: &str,
) -> bool {
    let lua = lua_binary().expect("a Lua interpreter is required for the journal regression");
    let script = temp.0.join("write-job.lua");
    fs::write(&script, WRITE_JOB_LUA).unwrap();
    let output = Command::new(lua)
        .arg(&script)
        .arg(Path::new(env!("MCP_REAPER_ROOT")).join("bridge"))
        .arg(spool)
        .arg(instance_id)
        .arg(session_id)
        .arg(project_id)
        .arg(job_id)
        .arg(state)
        .arg(log_bytes.to_string())
        .arg(value_bytes.to_string())
        .arg(artifact_id)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "Lua writer failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let reply: Value = serde_json::from_slice(&output.stdout).unwrap();
    reply["ok"] == true
}

#[cfg(unix)]
#[test]
fn lua_written_large_jobs_are_visible_and_overbound_is_rejected() {
    let Some(_) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };

    let temp = TemporaryDirectory::new();
    let fixture = artifact_start_fixture(&temp);
    let job_path = fixture
        .destination
        .join("jobs")
        .join(format!("{}.json", fixture.job_id));
    fs::remove_file(&job_path).unwrap();
    let artifact_id = format!("art1_{}", "a".repeat(32));
    assert!(write_lua_job(
        &temp,
        &fixture.spool,
        &fixture.target["instance_id"].as_str().unwrap(),
        fixture.arguments["expected_session_id"].as_str().unwrap(),
        fixture.target["project_id"].as_str().unwrap(),
        &fixture.job_id,
        "queued",
        2 * 1024 * 1024 - 8192,
        0,
        &artifact_id,
    ));
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&job_path).unwrap().permissions().mode() & 0o777,
            0o600,
            "the actual Lua job writer must publish a private journal"
        );
    }
    let worker = start_artifact_start_worker(&fixture);
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "start_artifact_export", &fixture.arguments)],
    );
    worker.join().unwrap();
    assert!(
        replies[0]["result"].get("isError").is_none(),
        "near-limit Lua job was rejected: {}",
        replies[0]["result"]
    );
    assert_eq!(
        replies[0]["result"]["structuredContent"],
        json!({"job_id": fixture.job_id})
    );

    let temp = TemporaryDirectory::new();
    let fixture = artifact_start_fixture(&temp);
    let job_path = fixture
        .destination
        .join("jobs")
        .join(format!("{}.json", fixture.job_id));
    fs::remove_file(&job_path).unwrap();
    assert!(!write_lua_job(
        &temp,
        &fixture.spool,
        &fixture.target["instance_id"].as_str().unwrap(),
        fixture.arguments["expected_session_id"].as_str().unwrap(),
        fixture.target["project_id"].as_str().unwrap(),
        &fixture.job_id,
        "queued",
        2 * 1024 * 1024 + 1,
        0,
        &artifact_id,
    ));
    assert!(
        !job_path.exists(),
        "the Lua writer must not publish an over-bound job journal"
    );

    let oversized = json!({
        "job_id": fixture.job_id, "instance_id": fixture.target["instance_id"],
        "session_id": fixture.arguments["expected_session_id"],
        "project_id": fixture.target["project_id"], "state": "queued",
        "log": "x".repeat(2 * 1024 * 1024 + 1), "log_truncated": false,
        "wire_version": 1
    });
    fs::write(&job_path, oversized.to_string()).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&job_path, fs::Permissions::from_mode(0o600)).unwrap();
    }
    let worker = start_artifact_start_worker(&fixture);
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "start_artifact_export", &fixture.arguments)],
    );
    worker.join().unwrap();
    assert_eq!(replies[0]["result"]["isError"], true);
    assert_eq!(
        replies[0]["result"]["structuredContent"]["error"]["code"],
        "io"
    );
}

#[cfg(unix)]
#[test]
fn lua_written_job_preserves_a_16k_log_and_128k_wire_value() {
    let Some(_) = lua_binary() else {
        eprintln!("skipped: no Lua interpreter is installed");
        return;
    };
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let job_path = destination
        .join("jobs")
        .join(format!("{}.json", fixture.job_id));
    fs::remove_file(&job_path).unwrap();
    assert!(write_lua_job(
        &temp,
        &fixture.spool,
        &fixture.instance_id,
        &fixture.session_id,
        &fixture.project_id,
        &fixture.job_id,
        "completed",
        16_384,
        131_072,
        &fixture.artifact_id,
    ));
    let mut response_job = fixture.job.clone();
    response_job["log"] = json!("L".repeat(16_384));
    response_job["values"] = json!([{
        "type": "string", "value": "v".repeat(131_072)
    }]);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job = response_job.clone();
        let job_id = fixture.job_id.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": job}).to_string(),
            );
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "completed", "{job}");
    assert_eq!(
        job["artifact"]["artifact_id"],
        fixture.artifact_id.as_str(),
        "{job}"
    );
    assert_eq!(job["log"].as_str().unwrap().len(), 16_384);
    assert_eq!(job["values"][0]["value"].as_str().unwrap().len(), 131_072);
    assert!(fixture.staged_directory.join("record.json").is_file());
    assert!(!fixture.staged_directory.join("staged.json").exists());
}

#[cfg(unix)]
#[test]
fn artifact_export_start_requires_durable_job_and_request_before_visibility() {
    for label in [
        "artifact-job",
        "artifact-request",
        "artifact-requests-directory",
        "artifact-jobs-directory",
        "artifact-instance-directory",
    ] {
        let temp = TemporaryDirectory::new();
        let fixture = artifact_start_fixture(&temp);
        let worker = start_artifact_start_worker(&fixture);
        let failed = run_server_with_env(
            &fixture.spool,
            "3000",
            &[tool_call(1, "start_artifact_export", &fixture.arguments)],
            &[("MCP_REAPER_TEST_FSYNC_FAIL", label)],
        );
        worker.join().unwrap();
        let result = &failed[0]["result"];
        assert_eq!(result["isError"], true, "{label}: {result}");
        assert_eq!(
            result["structuredContent"]["operation"], "start_artifact_export",
            "{label}: {result}"
        );
        assert_eq!(
            result["structuredContent"]["error"]["code"], "io",
            "{label}: {result}"
        );
        let message = result["structuredContent"]["error"]["message"]
            .as_str()
            .unwrap();
        assert!(
            message.contains(&fixture.job_id),
            "{label} must name the original job: {message}"
        );
        assert!(
            message.contains("Retry the same request_id"),
            "{label}: {message}"
        );
        let journal: Value = serde_json::from_str(
            &fs::read_to_string(
                fixture
                    .destination
                    .join("jobs")
                    .join(format!("{}.json", fixture.job_id)),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(journal["state"], "queued", "{label}: {journal}");
        let request: Value = serde_json::from_str(
            &fs::read_to_string(
                fixture
                    .destination
                    .join("artifact-requests-v1")
                    .join(format!("{}.json", fixture.request_id)),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(request["state"], "job", "{label}: {request}");
        assert_eq!(request["job_id"], fixture.job_id, "{label}: {request}");

        let worker = start_artifact_start_worker(&fixture);
        let retried = run_server(
            &fixture.spool,
            "3000",
            &[tool_call(1, "start_artifact_export", &fixture.arguments)],
        );
        worker.join().unwrap();
        let result = &retried[0]["result"];
        assert!(result.get("isError").is_none(), "{label}: {result}");
        assert_eq!(
            result["structuredContent"],
            json!({"job_id": fixture.job_id}),
            "{label}"
        );
        assert!(
            fixture
                .destination
                .join("jobs")
                .join(format!("{}.json", fixture.job_id))
                .is_file(),
            "{label}"
        );
        assert!(
            fixture
                .destination
                .join("artifact-requests-v1")
                .join(format!("{}.json", fixture.request_id))
                .is_file(),
            "{label}"
        );
    }
}

#[cfg(unix)]
#[test]
fn artifact_open_commits_lua_staging_before_the_local_read() {
    use std::os::unix::fs::PermissionsExt;

    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let instance_id = "a".repeat(32);
    let session_id = "b".repeat(32);
    let project_id = "c".repeat(32);
    let job_id = format!("{}-{}", "a".repeat(32), "d".repeat(32));
    let artifact_id = format!("art1_{}", "e".repeat(32));
    let destination = spool.join("instances").join(&instance_id);
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances").join(format!("{instance_id}.json")),
        json!({
            "instance_id": instance_id, "session_id": session_id,
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let jobs = destination.join("jobs");
    fs::create_dir(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(
        jobs.join(format!("{job_id}.json")),
        json!({
            "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
            "project_id": project_id, "state": "completed", "log": "",
            "log_truncated": false, "wire_version": 1, "created_unix_ms": heartbeat,
            "artifact_producer": {"version": 1, "kind": "export", "artifact_ids": [artifact_id]}
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        jobs.join(format!("{job_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let artifacts = destination.join("artifacts-v1");
    fs::create_dir(&artifacts).unwrap();
    fs::set_permissions(&artifacts, fs::Permissions::from_mode(0o700)).unwrap();
    let staged_directory = artifacts.join(&artifact_id);
    fs::create_dir(&staged_directory).unwrap();
    fs::set_permissions(&staged_directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = b"hello";
    fs::write(staged_directory.join("payload"), payload).unwrap();
    fs::set_permissions(
        staged_directory.join("payload"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    fs::write(
        staged_directory.join("staged.json"),
        json!({
            "version": 1, "state": "staging", "artifact_id": artifact_id,
            "owner": {
                "instance_id": instance_id, "session_id": session_id,
                "project_id": project_id, "job_id": job_id
            },
            "created_unix_ms": heartbeat, "reserved_bytes": payload.len(),
            "byte_count": payload.len(),
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
            "expected_sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "source_sha256": null, "source_path": null
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        staged_directory.join("staged.json"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();

    let target = json!({"instance_id": instance_id, "project_id": project_id});
    let open_arguments = json!({
        "target": target, "expected_session_id": session_id,
        "artifact_id": artifact_id
    });
    let projects_worker = thread::spawn({
        let destination = destination.clone();
        let (instance_id, session_id, project_id) =
            (instance_id.clone(), session_id.clone(), project_id.clone());
        move || {
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let opened = run_server(
        &spool,
        "3000",
        &[tool_call(1, "open_artifact", &open_arguments)],
    );
    projects_worker.join().unwrap();
    let result = &opened[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    let lease = result["structuredContent"]["lease_id"]
        .as_str()
        .unwrap()
        .to_owned();
    assert!(staged_directory.join("record.json").is_file());
    assert!(!staged_directory.join("staged.json").exists());
    let worker = thread::spawn({
        let destination = destination.clone();
        let instance_id = instance_id.clone();
        let session_id = session_id.clone();
        let project_id = project_id.clone();
        move || {
            for _ in 0..2 {
                reply_to_request(
                    &destination,
                    "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
                    &json!({
                        "instance_id": instance_id, "session_id": session_id,
                        "projects": [{
                            "project_id": project_id, "index": 0, "active": true,
                            "name": "fixture.rpp", "path": "", "revision": "project-revision"
                        }]
                    })
                    .to_string(),
                );
            }
        }
    });
    let again = run_server(
        &spool,
        "3000",
        &[tool_call(1, "open_artifact", &open_arguments)],
    );
    worker.join().unwrap();
    assert!(again[0]["result"].get("isError").is_none(), "{again:?}");

    let read_arguments = json!({
        "target": target, "expected_session_id": session_id,
        "artifact_id": artifact_id, "lease_id": lease,
        "offset_bytes": 0, "limit_bytes": 5
    });
    let projects_worker = thread::spawn({
        let destination = destination.clone();
        let (instance_id, session_id, project_id) =
            (instance_id.clone(), session_id.clone(), project_id.clone());
        move || {
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let read = run_server(
        &spool,
        "3000",
        &[tool_call(1, "read_artifact", &read_arguments)],
    );
    projects_worker.join().unwrap();
    assert_eq!(
        read[0]["result"]["structuredContent"]["data_hex"],
        "68656c6c6f"
    );
    assert_eq!(read[0]["result"]["structuredContent"]["eof"], true);
}

#[cfg(unix)]
#[test]
fn artifact_staging_from_a_cancelled_job_is_never_published() {
    use std::os::unix::fs::PermissionsExt;

    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let instance_id = "a".repeat(32);
    let session_id = "b".repeat(32);
    let project_id = "c".repeat(32);
    let job_id = format!("{}-{}", "a".repeat(32), "d".repeat(32));
    let artifact_id = format!("art1_{}", "e".repeat(32));
    let destination = spool.join("instances").join(&instance_id);
    private_directory(&destination);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    fs::write(
        spool.join("instances").join(format!("{instance_id}.json")),
        json!({
            "instance_id": instance_id, "session_id": session_id,
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let jobs = destination.join("jobs");
    fs::create_dir(&jobs).unwrap();
    fs::set_permissions(&jobs, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(
        jobs.join(format!("{job_id}.json")),
        json!({
            "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
            "project_id": project_id, "state": "cancelled", "log": "",
            "log_truncated": false, "wire_version": 1, "created_unix_ms": heartbeat,
            "artifact_producer": {"version": 1, "kind": "export", "artifact_ids": [artifact_id]}
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        jobs.join(format!("{job_id}.json")),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let artifacts = destination.join("artifacts-v1");
    fs::create_dir(&artifacts).unwrap();
    fs::set_permissions(&artifacts, fs::Permissions::from_mode(0o700)).unwrap();
    let staged_directory = artifacts.join(&artifact_id);
    fs::create_dir(&staged_directory).unwrap();
    fs::set_permissions(&staged_directory, fs::Permissions::from_mode(0o700)).unwrap();
    let payload = b"must not publish";
    fs::write(staged_directory.join("payload"), payload).unwrap();
    fs::set_permissions(
        staged_directory.join("payload"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    fs::write(
        staged_directory.join("staged.json"),
        json!({
            "version": 1, "state": "staging", "artifact_id": artifact_id,
            "owner": {
                "instance_id": instance_id, "session_id": session_id,
                "project_id": project_id, "job_id": job_id
            },
            "created_unix_ms": heartbeat, "reserved_bytes": payload.len(),
            "byte_count": payload.len(),
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
            "expected_sha256": null,
            "source_sha256": null, "source_path": null
        })
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(
        staged_directory.join("staged.json"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    let target = json!({"instance_id": instance_id, "project_id": project_id});
    let open_arguments = json!({
        "target": target, "expected_session_id": session_id,
        "artifact_id": artifact_id
    });
    let projects_worker = thread::spawn({
        let destination = destination.clone();
        let (instance_id, session_id, project_id) =
            (instance_id.clone(), session_id.clone(), project_id.clone());
        move || reply_live_projects(&destination, &instance_id, &session_id, &project_id)
    });
    let opened = run_server(
        &spool,
        "3000",
        &[tool_call(1, "open_artifact", &open_arguments)],
    );
    projects_worker.join().unwrap();
    let result = &opened[0]["result"];
    assert_eq!(result["isError"], true);
    assert_eq!(result["structuredContent"]["error"]["code"], "unavailable");
    assert!(!staged_directory.exists());
}

#[cfg(unix)]
struct ArtifactJobFixture {
    spool: PathBuf,
    instance_id: String,
    session_id: String,
    project_id: String,
    job_id: String,
    artifact_id: String,
    staged_directory: PathBuf,
    job: Value,
}

#[cfg(unix)]
impl ArtifactJobFixture {
    fn destination(&self) -> PathBuf {
        self.spool.join("instances").join(&self.instance_id)
    }

    fn journal(&self) -> PathBuf {
        self.destination()
            .join("jobs")
            .join(format!("{}.json", self.job_id))
    }

    fn owner(&self) -> Value {
        json!({
            "instance_id": self.instance_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "job_id": self.job_id
        })
    }
}

#[cfg(unix)]
fn artifact_job_fixture(
    temp: &TemporaryDirectory,
    job_state: &str,
    expected_sha256: Option<&str>,
) -> ArtifactJobFixture {
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    artifact_job_fixture_for(
        &spool,
        ['a', 'b', 'c', 'd', 'e'],
        job_state,
        expected_sha256,
    )
}

#[cfg(unix)]
fn artifact_job_fixture_for(
    spool: &Path,
    [instance, session, project, job, artifact]: [char; 5],
    job_state: &str,
    expected_sha256: Option<&str>,
) -> ArtifactJobFixture {
    use std::os::unix::fs::PermissionsExt;

    let instance_id = instance.to_string().repeat(32);
    let session_id = session.to_string().repeat(32);
    let project_id = project.to_string().repeat(32);
    let job_id = format!("{}-{}", instance_id, job.to_string().repeat(32));
    let artifact_id = format!("art1_{}", artifact.to_string().repeat(32));
    let destination = spool.join("instances").join(&instance_id);
    private_directory(&destination);
    let heartbeat = refresh_fixture_heartbeat(spool, &instance_id, &session_id);
    let jobs = destination.join("jobs");
    private_directory(&jobs);
    write_fixture_json(
        &jobs.join(format!("{job_id}.json")),
        &json!({
            "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
            "project_id": project_id, "state": job_state, "log": "",
            "log_truncated": false, "wire_version": 1, "created_unix_ms": heartbeat,
            "artifact_producer": {
                "version": 1, "kind": "export", "artifact_ids": [artifact_id]
            }
        }),
    );
    let owner = json!({
        "instance_id": instance_id, "session_id": session_id,
        "project_id": project_id, "job_id": job_id
    });
    let staged_directory = stage_fixture_artifact(
        &destination,
        &owner,
        &artifact_id,
        b"hello",
        expected_sha256,
    );
    let request_id = "f".repeat(32);
    let requests = destination.join("artifact-requests-v1");
    fs::create_dir(&requests).unwrap();
    fs::set_permissions(&requests, fs::Permissions::from_mode(0o700)).unwrap();
    write_fixture_json(
        &requests.join(format!("{request_id}.json")),
        &json!({
            "version": 1, "request_id": request_id, "instance_id": instance_id,
            "session_id": session_id, "project_id": project_id, "job_id": job_id,
            "state": "job"
        }),
    );
    let staged_value = json!({
        "type": "table", "id": "1", "entries": [{
            "key": {"type": "string", "value": "staged_artifact"},
            "value": {"type": "table", "id": "2", "entries": [
                {"key": {"type": "string", "value": "artifact_id"},
                 "value": {"type": "string", "value": artifact_id}},
                {"key": {"type": "string", "value": "staged"},
                 "value": {"type": "boolean", "value": true}}
            ]}
        }]
    });
    let job = json!({
        "job_id": job_id, "instance_id": instance_id, "session_id": session_id,
        "project_id": project_id, "state": job_state, "log": "",
        "log_truncated": false, "wire_version": 1, "values": [staged_value],
        "artifact_producer": {
            "version": 1, "kind": "export", "artifact_ids": [artifact_id]
        }
    });
    ArtifactJobFixture {
        spool: spool.to_owned(),
        instance_id,
        session_id,
        project_id,
        job_id,
        artifact_id,
        staged_directory,
        job,
    }
}

#[cfg(unix)]
fn refresh_fixture_heartbeat(spool: &Path, instance_id: &str, session_id: &str) -> u128 {
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    let manifest = spool.join("instances").join(format!("{instance_id}.json"));
    let temporary = manifest.with_extension("heartbeat");
    write_fixture_json(
        &temporary,
        &json!({
            "instance_id": instance_id, "session_id": session_id,
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        }),
    );
    fs::rename(temporary, manifest).unwrap();
    heartbeat
}

#[cfg(unix)]
fn stage_fixture_artifact(
    destination: &Path,
    owner: &Value,
    artifact_id: &str,
    payload: &[u8],
    expected_sha256: Option<&str>,
) -> PathBuf {
    let artifacts = destination.join("artifacts-v1");
    if !artifacts.exists() {
        private_directory(&artifacts);
    }
    let staged_directory = artifacts.join(artifact_id);
    private_directory(&staged_directory);
    write_fixture_file(&staged_directory.join("payload"), payload);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    write_fixture_json(
        &staged_directory.join("staged.json"),
        &json!({
            "version": 1, "state": "staging", "artifact_id": artifact_id,
            "owner": owner,
            "created_unix_ms": now, "reserved_bytes": payload.len(),
            "byte_count": payload.len(),
            "format": {"kind": "binary", "media_type": "application/octet-stream"},
            "expected_sha256": expected_sha256,
            "source_sha256": null, "source_path": null
        }),
    );
    staged_directory
}

#[cfg(unix)]
fn write_fixture_json(path: &Path, value: &Value) {
    write_fixture_file(path, &serde_json::to_vec(value).unwrap());
}

#[cfg(unix)]
fn write_fixture_file(path: &Path, bytes: &[u8]) {
    use std::os::unix::fs::OpenOptionsExt;
    fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)
        .unwrap()
        .write_all(bytes)
        .unwrap();
}

#[cfg(unix)]
fn job_projection_is_committed(value: &Value, artifact_id: &str) -> bool {
    value["artifact"]["artifact_id"] == artifact_id
        && value["values"].to_string().contains("staged_artifact")
}

#[cfg(unix)]
fn projection_path(destination: &Path, job_id: &str) -> PathBuf {
    destination
        .join("jobs")
        .join(format!("{job_id}.mcp-artifact.json"))
}

#[cfg(unix)]
fn get_job_arguments(job_id: &str) -> Value {
    json!({"job_id": job_id})
}

#[cfg(unix)]
fn get_job_request(job_id: &str) -> String {
    format!(
        "v013_json\n{}\n",
        json!({"tool": "get_job", "arguments": get_job_arguments(job_id)})
    )
}

#[cfg(unix)]
fn reply_live_projects(destination: &Path, instance_id: &str, session_id: &str, project_id: &str) {
    let (request, response) = live_projects_fixture_reply(instance_id, session_id, project_id);
    reply_to_request(destination, &request, &response);
}

#[cfg(unix)]
fn live_projects_fixture_reply(
    instance_id: &str,
    session_id: &str,
    project_id: &str,
) -> (String, String) {
    (
        "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n".into(),
        json!({
            "instance_id": instance_id, "session_id": session_id,
            "projects": [{
                "project_id": project_id, "index": 0, "active": true,
                "name": "fixture.rpp", "path": "", "revision": "project-revision"
            }]
        })
        .to_string(),
    )
}

#[cfg(unix)]
fn read_job_views(
    spool: &Path,
    destination: &Path,
    job: &Value,
    verify_project: bool,
) -> [Value; 2] {
    let job_id = job["job_id"].as_str().unwrap();
    let mut summary = job.clone();
    summary.as_object_mut().unwrap().remove("values");
    let heartbeat = verify_project.then(|| {
        (
            job["instance_id"].as_str().unwrap(),
            job["session_id"].as_str().unwrap(),
        )
    });
    let mut protocol = Vec::new();
    for (request, response) in [
        (get_job_request(job_id), json!({"job": job})),
        (
            format!(
                "v013_json\n{}\n",
                json!({"tool": "list_jobs", "arguments": {}})
            ),
            json!({"jobs": [summary]}),
        ),
    ] {
        protocol.push((request, response.to_string()));
        if let Some((instance, session)) = heartbeat {
            protocol.push(live_projects_fixture_reply(
                instance,
                session,
                job["project_id"].as_str().unwrap(),
            ));
        }
    }
    let replies = run_artifact_fixture_requests(
        spool,
        destination,
        heartbeat,
        &protocol,
        &[
            tool_call(1, "get_job", &get_job_arguments(job_id)),
            tool_call(2, "list_jobs", &json!({})),
        ],
    );
    for reply in &replies {
        assert!(reply["result"].get("isError").is_none(), "{reply}");
    }
    assert_eq!(replies.len(), 2);
    [
        replies[0]["result"]["structuredContent"]["job"].clone(),
        replies[1]["result"]["structuredContent"]["jobs"][0].clone(),
    ]
}

#[cfg(unix)]
fn run_artifact_fixture_requests(
    spool: &Path,
    destination: &Path,
    heartbeat: Option<(&str, &str)>,
    protocol: &[(String, String)],
    inputs: &[Value],
) -> Vec<Value> {
    let finished = AtomicBool::new(false);
    thread::scope(|scope| {
        let (stop, stopped) = std::sync::mpsc::channel::<()>();
        let heartbeat = heartbeat.map(|(instance, session)| {
            refresh_fixture_heartbeat(spool, instance, session);
            scope.spawn(move || {
                while let Err(std::sync::mpsc::RecvTimeoutError::Timeout) =
                    stopped.recv_timeout(Duration::from_secs(1))
                {
                    refresh_fixture_heartbeat(spool, instance, session);
                }
            })
        });
        let responder = scope.spawn(|| {
            for (request, response) in protocol {
                // Verification/commit can sync several files between RPCs.
                // The bridge's real timeout starts when it publishes each
                // request; the emulator must stay available through that call.
                assert!(
                    send_bridge_response_while(
                        destination,
                        request,
                        &format!("ok\n{response}"),
                        || !finished.load(Ordering::Acquire)
                    ),
                    "missing request {request:?} in {}",
                    destination.display()
                );
            }
        });
        let replies = std::panic::catch_unwind(|| run_server(spool, "3000", inputs));
        finished.store(true, Ordering::Release);
        drop(stop);
        if let Some(heartbeat) = heartbeat {
            heartbeat.join().unwrap();
        }
        if let Err(failure) = responder.join() {
            eprintln!("Server replies: {replies:#?}\nRegistry:");
            for entry in fs::read_dir(spool.join("instances")).unwrap().flatten() {
                if let Ok(record) = fs::read_to_string(entry.path()) {
                    eprintln!("{}: {record}", entry.path().display());
                }
            }
            std::panic::resume_unwind(failure);
        }
        replies.unwrap_or_else(|failure| std::panic::resume_unwind(failure))
    })
}

#[cfg(unix)]
#[test]
fn get_and_list_jobs_preserve_unavailable_origin_ordinary_history() {
    let temp = TemporaryDirectory::new();
    let origin = artifact_job_fixture(&temp, "completed", None);
    let survivor =
        artifact_job_fixture_for(&origin.spool, ['1', '2', '3', '4', '5'], "running", None);
    fs::remove_file(
        origin
            .spool
            .join("instances")
            .join(format!("{}.json", origin.instance_id)),
    )
    .unwrap();
    let producer_record: Value =
        serde_json::from_slice(&fs::read(origin.journal()).unwrap()).unwrap();

    let mut ordinary_record = producer_record.clone();
    ordinary_record
        .as_object_mut()
        .unwrap()
        .remove("artifact_producer");
    write_fixture_json(&origin.journal(), &ordinary_record);
    let before = fs::read(origin.journal()).unwrap();

    // The bridge's copy even carries a lookalike top-level producer marker.
    // Only the canonical on-disk producer record may authorize projection.
    let [get, list] = read_job_views(&origin.spool, &survivor.destination(), &origin.job, false);
    let mut expected = origin.job.clone();
    expected
        .as_object_mut()
        .unwrap()
        .remove("artifact_producer");
    assert_eq!(get, expected);
    expected.as_object_mut().unwrap().remove("values");
    assert_eq!(list, expected);
    assert_eq!(fs::read(origin.journal()).unwrap(), before);
    assert_eq!(
        fs::read(origin.staged_directory.join("payload")).unwrap(),
        b"hello"
    );

    // The same unavailable origin is an artifact failure once the authoritative
    // journal identifies this job as a producer.
    write_fixture_json(&origin.journal(), &producer_record);
    let [get, list] = read_job_views(&origin.spool, &survivor.destination(), &origin.job, false);
    for job in [get, list] {
        assert_eq!(job["state"], "failed", "{job}");
        assert_eq!(job["artifact_error"]["code"], "unavailable", "{job}");
        assert!(job.get("artifact").is_none(), "{job}");
    }
    assert!(!origin.staged_directory.join("record.json").exists());
}

#[cfg(unix)]
#[test]
fn get_and_list_jobs_verify_every_cached_and_journal_descriptor() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(&temp, "completed", None);
    let destination = fixture.destination();
    let sidecar = projection_path(&destination, &fixture.job_id);
    let second_id = format!("art1_{}", "7".repeat(32));
    let second =
        stage_fixture_artifact(&destination, &fixture.owner(), &second_id, b"second", None);
    let mut journal: Value = serde_json::from_slice(&fs::read(fixture.journal()).unwrap()).unwrap();
    journal["artifact_producer"]["artifact_ids"] = json!([fixture.artifact_id, second_id]);
    write_fixture_json(&fixture.journal(), &journal);

    let mut empty = fixture.owner();
    empty["version"] = json!(1);
    empty["state"] = json!("completed");
    write_fixture_json(&sidecar, &empty);
    let rejected = read_job_views(&fixture.spool, &destination, &fixture.job, true);
    for job in rejected {
        assert_eq!(job["artifact_error"]["code"], "corrupt", "{job}");
        assert!(job.get("artifact").is_none(), "{job}");
    }
    for directory in [&fixture.staged_directory, &second] {
        assert!(directory.join("staged.json").is_file());
        assert!(!directory.join("record.json").exists());
    }
    assert_eq!(
        fs::read(&sidecar).unwrap(),
        serde_json::to_vec(&empty).unwrap()
    );

    fs::remove_file(&sidecar).unwrap();
    let [first_get, first_list] = read_job_views(&fixture.spool, &destination, &fixture.job, true);
    let descriptors = &first_get["artifacts"];
    assert_eq!(first_get["state"], "completed", "{first_get}");
    assert_eq!(descriptors[0]["artifact_id"], fixture.artifact_id);
    assert_eq!(descriptors[1]["artifact_id"], second_id);
    assert_eq!(first_get["values"], fixture.job["values"]);
    assert_eq!(first_list["artifacts"], *descriptors);
    let good_sidecar: Value = serde_json::from_slice(&fs::read(&sidecar).unwrap()).unwrap();
    let ready_records = [
        fs::read(fixture.staged_directory.join("record.json")).unwrap(),
        fs::read(second.join("record.json")).unwrap(),
    ];

    let first = &descriptors[0];
    let mut foreign_owner = descriptors[1].clone();
    foreign_owner["owner"]["project_id"] = json!("f".repeat(32));
    let mut duplicate_id = descriptors[1].clone();
    duplicate_id["artifact_id"] = first["artifact_id"].clone();
    let mut unlisted = descriptors[1].clone();
    unlisted["artifact_id"] = json!(format!("art1_{}", "8".repeat(32)));
    let mut wrong_digest = descriptors[1].clone();
    wrong_digest["sha256"] = json!("0".repeat(64));
    let mut wrong_shape = descriptors[1].clone();
    wrong_shape["private_path"] = json!("hidden");
    for (case, all) in [
        ("foreign owner", json!([first, foreign_owner])),
        ("duplicate ID", json!([first, duplicate_id])),
        ("foreign ID", json!([first, unlisted])),
        ("omitted ID", json!([first])),
        (
            "inconsistent primary descriptor",
            json!([descriptors[1], first]),
        ),
        ("wrong digest", json!([first, wrong_digest])),
        ("unexpected descriptor key", json!([first, wrong_shape])),
    ] {
        let mut bad_sidecar = good_sidecar.clone();
        bad_sidecar["artifacts"] = all.clone();
        write_fixture_json(&sidecar, &bad_sidecar);
        refresh_fixture_heartbeat(&fixture.spool, &fixture.instance_id, &fixture.session_id);
        let via_sidecar = read_job_views(&fixture.spool, &destination, &fixture.job, true);
        assert_eq!(
            fs::read(&sidecar).unwrap(),
            serde_json::to_vec(&bad_sidecar).unwrap()
        );

        let mut bad_journal = journal.clone();
        bad_journal["artifact"] = first.clone();
        bad_journal["artifacts"] = all;
        write_fixture_json(&fixture.journal(), &bad_journal);
        write_fixture_json(&sidecar, &good_sidecar);
        let via_journal = read_job_views(&fixture.spool, &destination, &fixture.job, true);
        assert_eq!(
            fs::read(fixture.journal()).unwrap(),
            serde_json::to_vec(&bad_journal).unwrap()
        );
        write_fixture_json(&fixture.journal(), &journal);

        for job in via_sidecar.into_iter().chain(via_journal) {
            assert_eq!(job["state"], "failed", "{case}: {job}");
            assert_eq!(job["artifact_error"]["code"], "corrupt", "{case}: {job}");
            assert!(job.get("artifact").is_none(), "{case}: {job}");
            assert!(job.get("artifacts").is_none(), "{case}: {job}");
        }
    }

    let [reconnected_get, reconnected_list] =
        read_job_views(&fixture.spool, &destination, &fixture.job, true);
    assert_eq!(reconnected_get, first_get);
    assert_eq!(reconnected_list, first_list);
    fs::remove_file(&sidecar).unwrap();
    journal["artifact"] = first.clone();
    journal["artifacts"] = descriptors.clone();
    write_fixture_json(&fixture.journal(), &journal);
    let [legacy_get, legacy_list] =
        read_job_views(&fixture.spool, &destination, &fixture.job, true);
    assert_eq!(legacy_get, first_get);
    assert_eq!(legacy_list, first_list);
    assert_eq!(
        fs::read(fixture.journal()).unwrap(),
        serde_json::to_vec(&journal).unwrap()
    );
    write_fixture_file(&second.join("payload"), b"wrong!");
    for job in read_job_views(&fixture.spool, &destination, &fixture.job, true) {
        assert_eq!(job["state"], "failed", "{job}");
        assert_eq!(job["artifact_error"]["code"], "corrupt", "{job}");
        assert!(job.get("artifact").is_none(), "{job}");
    }
    assert_eq!(fs::read(second.join("payload")).unwrap(), b"wrong!");
    for (directory, before) in [&fixture.staged_directory, &second]
        .into_iter()
        .zip(ready_records)
    {
        assert_eq!(fs::read(directory.join("record.json")).unwrap(), before);
    }
}

#[cfg(unix)]
fn open_fixture_lease(fixture: &ArtifactJobFixture) -> Value {
    let destination = fixture.destination();
    let arguments = json!({
        "target": {"instance_id": fixture.instance_id, "project_id": fixture.project_id},
        "expected_session_id": fixture.session_id, "artifact_id": fixture.artifact_id
    });
    let project = live_projects_fixture_reply(
        &fixture.instance_id,
        &fixture.session_id,
        &fixture.project_id,
    );
    let replies = run_artifact_fixture_requests(
        &fixture.spool,
        &destination,
        Some((&fixture.instance_id, &fixture.session_id)),
        &[project.clone(), project],
        &[tool_call(1, "open_artifact", &arguments)],
    );
    let result = &replies[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    assert_eq!(
        result["structuredContent"]["artifact"]["artifact_id"],
        fixture.artifact_id
    );
    result["structuredContent"].clone()
}

#[cfg(unix)]
#[test]
fn compiled_maintenance_requires_canonical_owner_and_producer_membership() {
    let temp = TemporaryDirectory::new();
    let owner_a = artifact_job_fixture(&temp, "completed", None);
    let owner_b =
        artifact_job_fixture_for(&owner_a.spool, ['1', '2', '3', '4', '9'], "completed", None);
    let lease_a = open_fixture_lease(&owner_a);
    let lease_b = open_fixture_lease(&owner_b);
    let a_stage_id = format!("art1_{}", "a".repeat(32));
    let a_unlisted = stage_fixture_artifact(
        &owner_a.destination(),
        &owner_a.owner(),
        &a_stage_id,
        b"unlisted A",
        None,
    );
    // The same exact artifact ID is valid in a different instance's store.
    let a_settled = stage_fixture_artifact(
        &owner_a.destination(),
        &owner_a.owner(),
        &owner_b.artifact_id,
        b"settled A",
        None,
    );
    let b_stage_id = format!("art1_{}", "b".repeat(32));
    let b_staging = stage_fixture_artifact(
        &owner_b.destination(),
        &owner_b.owner(),
        &b_stage_id,
        b"protected B",
        None,
    );

    let mut a_job: Value = serde_json::from_slice(&fs::read(owner_a.journal()).unwrap()).unwrap();
    a_job["state"] = json!("cancelled");
    a_job["artifact_producer"]["artifact_ids"] = json!([owner_b.artifact_id]);
    write_fixture_json(&owner_a.journal(), &a_job);

    let mut b_job: Value = serde_json::from_slice(&fs::read(owner_b.journal()).unwrap()).unwrap();
    b_job["state"] = json!("running");
    write_fixture_json(&owner_b.journal(), &b_job);
    let mut b_terminal = b_job.clone();
    b_terminal["state"] = json!("failed");
    b_terminal["artifact_producer"]["artifact_ids"] = json!([owner_b.artifact_id, b_stage_id]);

    let worker_parent = owner_b.destination().join("artifact-workers-v1");
    if !worker_parent.exists() {
        private_directory(&worker_parent);
    }
    let worker_directory = worker_parent.join(&owner_b.job_id);
    private_directory(&worker_directory);
    let worker_request = json!({"protocol": 1, "event": "capture", "owner": owner_b.owner()});
    write_fixture_json(&worker_directory.join("request.json"), &worker_request);
    write_fixture_file(&worker_directory.join("worker.exit"), b"0\n");
    let check_worker_is_pinned = || {
        assert_eq!(
            fs::read(worker_directory.join("request.json")).unwrap(),
            serde_json::to_vec(&worker_request).unwrap()
        );
        assert_eq!(
            fs::read(worker_directory.join("worker.exit")).unwrap(),
            b"0\n"
        );
    };

    let ready_paths = [
        owner_a.staged_directory.join("record.json"),
        owner_b.staged_directory.join("record.json"),
    ];
    let ready_bytes = ready_paths.each_ref().map(|path| fs::read(path).unwrap());
    for (bytes, lease) in ready_bytes.iter().zip([lease_a, lease_b]) {
        let record: Value = serde_json::from_slice(bytes).unwrap();
        assert!(
            record["leases"]
                .to_string()
                .contains(lease["lease_id"].as_str().unwrap())
        );
    }

    // Server startup uses the same maintenance evidence scan as the idle tick.
    let run_maintenance = || {
        let reply = run_server(
            &owner_a.spool,
            "3000",
            &[json!({"jsonrpc":"2.0","id":1,"method":"ping"})],
        );
        assert_eq!(reply[0]["result"], json!({}));
        for (path, before) in ready_paths.iter().zip(&ready_bytes) {
            assert!(
                fs::read(path).unwrap() == *before,
                "ready metadata/leases changed at {}",
                path.display()
            );
            assert_eq!(fs::read(path.with_file_name("payload")).unwrap(), b"hello");
        }
        assert!(a_unlisted.join("staged.json").is_file());
        assert_eq!(fs::read(a_unlisted.join("payload")).unwrap(), b"unlisted A");
    };

    let wrong_instance = owner_a
        .destination()
        .join("jobs")
        .join(format!("{}.json", owner_b.job_id));
    let wrong_filename = owner_b.destination().join("jobs").join(format!(
        "{}-{}.json",
        owner_b.instance_id,
        "6".repeat(32)
    ));
    for path in [wrong_instance, wrong_filename] {
        write_fixture_json(&path, &b_terminal);
        run_maintenance();
        assert!(
            !a_settled.exists(),
            "matching membership did not clean A's staging"
        );
        assert!(b_staging.join("staged.json").is_file());
        assert_eq!(fs::read(b_staging.join("payload")).unwrap(), b"protected B");
        check_worker_is_pinned();
        fs::remove_file(path).unwrap();
    }
    for field in ["session_id", "project_id"] {
        let mut contested = b_terminal.clone();
        contested[field] = json!("f".repeat(32));
        write_fixture_json(&owner_b.journal(), &contested);
        run_maintenance();
        assert!(b_staging.join("staged.json").is_file(), "{field}");
        assert_eq!(
            fs::read(b_staging.join("payload")).unwrap(),
            b"protected B",
            "{field}"
        );
        check_worker_is_pinned();
    }

    let a_same_id = stage_fixture_artifact(
        &owner_a.destination(),
        &owner_a.owner(),
        &b_stage_id,
        b"second settled A",
        None,
    );
    a_job["artifact_producer"]["artifact_ids"] = json!([b_stage_id]);
    write_fixture_json(&owner_a.journal(), &a_job);
    b_terminal["artifact_producer"]["artifact_ids"] = json!([b_stage_id]);
    write_fixture_json(&owner_b.journal(), &b_terminal);
    run_maintenance();
    assert!(
        !a_same_id.exists(),
        "A's matching artifact ID was not cleaned"
    );
    assert!(
        !b_staging.exists(),
        "matching membership did not clean B's staging"
    );
    assert!(
        !worker_directory.exists(),
        "B's settled worker was not cleaned"
    );
}

#[cfg(unix)]
#[test]
fn get_job_rewrites_a_committed_artifact_and_is_idempotent() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job = fixture.job.clone();
        let job_id = fixture.job_id.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": job}).to_string(),
            );
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let first = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let result = &first[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    assert_eq!(result["structuredContent"]["job"]["state"], "completed");
    assert!(job_projection_is_committed(
        &result["structuredContent"]["job"],
        &fixture.artifact_id
    ));
    assert_eq!(
        result["structuredContent"]["job"]["values"], fixture.job["values"],
        "marked jobs must preserve arbitrary user values"
    );
    let text: Value = serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(text, result["structuredContent"]);
    assert!(fixture.staged_directory.join("record.json").is_file());
    assert!(!fixture.staged_directory.join("staged.json").exists());
    let projection: Value = serde_json::from_str(
        &fs::read_to_string(projection_path(&destination, &fixture.job_id)).unwrap(),
    )
    .unwrap();
    assert_eq!(projection["state"], "completed");
    assert_eq!(
        projection["artifact"]["artifact_id"],
        fixture.artifact_id.as_str()
    );
    let journal: Value = serde_json::from_str(
        &fs::read_to_string(
            destination
                .join("jobs")
                .join(format!("{}.json", fixture.job_id)),
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(journal["state"], "completed");
    assert!(journal.get("artifact").is_none());
    assert!(journal.get("artifact_error").is_none());

    let worker = thread::spawn({
        let destination = destination.clone();
        let job = fixture.job.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        let job_id = fixture.job_id.clone();
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": job}).to_string(),
            );
            reply_to_request(
                &destination,
                "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
                &json!({
                    "instance_id": instance_id, "session_id": session_id,
                    "projects": [{
                        "project_id": project_id, "index": 0, "active": true,
                        "name": "fixture.rpp", "path": "", "revision": "project-revision"
                    }]
                })
                .to_string(),
            );
        }
    });
    let second = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let result = &second[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    assert_eq!(result["structuredContent"]["job"]["state"], "completed");
    assert!(job_projection_is_committed(
        &result["structuredContent"]["job"],
        &fixture.artifact_id
    ));
    assert!(fixture.staged_directory.join("record.json").is_file());
    assert!(!fixture.staged_directory.join("staged.json").exists());
}

#[cfg(unix)]
#[test]
fn get_job_requires_durable_job_and_request_before_committing_ready() {
    for label in [
        "artifact-completed-job",
        "artifact-completed-request",
        "artifact-requests-directory",
        "artifact-jobs-directory",
        "artifact-instance-directory",
        #[cfg(debug_assertions)]
        "payload-open",
    ] {
        let temp = TemporaryDirectory::new();
        let fixture = artifact_job_fixture(
            &temp,
            "completed",
            Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
        );
        let destination = fixture.spool.join("instances").join(&fixture.instance_id);
        let start_job_worker = || {
            let destination = destination.clone();
            let job = fixture.job.clone();
            let job_id = fixture.job_id.clone();
            let (instance_id, session_id, project_id) = (
                fixture.instance_id.clone(),
                fixture.session_id.clone(),
                fixture.project_id.clone(),
            );
            thread::spawn(move || {
                reply_to_request(
                    &destination,
                    &get_job_request(&job_id),
                    &json!({"job": job}).to_string(),
                );
                reply_live_projects(&destination, &instance_id, &session_id, &project_id);
            })
        };
        let worker = start_job_worker();
        let failed = run_server_with_env(
            &fixture.spool,
            "3000",
            &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
            &[if label == "payload-open" {
                ("MCP_REAPER_TEST_PAYLOAD_EMFILE", "1")
            } else {
                ("MCP_REAPER_TEST_FSYNC_FAIL", label)
            }],
        );
        worker.join().unwrap();
        let result = &failed[0]["result"];
        assert!(result.get("isError").is_none(), "{label}: {result}");
        let job = &result["structuredContent"]["job"];
        assert_eq!(job["state"], "failed", "{label}: {job}");
        assert_eq!(job["artifact_error"]["code"], "io", "{label}: {job}");
        assert!(
            job["artifact_error"]["message"]
                .as_str()
                .unwrap()
                .contains("Retry get_job"),
            "{label}: {job}"
        );
        assert!(
            fixture.staged_directory.join("staged.json").is_file(),
            "{label}: staging must not be committed"
        );
        assert!(
            !fixture.staged_directory.join("record.json").exists(),
            "{label}: ready must not be visible"
        );
        assert!(
            !projection_path(&destination, &fixture.job_id).exists(),
            "{label}: failed durability must not publish a completed projection"
        );
        assert_eq!(
            fs::read(fixture.staged_directory.join("payload")).unwrap(),
            b"hello"
        );
        let journal: Value = serde_json::from_str(
            &fs::read_to_string(
                destination
                    .join("jobs")
                    .join(format!("{}.json", fixture.job_id)),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(journal["state"], "completed", "{label}: {journal}");
        assert!(
            journal.get("artifact_error").is_none(),
            "{label}: {journal}"
        );

        let worker = start_job_worker();
        let retried = run_server(
            &fixture.spool,
            "3000",
            &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
        );
        worker.join().unwrap();
        let result = &retried[0]["result"];
        assert!(result.get("isError").is_none(), "{label}: {result}");
        let job = &result["structuredContent"]["job"];
        assert_eq!(job["state"], "completed", "{label}: {job}");
        assert_eq!(
            job["artifact"]["artifact_id"],
            fixture.artifact_id.as_str(),
            "{label}: {job}"
        );
        assert!(
            fixture.staged_directory.join("record.json").is_file(),
            "{label}: ready must become visible"
        );
        assert!(
            !fixture.staged_directory.join("staged.json").exists(),
            "{label}"
        );
        assert!(
            destination
                .join("artifact-requests-v1")
                .join(format!("{}.json", "f".repeat(32)))
                .is_file(),
            "{label}: the request journal must remain"
        );
        let projection: Value = serde_json::from_str(
            &fs::read_to_string(projection_path(&destination, &fixture.job_id)).unwrap(),
        )
        .unwrap();
        assert_eq!(projection["state"], "completed", "{label}");
    }
}

#[cfg(unix)]
#[test]
fn get_job_reports_a_commit_mismatch_as_typed_artifact_error() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(&temp, "completed", Some(&"a".repeat(64)));
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job = fixture.job.clone();
        let job_id = fixture.job_id.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": job}).to_string(),
            );
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert!(result.get("isError").is_none(), "{result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "failed");
    assert_eq!(job["artifact_error"]["code"], "source_changed");
    assert!(job["artifact_error"]["message"].as_str().unwrap().len() <= 512);
    assert!(job["values"].to_string().contains("staged_artifact"));
    assert!(!fixture.staged_directory.exists());
    let projection: Value = serde_json::from_str(
        &fs::read_to_string(projection_path(&destination, &fixture.job_id)).unwrap(),
    )
    .unwrap();
    assert_eq!(projection["state"], "failed");
    assert_eq!(projection["artifact_error"]["code"], "source_changed");
    let journal: Value = serde_json::from_str(
        &fs::read_to_string(
            destination
                .join("jobs")
                .join(format!("{}.json", fixture.job_id)),
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(journal["state"], "completed");
    assert!(journal.get("artifact_error").is_none());
}

#[cfg(unix)]
fn assert_terminal_job_cleanup(state: &str, expected_code: &str) {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        state,
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job = fixture.job.clone();
        let job_id = fixture.job_id.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": job}).to_string(),
            );
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert!(result.get("isError").is_none(), "{state}: {result}");
    let job = &result["structuredContent"]["job"];
    assert_eq!(job["state"], "failed", "{state}");
    assert_eq!(job["artifact_error"]["code"], expected_code, "{state}");
    assert!(!fixture.staged_directory.exists(), "{state}");
    let projection: Value = serde_json::from_str(
        &fs::read_to_string(projection_path(&destination, &fixture.job_id)).unwrap(),
    )
    .unwrap();
    assert_eq!(projection["state"], "failed", "{state}");
    assert_eq!(
        projection["artifact_error"]["code"], expected_code,
        "{state}"
    );
    let journal: Value = serde_json::from_str(
        &fs::read_to_string(
            destination
                .join("jobs")
                .join(format!("{}.json", fixture.job_id)),
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(journal["state"], state, "{state}");
    assert!(journal.get("artifact_error").is_none(), "{state}");
}

#[cfg(unix)]
#[test]
fn get_job_cleans_failed_cancelled_and_lost_job_staging() {
    for (state, code) in [
        ("failed", "unavailable"),
        ("cancelled", "cancelled"),
        ("lost", "worker_lost"),
        ("expired", "deadline"),
    ] {
        assert_terminal_job_cleanup(state, code);
    }
}

#[cfg(unix)]
#[test]
fn unmarked_jobs_round_trip_arbitrary_staged_artifact_values() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let job_path = fixture
        .spool
        .join("instances")
        .join(&fixture.instance_id)
        .join("jobs")
        .join(format!("{}.json", fixture.job_id));
    let mut journal: Value = serde_json::from_str(&fs::read_to_string(&job_path).unwrap()).unwrap();
    journal.as_object_mut().unwrap().remove("artifact_producer");
    fs::write(&job_path, journal.to_string()).unwrap();
    let mut response_job = fixture.job.clone();
    response_job
        .as_object_mut()
        .unwrap()
        .remove("artifact_producer");
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job_id = fixture.job_id.clone();
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": response_job}).to_string(),
            )
        }
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let job = &replies[0]["result"]["structuredContent"]["job"];
    assert_eq!(job["values"], fixture.job["values"]);
    assert!(job.get("artifact").is_none());
    assert!(fixture.staged_directory.join("staged.json").is_file());
    assert!(!fixture.staged_directory.join("record.json").exists());
}

#[cfg(unix)]
#[test]
fn binary_marker_commits_without_a_magic_result_key() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let job_path = fixture
        .spool
        .join("instances")
        .join(&fixture.instance_id)
        .join("jobs")
        .join(format!("{}.json", fixture.job_id));
    let mut journal: Value = serde_json::from_str(&fs::read_to_string(&job_path).unwrap()).unwrap();
    journal["artifact_producer"]["kind"] = json!("binary");
    fs::write(&job_path, journal.to_string()).unwrap();
    let mut response_job = fixture.job.clone();
    response_job["artifact_producer"]["kind"] = json!("binary");
    response_job["values"] = json!([]);
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let job_id = fixture.job_id.clone();
        let (instance_id, session_id, project_id) = (
            fixture.instance_id.clone(),
            fixture.session_id.clone(),
            fixture.project_id.clone(),
        );
        move || {
            reply_to_request(
                &destination,
                &get_job_request(&job_id),
                &json!({"job": response_job}).to_string(),
            );
            reply_live_projects(&destination, &instance_id, &session_id, &project_id);
        }
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "get_job", &get_job_arguments(&fixture.job_id))],
    );
    worker.join().unwrap();
    let job = &replies[0]["result"]["structuredContent"]["job"];
    assert_eq!(job["artifact"]["artifact_id"], fixture.artifact_id.as_str());
    assert_eq!(job["values"], json!([]));
    assert!(fixture.staged_directory.join("record.json").is_file());
}

#[cfg(unix)]
#[test]
fn local_artifact_calls_fail_closed_when_the_project_list_is_unavailable() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let target = json!({
        "instance_id": fixture.instance_id, "project_id": fixture.project_id
    });
    let arguments = json!({
        "target": target, "expected_session_id": fixture.session_id,
        "artifact_id": fixture.artifact_id
    });
    let replies = run_server(
        &fixture.spool,
        "100",
        &[tool_call(1, "open_artifact", &arguments)],
    );
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    assert_eq!(result["structuredContent"]["error"]["code"], "unavailable");
    assert!(fixture.staged_directory.join("staged.json").is_file());
    assert!(!fixture.staged_directory.join("record.json").exists());
}

#[cfg(unix)]
#[test]
fn closed_project_list_invalidates_and_never_commits_staging() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let (instance_id, session_id) = (fixture.instance_id.clone(), fixture.session_id.clone());
        move || {
            reply_to_request(
                &destination,
                "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
                &json!({
                    "instance_id": instance_id, "session_id": session_id,
                    "projects": []
                })
                .to_string(),
            )
        }
    });
    let target = json!({
        "instance_id": fixture.instance_id, "project_id": fixture.project_id
    });
    let arguments = json!({
        "target": target, "expected_session_id": fixture.session_id,
        "artifact_id": fixture.artifact_id
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "open_artifact", &arguments)],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    assert_eq!(result["structuredContent"]["error"]["code"], "unavailable");
    assert!(!fixture.staged_directory.exists());
}

#[cfg(unix)]
#[test]
fn targeted_reads_do_not_reconcile_another_project() {
    let temp = TemporaryDirectory::new();
    let fixture = artifact_job_fixture(
        &temp,
        "completed",
        Some("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"),
    );
    let other_project = "f".repeat(32);
    let destination = fixture.spool.join("instances").join(&fixture.instance_id);
    let worker = thread::spawn({
        let destination = destination.clone();
        let (instance_id, session_id) = (fixture.instance_id.clone(), fixture.session_id.clone());
        let other_project = other_project.clone();
        move || {
            for _ in 0..2 {
                reply_to_request(
                    &destination,
                    "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
                    &json!({
                        "instance_id": instance_id, "session_id": session_id,
                        "projects": [{
                            "project_id": other_project, "index": 0, "active": true,
                            "name": "other.rpp", "path": "", "revision": "other-revision"
                        }]
                    })
                    .to_string(),
                );
            }
        }
    });
    let target = json!({
        "instance_id": fixture.instance_id, "project_id": other_project
    });
    let arguments = json!({
        "target": target, "expected_session_id": fixture.session_id,
        "artifact_id": fixture.artifact_id
    });
    let replies = run_server(
        &fixture.spool,
        "3000",
        &[tool_call(1, "open_artifact", &arguments)],
    );
    worker.join().unwrap();
    assert_eq!(replies[0]["result"]["isError"], true);
    assert!(fixture.staged_directory.join("staged.json").is_file());
    assert!(!fixture.staged_directory.join("record.json").exists());
}

#[test]
fn bounds_bridge_failure_text_to_the_published_diagnostic_limit() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let worker = thread::spawn({
        let spool = spool.clone();
        move || {
            send_bridge_response(
                &spool,
                "get_project_name\n",
                &format!("error\n{}", "x".repeat(TOOL_TEXT_LIMIT + 1024)),
            );
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[tool_call(1, "get_project_name", &json!({}))],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    assert_eq!(result["content"].as_array().unwrap().len(), 1);
    assert_eq!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .chars()
            .count(),
        TOOL_TEXT_LIMIT
    );
    assert!(result.get("structuredContent").is_none());
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn rejects_a_crlf_bridge_reply_without_relaxing_binary_line_framing() {
    // The real Lua bridge opens the reply in binary mode and writes `ok\n`.
    // A CRLF status line means a text-mode writer, which must not be accepted
    // by trimming it: that would change the published bridge wire contract.
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let worker = thread::spawn({
        let spool = spool.clone();
        move || send_bridge_response(&spool, "get_project_name\n", "ok\r\nName\r\n")
    });
    let replies = run_server(
        &spool,
        "3000",
        &[tool_call(1, "get_project_name", &json!({}))],
    );
    worker.join().unwrap();
    let result = &replies[0]["result"];
    assert_eq!(result["isError"], true);
    let text = result["content"][0]["text"].as_str().unwrap();
    assert!(text.contains("invalid bridge response"), "{text}");
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[test]
fn cleans_an_unpublished_bridge_reply_after_a_timeout() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let worker = thread::spawn({
        let spool = spool.clone();
        move || {
            let started = Instant::now();
            loop {
                if let Ok(files) = fs::read_dir(&spool) {
                    for file in files {
                        let path = file.unwrap().path();
                        if path.extension().is_some_and(|ext| ext == "req") {
                            fs::write(path.with_extension("reply"), b"partial").unwrap();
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
    });
    let replies = run_server(
        &spool,
        "500",
        &[tool_call(1, "get_project_name", &json!({}))],
    );
    worker.join().unwrap();
    assert_eq!(replies[0]["result"]["isError"], true);
    assert!(
        fs::read_dir(spool).unwrap().next().is_none(),
        "the client abandoned an unpublished bridge reply in its spool"
    );
}

#[cfg(windows)]
#[test]
fn instance_registry_prefers_the_primary_manifest_and_uses_a_replace_backup() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    private_directory(&spool.join("instances"));
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    let manifest = |id: &str, heartbeat: u64| {
        json!({
            "instance_id": id, "session_id": format!("session-{id}"),
            "heartbeat_unix_ms": heartbeat, "reaper_version": "7.86",
            "bridge_version": "0.1.5"
        })
    };
    // The newer stopped manifest wins over its still-live previous copy.
    fs::write(
        spool.join("instances/primary.json"),
        manifest("primary", 0).to_string(),
    )
    .unwrap();
    fs::write(
        spool.join("instances/primary.json.previous"),
        manifest("primary", heartbeat).to_string(),
    )
    .unwrap();
    // A Windows atomic replace briefly exposes only the backup manifest.
    let destination = spool.join("instances/fallback");
    private_directory(&destination);
    fs::write(
        spool.join("instances/fallback.json.previous"),
        manifest("fallback", heartbeat).to_string(),
    )
    .unwrap();
    for (id, primary) in [
        ("bad-json", "{".to_owned()),
        ("wrong-id", manifest("other", heartbeat).to_string()),
    ] {
        fs::write(spool.join("instances").join(format!("{id}.json")), primary).unwrap();
        fs::write(
            spool.join("instances").join(format!("{id}.json.previous")),
            manifest(id, heartbeat).to_string(),
        )
        .unwrap();
    }
    let locked_primary = spool.join("instances/locked.json");
    fs::write(&locked_primary, manifest("locked", heartbeat).to_string()).unwrap();
    fs::write(
        spool.join("instances/locked.json.previous"),
        manifest("locked", heartbeat).to_string(),
    )
    .unwrap();
    use std::os::windows::fs::OpenOptionsExt;
    let _locked = fs::OpenOptions::new()
        .read(true)
        .share_mode(0)
        .open(locked_primary)
        .unwrap();
    let worker = thread::spawn({
        let destination = destination.clone();
        move || {
            let request = format!(
                "v013_json\n{}\n",
                json!({
                    "tool": "legacy_dispatch",
                    "arguments": {"request": "get_project_name\n"},
                    "target": {"instance_id": "fallback"}
                })
            );
            reply_to_request(&destination, &request, "Backup.rpp\n");
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "list_instances", &json!({"include_stale": true})),
            tool_call(
                2,
                "get_project_name",
                &json!({"target": {"instance_id": "fallback"}}),
            ),
        ],
    );
    worker.join().unwrap();
    let discovery = &replies[0]["result"]["structuredContent"];
    let instances = discovery["instances"].as_array().unwrap();
    assert_eq!(instances.len(), 2, "{discovery}");
    assert_eq!(instances[0]["instance_id"], "fallback");
    assert_eq!(instances[0]["available"], true);
    assert_eq!(instances[1]["instance_id"], "primary");
    assert_eq!(instances[1]["available"], false);
    assert_eq!(discovery["selected_instance_id"], "fallback");
    assert_eq!(
        replies[1]["result"]["structuredContent"]["name"],
        "Backup.rpp\n"
    );
    assert!(fs::read_dir(&destination).unwrap().next().is_none());
}

#[cfg(unix)]
#[test]
fn instance_registry_requires_the_unix_primary_even_with_a_fresh_backup() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    private_directory(&spool);
    let instances = spool.join("instances");
    private_directory(&instances);
    let heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    fs::write(
        instances.join("backup.json.previous"),
        json!({
            "instance_id": "backup", "session_id": "session", "heartbeat_unix_ms": heartbeat,
            "reaper_version": "7.86", "bridge_version": "0.1.5"
        })
        .to_string(),
    )
    .unwrap();
    let replies = run_server(
        &spool,
        "1000",
        &[tool_call(1, "list_instances", &json!({}))],
    );
    assert_eq!(
        replies[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
}

#[test]
fn validates_legacy_outputs_and_preserves_post_dispatch_uncertainty() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("spool");
    let notes_arguments = json!({
        "item_guid": ITEM_GUID,
        "notes": [{
            "pitch": 60, "velocity": 99, "channel": 1,
            "start_beat": 0, "duration_beats": 0.5
        }]
    });
    let notes_request = format!("create_midi_notes\n{ITEM_GUID}\n60\t99\t1\t0e0\t5e-1\n");
    let mut oversized_invalid = serde_json::Map::new();
    oversized_invalid.insert("item_guid".into(), json!(ITEM_GUID));
    oversized_invalid.insert("inserted_count".into(), json!(1));
    oversized_invalid.insert("k".repeat(TOOL_TEXT_LIMIT + 2048), json!(true));
    let oversized_invalid = Value::Object(oversized_invalid).to_string();
    let worker = thread::spawn({
        let spool = spool.clone();
        move || {
            reply_to_request(&spool, "inspect_tracks\n", "not-json");
            reply_to_request(&spool, "inspect_tracks\n", "[]");
            reply_to_request(
                &spool,
                "inspect_tracks\n",
                &json!({"tracks": "not-an-array"}).to_string(),
            );
            reply_to_request(
                &spool,
                &format!("create_midi_item\n{TRACK_GUID}\t0\t1\n"),
                "not-json",
            );
            reply_to_request(
                &spool,
                &notes_request,
                &json!({"item_guid": ITEM_GUID, "inserted_count": 0}).to_string(),
            );
            reply_to_request(&spool, &notes_request, &oversized_invalid);
            reply_to_request(
                &spool,
                &notes_request,
                &json!({"item_guid": ITEM_GUID, "inserted_count": 1}).to_string(),
            );
            reply_to_request(&spool, "get_project_name\n", "{not-json}\n");
        }
    });
    let replies = run_server(
        &spool,
        "3000",
        &[
            tool_call(1, "inspect_tracks", &json!({})),
            tool_call(2, "inspect_tracks", &json!({})),
            tool_call(3, "inspect_tracks", &json!({})),
            tool_call(
                4,
                "create_midi_item",
                &json!({"track_guid": TRACK_GUID, "start_seconds": 0, "length_seconds": 1}),
            ),
            tool_call(5, "create_midi_notes", &notes_arguments),
            tool_call(6, "create_midi_notes", &notes_arguments),
            tool_call(7, "create_midi_notes", &notes_arguments),
            tool_call(8, "get_project_name", &json!({})),
        ],
    );
    worker.join().unwrap();
    let text = |index: usize| {
        replies[index]["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
    };

    for index in [0, 1] {
        assert_eq!(replies[index]["result"]["isError"], true);
        assert!(
            text(index).contains("Invalid JSON object from the REAPER bridge."),
            "{index}: {}",
            text(index)
        );
        assert!(!text(index).contains("The edit may have been applied"));
        assert!(replies[index]["result"].get("structuredContent").is_none());
    }

    assert_eq!(replies[2]["result"]["isError"], true);
    assert!(
        text(2).contains("Invalid result from the REAPER bridge"),
        "{}",
        text(2)
    );
    assert!(!text(2).contains("The edit may have been applied"));
    assert!(replies[2]["result"].get("structuredContent").is_none());

    assert_eq!(replies[3]["result"]["isError"], true);
    assert!(
        text(3).contains("Invalid JSON object from the REAPER bridge."),
        "{}",
        text(3)
    );
    assert!(text(3).ends_with(EDIT_OUTCOME_UNCERTAIN), "{}", text(3));
    assert_eq!(text(3).matches(EDIT_OUTCOME_UNCERTAIN).count(), 1);
    assert!(replies[3]["result"].get("structuredContent").is_none());

    assert_eq!(replies[4]["result"]["isError"], true);
    assert!(
        text(4).contains("Invalid result from the REAPER bridge"),
        "{}",
        text(4)
    );
    assert!(text(4).ends_with(EDIT_OUTCOME_UNCERTAIN), "{}", text(4));
    assert_eq!(text(4).matches(EDIT_OUTCOME_UNCERTAIN).count(), 1);
    assert!(replies[4]["result"].get("structuredContent").is_none());

    assert_eq!(replies[5]["result"]["isError"], true);
    assert_eq!(text(5).chars().count(), TOOL_TEXT_LIMIT);
    assert!(text(5).ends_with(EDIT_OUTCOME_UNCERTAIN), "{}", text(5));
    assert_eq!(text(5).matches(EDIT_OUTCOME_UNCERTAIN).count(), 1);
    assert!(replies[5]["result"].get("structuredContent").is_none());

    assert!(
        replies[6]["result"].get("isError").is_none(),
        "{:?}",
        replies[6]
    );
    assert_eq!(
        replies[6]["result"]["structuredContent"],
        json!({"item_guid": ITEM_GUID, "inserted_count": 1})
    );
    assert!(
        replies[7]["result"].get("isError").is_none(),
        "{:?}",
        replies[7]
    );
    assert_eq!(
        replies[7]["result"]["structuredContent"]["name"], "{not-json}\n",
        "legacy project-name responses remain plain text"
    );
    assert!(fs::read_dir(spool).unwrap().next().is_none());
}

#[cfg(windows)]
fn windows_acl(path: &Path, arguments: &[&str]) -> Vec<u8> {
    let output = Command::new("icacls")
        .arg(path)
        .args(arguments)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}

#[cfg(windows)]
#[test]
fn fresh_windows_bridge_spool_creates_private_intermediate_directories() {
    let temp = TemporaryDirectory::new();
    windows_acl(&temp.0, &["/grant", "*S-1-1-0:(OI)(CI)RX"]);
    let intermediate = temp.0.join("new-home");
    let spool = intermediate.join("bridge");
    assert!(!intermediate.exists());

    let list = tool_call(1, "list_instances", &json!({}));
    let fresh = run_server(&spool, "1000", std::slice::from_ref(&list));
    assert_eq!(
        fresh[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
    assert!(spool.is_dir());
    // Both newly created directories validate as private even though their
    // ancestor explicitly grants inheritance to Everyone.
    let parent = run_server(&intermediate, "1000", &[list]);
    assert_eq!(
        parent[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
    let inherited = spool.join("inherited");
    fs::create_dir(&inherited).unwrap();
    let child = run_server(
        &inherited,
        "1000",
        &[tool_call(1, "list_instances", &json!({}))],
    );
    assert_eq!(
        child[0]["result"]["structuredContent"]["instances"],
        json!([])
    );
}

#[cfg(windows)]
#[test]
fn unsafe_windows_bridge_spool_is_rejected_without_rewriting_acl() {
    let temp = TemporaryDirectory::new();
    let spool = temp.0.join("already-present");
    fs::create_dir(&spool).unwrap();
    fs::write(spool.join("sentinel"), b"keep original bytes").unwrap();
    windows_acl(&spool, &["/grant", "*S-1-1-0:(OI)(CI)RX"]);
    let original = windows_acl(&spool, &[]);

    let replies = run_server(
        &spool,
        "100",
        &[
            tool_call(1, "list_instances", &json!({})),
            tool_call(2, "get_project_name", &json!({})),
        ],
    );
    for reply in &replies {
        let result = &reply["result"];
        assert_eq!(result["isError"], true, "{reply}");
        assert!(
            result["content"][0]["text"]
                .as_str()
                .unwrap()
                .contains("private ACL"),
            "{reply}"
        );
    }
    assert_eq!(windows_acl(&spool, &[]), original);
    assert_eq!(
        fs::read(spool.join("sentinel")).unwrap(),
        b"keep original bytes"
    );
    assert_eq!(fs::read_dir(&spool).unwrap().count(), 1);
}

#[cfg(windows)]
#[test]
fn core_first_windows_spool_creation_does_not_follow_an_intermediate_junction() {
    let temp = TemporaryDirectory::new();
    let destination = temp.0.join("outside");
    fs::create_dir(&destination).unwrap();
    let junction = temp.0.join("junction");
    let status = Command::new("cmd")
        .args(["/d", "/c", "mklink", "/J"])
        .arg(&junction)
        .arg(&destination)
        .status()
        .unwrap();
    assert!(status.success());

    let replies = run_server(
        &junction.join("missing").join("bridge"),
        "1000",
        &[tool_call(1, "list_instances", &json!({}))],
    );
    fs::remove_dir(&junction).unwrap();
    assert_eq!(replies[0]["result"]["isError"], true, "{replies:?}");
    assert!(!destination.join("missing").exists());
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

fn reply_to_request(spool: &Path, expected: &str, body: &str) {
    send_bridge_response(spool, expected, &format!("ok\n{body}"));
}

fn send_bridge_response(spool: &Path, expected: &str, response: &str) {
    let started = Instant::now();
    assert!(
        send_bridge_response_while(spool, expected, response, || started.elapsed()
            < Duration::from_secs(3)),
        "missing request {expected:?} in {}",
        spool.display()
    );
}

fn send_bridge_response_while(
    spool: &Path,
    expected: &str,
    response: &str,
    waiting: impl Fn() -> bool,
) -> bool {
    while waiting() {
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
                    return true;
                }
            }
        }
        thread::sleep(Duration::from_millis(5));
    }
    false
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
        #[cfg(not(windows))]
        fs::create_dir(&path).unwrap();
        #[cfg(windows)]
        {
            let replies = run_server(&path, "1000", &[tool_call(1, "list_instances", &json!({}))]);
            assert_eq!(
                replies[0]["result"]["structuredContent"]["instances"],
                json!([])
            );
            assert!(path.is_dir());
        }
        Self(path)
    }
}

impl Drop for TemporaryDirectory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
