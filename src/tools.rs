use std::collections::HashMap;
use std::fmt::Write;
use std::sync::LazyLock;

use jsonschema::Validator;
use serde_json::{Map, Value, json};

use crate::bridge::{Bridge, EDIT_OUTCOME_UNCERTAIN};

mod schema;

const LEGACY_TOOLS_JSON: &str = include_str!("../schemas/legacy-tools.json");
const MAX_NOTES: usize = 1024;

static LEGACY_SCHEMAS: LazyLock<Vec<Value>> = LazyLock::new(|| {
    serde_json::from_str(LEGACY_TOOLS_JSON).expect("Invalid embedded legacy tool records")
});

static LEGACY_OUTPUT_VALIDATORS: LazyLock<HashMap<String, Validator>> = LazyLock::new(|| {
    LEGACY_SCHEMAS
        .iter()
        .map(|schema| {
            let name = schema["name"]
                .as_str()
                .expect("Legacy tool must declare a name");
            let output_schema = schema
                .get("outputSchema")
                .expect("Legacy tool must declare an output schema");
            let output = jsonschema::draft202012::new(output_schema)
                .expect("Invalid embedded legacy output schema");
            (name.to_owned(), output)
        })
        .collect()
});

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ToolDomain {
    Generic,
    Preference,
    Artifact,
}

/// The internal result of one tool call.
///
/// The MCP layer is the only place that decides how a domain outcome maps to
/// JSON-RPC. Keeping the variants explicit prevents a legacy application field
/// named `error` or `status` from being mistaken for a protocol failure.
#[derive(Debug)]
pub enum ToolOutcome {
    /// Existing successful result: `structuredContent` plus a text mirror.
    Success(Value),
    /// Existing generic tool failure: `isError: true` and one text item.
    Failure(String),
    /// A typed domain rejection that happened before dispatch. The complete
    /// typed payload is retained as `structuredContent`.
    Rejected { payload: Value, message: String },
    /// A started write whose effect is uncertain. This is a successful MCP
    /// result so clients can inspect the retained acknowledgement/readback.
    Uncertain(Value),
}

impl ToolOutcome {
    pub fn from_legacy(result: Result<Value, String>) -> Self {
        match result {
            Ok(value) => Self::Success(value),
            Err(message) => Self::Failure(message),
        }
    }

    pub fn success(value: Value) -> Self {
        Self::Success(value)
    }

    pub fn failure(message: impl Into<String>) -> Self {
        Self::Failure(message.into())
    }

    pub fn rejected(payload: Value, message: impl Into<String>) -> Self {
        Self::Rejected {
            payload,
            message: message.into(),
        }
    }

    pub fn uncertain(payload: Value) -> Self {
        Self::Uncertain(payload)
    }
}

#[derive(Clone, Copy)]
pub struct Tool(ToolKind);

#[derive(Clone, Copy)]
enum ToolKind {
    Legacy(LegacyTool),
    Schema(&'static schema::SchemaTool),
}

#[derive(Clone, Copy)]
enum LegacyTool {
    ProjectName,
    InspectTracks,
    CreateMidiItem,
    CreateMidiNotes,
}

const LEGACY_TOOLS: [LegacyTool; 4] = [
    LegacyTool::ProjectName,
    LegacyTool::InspectTracks,
    LegacyTool::CreateMidiItem,
    LegacyTool::CreateMidiNotes,
];

pub(crate) fn maintain_artifacts(bridge: &Bridge) {
    schema::maintain_artifacts(bridge);
}

pub(crate) fn maintain_artifacts_at_force(root: &std::path::Path) {
    schema::maintain_artifacts_at_force(root);
}

pub fn list() -> Vec<Value> {
    LEGACY_SCHEMAS
        .iter()
        .cloned()
        .chain(schema::tools().iter().map(|tool| tool.schema().clone()))
        .collect()
}

impl Tool {
    pub fn find(name: &str) -> Option<Self> {
        LEGACY_TOOLS
            .into_iter()
            .find(|tool| tool.name() == name)
            .map(ToolKind::Legacy)
            .or_else(|| {
                schema::tools()
                    .iter()
                    .find(|tool| tool.name() == name)
                    .map(ToolKind::Schema)
            })
            .map(Self)
    }

