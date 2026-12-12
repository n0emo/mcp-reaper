use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

const ARTIFACT_TOOLS: &str = include_str!("../../../schemas/artifact-tools.json");
const PREFERENCE_TOOLS: &str = include_str!("../../../schemas/preference-tools.json");
const LEGACY_TOOLS: &str = include_str!("../../../schemas/legacy-tools.json");
const ARTIFACT_NAMES: [&str; 5] = [
    "start_artifact_export",
    "open_artifact",
    "renew_artifact",
    "read_artifact",
    "release_artifact",
];
const PREFERENCE_NAMES: [&str; 3] = ["list_preferences", "get_preference", "set_preference"];
const LEGACY_NAMES: [&str; 4] = [
    "get_project_name",
    "inspect_tracks",
    "create_midi_item",
    "create_midi_notes",
];

fn published_tools() -> Vec<Value> {
    let mut tools: Vec<Value> = serde_json::from_str(LEGACY_TOOLS).unwrap();
    tools.extend(serde_json::from_str::<Vec<Value>>(ARTIFACT_TOOLS).unwrap());
    tools.extend(serde_json::from_str::<Vec<Value>>(PREFERENCE_TOOLS).unwrap());
    tools
}

fn assert_no_references(value: &Value, location: &str) {
    match value {
        Value::Object(object) => {
            assert!(
                !object.contains_key("$ref"),
                "{location} contains an unresolved `$ref`"
            );
            for (key, child) in object {
                assert_no_references(child, &format!("{location}/{key}"));
            }
        }
        Value::Array(items) => {
            for (index, child) in items.iter().enumerate() {
                assert_no_references(child, &format!("{location}/{index}"));
            }
        }
        _ => {}
    }
}

fn raw_tools(spool: &Path) -> Vec<Value> {
    let mut server = Command::new(env!("CARGO_BIN_EXE_mcp-reaper"))
        .arg("--bridge-dir")
        .arg(spool)
        .args(["--timeout-ms", "100"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = server.stdin.take().unwrap();
    writeln!(
        input,
        "{}",
        json!({"jsonrpc":"2.0","id":1,"method":"tools/list"})
    )
    .unwrap();
    drop(input);
    let output = server.wait_with_output().unwrap();
    assert!(output.status.success());
    let responses: Vec<Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(responses.len(), 1);
    responses[0]["result"]["tools"].as_array().unwrap().clone()
}

fn descriptor<'a>(tools: &'a [Value], name: &str) -> &'a Value {
    tools
        .iter()
        .find(|tool| tool["name"] == name)
        .unwrap_or_else(|| panic!("tools/list is missing {name}"))
}

#[test]
fn raw_tools_list_descriptors_match_published_artifact_preference_and_legacy_files() {
    let directory = TemporaryDirectory::new();
    let actual = raw_tools(&directory.0.join("spool"));
    let published = published_tools();

    let first_names: Vec<_> = actual
        .iter()
        .take(LEGACY_NAMES.len())
        .map(|tool| tool["name"].as_str().unwrap())
        .collect();
    assert_eq!(
        first_names, LEGACY_NAMES,
        "legacy descriptors must remain first and keep their published order"
    );

    for name in ARTIFACT_NAMES
        .into_iter()
        .chain(PREFERENCE_NAMES)
        .chain(LEGACY_NAMES)
    {
        let expected = descriptor(&published, name);
        let observed = descriptor(&actual, name);
        for field in ["name", "description", "annotations"] {
            assert_eq!(
                observed[field], expected[field],
                "{name}: raw tools/list field `{field}` differs from the published file"
            );
        }
        for field in ["inputSchema", "outputSchema"] {
            assert_eq!(
                observed[field], expected[field],
                "{name}: raw tools/list `{field}` differs from the published file; \
                 the server must publish the file descriptor without runtime schema repair"
            );
        }
    }
}

#[test]
fn artifact_descriptors_require_scope_and_publish_only_the_normalized_job_identity() {
    let tools: Vec<Value> = serde_json::from_str(ARTIFACT_TOOLS).unwrap();
    assert_eq!(tools.len(), ARTIFACT_NAMES.len());

    for tool in &tools {
        let name = tool["name"].as_str().unwrap();
        let input = &tool["inputSchema"];
        let output = &tool["outputSchema"];
        assert_no_references(input, name);
        assert_no_references(output, name);
        assert_eq!(input["type"], "object", "{name} input root type");
        assert!(input["properties"].is_object(), "{name} input properties");
        assert_eq!(output["type"], "object", "{name} output root type");
        assert_eq!(
            input["properties"]["target"],
            json!({
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "instance_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                    "project_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}
                },
                "required": ["instance_id", "project_id"]
            }),
            "{name} target contract"
        );
        let required = input["required"].as_array().unwrap();
        for field in ["target", "expected_session_id"] {
            assert!(
                required.contains(&json!(field)),
                "{name} does not require {field}"
            );
        }
        jsonschema::draft202012::new(input).unwrap();
        jsonschema::draft202012::new(output).unwrap();
    }

    let start = tools
        .iter()
        .find(|tool| tool["name"] == "start_artifact_export")
        .unwrap();
    assert_eq!(
        start["outputSchema"],
        json!({
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "pattern": "^[0-9a-f]{32}-[0-9a-f]{32}$"}
            },
            "required": ["job_id"],
            "additionalProperties": false
        }),
        "start_artifact_export must publish the normalized job identity only"
    );
    let output = jsonschema::draft202012::new(&start["outputSchema"]).unwrap();
    assert!(output.is_valid(&json!({"job_id": format!("{}-{}", "a".repeat(32), "b".repeat(32))})));
    assert!(
        !output.is_valid(&json!({
            "job_id": format!("{}-{}", "a".repeat(32), "b".repeat(32)),
            "job": {}
        })),
        "start_artifact_export output schema must reject the old job envelope"
    );
}

