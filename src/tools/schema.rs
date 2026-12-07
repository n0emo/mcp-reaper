use std::collections::BTreeSet;
#[cfg(not(windows))]
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

use jsonschema::Validator;
use serde_json::{Value, json};

use super::{
    TargetContract, Tool, ToolDomain, ToolOutcome, parse_bridge_object, with_target_schema,
};
use crate::artifacts::{ArtifactError, Owner};
use crate::bridge::{Bridge, EDIT_OUTCOME_UNCERTAIN};

const MIDI_TOOLS_JSON: &str = include_str!("../../schemas/midi-tools.json");
const MAX_REQUEST_BYTES: usize = 1024 * 1024;
const MAX_INSTANCE_PROBES_PER_PASS: usize = 32;
const EXECUTE_LUA_TIMEOUT_MAX_MS: u64 = 60_000;
const EXECUTE_LUA_TIMEOUT_UNCERTAIN: &str = " The Lua execution outcome is unknown: the chunk may have run, may still be running, or may have changed the project or external state. Inspect the affected state before retrying. For cooperative work that yields between slices, use start_lua_job; a blocked native call still cannot be interrupted.";
const MAX_EVIDENCE_UNIX_MS: u64 = 9_007_199_254_740_991;
const MAX_REGISTRY_RECORD_BYTES: u64 = 16 * 1024;
const MAX_REQUEST_RECORD_BYTES: u64 = 16 * 1024;
const MAX_CONTROL_RECORD_BYTES: u64 = 64 * 1024;
const MAX_JOB_RECORD_BYTES: u64 = 2 * 1024 * 1024;
const ARTIFACT_ERROR_CODES: [&str; 14] = [
    "invalid_request",
    "unavailable",
    "range",
    "limit",
    "quota",
    "path_denied",
    "source_changed",
    "worker_unavailable",
    "worker_lost",
    "deadline",
    "cancelled",
    "io",
    "corrupt",
    "unsupported_format",
];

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
        .map(|schema| SchemaTool::generic(schema, "midi_json"))
        .chain(
            tracks
                .into_iter()
                .map(|schema| SchemaTool::generic(schema, "track_json")),
        )
        .chain(
            execution
                .into_iter()
                .map(|schema| SchemaTool::generic(schema, "execution_json")),
        )
        .chain(
            runtime
                .into_iter()
                .chain(timeline)
                .chain(workflows)
                .chain(discovery)
                .chain(native_scripts)
                .chain(release_tools)
                .map(|schema| SchemaTool::generic(schema, "v013_json")),
        )
        .chain(preference_tools())
        .chain(artifact_tools())
        .collect()
});

pub(super) struct SchemaTool {
    schema: Value,
    input: Validator,
    output: Validator,
    namespace: &'static str,
    domain: ToolDomain,
    target_contract: TargetContract,
}

pub(super) fn tools() -> &'static [SchemaTool] {
    &TOOLS
}

impl SchemaTool {
    pub(super) fn generic(schema: Value, namespace: &'static str) -> Self {
        Self::new(
            schema,
            namespace,
            ToolDomain::Generic,
            TargetContract::LegacyProjectOrInstance,
        )
    }

    /// Register a fully materialized canonical public descriptor verbatim.
    pub(super) fn canonical(
        schema: Value,
        namespace: &'static str,
        domain: ToolDomain,
        target: TargetContract,
    ) -> Self {
        Self::compile(schema, namespace, domain, target)
    }

    pub(super) fn new(
        schema: Value,
        namespace: &'static str,
        domain: ToolDomain,
        target: TargetContract,
    ) -> Self {
        let schema = with_target_schema(schema, target);
        Self::compile(schema, namespace, domain, target)
    }