    pub fn call(self, arguments: &Value, bridge: &Bridge) -> ToolOutcome {
        match self.0 {
            ToolKind::Legacy(tool) => {
                let mut arguments = arguments
                    .as_object()
                    .expect("MCP arguments must be an object")
                    .clone();
                let target = arguments.remove("target");
                if let Some(target) = &target {
                    if let Err(error) = validate_target(target) {
                        return ToolOutcome::failure(error);
                    }
                }
                ToolOutcome::from_legacy(tool.call(&arguments, bridge, target.as_ref()))
            }
            ToolKind::Schema(tool) => tool.call(arguments, bridge),
        }
    }

    pub(super) fn prepare_edit_step(step: &Value) -> Result<Value, String> {
        let name = step["tool"].as_str().ok_or("Expected an edit tool name")?;
        if edit_group_excluded(name) {
            return Err(
                "Edit requests cannot contain request-management, preference or artifact tools"
                    .into(),
            );
        }
        let tool = Self::find(name).ok_or_else(|| format!("Unknown edit tool {name}"))?;
        let arguments = step["arguments"]
            .as_object()
            .ok_or("Expected edit step arguments object")?;
        if arguments.contains_key("target") {
            return Err("Edit steps inherit the request target".into());
        }
        let mut prepared = step.clone();
        match tool.0 {
            ToolKind::Legacy(tool) => {
                if !tool.mutating() {
                    return Err("Edit steps must use mutating tools".into());
                }
                prepared["namespace"] = json!("legacy");
                prepared["legacy_request"] = json!(tool.build_request(arguments)?);
            }
            ToolKind::Schema(tool) => {
                if tool.schema()["annotations"]["readOnlyHint"] == true {
                    return Err("Edit steps must use mutating tools".into());
                }
                let mut validation_arguments = Value::Object(arguments.clone());
                let required = tool.schema()["inputSchema"]["required"].as_array();
                let project_revision = !matches!(name, "edit_midi_events" | "replace_midi_raw");
                if project_revision
                    && !arguments.contains_key("expected_revision")
                    && required
                        .is_some_and(|fields| fields.iter().any(|v| v == "expected_revision"))
                {
                    validation_arguments["expected_revision"] = json!("provided-by-edit-request");
                }
                tool.validate_arguments(&validation_arguments)?;
                prepared["namespace"] = json!(tool.namespace());
            }
        }
        Ok(prepared)
    }
}

impl LegacyTool {
    fn name(self) -> &'static str {
        match self {
            Self::ProjectName => "get_project_name",
            Self::InspectTracks => "inspect_tracks",
            Self::CreateMidiItem => "create_midi_item",
            Self::CreateMidiNotes => "create_midi_notes",
        }
    }

    fn mutating(self) -> bool {
        matches!(self, Self::CreateMidiItem | Self::CreateMidiNotes)
    }

    fn build_request(self, arguments: &Map<String, Value>) -> Result<String, String> {
        let mut request = format!("{}\n", self.name());
        match self {
            Self::ProjectName | Self::InspectTracks => {
                if !arguments.is_empty() {
                    return Err(format!("{} takes no arguments", self.name()));
                }
            }
            Self::CreateMidiItem => {
                require_fields(
                    arguments,
                    &["track_guid", "start_seconds", "length_seconds"],
                )?;
                let track = guid(arguments, "track_guid")?;
                let start = number(arguments, "start_seconds", false)?;
                let length = number(arguments, "length_seconds", true)?;
                if !(start + length).is_finite() || start + length <= start {
                    return Err("The MIDI item end must be finite and after its start.".into());
                }
                writeln!(request, "{track}\t{start}\t{length}").unwrap();
            }
            Self::CreateMidiNotes => {
                require_fields(arguments, &["item_guid", "notes"])?;
                let item = guid(arguments, "item_guid")?;
                let notes = arguments["notes"]
                    .as_array()
                    .filter(|notes| (1..=MAX_NOTES).contains(&notes.len()))
                    .ok_or_else(|| {
                        format!("notes must contain between 1 and {MAX_NOTES} entries")
                    })?;
                writeln!(request, "{item}").unwrap();
                for (index, note) in notes.iter().enumerate() {
                    write_note(&mut request, note)
                        .map_err(|error| format!("Note {}: {error}", index + 1))?;
                }
            }
        }

        Ok(request)
    }

