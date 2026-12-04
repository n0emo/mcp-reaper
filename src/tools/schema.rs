use std::sync::LazyLock;

use jsonschema::Validator;
use serde_json::{Value, json};

use super::parse_bridge_object;
use crate::bridge::{Bridge, EDIT_OUTCOME_UNCERTAIN};

const MIDI_TOOLS_JSON: &str = include_str!("../../schemas/midi-tools.json");
const MAX_REQUEST_BYTES: usize = 1024 * 1024;

static TOOLS: LazyLock<Vec<SchemaTool>> = LazyLock::new(|| {
    let schemas: Vec<Value> =
        serde_json::from_str(MIDI_TOOLS_JSON).expect("Invalid embedded tool records");
    let tracks: Vec<Value> = serde_json::from_str(include_str!("../../schemas/track-tools.json"))
        .expect("Invalid embedded track tool records");
    let execution: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/execution-tools.json"))
            .expect("Invalid embedded execution tool records");
    schemas
        .into_iter()
        .map(|schema| SchemaTool::new(schema, "midi_json"))
        .chain(
            tracks
                .into_iter()
                .map(|schema| SchemaTool::new(schema, "track_json")),
        )
        .chain(
            execution
                .into_iter()
                .map(|schema| SchemaTool::new(schema, "execution_json")),
        )
        .collect()
});

pub(super) struct SchemaTool {
    schema: Value,
    input: Validator,
    output: Validator,
    namespace: &'static str,
}

pub(super) fn tools() -> &'static [SchemaTool] {
    &TOOLS
}

impl SchemaTool {
    pub(super) fn new(schema: Value, namespace: &'static str) -> Self {
        let compile = |key| {
            jsonschema::draft202012::new(&schema[key])
                .unwrap_or_else(|error| panic!("Invalid embedded {key}: {error}"))
        };
        Self {
            input: compile("inputSchema"),
            output: compile("outputSchema"),
            schema,
            namespace,
        }
    }

    pub(super) fn name(&self) -> &str {
        self.schema["name"]
            .as_str()
            .expect("Embedded tool must have a name")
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
        let request = format!("{}\n{envelope}\n", self.namespace);
        if request.len() > MAX_REQUEST_BYTES {
            return Err("Request exceeds the REAPER bridge size limit.".into());
        }

        let read_only = self.schema["annotations"]["readOnlyHint"]
            .as_bool()
            .expect("Embedded tool must declare readOnlyHint");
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