    fn compile(
        schema: Value,
        namespace: &'static str,
        domain: ToolDomain,
        target_contract: TargetContract,
    ) -> Self {
        let compile = |key| {
            jsonschema::draft202012::new(&schema[key])
                .unwrap_or_else(|error| panic!("Invalid embedded {key}: {error}"))
        };
        Self {
            input: compile("inputSchema"),
            output: compile("outputSchema"),
            schema,
            namespace,
            domain,
            target_contract,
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

    fn validate_target_contract(&self, arguments: &Value) -> Result<(), String> {
        let target = arguments.get("target");
        match self.target_contract {
            TargetContract::LegacyProjectOrInstance => Ok(()),
            TargetContract::InstanceOnly => {
                let target = target
                    .and_then(Value::as_object)
                    .ok_or("Invalid arguments: preference tools require target.instance_id")?;
                let instance = target
                    .get("instance_id")
                    .and_then(Value::as_str)
                    .ok_or("Invalid arguments: preference tools require target.instance_id")?;
                if !(1..=128).contains(&instance.len())
                    || !instance
                        .bytes()
                        .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
                {
                    return Err("Invalid arguments: target.instance_id is invalid".into());
                }
                if target.contains_key("project_id") {
                    return Err(
                        "Invalid arguments: preference targets cannot include project_id".into(),
                    );
                }
                Ok(())
            }
            TargetContract::ArtifactScope => {
                let target = target
                    .and_then(Value::as_object)
                    .ok_or("Invalid arguments: artifact tools require target")?;
                for field in ["instance_id", "project_id"] {
                    let value = target.get(field).and_then(Value::as_str).ok_or_else(|| {
                        format!("Invalid arguments: artifact target requires {field}")
                    })?;
                    if value.len() != 32
                        || !value
                            .bytes()
                            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                    {
                        return Err(format!("Invalid arguments: target.{field} is invalid"));
                    }
                }
                Ok(())
            }
        }
    }

    pub(super) fn call(&self, arguments: &Value, bridge: &Bridge) -> ToolOutcome {
        if let Err(error) = self.validate_arguments(arguments) {
            return ToolOutcome::failure(error);
        }
        if let Err(error) = self.validate_target_contract(arguments) {
            return ToolOutcome::failure(error);
        }

        let local_result = match self.name() {
            "list_instances" => Some(
                bridge.list_instances_filtered(
                    arguments
                        .get("include_stale")
                        .and_then(Value::as_bool)
                        .unwrap_or(false),
                ),
            ),
            "compare_api_inventories" => Some(crate::inventory::compare(
                bridge,
                arguments,
                arguments.get("target"),
            )),
            _ => None,
        };
        if let Some(result) = local_result {
            return match result.and_then(|result| {
                self.output
                    .validate(&result)
                    .map_err(|e| format!("Invalid local tool result: {}", e.masked()))?;
                Ok(result)
            }) {
                Ok(result) => ToolOutcome::success(result),
                Err(error) => ToolOutcome::Failure(error),
            };
        }
        let mut arguments = arguments.clone();
        let timeout = if self.name() == "execute_lua" {
            match take_execute_lua_timeout(&mut arguments) {
                Ok(timeout) => timeout,
                Err(error) => return ToolOutcome::failure(error),
            }
        } else {
            None
        };
        if self.name() == "apply_edit_request" {
            let steps = arguments["steps"].as_array().unwrap();
            let prepared = steps
                .iter()
                .enumerate()
                .map(|(index, step)| {
                    Tool::prepare_edit_step(step)
                        .map(|mut prepared| {
                            // A per-call MCP wait cannot apply to one step inside
                            // a grouped request, and the bridge handler rejects
                            // transport-only fields. Keep the step contract clean.
                            if prepared["tool"] == "execute_lua"
                                && let Some(arguments) = prepared["arguments"].as_object_mut()
                            {
                                arguments.remove("timeout_ms");
                            }
                            prepared
                        })
                        .map_err(|error| format!("Edit step {}: {error}", index + 1))
                })
                .collect::<Result<Vec<_>, _>>();
            match prepared {
                Ok(prepared) => arguments["steps"] = Value::Array(prepared),
                Err(error) => return ToolOutcome::failure(error),
            }
        }
        if self.domain == ToolDomain::Artifact && is_local_artifact_operation(self.name()) {
            return local_artifact_call(self.name(), &arguments, bridge);
        }
        let target = arguments.as_object_mut().unwrap().remove("target");
        let mut envelope = json!({ "tool": self.name(), "arguments": arguments });
        if let Some(target) = &target {
            envelope["target"] = target.clone();
        }
        let request = format!("{}\n{envelope}\n", self.namespace);
        if request.len() > MAX_REQUEST_BYTES {
            return ToolOutcome::failure("Request exceeds the REAPER bridge size limit.");
        }

        let read_only = self.schema["annotations"]["readOnlyHint"]
            .as_bool()
            .expect("Embedded tool must declare readOnlyHint");
        let response = match bridge.request_target_with_timeout(
            &request,
            !read_only,
            target.as_ref(),
            timeout,
        ) {
            Ok(response) => response,
            Err(error) => {
                if self.name() == "execute_lua" && error.contains("timed out waiting for REAPER") {
                    let error = error.strip_suffix(EDIT_OUTCOME_UNCERTAIN).unwrap_or(&error);
                    return ToolOutcome::failure(format!("{error}{EXECUTE_LUA_TIMEOUT_UNCERTAIN}"));
                }
                if self.domain == ToolDomain::Artifact {
                    if let Some(outcome) = artifact_bridge_rejection(self.name(), &error) {
                        return outcome;
                    }
                }
                return ToolOutcome::failure(error);
            }
        };
        let parsed = parse_bridge_object(&response).and_then(|value| {
            let mut value = normalize_domain_payload(self.name(), value);
            if matches!(self.name(), "get_job" | "list_jobs" | "cancel_job") {
                rewrite_job_artifacts(bridge, &mut value);
            }
            self.output.validate(&value).map_err(|error| {
                format!(
                    "Invalid result from the REAPER bridge{}: {}",
                    error_location(&error),
                    error.masked()
                )
            })?;
            Ok(value)
        });
        match parsed {
            Ok(value) => {
                if self.name() == "start_artifact_export" {
                    let job_id = value["job_id"]
                        .as_str()
                        .expect("Validated artifact start output must contain a job ID");
                    if let Err(error) =
                        sync_start_artifact_metadata(bridge, target.as_ref(), &arguments, job_id)
                    {
                        let message = format!(
                            "Artifact export job {job_id} was dispatched, but its durability is uncertain: {error}. Retry the same request_id to reconcile the existing job."
                        );
                        let message: String = message.chars().take(512).collect();
                        let payload = json!({
                            "operation": "start_artifact_export",
                            "error": {"code": "io", "message": message}
                        });
                        return ToolOutcome::rejected(payload, message);
                    }
                }
                self.domain_outcome(value)
            }
            Err(mut error) => {
                if !read_only {
                    error.push_str(EDIT_OUTCOME_UNCERTAIN);
                }
                ToolOutcome::failure(error)
            }
        }
    }

    /// Decide the result variant at the handler boundary. Only tools that
    /// declare a typed domain are inspected; every existing tool keeps the
    /// historical success mapping even when its payload happens to contain a
    /// field named `error` or `status`.
    fn domain_outcome(&self, value: Value) -> ToolOutcome {
        match self.domain {
            ToolDomain::Generic => ToolOutcome::Success(value),
            ToolDomain::Preference => preference_outcome(value),
            ToolDomain::Artifact => artifact_outcome(value),
        }
    }
}

fn preference_outcome(value: Value) -> ToolOutcome {
    match value.get("status").and_then(Value::as_str) {
        Some("rejected") => {
            let message = domain_message(&value)
                .unwrap_or("Preference request rejected.")
                .to_owned();
            ToolOutcome::rejected(value, message)
        }
        Some("uncertain") => ToolOutcome::uncertain(value),
        _ => ToolOutcome::Success(value),
    }
}

fn artifact_outcome(value: Value) -> ToolOutcome {
    if value.get("operation").is_some() && value.get("error").is_some() {
        let message = domain_message(&value)
            .unwrap_or("Artifact operation rejected.")
            .to_owned();
        ToolOutcome::rejected(value, message)
    } else {
        // A job read is an ordinary successful result even when the observed
        // job state is failed/expired/lost/cancelled.
        ToolOutcome::Success(value)
    }
}

fn domain_message(value: &Value) -> Option<&str> {
    value
        .pointer("/error/message")
        .and_then(Value::as_str)
        .filter(|message| !message.is_empty())
}

fn preference_tools() -> Vec<SchemaTool> {
    serde_json::from_str::<Vec<Value>>(include_str!("../../schemas/preference-tools.json"))
        .expect("Invalid embedded preference tool records")
        .into_iter()
        .map(|schema| {
            SchemaTool::canonical(
                schema,
                "v013_json",
                ToolDomain::Preference,
                TargetContract::InstanceOnly,
            )
        })
        .collect()
}

fn artifact_tools() -> Vec<SchemaTool> {
    serde_json::from_str::<Vec<Value>>(include_str!("../../schemas/artifact-tools.json"))
        .expect("Invalid embedded artifact tool records")
        .into_iter()
        .map(|schema| {
            SchemaTool::canonical(
                schema,
                "v013_json",
                ToolDomain::Artifact,
                TargetContract::ArtifactScope,
            )
        })
        .collect()
}

fn is_local_artifact_operation(name: &str) -> bool {
    matches!(
        name,
        "open_artifact" | "renew_artifact" | "read_artifact" | "release_artifact"
    )
}

fn normalize_domain_payload(name: &str, value: Value) -> Value {
    if name == "start_artifact_export" {
        if let Some(job_id) = value.pointer("/job/job_id").and_then(Value::as_str) {
            return json!({"job_id": job_id});
        }
    }
    value
}

/// `timeout_ms` is an MCP transport wait, not a Lua argument. Remove it before
/// dispatch and enforce the same bound as the published schema.
fn take_execute_lua_timeout(arguments: &mut Value) -> Result<Option<Duration>, String> {
    let Some(object) = arguments.as_object_mut() else {
        return Err("Invalid arguments: expected an object".into());
    };
    let Some(value) = object.remove("timeout_ms") else {
        return Ok(None);
    };
    let millis = value
        .as_u64()
        .filter(|millis| (1..=EXECUTE_LUA_TIMEOUT_MAX_MS).contains(millis))
        .ok_or_else(|| {
            format!(
                "Invalid arguments: timeout_ms must be an integer from 1 through {EXECUTE_LUA_TIMEOUT_MAX_MS}"
            )
        })?;
    Ok(Some(Duration::from_millis(millis)))
}

fn artifact_rejection_valid(payload: &Value) -> bool {
    let Some(object) = payload.as_object() else {
        return false;
    };
    object.len() == 2
        && object["operation"].as_str().is_some_and(|operation| {
            matches!(
                operation,
                "start_artifact_export"
                    | "open_artifact"
                    | "renew_artifact"
                    | "read_artifact"
                    | "release_artifact"
            )
        })
        && object["error"]["code"]
            .as_str()
            .is_some_and(|code| ARTIFACT_ERROR_CODES.contains(&code))
        && object["error"]["message"]
            .as_str()
            .is_some_and(|message| !message.is_empty() && message.chars().count() <= 512)
}

fn artifact_bridge_rejection(operation: &str, error: &str) -> Option<ToolOutcome> {
    let marker = error.find("ARTIFACT[")?;
    let rest = &error[marker + "ARTIFACT[".len()..];
    let (code, message) = rest.split_once("]:")?;
    if !ARTIFACT_ERROR_CODES.contains(&code) {
        return None;
    }
    let message: String = message.trim().chars().take(512).collect();
    let message = if message.is_empty() {
        "Artifact operation rejected.".to_owned()
    } else {
        message
    };
    let payload = json!({
        "operation": operation,
        "error": {"code": code, "message": message}
    });
    artifact_rejection_valid(&payload).then_some(ToolOutcome::Rejected { payload, message })
}

fn local_artifact_call(operation: &str, arguments: &Value, bridge: &Bridge) -> ToolOutcome {
    if let Some(root) = bridge.directory() {
        maintain_artifacts_at_force(root);
    }
    let prepared = reconcile_artifacts(bridge, arguments.get("target"))
        .and_then(|_| dispatch_local_artifact(operation, arguments, bridge));
    match prepared {
        Ok(result) => ToolOutcome::success(result),
        Err(error) => {
            let message = error.message().to_owned();
            let payload = error.envelope(operation);
            if !artifact_rejection_valid(&payload) {
                return ToolOutcome::failure(
                    "Invalid artifact error envelope from the private store.",
                );
            }
            ToolOutcome::Rejected { payload, message }
        }
    }
}

fn dispatch_local_artifact(
    operation: &str,
    arguments: &Value,
    bridge: &Bridge,
) -> Result<Value, crate::artifacts::ArtifactError> {
    use crate::artifacts::{ArtifactError, ArtifactStore, VerifiedScope};

    let target = arguments
        .get("target")
        .and_then(Value::as_object)
        .ok_or_else(|| ArtifactError::new("invalid_request", "Expected a target object."))?;
    let instance_id = target
        .get("instance_id")
        .and_then(Value::as_str)
        .ok_or_else(|| ArtifactError::new("invalid_request", "Expected target.instance_id."))?;
    let project_id = target
        .get("project_id")
        .and_then(Value::as_str)
        .ok_or_else(|| ArtifactError::new("invalid_request", "Expected target.project_id."))?;
    let expected_session = arguments
        .get("expected_session_id")
        .and_then(Value::as_str)
        .ok_or_else(|| ArtifactError::new("invalid_request", "Expected expected_session_id."))?;

    let discovery = bridge
        .list_instances()
        .map_err(|error| artifact_failure("unavailable", error))?;
    let instance = discovery["instances"]
        .as_array()
        .and_then(|instances| {
            instances
                .iter()
                .find(|instance| instance["instance_id"] == instance_id)
        })
        .filter(|instance| instance["available"] == true)
        .ok_or_else(|| {
            ArtifactError::new("unavailable", "The artifact instance is unavailable.")
        })?;
    let session_id = instance["session_id"].as_str().ok_or_else(|| {
        ArtifactError::new("unavailable", "The artifact instance has no session.")
    })?;
    if session_id != expected_session {
        return Err(ArtifactError::new(
            "unavailable",
            "The artifact scope addresses another bridge session.",
        ));
    }
    let spool = instance["spool_directory"].as_str().ok_or_else(|| {
        ArtifactError::new("unavailable", "The artifact instance has no directory.")
    })?;
    let root = Path::new(spool)
        .parent()
        .and_then(Path::parent)
        .ok_or_else(|| ArtifactError::new("unavailable", "Invalid artifact instance directory."))?;
    verify_live_project(bridge, root, instance_id, session_id, project_id)?;
    let scope = VerifiedScope::new(instance_id, session_id, project_id)?;
    let store = ArtifactStore::open(root, scope)?;
    store.dispatch(operation, arguments)
}

fn artifact_failure(
    code: &'static str,
    message: impl Into<String>,
) -> crate::artifacts::ArtifactError {
    let mut message = message.into();
    if message.chars().count() > 512 {
        message = message.chars().take(512).collect();
    }
    crate::artifacts::ArtifactError::new(code, message)
}

static SWEPT_INSTANCES: LazyLock<Mutex<BTreeSet<String>>> =
    LazyLock::new(|| Mutex::new(BTreeSet::new()));

fn store_scope_key(root: &Path, instance_id: &str) -> String {
    format!("{}|{instance_id}", root.display())
}

fn instance_swept(root: &Path, instance_id: &str) -> bool {
    SWEPT_INSTANCES
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .contains(&store_scope_key(root, instance_id))
}

fn mark_instance_swept(root: &Path, instance_id: &str) {
    SWEPT_INSTANCES
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .insert(store_scope_key(root, instance_id));
}

static LAST_ARTIFACT_MAINTENANCE: LazyLock<Mutex<Option<std::time::Instant>>> =
    LazyLock::new(|| Mutex::new(None));

#[cfg(unix)]
fn read_private_bounded(path: &Path, limit: u64) -> Option<Vec<u8>> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    let uid = unsafe { libc::geteuid() };
    let private_regular = |metadata: &fs::Metadata| {
        metadata.is_file()
            && metadata.len() <= limit
            && metadata.mode() & 0o077 == 0
            && metadata.uid() == uid
    };
    let before = fs::symlink_metadata(path).ok()?;
    if !private_regular(&before) {
        return None;
    }
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .ok()?;
    let after = file.metadata().ok()?;
    if !private_regular(&after) || (before.dev(), before.ino()) != (after.dev(), after.ino()) {
        return None;
    }
    let mut bytes = Vec::new();
    file.take(limit + 1).read_to_end(&mut bytes).ok()?;
    (bytes.len() as u64 <= limit).then_some(bytes)
}

#[cfg(windows)]
fn read_private_bounded(path: &Path, limit: u64) -> Option<Vec<u8>> {
    crate::artifacts::windows_metadata::read_metadata_file(path, limit)
        .ok()
        .flatten()
}

#[cfg(not(any(unix, windows)))]
fn read_private_bounded(_path: &Path, _limit: u64) -> Option<Vec<u8>> {
    None
}

fn read_private_registry(path: &Path) -> Option<Vec<u8>> {
    read_private_bounded(path, MAX_REGISTRY_RECORD_BYTES)
}

fn read_private_request(path: &Path) -> Option<Vec<u8>> {
    read_private_bounded(path, MAX_REQUEST_RECORD_BYTES)
}

fn read_private_control(path: &Path) -> Option<Vec<u8>> {
    read_private_bounded(path, MAX_CONTROL_RECORD_BYTES)
}

fn read_private_job(path: &Path) -> Option<Vec<u8>> {
    read_private_bounded(path, MAX_JOB_RECORD_BYTES)
}

#[cfg(unix)]
fn trusted_directory(path: &Path, private: bool) -> bool {
    use std::os::unix::fs::MetadataExt;
    fs::symlink_metadata(path).is_ok_and(|metadata| {
        let denied_bits = if private { 0o077 } else { 0o022 };
        metadata.is_dir()
            && metadata.uid() == unsafe { libc::geteuid() }
            && metadata.mode() & denied_bits == 0
    })
}

#[cfg(windows)]
fn trusted_directory(path: &Path, _private: bool) -> bool {
    crate::artifacts::windows_metadata::trusted_metadata_directory(path)
}

#[cfg(not(any(unix, windows)))]
fn trusted_directory(_path: &Path, _private: bool) -> bool {
    false
}

#[cfg(windows)]
fn metadata_entries(path: &Path) -> Result<impl Iterator<Item = PathBuf>, ArtifactError> {
    crate::artifacts::windows_metadata::list_metadata_directory(path).map(Vec::into_iter)
}

#[cfg(not(windows))]
fn metadata_entries(path: &Path) -> std::io::Result<impl Iterator<Item = PathBuf>> {
    Ok(fs::read_dir(path)?.flatten().map(|entry| entry.path()))
}

pub(super) fn maintain_artifacts(bridge: &Bridge) {
    if let Some(root) = bridge.directory() {
        maintain_artifacts_impl(root, false);
    }
}

pub(super) fn maintain_artifacts_at_force(root: &Path) {
    maintain_artifacts_impl(root, true);
}

static NEXT_INSTANCE_PROBE: Mutex<usize> = Mutex::new(0);

fn instance_has_retained_state(instances: &Path, instance_id: &str) -> bool {
    let directory = instances.join(instance_id);
    if !trusted_directory(&directory, false) {
        return false;
    }
    metadata_entries(&directory).is_ok_and(|mut entries| {
        entries.any(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| {
                    matches!(
                        name,
                        "artifacts-v1" | "artifact-workers-v1" | "jobs" | "retired-generations-v1"
                    )
                })
        })
    })
}