    fn call(
        self,
        arguments: &Map<String, Value>,
        bridge: &Bridge,
        target: Option<&Value>,
    ) -> Result<Value, String> {
        let request = self.build_request(arguments)?;
        let response = if let Some(target) = target {
            let envelope = json!({"tool": "legacy_dispatch", "arguments": {"request": request}, "target": target});
            bridge.request_target(
                &format!("v013_json\n{envelope}\n"),
                self.mutating(),
                Some(target),
            )?
        } else {
            bridge.request(&request, self.mutating())?
        };
        let result = if matches!(self, Self::ProjectName) {
            // Legacy project-name calls return plain text; wrap it without
            // parsing it as JSON, then apply the published output schema.
            Ok(json!({ "name": response }))
        } else {
            parse_bridge_object(&response)
        }
        .and_then(|value| {
            self.validate_output(&value)?;
            Ok(value)
        });

        match result {
            Ok(value) => Ok(value),
            Err(message) if self.mutating() => Err(format!("{message}{EDIT_OUTCOME_UNCERTAIN}")),
            Err(message) => Err(message),
        }
    }

    fn validate_output(self, value: &Value) -> Result<(), String> {
        let validator = LEGACY_OUTPUT_VALIDATORS
            .get(self.name())
            .expect("Legacy tool must have an embedded output schema");
        validator.validate(value).map_err(|error| {
            let path = error.instance_path().as_str();
            if path.is_empty() {
                format!("Invalid result from the REAPER bridge: {}", error.masked())
            } else {
                format!(
                    "Invalid result from the REAPER bridge at {path}: {}",
                    error.masked()
                )
            }
        })
    }
}

fn target_schema() -> Value {
    json!({"type":"object", "additionalProperties":false, "properties":{
        "instance_id":{"type":"string","pattern":"^[A-Za-z0-9_-]{1,128}$"},
        "project_id":{"type":"string","minLength":1,"maxLength":512}
    }})
}

/// Target contracts are deliberately per-domain instead of relaxing the
/// existing project-instance target. Preferences are application settings and
/// must never acquire a project scope; artifact operations need both a
/// concrete instance and project (plus their separate session binding).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum TargetContract {
    LegacyProjectOrInstance,
    InstanceOnly,
    ArtifactScope,
}

fn target_schema_for(contract: TargetContract) -> Value {
    match contract {
        TargetContract::LegacyProjectOrInstance => target_schema(),
        TargetContract::InstanceOnly => json!({
            "type": "object", "additionalProperties": false,
            "properties": {
                "instance_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"}
            },
            "required": ["instance_id"]
        }),
        TargetContract::ArtifactScope => json!({
            "type": "object", "additionalProperties": false,
            "properties": {
                "instance_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                "project_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}
            },
            "required": ["instance_id", "project_id"]
        }),
    }
}

fn with_target_schema(mut schema: Value, contract: TargetContract) -> Value {
    let properties = schema["inputSchema"]["properties"]
        .as_object_mut()
        .expect("Tool schema properties must be an object");
    match contract {
        TargetContract::LegacyProjectOrInstance => {
            properties
                .entry("target")
                .or_insert_with(|| target_schema_for(contract));
        }
        TargetContract::InstanceOnly | TargetContract::ArtifactScope => {
            properties.insert("target".into(), target_schema_for(contract));
        }
    }
    if contract != TargetContract::LegacyProjectOrInstance {
        let required = schema["inputSchema"]["required"]
            .as_array_mut()
            .expect("Strict contract input schema must declare required fields");
        if !required.iter().any(|field| field == "target") {
            required.push(json!("target"));
        }
    }
    schema
}

fn edit_group_excluded(name: &str) -> bool {
    matches!(
        name,
        "apply_edit_request"
            | "get_edit_request"
            | "list_instances"
            | "set_preference"
            | "start_artifact_export"
            | "open_artifact"
            | "renew_artifact"
            | "read_artifact"
            | "release_artifact"
    )
}

fn validate_target(target: &Value) -> Result<(), String> {
    jsonschema::draft202012::new(&target_schema())
        .expect("Invalid target schema")
        .validate(target)
        .map_err(|e| format!("Invalid target: {}", e.masked()))
}

fn parse_bridge_object(response: &str) -> Result<Value, String> {
    match serde_json::from_str(response) {
        Ok(value @ Value::Object(_)) => Ok(value),
        _ => Err("Invalid JSON object from the REAPER bridge.".into()),
    }
}

