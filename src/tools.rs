use std::fmt::Write;

use serde_json::{Map, Value, json};

use crate::bridge::Bridge;

mod schema;

const MAX_NOTES: usize = 1024;
const GUID_PATTERN: &str =
    r"^\{[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\}$";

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

pub fn list() -> Vec<Value> {
    LEGACY_TOOLS
        .into_iter()
        .map(LegacyTool::schema)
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

    pub fn call(self, arguments: &Value, bridge: &Bridge) -> Result<Value, String> {
        match self.0 {
            ToolKind::Legacy(tool) => {
                let mut arguments = arguments
                    .as_object()
                    .expect("MCP arguments must be an object")
                    .clone();
                let target = arguments.remove("target");
                if let Some(target) = &target {
                    validate_target(target)?;
                }
                tool.call(&arguments, bridge, target.as_ref())
            }
            ToolKind::Schema(tool) => tool.call(arguments, bridge),
        }
    }

    pub(super) fn prepare_edit_step(step: &Value) -> Result<Value, String> {
        let name = step["tool"].as_str().ok_or("Expected an edit tool name")?;
        if matches!(
            name,
            "apply_edit_request" | "get_edit_request" | "list_instances"
        ) {
            return Err("Edit requests cannot contain request-management tools".into());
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

    fn schema(self) -> Value {
        let guid = json!({"type": "string", "pattern": GUID_PATTERN});
        let seconds = json!({"type": "number", "minimum": 0, "x-unit": "seconds"});
        let duration = json!({"type": "number", "exclusiveMinimum": 0, "x-unit": "seconds"});
        let (description, apis, input, output) = match self {
            Self::ProjectName => (
                "Get the name of the current REAPER project as reported by REAPER.",
                json!(["reaper.GetProjectName"]),
                json!({}),
                json!({"name": {"type": "string"}}),
            ),
            Self::InspectTracks => (
                "List regular tracks in the active REAPER project in project order.",
                json!([
                    "reaper.GetTrack",
                    "reaper.GetTrackGUID",
                    "reaper.GetTrackName"
                ]),
                json!({}),
                json!({"tracks": {"type": "array", "items": object_schema(json!({
                    "track_guid": guid, "name": {"type": "string"},
                    "index": {"type": "integer", "minimum": 1, "x-unit": "one_based_index"}
                }))}}),
            ),
            Self::CreateMidiItem => (
                "Add an empty MIDI item to a track in the active REAPER project. Position and length are in seconds.",
                json!(["reaper.CreateNewMIDIItemInProj"]),
                json!({"track_guid": guid, "start_seconds": seconds, "length_seconds": duration}),
                json!({"item_guid": guid, "track_guid": guid, "start_seconds": seconds, "length_seconds": duration}),
            ),
            Self::CreateMidiNotes => (
                "Add notes to an item's active MIDI take. Times are quarter notes relative to the item start. All notes must fit inside the item.",
                json!([
                    "reaper.TimeMap2_timeToQN",
                    "reaper.MIDI_GetPPQPosFromProjQN",
                    "reaper.MIDI_InsertNote",
                    "reaper.MIDI_Sort"
                ]),
                json!({"item_guid": guid, "notes": {
                    "type": "array", "minItems": 1, "maxItems": MAX_NOTES,
                    "items": object_schema(json!({
                        "pitch": {"type": "integer", "minimum": 0, "maximum": 127, "x-unit": "midi_note_number"},
                        "velocity": {"type": "integer", "minimum": 1, "maximum": 127, "x-unit": "midi_velocity"},
                        "channel": {"type": "integer", "minimum": 1, "maximum": 16, "x-unit": "midi_channel_1_based"},
                        "start_beat": {"type": "number", "minimum": 0, "x-unit": "quarter_notes"},
                        "duration_beats": {"type": "number", "exclusiveMinimum": 0, "x-unit": "quarter_notes"}
                    }))
                }}),
                json!({"item_guid": guid, "inserted_count": {
                    "type": "integer", "minimum": 1, "maximum": MAX_NOTES, "x-unit": "count"
                }}),
            ),
        };
        let mut input = object_schema(input);
        input["x-reaper-apis"] = apis;
        with_target_schema(json!({
            "name": self.name(),
            "description": description,
            "inputSchema": input,
            "outputSchema": object_schema(output),
            "annotations": {
                "readOnlyHint": !self.mutating(),
                "destructiveHint": false,
                "idempotentHint": !self.mutating(),
                "openWorldHint": false
            }
        }))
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
        if matches!(self, Self::ProjectName) {
            return Ok(json!({ "name": response }));
        }

        parse_bridge_object(&response)
    }
}

fn target_schema() -> Value {
    json!({"type":"object", "additionalProperties":false, "properties":{
        "instance_id":{"type":"string","pattern":"^[A-Za-z0-9_-]{1,128}$"},
        "project_id":{"type":"string","minLength":1,"maxLength":512}
    }})
}

fn with_target_schema(mut schema: Value) -> Value {
    schema["inputSchema"]["properties"]
        .as_object_mut()
        .expect("Tool schema properties must be an object")
        .entry("target")
        .or_insert_with(target_schema);
    schema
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

fn object_schema(properties: Value) -> Value {
    let required: Vec<_> = properties.as_object().unwrap().keys().collect();
    json!({
        "type": "object", "properties": properties, "required": required,
        "additionalProperties": false
    })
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