fn maintain_artifacts_impl(root: &Path, force: bool) {
    use crate::artifacts::{MaintenanceEvidence, MaintenanceOwnerEvidence, maintain};
    use std::collections::BTreeMap;

    let instances = root.join("instances");
    if !trusted_directory(root, false) || !trusted_directory(&instances, false) {
        return;
    }
    if !force {
        let mut last = LAST_ARTIFACT_MAINTENANCE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if last.is_some_and(|last| last.elapsed() < std::time::Duration::from_secs(60)) {
            return;
        }
        *last = Some(std::time::Instant::now());
    }
    let mut evidence = MaintenanceEvidence::default();
    let mut candidates: Vec<(String, Value)> = Vec::new();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;
    if let Ok(entries) = metadata_entries(&instances) {
        for path in entries {
            if path.extension().and_then(|value| value.to_str()) != Some("json") {
                continue;
            }
            let Some(instance_id) = path.file_stem().and_then(|name| name.to_str()) else {
                continue;
            };
            // The artifact store only considers 32-hex instance IDs. An expired
            // registration with no retained artifact/job tree has nothing to
            // reclaim, so it must not spawn an external process-identity probe.
            if !is_hex_id(instance_id) {
                continue;
            }
            let Some(bytes) = read_private_registry(&path) else {
                continue;
            };
            let Ok(manifest) = serde_json::from_slice::<Value>(&bytes) else {
                continue;
            };
            if manifest["instance_id"].as_str() != Some(instance_id) {
                continue;
            }
            let retained = instance_has_retained_state(&instances, instance_id);
            let expired = manifest["heartbeat_unix_ms"]
                .as_u64()
                .is_none_or(|heartbeat| {
                    heartbeat == 0
                        || (heartbeat <= now.saturating_add(5000)
                            && now.saturating_sub(heartbeat) >= 10_000)
                });
            if expired && !retained {
                continue;
            }
            candidates.push((instance_id.to_owned(), manifest));
        }
    }
    // A large historical registry can otherwise spawn one POSIX `ps` per
    // manifest before the first tool call. Bound each maintenance pass and
    // rotate the window so retained state is still inspected across passes.
    candidates.sort_by(|left, right| left.0.cmp(&right.0));
    let total = candidates.len();
    if total > 0 {
        let start = if total > MAX_INSTANCE_PROBES_PER_PASS {
            let mut cursor = NEXT_INSTANCE_PROBE
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let start = *cursor % total;
            *cursor = (start + MAX_INSTANCE_PROBES_PER_PASS) % total;
            start
        } else {
            0
        };
        let count = total.min(MAX_INSTANCE_PROBES_PER_PASS);
        for offset in 0..count {
            let (instance_id, manifest) = &candidates[(start + offset) % total];
            if crate::process_identity::probe(manifest)
                == crate::process_identity::ProcessState::Dead
            {
                evidence.dead_instances.insert(instance_id.clone());
                // The registry manifest carries no authoritative death
                // timestamp. Leave dead_instance_unix_ms empty instead of
                // guessing from age or heartbeat; the store's persisted
                // first-observation deadline is the safe fallback.
            }
        }
    }
    if let Ok(entries) = metadata_entries(&instances) {
        for path in entries {
            if !trusted_directory(&path, false) {
                continue;
            }
            let Some(instance_id) = path.file_name().and_then(|name| name.to_str()) else {
                continue;
            };
            let retired_dir = path.join("retired-generations-v1");
            if trusted_directory(&retired_dir, false)
                && let Ok(retired) = metadata_entries(&retired_dir)
            {
                for proof_path in retired {
                    if proof_path.extension().and_then(|value| value.to_str()) != Some("json") {
                        continue;
                    }
                    let Some(session_id) = proof_path.file_stem().and_then(|name| name.to_str())
                    else {
                        continue;
                    };
                    let Some(bytes) = read_private_registry(&proof_path) else {
                        continue;
                    };
                    let Ok(proof) = serde_json::from_slice::<Value>(&bytes) else {
                        continue;
                    };
                    let kind = proof["process_start_kind"]
                        .as_str()
                        .or_else(|| proof["process_start_type"].as_str());
                    let retired_unix_ms = proof["retired_unix_ms"]
                        .as_u64()
                        .filter(|value| *value <= MAX_EVIDENCE_UNIX_MS);
                    if proof["version"].as_u64() == Some(1)
                        && proof["instance_id"].as_str() == Some(instance_id)
                        && proof["session_id"].as_str() == Some(session_id)
                        && proof["writes_stopped"] == true
                        && retired_unix_ms.is_some()
                        && matches!(
                            proof["reason"].as_str(),
                            Some("bridge_replaced" | "shutdown")
                        )
                        && proof["process_id"].as_str().is_some_and(|pid| {
                            !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit())
                        })
                        && proof["process_start"]
                            .as_str()
                            .is_some_and(|start| !start.is_empty())
                        && kind.is_some_and(crate::process_identity::known_start_kind)
                    {
                        let key = (instance_id.to_owned(), session_id.to_owned());
                        evidence.dead_generations.insert(key.clone());
                        if let Some(retired_unix_ms) = retired_unix_ms {
                            evidence
                                .dead_generation_unix_ms
                                .insert(key, retired_unix_ms);
                        }
                    }
                }
            }
            let jobs = path.join("jobs");
            if !trusted_directory(&jobs, true) {
                continue;
            }
            let Ok(jobs) = metadata_entries(&jobs) else {
                continue;
            };
            let mut terminal_artifacts: BTreeMap<String, Option<MaintenanceOwnerEvidence>> =
                BTreeMap::new();
            for path in jobs {
                let Some((owner, record)) = canonical_job_record(&path, instance_id) else {
                    continue;
                };
                let state = record["state"].as_str().unwrap_or_default();
                if !matches!(
                    state,
                    "completed" | "failed" | "cancelled" | "expired" | "lost"
                ) {
                    continue;
                }
                evidence.terminal_job_owners.insert(
                    owner.clone(),
                    record["updated_unix_ms"]
                        .as_u64()
                        .filter(|value| *value <= MAX_EVIDENCE_UNIX_MS),
                );
                if let (Some(reason), Ok(Some(producer))) =
                    (terminal_cleanup_reason(state), artifact_producer(&record))
                {
                    for artifact_id in producer.artifact_ids {
                        // Competing terminal journals cannot each authorize deletion.
                        terminal_artifacts
                            .entry(artifact_id)
                            .and_modify(|previous| *previous = None)
                            .or_insert_with(|| {
                                Some(MaintenanceOwnerEvidence {
                                    owner: owner.clone(),
                                    reason,
                                })
                            });
                    }
                }
            }
            evidence
                .terminal_artifacts
                .extend(terminal_artifacts.into_iter().filter_map(|(id, evidence)| {
                    evidence.map(|evidence| ((instance_id.to_owned(), id), evidence))
                }));
        }
    }
    if let Err(error) = maintain(root, &evidence) {
        eprintln!(
            "mcp-reaper: artifact maintenance failed: {}",
            error.message()
        );
    }
}

fn live_projects(
    bridge: &Bridge,
    instance_id: &str,
    session_id: &str,
) -> Result<Vec<String>, ArtifactError> {
    let target = json!({"instance_id": instance_id});
    let response = bridge
        .request_target(
            "v013_json\n{\"tool\":\"list_projects\",\"arguments\":{}}\n",
            false,
            Some(&target),
        )
        .map_err(|error| artifact_failure("unavailable", error))?;
    let value =
        parse_bridge_object(&response).map_err(|error| artifact_failure("unavailable", error))?;
    if value["instance_id"].as_str() != Some(instance_id)
        || value["session_id"].as_str() != Some(session_id)
    {
        return Err(artifact_failure(
            "unavailable",
            "The project list belongs to another REAPER instance or bridge session.",
        ));
    }
    value["projects"]
        .as_array()
        .ok_or_else(|| artifact_failure("unavailable", "The project list is malformed."))?
        .iter()
        .map(|project| {
            project["project_id"]
                .as_str()
                .map(str::to_owned)
                .ok_or_else(|| artifact_failure("unavailable", "A project identity is malformed."))
        })
        .collect()
}

fn verify_live_project(
    bridge: &Bridge,
    root: &Path,
    instance_id: &str,
    session_id: &str,
    project_id: &str,
) -> Result<(), ArtifactError> {
    let projects = live_projects(bridge, instance_id, session_id)?;
    if projects.iter().any(|project| project == project_id) {
        return Ok(());
    }
    invalidate_project(root, instance_id, session_id, project_id);
    Err(artifact_failure(
        "unavailable",
        "The target project is no longer live.",
    ))
}

fn invalidate_project(root: &Path, instance_id: &str, session_id: &str, project_id: &str) {
    use crate::artifacts::{ArtifactStore, RetireReason, VerifiedScope};
    let Ok(scope) = VerifiedScope::new(instance_id, session_id, project_id) else {
        return;
    };
    if let Ok(store) = ArtifactStore::open(root, scope) {
        let _ = store.invalidate_project(project_id, RetireReason::ProjectClosed);
    }
}

