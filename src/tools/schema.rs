use std::sync::LazyLock;

use jsonschema::Validator;
use serde_json::{Value, json};

use super::{Tool, parse_bridge_object, with_target_schema};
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
    let runtime: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/runtime-tools.json"))
            .expect("Invalid embedded runtime tool records");
    let timeline: Vec<Value> = serde_json::from_str(include_str!("../../schemas/v013-tools.json"))
        .expect("Invalid embedded project tool records");
    let workflows: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/workflow-tools.json"))
            .expect("Invalid embedded workflow tool records");
    let discovery: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/discovery-tools.json"))
            .expect("Invalid embedded discovery tool records");
    let native_scripts: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/native-script-tools.json"))
            .expect("Invalid embedded native script tool records");
    let release_tools: Vec<Value> =
        serde_json::from_str(include_str!("../../schemas/v015-tools.json"))
            .expect("Invalid embedded v0.1.5 tool records");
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
        .chain(
            runtime
                .into_iter()
                .chain(timeline)
                .chain(workflows)
                .chain(discovery)
                .chain(native_scripts)
                .chain(release_tools)
                .map(|schema| SchemaTool::new(schema, "v013_json")),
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
        let schema = with_target_schema(schema);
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

    pub(super) fn namespace(&self) -> &str {
        self.namespace
    }

    pub(super) fn validate_arguments(&self, arguments: &Value) -> Result<(), String> {
        self.input.validate(arguments).map_err(|error| {
            format!(
                "Invalid arguments{}: {}",
                error_location(&error),
                error.masked()
            )
        })
    }

    pub(super) fn call(&self, arguments: &Value, bridge: &Bridge) -> Result<Value, String> {
        self.validate_arguments(arguments)?;

        let local_result = match self.name() {
            "list_instances" => Some(bridge.list_instances()?),
            "compare_api_inventories" => Some(crate::inventory::compare(
                bridge,
                arguments,
                arguments.get("target"),
            )?),
            _ => None,
        };
        if let Some(result) = local_result {
            self.output
                .validate(&result)
                .map_err(|e| format!("Invalid local tool result: {}", e.masked()))?;
            return Ok(result);
        }
        let mut arguments = arguments.clone();
        if self.name() == "apply_edit_request" {
            let steps = arguments["steps"].as_array().unwrap();
            let prepared = steps
                .iter()
                .enumerate()
                .map(|(index, step)| {
                    Tool::prepare_edit_step(step)
                        .map_err(|error| format!("Edit step {}: {error}", index + 1))
                })
                .collect::<Result<Vec<_>, _>>()?;
            arguments["steps"] = Value::Array(prepared);
        }
        let target = arguments.as_object_mut().unwrap().remove("target");
        let mut envelope = json!({ "tool": self.name(), "arguments": arguments });
        if let Some(target) = &target {
            envelope["target"] = target.clone();
        }
        let request = format!("{}\n{envelope}\n", self.namespace);
        if request.len() > MAX_REQUEST_BYTES {
            return Err("Request exceeds the REAPER bridge size limit.".into());
        }

        let read_only = self.schema["annotations"]["readOnlyHint"]
            .as_bool()
            .expect("Embedded tool must declare readOnlyHint");
        let response = bridge.request_target(&request, !read_only, target.as_ref())?;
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