#[test]
fn export_deadline_agrees_in_the_wire_and_planned_contracts() {
    let temp = TemporaryDirectory::new();
    let tools = raw_tools(&temp.0.join("spool"));
    let wire =
        jsonschema::draft202012::new(&descriptor(&tools, "start_artifact_export")["inputSchema"])
            .unwrap();
    let artifact: Value = serde_json::from_str(include_str!(
        "../../../schemas/planned/artifacts/artifact.schema.json"
    ))
    .unwrap();
    let operations: Value = serde_json::from_str(include_str!(
        "../../../schemas/planned/artifacts/operations.schema.json"
    ))
    .unwrap();
    let artifact_uri = artifact["$id"].as_str().unwrap().to_owned();
    let operations_uri = operations["$id"].as_str().unwrap().to_owned();
    let registry = jsonschema::Registry::new()
        .add(artifact_uri, artifact)
        .unwrap()
        .add(&operations_uri, operations)
        .unwrap()
        .prepare()
        .unwrap();
    let planned = jsonschema::draft202012::options()
        .offline()
        .with_registry(&registry)
        .build(&json!({"$ref": format!("{operations_uri}#/$defs/start_artifact_exportRequest")}))
        .unwrap();
    let original = json!({
        "target": {"instance_id": "a".repeat(32), "project_id": "b".repeat(32)},
        "expected_session_id": "c".repeat(32),
        "request_id": "d".repeat(32),
        "expected_revision": "revision",
        "source": {"kind": "midi", "take_guid": "{31B38869-A542-4621-BFDB-278A9C5E6CCA}"}
    });
    for (deadline, valid) in [
        (None, true),
        (Some(json!(0.001)), true),
        (Some(json!(600)), true),
        (Some(json!(0)), false),
        (Some(json!(-1)), false),
        (Some(json!(600.001)), false),
        (Some(json!("600")), false),
        (Some(Value::Null), false),
    ] {
        let mut arguments = original.clone();
        if let Some(deadline) = deadline {
            arguments["deadline_seconds"] = deadline;
        }
        assert_eq!(wire.is_valid(&arguments), valid, "wire: {arguments}");
        let request = json!({"operation": "start_artifact_export", "arguments": arguments});
        assert_eq!(planned.is_valid(&request), valid, "planned: {request}");
    }

    let mut extra = original.clone();
    extra["undocumented"] = Value::Bool(true);
    let mut unscoped = original;
    unscoped["target"]
        .as_object_mut()
        .unwrap()
        .remove("project_id");
    for arguments in [extra, unscoped] {
        assert!(!wire.is_valid(&arguments), "wire: {arguments}");
        let request = json!({"operation": "start_artifact_export", "arguments": arguments});
        assert!(!planned.is_valid(&request), "planned: {request}");
    }
}

#[test]
fn preference_descriptors_use_a_canonical_object_root_with_oneof_outcomes() {
    let tools: Vec<Value> = serde_json::from_str(PREFERENCE_TOOLS).unwrap();
    assert_eq!(tools.len(), PREFERENCE_NAMES.len());

    for tool in &tools {
        let name = tool["name"].as_str().unwrap();
        let input = &tool["inputSchema"];
        let output = &tool["outputSchema"];
        assert_no_references(input, name);
        assert_no_references(output, name);
        assert_eq!(input["type"], "object", "{name} input root type");
        assert!(input["properties"].is_object(), "{name} input properties");
        assert_eq!(output["type"], "object", "{name} output root type");
        assert!(output["oneOf"].is_array(), "{name} output must use oneOf");
        assert!(
            input["required"]
                .as_array()
                .unwrap()
                .contains(&json!("target")),
            "{name} must require target"
        );
        assert_eq!(
            input["properties"]["target"],
            json!({
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "instance_id": {
                        "type": "string", "minLength": 1, "maxLength": 128,
                        "pattern": "^[A-Za-z0-9_-]+$"
                    }
                },
                "required": ["instance_id"]
            }),
            "{name} target contract"
        );
        jsonschema::draft202012::new(input).unwrap();
        jsonschema::draft202012::new(output).unwrap();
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
            "mcp-reaper-public-contracts-{}-{nonce}-{id}",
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