fn job_owner(job: &Value) -> Option<Owner> {
    Owner::new(
        job["instance_id"].as_str()?,
        job["session_id"].as_str()?,
        job["project_id"].as_str()?,
        job["job_id"].as_str()?,
    )
    .ok()
}

fn record_owner(value: &Value) -> Option<Owner> {
    let artifact = if value["artifact"].is_object() {
        &value["artifact"]
    } else {
        value
    };
    job_owner(&artifact["owner"])
}

fn artifact_owner(directory: &Path, name: &str, instance_id: &str) -> Option<Owner> {
    let value: Value =
        serde_json::from_slice(&read_private_control(&directory.join(name))?).ok()?;
    let artifact = if value["artifact"].is_object() {
        &value["artifact"]
    } else {
        &value
    };
    if artifact["artifact_id"].as_str()? != directory.file_name()?.to_str()? {
        return None;
    }
    let owner = record_owner(&value)?;
    (owner.instance_id == instance_id).then_some(owner)
}

fn is_artifact_id(value: &str) -> bool {
    value.strip_prefix("art1_").is_some_and(is_hex_id)
}

fn is_hex_id(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn scan_instance_staging(root: &Path, instance_id: &str, project_id: &str) -> Vec<(String, Owner)> {
    let directory = root
        .join("instances")
        .join(instance_id)
        .join("artifacts-v1");
    let Ok(entries) = metadata_entries(&directory) else {
        return Vec::new();
    };
    let mut staged = Vec::new();
    for path in entries {
        let Some(artifact_id) = path.file_name().and_then(|name| name.to_str()) else {
            continue;
        };
        if !is_artifact_id(artifact_id) {
            continue;
        }
        #[cfg(not(windows))]
        if !fs::symlink_metadata(&path).is_ok_and(|metadata| metadata.is_dir()) {
            continue;
        }
        if let Some(owner) = artifact_owner(&path, "staged.json", instance_id) {
            if owner.project_id == project_id {
                staged.push((artifact_id.to_owned(), owner));
            }
        }
    }
    staged
}

/// Reconcile only the explicitly targeted live instance/project. No age or
/// heartbeat decision authorizes cleanup; terminal evidence comes from the
/// matching authoritative job journal.
fn reconcile_artifacts(bridge: &Bridge, target: Option<&Value>) -> Result<(), ArtifactError> {
    use crate::artifacts::{ArtifactStore, VerifiedScope};
    let target = target
        .and_then(Value::as_object)
        .ok_or_else(|| artifact_failure("invalid_request", "Expected a target object."))?;
    let instance_id = target
        .get("instance_id")
        .and_then(Value::as_str)
        .ok_or_else(|| artifact_failure("invalid_request", "Expected target.instance_id."))?;
    let project_id = target
        .get("project_id")
        .and_then(Value::as_str)
        .ok_or_else(|| artifact_failure("invalid_request", "Expected target.project_id."))?;
    let Some((root, live_session)) = instance_root(bridge, instance_id) else {
        return Err(artifact_failure(
            "unavailable",
            "The artifact instance is unavailable.",
        ));
    };
    verify_live_project(bridge, &root, instance_id, &live_session, project_id)?;
    if !instance_swept(&root, instance_id) {
        let Ok(scope) = VerifiedScope::new(instance_id, &live_session, project_id) else {
            return Err(artifact_failure(
                "invalid_request",
                "Artifact scope is invalid.",
            ));
        };
        if let Ok(store) = ArtifactStore::open(&root, scope) {
            if store.recover().is_ok() {
                mark_instance_swept(&root, instance_id);
            }
        }
    }
    for (artifact_id, owner) in scan_instance_staging(&root, instance_id, project_id) {
        let Some(record) = job_record(&root, &owner) else {
            continue;
        };
        let Ok(Some(producer)) = artifact_producer(&record) else {
            continue;
        };
        if !producer.artifact_ids.contains(&artifact_id) {
            continue;
        }
        let Some(state) = record["state"].as_str() else {
            continue;
        };
        let Ok(scope) = VerifiedScope::new(instance_id, &owner.session_id, &owner.project_id)
        else {
            continue;
        };
        let Ok(store) = ArtifactStore::open(&root, scope) else {
            continue;
        };
        if state == "completed" && owner.session_id == live_session {
            // Embedded result descriptors and sidecars describe an already
            // projected job. Never use them to create a new ready record.
            if !has_descriptors(&record)
                && record.get("artifact_error").is_none()
                && matches!(read_job_projection(&root, &owner), Ok(None))
                && sync_completed_job_journal(&root, &owner, &record).is_ok()
            {
                let _ = store.commit_staged(&owner, &artifact_id);
            }
        } else if let Some(reason) = terminal_cleanup_reason(state) {
            let _ = store.cleanup_staging(&owner, &artifact_id, reason);
        }
    }
    Ok(())
}

fn trusted_jobs_directory(root: &Path, instance_id: &str) -> Option<PathBuf> {
    let instances = root.join("instances");
    let instance = instances.join(instance_id);
    let jobs = instance.join("jobs");
    (trusted_directory(root, false)
        && trusted_directory(&instances, false)
        && trusted_directory(&instance, false)
        && trusted_directory(&jobs, true))
    .then_some(jobs)
}

fn canonical_job_record(path: &Path, instance_id: &str) -> Option<(Owner, Value)> {
    let job_id = path.file_name()?.to_str()?.strip_suffix(".json")?;
    let (prefix, suffix) = job_id.split_once('-')?;
    if prefix != instance_id || !is_hex_id(prefix) || !is_hex_id(suffix) {
        return None;
    }
    let record: Value = serde_json::from_slice(&read_private_job(path)?).ok()?;
    let owner = job_owner(&record)?;
    (owner.instance_id == instance_id && owner.job_id == job_id).then_some((owner, record))
}

fn job_record(root: &Path, owner: &Owner) -> Option<Value> {
    let jobs = trusted_jobs_directory(root, &owner.instance_id)?;
    let path = jobs.join(format!("{}.json", owner.job_id));
    let (journal_owner, record) = canonical_job_record(&path, &owner.instance_id)?;
    (journal_owner == *owner).then_some(record)
}

fn terminal_cleanup_reason(state: &str) -> Option<crate::artifacts::RetireReason> {
    use crate::artifacts::RetireReason;
    match state {
        "failed" => Some(RetireReason::Failed),
        "cancelled" => Some(RetireReason::Cancelled),
        "lost" => Some(RetireReason::Lost),
        "expired" => Some(RetireReason::Expired),
        _ => None,
    }
}

fn cleanup_terminal_staging(
    store: &crate::artifacts::ArtifactStore,
    owner: &crate::artifacts::Owner,
    artifact_ids: &[String],
    state: &str,
) -> Result<(), (String, String)> {
    use crate::artifacts::RetireReason;
    let Some(reason) = terminal_cleanup_reason(state) else {
        return Ok(());
    };
    for artifact_id in artifact_ids {
        match store.cleanup_staging(owner, artifact_id, reason) {
            Ok(_) => {}
            Err(error) if reason == RetireReason::Expired && error.code() == "invalid_request" => {
                // Older store builds rejected expired evidence. The explicit
                // terminal journal still authorizes removal; retry with the
                // neutral terminal reason until the store accepts Expired.
                if let Err(error) = store.cleanup_staging(owner, artifact_id, RetireReason::Failed)
                {
                    return Err((error.code().to_owned(), error.message().to_owned()));
                }
            }
            Err(error) => {
                return Err((error.code().to_owned(), error.message().to_owned()));
            }
        }
    }
    Ok(())
}

fn instance_root(bridge: &Bridge, instance_id: &str) -> Option<(PathBuf, String)> {
    let discovery = bridge.list_instances().ok()?;
    let instance = discovery["instances"]
        .as_array()?
        .iter()
        .find(|instance| instance["instance_id"] == instance_id && instance["available"] == true)?;
    let session_id = instance["session_id"].as_str()?.to_owned();
    let root = Path::new(instance["spool_directory"].as_str()?)
        .parent()
        .and_then(Path::parent)?
        .to_owned();
    Some((root, session_id))
}

#[derive(Clone, Debug)]
struct ArtifactProducer {
    artifact_ids: Vec<String>,
}

fn artifact_producer(job: &Value) -> Result<Option<ArtifactProducer>, String> {
    let Some(marker) = job.get("artifact_producer") else {
        return Ok(None);
    };
    if !marker.is_object() {
        return Err("artifact_producer must be an object.".to_owned());
    }
    if marker["version"].as_u64() != Some(1) {
        return Err("Unsupported artifact_producer version.".to_owned());
    }
    if !matches!(marker["kind"].as_str(), Some("export" | "binary")) {
        return Err("artifact_producer kind must be export or binary.".to_owned());
    }
    let ids = marker["artifact_ids"]
        .as_array()
        .ok_or_else(|| "artifact_producer.artifact_ids must be an array.".to_owned())?;
    if ids.is_empty() || ids.len() > 16 {
        return Err("artifact_producer must list 1 to 16 artifacts.".to_owned());
    }
    let mut artifact_ids = Vec::with_capacity(ids.len());
    for id in ids {
        let Some(id) = id.as_str().filter(|id| is_artifact_id(id)) else {
            return Err("artifact_producer contains an invalid artifact ID.".to_owned());
        };
        if artifact_ids.iter().any(|existing| existing == id) {
            return Err("artifact_producer contains a duplicate artifact ID.".to_owned());
        }
        artifact_ids.push(id.to_owned());
    }
    Ok(Some(ArtifactProducer { artifact_ids }))
}

fn injected_sync_failure(label: &str) -> bool {
    #[cfg(debug_assertions)]
    {
        return std::env::var("MCP_REAPER_TEST_FSYNC_FAIL")
            .ok()
            .is_some_and(|value| value == label);
    }
    #[cfg(not(debug_assertions))]
    {
        let _ = label;
        false
    }
}

#[cfg(unix)]
fn sync_private_json(
    path: &Path,
    limit: u64,
    label: &str,
    validate: impl Fn(&Value) -> bool,
) -> Result<(), String> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
    if injected_sync_failure(label) {
        return Err(format!("injected fsync failure for {label}"));
    }
    let mut file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|error| format!("{label} open failed: {error}"))?;
    let before = file
        .metadata()
        .map_err(|error| format!("{label} metadata failed: {error}"))?;
    if !before.is_file()
        || before.len() > limit
        || before.permissions().mode() & 0o077 != 0
        || before.uid() != unsafe { libc::geteuid() }
    {
        return Err(format!("{label} is not a private bounded regular file"));
    }
    let mut bytes = Vec::new();
    file.by_ref()
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| format!("{label} read failed: {error}"))?;
    let after = file
        .metadata()
        .map_err(|error| format!("{label} final metadata failed: {error}"))?;
    if bytes.len() as u64 > limit
        || before.dev() != after.dev()
        || before.ino() != after.ino()
        || before.len() != after.len()
    {
        return Err(format!("{label} changed while being made durable"));
    }
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|error| format!("{label} is not valid JSON: {error}"))?;
    if !validate(&value) {
        return Err(format!(
            "{label} identity does not match the accepted operation"
        ));
    }
    file.sync_all()
        .map_err(|error| format!("{label} fsync failed: {error}"))
}

