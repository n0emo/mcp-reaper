use std::sync::LazyLock;

use jsonschema::Validator;
use serde_json::{Value, json};

use super::parse_bridge_object;
use crate::bridge::{Bridge, EDIT_OUTCOME_UNCERTAIN};

const MIDI_TOOLS_JSON: &str = include_str!("../../schemas/midi-tools.json");
const MAX_REQUEST_BYTES: usize = 1024 * 1024;

static MIDI_TOOLS: LazyLock<Vec<MidiTool>> = LazyLock::new(|| {
    let schemas: Vec<Value> =
        serde_json::from_str(MIDI_TOOLS_JSON).expect("Invalid embedded MIDI tool records");
    schemas.into_iter().map(MidiTool::new).collect()
});

pub(super) struct MidiTool {
    schema: Value,
    input: Validator,
    output: Validator,
}

pub(super) fn tools() -> &'static [MidiTool] {
    &MIDI_TOOLS
}

impl MidiTool {
    fn new(schema: Value) -> Self {
        let compile = |key| {
            jsonschema::draft202012::new(&schema[key])
                .unwrap_or_else(|error| panic!("Invalid embedded MIDI {key}: {error}"))
        };
        Self {
            input: compile("inputSchema"),
            output: compile("outputSchema"),
            schema,
        }
    }

    pub(super) fn name(&self) -> &str {
        self.schema["name"]
            .as_str()
            .expect("Embedded MIDI tool must have a name")
    }

    pub(super) fn schema(&self) -> &Value {
        &self.schema
    }

    pub(super) fn call(&self, arguments: &Value, bridge: &Bridge) -> Result<Value, String> {
        self.input.validate(arguments).map_err(|error| {
            format!(
                "Invalid arguments{}: {}",
                error_location(&error),
                error.masked()
            )
        })?;

        let envelope = json!({ "tool": self.name(), "arguments": arguments });
        let request = format!("midi_json\n{envelope}\n");
        if request.len() > MAX_REQUEST_BYTES {
            return Err("MIDI request exceeds the REAPER bridge size limit.".into());
        }

        let read_only = self.schema["annotations"]["readOnlyHint"]
            .as_bool()
            .expect("Embedded MIDI tool must declare readOnlyHint");
        let response = bridge.request(&request, !read_only)?;
        let parsed = parse_bridge_object(&response).and_then(|value| {
            self.output.validate(&value).map_err(|error| {
                format!(
                    "Invalid result from the REAPER bridge{}: {}",
                    error_location(&error),
                    error.masked()
                )
            })?;
            Ok(value)
        });
        parsed.map_err(|mut error| {
            if !read_only {
                error.push_str(EDIT_OUTCOME_UNCERTAIN);
            }
            error
        })
    }
}

fn error_location(error: &jsonschema::ValidationError<'_>) -> String {
    let path = error.instance_path().as_str();
    if path.is_empty() {
        String::new()
    } else {
        format!(" at {path}")
    }
}