fn require_fields(arguments: &Map<String, Value>, fields: &[&str]) -> Result<(), String> {
    for field in arguments.keys() {
        if !fields.contains(&field.as_str()) {
            return Err(format!("Unexpected field {field}"));
        }
    }
    for field in fields {
        if !arguments.contains_key(*field) {
            return Err(format!("Missing required field {field}"));
        }
    }
    Ok(())
}

fn guid<'a>(arguments: &'a Map<String, Value>, field: &str) -> Result<&'a str, String> {
    arguments[field]
        .as_str()
        .filter(|guid| {
            guid.len() == 38
                && guid.bytes().enumerate().all(|(index, byte)| match index {
                    0 => byte == b'{',
                    9 | 14 | 19 | 24 => byte == b'-',
                    37 => byte == b'}',
                    _ => byte.is_ascii_hexdigit(),
                })
        })
        .ok_or_else(|| format!("{field} must be a REAPER GUID enclosed in braces"))
}

fn number(arguments: &Map<String, Value>, field: &str, positive: bool) -> Result<f64, String> {
    arguments[field]
        .as_f64()
        .filter(|value| {
            value.is_finite()
                && if positive {
                    *value > 0.0
                } else {
                    *value >= 0.0
                }
        })
        .ok_or_else(|| {
            let range = if positive { "positive" } else { "nonnegative" };
            format!("{field} must be a finite {range} number")
        })
}

fn integer(arguments: &Map<String, Value>, field: &str, min: u64, max: u64) -> Result<u64, String> {
    arguments[field]
        .as_u64()
        .or_else(|| {
            arguments[field]
                .as_f64()
                .filter(|value| {
                    value.fract() == 0.0 && *value >= min as f64 && *value <= max as f64
                })
                .map(|value| value as u64)
        })
        .filter(|value| (min..=max).contains(value))
        .ok_or_else(|| format!("{field} must be an integer from {min} to {max}"))
}

fn write_note(request: &mut String, note: &Value) -> Result<(), String> {
    let note = note.as_object().ok_or("Expected a note object")?;
    require_fields(
        note,
        &[
            "pitch",
            "velocity",
            "channel",
            "start_beat",
            "duration_beats",
        ],
    )?;
    let pitch = integer(note, "pitch", 0, 127)?;
    let velocity = integer(note, "velocity", 1, 127)?;
    let channel = integer(note, "channel", 1, 16)?;
    let start = number(note, "start_beat", false)?;
    let duration = number(note, "duration_beats", true)?;
    writeln!(
        request,
        "{pitch}\t{velocity}\t{channel}\t{start:e}\t{duration:e}"
    )
    .unwrap();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const TRACK_GUID: &str = "{D49FCA96-4D05-4EDF-9811-48B52D059C16}";
    const ITEM_GUID: &str = "{A4911C1C-7BF8-489C-B1E4-D8ACE7820321}";

    #[test]
    fn every_legacy_tool_has_a_compiled_output_validator() {
        for tool in LEGACY_TOOLS {
            assert!(
                LEGACY_OUTPUT_VALIDATORS.contains_key(tool.name()),
                "{} has no output validator",
                tool.name()
            );
        }
    }

    #[test]
    fn legacy_output_validators_accept_published_shapes() {
        let positives = [
            (LegacyTool::ProjectName, json!({"name": "project.rpp"})),
            (
                LegacyTool::InspectTracks,
                json!({"tracks": [{"index": 1, "name": "Track", "track_guid": TRACK_GUID}]}),
            ),
            (
                LegacyTool::CreateMidiItem,
                json!({
                    "item_guid": ITEM_GUID, "track_guid": TRACK_GUID,
                    "start_seconds": 0, "length_seconds": 1
                }),
            ),
            (
                LegacyTool::CreateMidiNotes,
                json!({"item_guid": ITEM_GUID, "inserted_count": 1}),
            ),
        ];
        for (tool, value) in positives {
            assert!(
                tool.validate_output(&value).is_ok(),
                "{} rejected {value}",
                tool.name()
            );
        }
    }

    #[test]
    fn legacy_output_validators_reject_schema_invalid_shapes() {
        assert!(
            LegacyTool::InspectTracks
                .validate_output(&json!({"tracks": "not-an-array"}))
                .is_err()
        );
        assert!(
            LegacyTool::CreateMidiItem
                .validate_output(&json!({}))
                .is_err()
        );
        assert!(
            LegacyTool::CreateMidiNotes
                .validate_output(&json!({"item_guid": ITEM_GUID, "inserted_count": 0}))
                .is_err()
        );
    }
}