#[cfg(windows)]
fn sync_private_json(
    path: &Path,
    limit: u64,
    label: &str,
    validate: impl Fn(&Value) -> bool,
) -> Result<(), String> {
    if injected_sync_failure(label) {
        return Err(format!("injected fsync failure for {label}"));
    }
    crate::artifacts::windows_metadata::sync_metadata_json(path, limit, validate)
        .map_err(|error| format!("{label} sync failed: {}", error.message()))
}

#[cfg(not(any(unix, windows)))]
fn sync_private_json(
    _path: &Path,
    _limit: u64,
    _label: &str,
    _validate: impl Fn(&Value) -> bool,
) -> Result<(), String> {
    Err("artifact durability requires a supported secure store".to_owned())
}

fn sync_private_directory(path: &Path, label: &str) -> Result<(), String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        if injected_sync_failure(label) {
            return Err(format!("injected fsync failure for {label}"));
        }
        let directory = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
            .open(path)
            .map_err(|error| format!("{label} open failed: {error}"))?;
        let metadata = directory
            .metadata()
            .map_err(|error| format!("{label} metadata failed: {error}"))?;
        if !metadata.is_dir() || metadata.permissions().mode() & 0o077 != 0 {
            return Err(format!("{label} is not a private directory"));
        }
        directory
            .sync_all()
            .map_err(|error| format!("{label} fsync failed: {error}"))
    }
    #[cfg(windows)]
    {
        if injected_sync_failure(label) {
            return Err(format!("injected fsync failure for {label}"));
        }
        crate::artifacts::windows_metadata::sync_metadata_directory(path)
            .map_err(|error| format!("{label} sync failed: {}", error.message()))
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (path, label);
        Err("artifact durability requires a supported secure store".to_owned())
    }
}

fn sync_start_artifact_metadata(
    bridge: &Bridge,
    target: Option<&Value>,
    arguments: &Value,
    job_id: &str,
) -> Result<(), String> {
    let target = target
        .and_then(Value::as_object)
        .ok_or_else(|| "artifact start target is missing".to_owned())?;
    let instance_id = target
        .get("instance_id")
        .and_then(Value::as_str)
        .ok_or_else(|| "artifact start instance is missing".to_owned())?;
    let project_id = target
        .get("project_id")
        .and_then(Value::as_str)
        .ok_or_else(|| "artifact start project is missing".to_owned())?;
    let session_id = arguments
        .get("expected_session_id")
        .and_then(Value::as_str)
        .ok_or_else(|| "artifact start session is missing".to_owned())?;
    let request_id = arguments
        .get("request_id")
        .and_then(Value::as_str)
        .filter(|value| {
            value.len() == 32
                && value
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        })
        .ok_or_else(|| "artifact start request ID is invalid".to_owned())?;
    if !job_id
        .strip_prefix(instance_id)
        .is_some_and(|suffix| suffix.len() == 33 && suffix.starts_with('-'))
    {
        return Err("artifact start job identity is invalid".to_owned());
    }
    let Some((root, live_session)) = instance_root(bridge, instance_id) else {
        return Err("artifact start instance is unavailable".to_owned());
    };
    if live_session != session_id {
        return Err("artifact start session changed before durability".to_owned());
    }
    let jobs = trusted_jobs_directory(&root, instance_id)
        .ok_or_else(|| "The artifact jobs directory is not private.".to_owned())?;
    let requests = root
        .join("instances")
        .join(instance_id)
        .join("artifact-requests-v1");
    let job_identity = (
        job_id.to_owned(),
        instance_id.to_owned(),
        session_id.to_owned(),
        project_id.to_owned(),
    );
    sync_private_json(
        &jobs.join(format!("{job_id}.json")),
        MAX_JOB_RECORD_BYTES,
        "artifact-job",
        |value| {
            value["job_id"].as_str() == Some(job_identity.0.as_str())
                && value["instance_id"].as_str() == Some(job_identity.1.as_str())
                && value["session_id"].as_str() == Some(job_identity.2.as_str())
                && value["project_id"].as_str() == Some(job_identity.3.as_str())
        },
    )?;
    sync_private_json(
        &requests.join(format!("{request_id}.json")),
        MAX_REQUEST_RECORD_BYTES,
        "artifact-request",
        |value| {
            value["request_id"].as_str() == Some(request_id)
                && value["instance_id"].as_str() == Some(job_identity.1.as_str())
                && value["session_id"].as_str() == Some(job_identity.2.as_str())
                && value["project_id"].as_str() == Some(job_identity.3.as_str())
                && value["job_id"].as_str() == Some(job_identity.0.as_str())
        },
    )?;
    sync_private_directory(&jobs, "artifact-jobs-directory")?;
    sync_private_directory(&requests, "artifact-requests-directory")?;
    sync_private_directory(
        &root.join("instances").join(instance_id),
        "artifact-instance-directory",
    )?;
    Ok(())
}

fn sync_completed_job_journal(root: &Path, owner: &Owner, completed: &Value) -> Result<(), String> {
    let jobs = trusted_jobs_directory(root, &owner.instance_id)
        .ok_or_else(|| "The artifact jobs directory is not private.".to_owned())?;
    let instance = root.join("instances").join(&owner.instance_id);
    sync_private_json(
        &jobs.join(format!("{}.json", owner.job_id)),
        MAX_JOB_RECORD_BYTES,
        "artifact-completed-job",
        |value| {
            job_owner(value).as_ref() == Some(owner)
                && value["state"].as_str() == Some("completed")
                && [
                    "artifact_producer",
                    "artifact_export_request",
                    "artifact",
                    "artifacts",
                    "artifact_error",
                ]
                .into_iter()
                .all(|field| value.get(field) == completed.get(field))
        },
    )?;
    let requests = instance.join("artifact-requests-v1");
    sync_completed_request(&requests, owner, completed.get("artifact_export_request"))?;
    sync_private_directory(&jobs, "artifact-jobs-directory")?;
    sync_private_directory(&instance, "artifact-instance-directory")
}

fn private_request_entries(path: &Path) -> Result<Vec<PathBuf>, String> {
    let failed = || "The private artifact request directory could not be enumerated.".to_owned();
    #[cfg(windows)]
    {
        crate::artifacts::windows_metadata::list_optional_metadata_directory(path)
            .map(Option::unwrap_or_default)
            .map_err(|_| failed())
    }
    #[cfg(not(windows))]
    {
        match fs::symlink_metadata(path) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Ok(_) if trusted_directory(path, true) => {}
            _ => return Err(failed()),
        }
        fs::read_dir(path)
            .and_then(|entries| {
                entries
                    .map(|entry| entry.map(|entry| entry.path()))
                    .collect()
            })
            .map_err(|_| failed())
    }
}

fn request_entry_id(path: &Path) -> Option<&str> {
    let name = path.file_name()?.to_str()?;
    // On Windows a backup-only key means publication is in progress, not
    // that the legacy job has no request. Require the primary to sync.
    #[cfg(windows)]
    let name = name.strip_suffix(".previous").unwrap_or(name);
    name.strip_suffix(".json").filter(|id| is_hex_id(id))
}

fn matching_request(value: &Value, request_id: &str, owner: &Owner) -> bool {
    value["version"].as_u64() == Some(1)
        && value["state"].as_str() == Some("job")
        && value["request_id"].as_str() == Some(request_id)
        && value["instance_id"].as_str() == Some(owner.instance_id.as_str())
        && value["session_id"].as_str() == Some(owner.session_id.as_str())
        && value["project_id"].as_str() == Some(owner.project_id.as_str())
        && value["job_id"].as_str() == Some(owner.job_id.as_str())
}

fn sync_completed_request(
    requests: &Path,
    owner: &Owner,
    link: Option<&Value>,
) -> Result<(), String> {
    let invalid = || "The private artifact request journal could not be verified.".to_owned();
    let mut matched = false;
    if let Some(link) = link {
        let request_id = link["request_id"]
            .as_str()
            .filter(|id| is_hex_id(id))
            .ok_or_else(invalid)?;
        if link["version"].as_u64() != Some(1)
            || link["job_id"].as_str() != Some(&owner.job_id)
            || !link["launch_id"].as_str().is_some_and(is_hex_id)
            || !link["canonical"].is_string()
            || !matches!(
                link["source_kind"].as_str(),
                Some("midi" | "render" | "waveform")
            )
            || !link["artifact_id"].as_str().is_some_and(is_artifact_id)
            || !trusted_directory(requests, true)
        {
            return Err(invalid());
        }
        sync_private_json(
            &requests.join(format!("{request_id}.json")),
            MAX_REQUEST_RECORD_BYTES,
            "artifact-completed-request",
            |value| {
                matching_request(value, request_id, owner)
                    && ["launch_id", "canonical", "source_kind", "artifact_id"]
                        .into_iter()
                        .all(|field| value.get(field) == link.get(field))
            },
        )?;
        matched = true;
    } else {
        // Legacy producers may have no request. Without a persisted link, an
        // unreadable canonical entry cannot be excluded from this job.
        let entries = private_request_entries(requests)?;
        let ids: BTreeSet<_> = entries
            .iter()
            .filter_map(|path| request_entry_id(path))
            .collect();
        for request_id in ids {
            let path = requests.join(format!("{request_id}.json"));
            let bytes = read_private_request(&path).ok_or_else(invalid)?;
            let value: Value = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
            let job_id = value.get("job_id").filter(|value| !value.is_null());
            if value["version"].as_u64() != Some(1)
                || value["request_id"].as_str() != Some(request_id)
                || value["instance_id"].as_str() != Some(owner.instance_id.as_str())
                || !value["session_id"].as_str().is_some_and(is_hex_id)
                || !value["project_id"].as_str().is_some_and(is_hex_id)
                || (value["state"] == "job" && job_id.is_none())
                || job_id.is_some_and(|job_id| {
                    !job_id
                        .as_str()
                        .and_then(|id| id.strip_prefix(owner.instance_id.as_str()))
                        .and_then(|suffix| suffix.strip_prefix('-'))
                        .is_some_and(is_hex_id)
                })
            {
                return Err(invalid());
            }
            if value["job_id"].as_str() != Some(owner.job_id.as_str()) {
                continue;
            }
            sync_private_json(
                &path,
                MAX_REQUEST_RECORD_BYTES,
                "artifact-completed-request",
                |value| matching_request(value, request_id, owner),
            )?;
            matched = true;
        }
    }
    if matched {
        sync_private_directory(requests, "artifact-requests-directory")?;
    }
    Ok(())
}

fn projection_path(root: &Path, owner: &Owner) -> Result<PathBuf, ArtifactError> {
    let jobs = trusted_jobs_directory(root, &owner.instance_id).ok_or_else(|| {
        artifact_failure("unavailable", "The private jobs directory is unavailable.")
    })?;
    Ok(jobs.join(format!("{}.mcp-artifact.json", owner.job_id)))
}

fn read_job_projection(root: &Path, owner: &Owner) -> Result<Option<Value>, ArtifactError> {
    let path = projection_path(root, owner)?;
    let malformed =
        || artifact_failure("corrupt", "The private artifact job projection is invalid.");
    #[cfg(windows)]
    let bytes = {
        let Some(bytes) =
            crate::artifacts::windows_metadata::read_metadata_file(&path, MAX_JOB_RECORD_BYTES)
                .map_err(|_| malformed())?
        else {
            return Ok(None);
        };
        bytes
    };
    #[cfg(not(windows))]
    let bytes = {
        if let Err(error) = fs::symlink_metadata(&path)
            && error.kind() == std::io::ErrorKind::NotFound
        {
            return Ok(None);
        }
        read_private_job(&path).ok_or_else(malformed)?
    };
    let value: Value = serde_json::from_slice(&bytes).map_err(|_| malformed())?;
    if value["version"].as_u64() != Some(1)
        || job_owner(&value).as_ref() != Some(owner)
        || !matches!(value["state"].as_str(), Some("completed" | "failed"))
    {
        return Err(malformed());
    }
    Ok(Some(value))
}

fn sync_job_projection(root: &Path, owner: &Owner, projection: &Value) -> Result<(), String> {
    let path = projection_path(root, owner).map_err(|error| error.message().to_owned())?;
    sync_private_json(
        &path,
        MAX_JOB_RECORD_BYTES,
        "artifact-projection",
        |value| value == projection,
    )?;
    sync_private_directory(path.parent().unwrap(), "artifact-projection-directory")
}

fn write_job_projection(
    root: &Path,
    owner: &Owner,
    state: &str,
    artifact: Option<&Value>,
    artifacts: Option<&Value>,
    error: Option<(&str, &str)>,
    cleanup_pending: Option<(&str, &str)>,
) -> Result<(), String> {
    let mut projection = json!({
        "version": 1,
        "job_id": owner.job_id,
        "instance_id": owner.instance_id,
        "session_id": owner.session_id,
        "project_id": owner.project_id,
        "state": state
    });
    if let Some(artifact) = artifact {
        projection["artifact"] = artifact.clone();
    }
    if let Some(artifacts) = artifacts {
        projection["artifacts"] = artifacts.clone();
    }
    if let Some((code, message)) = error {
        projection["artifact_error"] = json!({"code": code, "message": message});
    }
    if let Some((code, message)) = cleanup_pending {
        projection["cleanup_pending"] = json!(true);
        projection["cleanup_error"] = json!({"code": code, "message": message});
    }
    let path = projection_path(root, owner).map_err(|error| error.message().to_owned())?;
    let bytes = serde_json::to_vec(&projection)
        .map_err(|_| "The artifact projection could not be serialized.".to_owned())?;
    if bytes.len() as u64 > MAX_JOB_RECORD_BYTES {
        return Err("The artifact projection exceeds the size limit.".to_owned());
    }
    #[cfg(any(unix, windows))]
    let temporary_name = {
        let mut random = [0_u8; 16];
        getrandom::fill(&mut random)
            .map_err(|_| "Could not allocate an artifact projection temp name.".to_owned())?;
        let mut suffix = String::with_capacity(32);
        for byte in random {
            use std::fmt::Write as _;
            write!(suffix, "{byte:02x}").unwrap();
        }
        format!("{}.mcp-artifact.{suffix}.tmp", owner.job_id)
    };
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let temporary = path.with_file_name(temporary_name);
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&temporary)
            .map_err(|_| "Could not create the artifact projection.".to_owned())?;
        if let Err(error) = file.write_all(&bytes).and_then(|_| file.sync_all()) {
            let _ = fs::remove_file(&temporary);
            return Err(format!(
                "Could not persist the artifact projection: {error}"
            ));
        }
        drop(file);
        if let Err(error) = fs::rename(&temporary, &path) {
            let _ = fs::remove_file(&temporary);
            return Err(format!(
                "Could not publish the artifact projection: {error}"
            ));
        }
        sync_private_directory(path.parent().unwrap(), "artifact-projection-directory")
    }
    #[cfg(windows)]
    {
        crate::artifacts::windows_metadata::publish_metadata_file(
            &path,
            &temporary_name,
            &bytes,
            || {
                if injected_sync_failure("artifact-projection-directory") {
                    return Err(artifact_failure(
                        "io",
                        "injected fsync failure for artifact-projection-directory",
                    ));
                }
                Ok(())
            },
        )
        .map_err(|error| {
            format!(
                "Could not publish the artifact projection: {}",
                error.message()
            )
        })
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (path, bytes);
        Err("Artifact projection requires a supported secure store.".to_owned())
    }
}

fn project_job_success(mut job: Value, artifacts: Vec<Value>) -> Value {
    job["state"] = json!("completed");
    if let Some(first) = artifacts.first() {
        job["artifact"] = first.clone();
    }
    if artifacts.len() > 1 {
        job["artifacts"] = Value::Array(artifacts);
    } else {
        let _ = job.as_object_mut().map(|object| object.remove("artifacts"));
    }
    if let Some(object) = job.as_object_mut() {
        object.remove("artifact_error");
    }
    job
}

fn project_job_failure(mut job: Value, code: &str, message: &str) -> Value {
    let message: String = message.chars().take(512).collect();
    job["state"] = json!("failed");
    job["artifact_error"] = json!({"code": code, "message": message});
    if job["error"].as_str().is_none_or(str::is_empty) {
        job["error"] = json!(message);
    }
    if let Some(object) = job.as_object_mut() {
        object.remove("artifact");
        object.remove("artifacts");
    }
    job
}

fn has_descriptors(record: &Value) -> bool {
    record.get("artifact").is_some() || record.get("artifacts").is_some()
}

fn verify_completed_descriptors(
    store: &crate::artifacts::ArtifactStore,
    owner: &Owner,
    producer: &ArtifactProducer,
    record: &Value,
) -> Result<Vec<Value>, ArtifactError> {
    let mismatched = || {
        artifact_failure(
            "corrupt",
            "The artifact descriptors do not match the producing job.",
        )
    };
    let primary = record.get("artifact").ok_or_else(mismatched)?;
    let descriptors: Vec<&Value> = match record.get("artifacts") {
        Some(all) => {
            let all = all.as_array().ok_or_else(mismatched)?;
            if all.first() != Some(primary) {
                return Err(mismatched());
            }
            all.iter().collect()
        }
        None => vec![primary],
    };
    if descriptors.len() != producer.artifact_ids.len() {
        return Err(mismatched());
    }
    let expected_owner = owner.to_value();
    let mut ids = BTreeSet::new();
    for descriptor in &descriptors {
        let id = descriptor["artifact_id"].as_str().ok_or_else(mismatched)?;
        if descriptor["owner"] != expected_owner
            || !producer.artifact_ids.iter().any(|expected| expected == id)
            || !ids.insert(id)
        {
            return Err(mismatched());
        }
    }
    // The store verifies the full public metadata shape and the privately
    // committed payload. Compare every field against that canonical descriptor.
    descriptors
        .into_iter()
        .map(|descriptor| {
            let artifact_id = descriptor["artifact_id"].as_str().unwrap();
            let committed = store.committed_artifact(owner, artifact_id)?;
            if &committed != descriptor {
                return Err(artifact_failure(
                    "corrupt",
                    "An artifact descriptor disagrees with the verified store.",
                ));
            }
            Ok(committed)
        })
        .collect()
}

fn rewrite_job_artifacts(bridge: &Bridge, value: &mut Value) {
    if let Some(job) = value.get_mut("job") {
        *job = rewrite_one_job_artifact(bridge, std::mem::take(job));
    }
    if let Some(jobs) = value.get_mut("jobs").and_then(Value::as_array_mut) {
        for job in jobs {
            *job = rewrite_one_job_artifact(bridge, std::mem::take(job));
        }
    }
}

fn rewrite_one_job_artifact(bridge: &Bridge, mut job: Value) -> Value {
    use crate::artifacts::{ArtifactStore, VerifiedScope};

    if let Some(object) = job.as_object_mut() {
        object.remove("artifact_producer");
        object.remove("artifact");
        object.remove("artifacts");
    }

    let (Some(owner), Some(root)) = (job_owner(&job), bridge.directory()) else {
        return job;
    };
    let Some(record) = job_record(root, &owner) else {
        // Marker authority is the journal. Without it, arbitrary user return
        // values round-trip untouched.
        return job;
    };
    let producer = match artifact_producer(&record) {
        Ok(Some(producer)) => producer,
        Ok(None) => return job,
        Err(message) => return project_job_failure(job, "invalid_request", &message),
    };
    let instance_id = owner.instance_id.as_str();
    let session_id = owner.session_id.as_str();
    let project_id = owner.project_id.as_str();
    let Some((_, live_session)) = instance_root(bridge, instance_id) else {
        return project_job_failure(
            job,
            "unavailable",
            "The artifact job instance is unavailable.",
        );
    };
    if live_session != session_id {
        return project_job_failure(
            job,
            "unavailable",
            "The artifact job addresses a replaced bridge session.",
        );
    }
    let projects = match live_projects(bridge, instance_id, session_id) {
        Ok(projects) => projects,
        Err(error) => {
            return project_job_failure(job, error.code(), error.message());
        }
    };
    if !projects.iter().any(|project| project == project_id) {
        invalidate_project(root, instance_id, session_id, project_id);
        let message = "The artifact job project is no longer live.";
        let _ = write_job_projection(
            root,
            &owner,
            "failed",
            None,
            None,
            Some(("unavailable", message)),
            None,
        );
        return project_job_failure(job, "unavailable", message);
    }
    let journal_state = record["state"].as_str().unwrap_or_default();
    let projection = match read_job_projection(root, &owner) {
        Ok(projection) => projection,
        Err(error) => return project_job_failure(job, error.code(), error.message()),
    };
    if let Some(projection) = &projection {
        if projection["state"] == "completed"
            && (journal_state != "completed" || projection.get("artifact_error").is_some())
        {
            return project_job_failure(
                job,
                "corrupt",
                "The artifact completion disagrees with the job journal.",
            );
        }
        if projection["state"] == "failed" {
            let code = projection["artifact_error"]["code"]
                .as_str()
                .filter(|code| ARTIFACT_ERROR_CODES.contains(code));
            let message = projection["artifact_error"]["message"]
                .as_str()
                .filter(|message| !message.is_empty() && message.chars().count() <= 512);
            let (Some(code), Some(message)) = (code, message) else {
                return project_job_failure(
                    job,
                    "corrupt",
                    "The private artifact job error is invalid.",
                );
            };
            if has_descriptors(projection)
                || (journal_state != "completed"
                    && terminal_cleanup_reason(journal_state).is_none())
            {
                return project_job_failure(
                    job,
                    "corrupt",
                    "The artifact failure disagrees with the job journal.",
                );
            }
            let cleanup = match VerifiedScope::new(instance_id, session_id, project_id)
                .and_then(|scope| ArtifactStore::open(root, scope))
            {
                Ok(store) => {
                    cleanup_terminal_staging(&store, &owner, &producer.artifact_ids, "failed")
                }
                Err(error) => Err((error.code().to_owned(), error.message().to_owned())),
            };
            if cleanup.is_err() || projection["cleanup_pending"] == true {
                let _ = write_job_projection(
                    root,
                    &owner,
                    "failed",
                    None,
                    None,
                    Some((code, message)),
                    cleanup
                        .as_ref()
                        .err()
                        .map(|(code, message)| (code.as_str(), message.as_str())),
                );
            }
            return project_job_failure(job, code, message);
        }
    }
    if let Some(error) = record.get("artifact_error") {
        let Some(error) = error.as_object() else {
            return project_job_failure(
                job,
                "corrupt",
                "The private artifact job error is invalid.",
            );
        };
        // Already projected as failed: retry only cleanup, never commit.
        let Ok(scope) = VerifiedScope::new(instance_id, session_id, project_id) else {
            return project_job_failure(job, "unavailable", "Artifact job scope is invalid.");
        };
        let cleanup = match ArtifactStore::open(root, scope) {
            Ok(store) => {
                cleanup_terminal_staging(&store, &owner, &producer.artifact_ids, journal_state)
            }
            Err(error) => Err((error.code().to_owned(), error.message().to_owned())),
        };
        let cleanup_pending = cleanup.as_ref().err().cloned();
        let code = error
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or("unavailable");
        let message = error
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("The artifact job failed.");
        let _ = write_job_projection(
            root,
            &owner,
            "failed",
            None,
            None,
            Some((code, message)),
            cleanup_pending
                .as_ref()
                .map(|(code, message)| (code.as_str(), message.as_str())),
        );
        return project_job_failure(job, code, message);
    }
    if journal_state == "completed" {
        let Ok(scope) = VerifiedScope::new(instance_id, session_id, project_id) else {
            return project_job_failure(job, "unavailable", "Artifact job scope is invalid.");
        };
        let Ok(store) = ArtifactStore::open(root, scope) else {
            return project_job_failure(
                job,
                "unavailable",
                "The private artifact store is unavailable.",
            );
        };
        let mut verified = None;
        // A legacy journal and its sidecar can coexist. Each persisted set must
        // match the producer and store; the sidecar cannot mask an invalid journal.
        for completion in has_descriptors(&record)
            .then_some(&record)
            .into_iter()
            .chain(projection.as_ref())
        {
            match verify_completed_descriptors(&store, &owner, &producer, completion) {
                Ok(artifacts) => verified = Some(artifacts),
                Err(error) => return project_job_failure(job, error.code(), error.message()),
            }
        }
        if let Err(error) = sync_completed_job_journal(root, &owner, &record) {
            return project_job_failure(
                job,
                "io",
                &format!(
                    "Artifact completion is not yet durably confirmed: {error}. Retry get_job."
                ),
            );
        }
        if let Some(artifacts) = verified {
            if let Some(projection) = &projection
                && let Err(error) = sync_job_projection(root, &owner, projection)
            {
                return project_unconfirmed_projection(job, &error);
            }
            return project_job_success(job, artifacts);
        }
        let mut artifacts = Vec::new();
        for artifact_id in &producer.artifact_ids {
            match store.commit_staged(&owner, artifact_id) {
                Ok(artifact) => artifacts.push(artifact),
                Err(error) if error.keeps_staging() => {
                    let message = if error.is_retryable() {
                        format!("{} Retry get_job.", error.message())
                    } else {
                        error.message().to_owned()
                    };
                    return project_job_failure(job, error.code(), &message);
                }
                Err(error) => {
                    let cleanup =
                        cleanup_terminal_staging(&store, &owner, &producer.artifact_ids, "failed");
                    let cleanup_pending = cleanup.as_ref().err();
                    let code = error.code().to_owned();
                    let message = error.message().to_owned();
                    let _ = write_job_projection(
                        root,
                        &owner,
                        "failed",
                        None,
                        None,
                        Some((&code, &message)),
                        cleanup_pending.map(|(code, message)| (code.as_str(), message.as_str())),
                    );
                    return project_job_failure(job, &code, &message);
                }
            }
        }
        let projected = artifacts.first().cloned();
        let all = if artifacts.len() > 1 {
            Some(Value::Array(artifacts.clone()))
        } else {
            None
        };
        if let Err(error) = write_job_projection(
            root,
            &owner,
            "completed",
            projected.as_ref(),
            all.as_ref(),
            None,
            None,
        ) {
            return project_unconfirmed_projection(job, &error);
        }
        return project_job_success(job, artifacts);
    }
    if terminal_cleanup_reason(journal_state).is_some() {
        let Ok(scope) = VerifiedScope::new(instance_id, session_id, project_id) else {
            return project_job_failure(job, "unavailable", "Artifact job scope is invalid.");
        };
        let cleanup = match ArtifactStore::open(root, scope) {
            Ok(store) => {
                cleanup_terminal_staging(&store, &owner, &producer.artifact_ids, journal_state)
            }
            Err(error) => Err((error.code().to_owned(), error.message().to_owned())),
        };
        let (code, message) = match journal_state {
            "cancelled" => ("cancelled", "Artifact staging belongs to a cancelled job."),
            "lost" => ("worker_lost", "Artifact staging belongs to a lost job."),
            "expired" => ("deadline", "Artifact job expired before commit."),
            _ => (
                "unavailable",
                "Artifact staging belongs to a job that did not complete successfully.",
            ),
        };
        let _ = write_job_projection(
            root,
            &owner,
            "failed",
            None,
            None,
            Some((code, message)),
            cleanup
                .as_ref()
                .err()
                .map(|(code, message)| (code.as_str(), message.as_str())),
        );
        return project_job_failure(job, code, message);
    }
    job
}

fn project_unconfirmed_projection(job: Value, error: &str) -> Value {
    project_job_failure(
        job,
        "io",
        &format!(
            "Artifact payload is committed, but the job projection is not durably confirmed. Retry get_job. {error}"
        ),
    )
}
fn error_location(error: &jsonschema::ValidationError<'_>) -> String {
    let path = error.instance_path().as_str();
    if path.is_empty() {
        String::new()
    } else {
        format!(" at {path}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    fn write_settled_worker(directory: &Path, owner: Owner) {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let request = json!({"protocol": 1, "event": "capture", "owner": owner.to_value()});
        for (name, bytes) in [
            ("request.json", serde_json::to_vec(&request).unwrap()),
            ("worker.exit", b"0\n".to_vec()),
        ] {
            fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(directory.join(name))
                .unwrap()
                .write_all(&bytes)
                .unwrap();
        }
    }

    fn tool(domain: ToolDomain) -> SchemaTool {
        SchemaTool::new(
            json!({
                "name": "domain_fixture",
                "inputSchema": {"type": "object", "properties": {}},
                "outputSchema": true,
                "annotations": {"readOnlyHint": true}
            }),
            "v013_json",
            domain,
            TargetContract::LegacyProjectOrInstance,
        )
    }

    #[test]
    fn generic_payloads_never_become_typed_outcomes() {
        let value = json!({"error": "application data", "status": "rejected"});
        assert!(matches!(
            tool(ToolDomain::Generic).domain_outcome(value.clone()),
            ToolOutcome::Success(payload) if payload == value
        ));
    }

    #[test]
    fn preference_rejection_retains_the_complete_typed_payload() {
        let value = json!({
            "status": "rejected",
            "error": {"code": "stale_revision", "message": "Read again."},
            "dispatched": false
        });
        match tool(ToolDomain::Preference).domain_outcome(value.clone()) {
            ToolOutcome::Rejected { payload, message } => {
                assert_eq!(payload, value);
                assert_eq!(message, "Read again.");
            }
            other => panic!("unexpected outcome: {other:?}"),
        }
    }

    #[test]
    fn uncertain_preference_writes_are_successful_payloads() {
        let value = json!({
            "status": "uncertain",
            "possibly_changed": true,
            "observed": null,
            "host": {"provider": "core", "return_code": 0},
            "error": {"code": "ambiguous_outcome", "message": "Read again."}
        });
        assert!(matches!(
            tool(ToolDomain::Preference).domain_outcome(value.clone()),
            ToolOutcome::Uncertain(payload) if payload == value
        ));
    }

    #[test]
    fn artifact_rejections_are_typed_but_job_failures_are_successful_reads() {
        let rejection = json!({
            "operation": "read_artifact",
            "error": {"code": "range", "message": "Offset is past the artifact."}
        });
        match tool(ToolDomain::Artifact).domain_outcome(rejection.clone()) {
            ToolOutcome::Rejected { payload, message } => {
                assert_eq!(payload, rejection);
                assert_eq!(message, "Offset is past the artifact.");
            }
            other => panic!("unexpected outcome: {other:?}"),
        }

        let failed_job = json!({
            "state": "failed",
            "artifact_error": {"code": "cancelled", "message": "The job was cancelled."}
        });
        assert!(matches!(
            tool(ToolDomain::Artifact).domain_outcome(failed_job.clone()),
            ToolOutcome::Success(payload) if payload == failed_job
        ));
    }

    #[test]
    fn target_contracts_do_not_relax_existing_project_targets() {
        let legacy = with_target_schema(
            json!({"name": "legacy", "inputSchema": {"type": "object", "properties": {}}}),
            TargetContract::LegacyProjectOrInstance,
        );
        assert!(
            legacy["inputSchema"]["properties"]["target"]["properties"]["project_id"].is_object()
        );
        assert!(legacy["inputSchema"]["required"].is_null());

        let preference = with_target_schema(
            json!({"name": "preference", "inputSchema": {
                "type": "object", "properties": {}, "required": []
            }}),
            TargetContract::InstanceOnly,
        );
        assert_eq!(
            preference["inputSchema"]["properties"]["target"],
            json!({
                "type": "object", "additionalProperties": false,
                "properties": {"instance_id": {
                    "type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"
                }},
                "required": ["instance_id"]
            })
        );
        assert_eq!(preference["inputSchema"]["required"], json!(["target"]));

        let artifact = with_target_schema(
            json!({"name": "artifact", "inputSchema": {
                "type": "object", "properties": {}, "required": ["expected_session_id"]
            }}),
            TargetContract::ArtifactScope,
        );
        assert_eq!(
            artifact["inputSchema"]["properties"]["target"]["properties"]["project_id"]["pattern"],
            "^[0-9a-f]{32}$"
        );
        assert_eq!(
            artifact["inputSchema"]["required"],
            json!(["expected_session_id", "target"])
        );
    }

    #[cfg(unix)]
    #[test]
    fn repeated_reads_reuse_the_process_verification_cache() {
        use crate::artifacts::{
            ArtifactStore, Owner, VerifiedScope, verification_hash_count_for_tests,
        };
        use std::os::unix::fs::PermissionsExt;

        let root = std::env::temp_dir().join(format!(
            "mcp-reaper-cache-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        let instance = "1".repeat(32);
        let session = "2".repeat(32);
        let project = "3".repeat(32);
        let job = format!("{instance}-{}", "4".repeat(32));
        let scope = VerifiedScope::new(&instance, &session, &project).unwrap();
        let owner = Owner::new(&instance, &session, &project, &job).unwrap();
        let store = ArtifactStore::open(&root, scope.clone()).unwrap();
        let artifact = store
            .commit(
                &owner,
                json!({"kind": "binary", "media_type": "application/octet-stream"}),
                b"cache verification fixture",
            )
            .unwrap();
        let artifact_id = artifact["artifact_id"].as_str().unwrap().to_owned();
        let opened = store.open_artifact(&session, &artifact_id).unwrap();
        let lease = opened["lease_id"].as_str().unwrap().to_owned();
        store
            .read_artifact(&session, &artifact_id, &lease, 0, 4)
            .unwrap();
        let before = verification_hash_count_for_tests(&artifact_id);
        drop(store);

        let store = ArtifactStore::open(&root, scope).unwrap();
        store
            .read_artifact(&session, &artifact_id, &lease, 4, 4)
            .unwrap();
        let after = verification_hash_count_for_tests(&artifact_id);
        assert_eq!(
            after, before,
            "a repeated read must not rehash an unchanged payload"
        );
        drop(store);
        let _ = fs::remove_dir_all(root);
    }

    #[cfg(unix)]
    #[test]
    fn retired_generation_proof_reclaims_the_matching_old_scope() {
        use crate::bridge::Bridge;
        use std::os::unix::fs::PermissionsExt;
        use std::time::Duration;

        let root = std::env::temp_dir().join(format!(
            "mcp-reaper-retired-generation-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        let instances = root.join("instances");
        fs::create_dir(&instances).unwrap();
        fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
        let instance = "c".repeat(32);
        let session = "d".repeat(32);
        let project = "e".repeat(32);
        let job = format!("{instance}-{}", "f".repeat(32));
        let artifact = format!("art1_{}", "a".repeat(32));
        let instance_dir = instances.join(&instance);
        let retired = instance_dir.join("retired-generations-v1");
        let artifacts = instance_dir.join("artifacts-v1").join(&artifact);
        let workers = instance_dir.join("artifact-workers-v1").join(&job);
        for directory in [&retired, &artifacts, &workers] {
            fs::create_dir_all(directory).unwrap();
            fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
        }
        fs::write(
            retired.join(format!("{session}.json")),
            json!({
                "version": 1, "instance_id": instance, "session_id": session,
                "process_id": "12345", "process_start": "fixture-start",
                "process_start_kind": "posix-ps-start",
                "retired_unix_ms": 1, "writes_stopped": true,
                "reason": "bridge_replaced"
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(
            retired.join(format!("{session}.json")),
            fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        fs::write(artifacts.join("payload"), b"retired").unwrap();
        fs::write(
            artifacts.join("staged.json"),
            json!({
                "version": 1, "state": "staging", "artifact_id": artifact,
                "owner": {"instance_id": instance, "session_id": session,
                    "project_id": project, "job_id": job},
                "created_unix_ms": 1, "reserved_bytes": 7, "byte_count": 7,
                "format": {"kind": "binary", "media_type": "application/octet-stream"},
                "expected_sha256": null, "source_sha256": null, "source_path": null
            })
            .to_string(),
        )
        .unwrap();
        for name in ["payload", "staged.json"] {
            fs::set_permissions(artifacts.join(name), fs::Permissions::from_mode(0o600)).unwrap();
        }
        *LAST_ARTIFACT_MAINTENANCE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        let bridge = Bridge::new(Some(root.clone()), Duration::from_millis(100));
        super::maintain_artifacts(&bridge);
        assert!(
            !artifacts.exists(),
            "retired generation staging was not reclaimed"
        );
        assert!(
            workers.exists(),
            "a worker without terminal job evidence must stay pinned"
        );
        let _ = fs::remove_dir_all(root);
    }

    #[cfg(unix)]
    #[test]
    fn startup_maintenance_reclaims_a_spool_for_a_verified_dead_host() {
        use crate::bridge::Bridge;
        use std::os::unix::fs::PermissionsExt;
        use std::process::{Command, Stdio};
        use std::time::Duration;

        let mut child = Command::new("sleep")
            .arg("30")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let pid = child.id();
        let (kind, started) =
            crate::process_identity::capture_for_tests(pid).expect("capture child identity");
        child.kill().unwrap();
        child.wait().unwrap();

        let root = std::env::temp_dir().join(format!(
            "mcp-reaper-dead-host-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        let instances = root.join("instances");
        fs::create_dir(&instances).unwrap();
        fs::set_permissions(&instances, fs::Permissions::from_mode(0o700)).unwrap();
        let instance = "7".repeat(32);
        let session = "8".repeat(32);
        let project = "9".repeat(32);
        let job = format!("{instance}-{}", "a".repeat(32));
        let artifact = format!("art1_{}", "b".repeat(32));
        fs::write(
            instances.join(format!("{instance}.json")),
            json!({
                "instance_id": instance, "session_id": session,
                "heartbeat_unix_ms": 0, "reaper_version": "fixture",
                "bridge_version": "0.1.5",
                "process_id": pid.to_string(), "process_start": started,
                "process_start_kind": kind
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(
            instances.join(format!("{instance}.json")),
            fs::Permissions::from_mode(0o644),
        )
        .unwrap();
        let instance_dir = instances.join(&instance);
        let artifacts = instance_dir.join("artifacts-v1").join(&artifact);
        let workers = instance_dir.join("artifact-workers-v1").join(&job);
        for directory in [&artifacts, &workers] {
            fs::create_dir_all(directory).unwrap();
            fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
        }
        fs::write(artifacts.join("payload"), b"dead host").unwrap();
        fs::write(
            artifacts.join("staged.json"),
            json!({
                "version": 1, "state": "staging", "artifact_id": artifact,
                "owner": {"instance_id": instance, "session_id": session,
                    "project_id": project, "job_id": job},
                "created_unix_ms": 1, "reserved_bytes": 9, "byte_count": 9,
                "format": {"kind": "binary", "media_type": "application/octet-stream"},
                "expected_sha256": null, "source_sha256": null, "source_path": null
            })
            .to_string(),
        )
        .unwrap();
        for name in ["payload", "staged.json"] {
            fs::set_permissions(artifacts.join(name), fs::Permissions::from_mode(0o600)).unwrap();
        }
        write_settled_worker(
            &workers,
            Owner::new(&instance, &session, &project, &job).unwrap(),
        );
        *LAST_ARTIFACT_MAINTENANCE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        let bridge = Bridge::new(Some(root.clone()), Duration::from_millis(100));
        super::maintain_artifacts(&bridge);
        assert!(
            artifacts.exists() && workers.exists(),
            "a non-private registry must stay pending"
        );
        fs::set_permissions(
            instances.join(format!("{instance}.json")),
            fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        *LAST_ARTIFACT_MAINTENANCE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        super::maintain_artifacts(&bridge);
        assert!(
            !artifacts.exists(),
            "verified dead host staging was not reclaimed"
        );
        assert!(
            !workers.exists(),
            "verified dead host worker was not reclaimed"
        );
        let _ = fs::remove_dir_all(root);
    }

    #[cfg(unix)]
    #[test]
    fn startup_maintenance_uses_terminal_journal_evidence_and_pins_unknown_workers() {
        use crate::bridge::Bridge;
        use std::os::unix::fs::PermissionsExt;
        use std::time::Duration;

        let root = std::env::temp_dir().join(format!(
            "mcp-reaper-maintenance-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        let instance = "1".repeat(32);
        let session = "2".repeat(32);
        let project = "3".repeat(32);
        let job = format!("{instance}-{}", "4".repeat(32));
        let artifact = format!("art1_{}", "5".repeat(32));
        let instance_dir = root.join("instances").join(&instance);
        let jobs = instance_dir.join("jobs");
        let artifacts = instance_dir.join("artifacts-v1").join(&artifact);
        let workers = instance_dir.join("artifact-workers-v1").join(&job);
        for directory in [&jobs, &artifacts, &workers] {
            fs::create_dir_all(directory).unwrap();
            fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
        }
        fs::write(
            jobs.join(format!("{job}.json")),
            json!({
                "job_id": job, "instance_id": instance, "session_id": session,
                "project_id": project, "state": "failed", "log": "",
                "log_truncated": false, "wire_version": 1,
                "artifact_producer": {"version": 1, "kind": "binary", "artifact_ids": [artifact]}
            })
            .to_string(),
        )
        .unwrap();
        fs::set_permissions(
            jobs.join(format!("{job}.json")),
            fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        fs::write(artifacts.join("payload"), b"terminal fixture").unwrap();
        fs::write(
            artifacts.join("staged.json"),
            json!({
                "version": 1, "state": "staging", "artifact_id": artifact,
                "owner": {"instance_id": instance, "session_id": session,
                    "project_id": project, "job_id": job},
                "created_unix_ms": 1, "reserved_bytes": 16, "byte_count": 16,
                "format": {"kind": "binary", "media_type": "application/octet-stream"},
                "expected_sha256": null, "source_sha256": null, "source_path": null
            })
            .to_string(),
        )
        .unwrap();
        write_settled_worker(
            &workers,
            Owner::new(&instance, &session, &project, &job).unwrap(),
        );
        for name in ["payload", "staged.json"] {
            fs::set_permissions(artifacts.join(name), fs::Permissions::from_mode(0o600)).unwrap();
        }
        let unknown_worker = instance_dir
            .join("artifact-workers-v1")
            .join(format!("{instance}-{}", "6".repeat(32)));
        fs::create_dir(&unknown_worker).unwrap();
        fs::set_permissions(&unknown_worker, fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(unknown_worker.join("request.json"), b"{}").unwrap();

        *LAST_ARTIFACT_MAINTENANCE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        let bridge = Bridge::new(Some(root.clone()), Duration::from_millis(100));
        super::maintain_artifacts(&bridge);

        assert!(!artifacts.exists(), "terminal staging was not reclaimed");
        assert!(
            !workers.exists(),
            "terminal worker directory was not reclaimed"
        );
        assert!(
            unknown_worker.exists(),
            "worker without terminal evidence must stay pinned"
        );
        let _ = fs::remove_dir_all(root);
    }
}
