use std::io::{self, BufRead, Read, Write};
use std::path::Path;
use std::time::Duration;

use serde_json::{Value, json};

use crate::bridge::{Bridge, EDIT_OUTCOME_UNCERTAIN};
use crate::tools::{self, Tool, ToolOutcome};

const PROTOCOL_VERSION: &str = "2025-11-25";
const MAX_LINE_BYTES: u64 = 1024 * 1024;
const MAX_TOOL_TEXT_CHARS: usize = 131_072;

pub fn serve(input: impl BufRead, output: impl Write, bridge: &Bridge) -> io::Result<()> {
    let interval = if cfg!(debug_assertions) {
        std::env::var("MCP_REAPER_TEST_MAINTENANCE_INTERVAL_MS")
            .ok()
            .and_then(|value| value.parse::<u64>().ok())
            .filter(|value| (1..=60_000).contains(value))
            .map(Duration::from_millis)
            .unwrap_or(Duration::from_secs(60))
    } else {
        Duration::from_secs(60)
    };
    serve_with_maintenance_interval(input, output, bridge, interval)
}

/// Testable serve entry point. Production `serve` fixes the interval at 60s;
/// this hook lets an integration test exercise actual idle-stdin maintenance
/// without an environment bypass. The background janitor clones only the
/// bridge root path and never performs REAPER RPC.
pub(crate) fn serve_with_maintenance_interval(
    mut input: impl BufRead,
    mut output: impl Write,
    bridge: &Bridge,
    maintenance_interval: Duration,
) -> io::Result<()> {
    let mut line = Vec::new();
    let (stop_tx, stop_rx) = std::sync::mpsc::channel();
    let maintenance = bridge.directory().map(Path::to_path_buf).map(|root| {
        let interval = maintenance_interval.max(Duration::from_millis(1));
        std::thread::spawn(move || {
            let mut cursor = 0;
            tools::maintain_artifacts_with_cursor(&root, &mut cursor);
            loop {
                match stop_rx.recv_timeout(interval) {
                    Ok(()) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
                    Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                        tools::maintain_artifacts_with_cursor(&root, &mut cursor);
                    }
                }
            }
        })
    });

    let result = (|| {
        loop {
            line.clear();
            let bytes = (&mut input)
                .take(MAX_LINE_BYTES + 1)
                .read_until(b'\n', &mut line)?;
            if bytes == 0 {
                return Ok(());
            }

            let response = if bytes as u64 > MAX_LINE_BYTES {
                if line.last() != Some(&b'\n') {
                    input.skip_until(b'\n')?;
                }
                Some(error(Value::Null, -32700, "Message exceeds the size limit"))
            } else {
                match serde_json::from_slice(&line) {
                    Ok(message) => dispatch(message, bridge),
                    Err(_) => Some(error(Value::Null, -32700, "Parse error")),
                }
            };

            if let Some(response) = response {
                serde_json::to_writer(&mut output, &response)?;
                output.write_all(b"\n")?;
                output.flush()?;
            }
        }
    })();

    drop(stop_tx);
    if let Some(maintenance) = maintenance {
        let _ = maintenance.join();
    }
    result
}

fn dispatch(message: Value, bridge: &Bridge) -> Option<Value> {
    let Some(method) = message["method"].as_str() else {
        return Some(error(Value::Null, -32600, "Invalid Request"));
    };
    if message["jsonrpc"] != "2.0" {
        return Some(error(Value::Null, -32600, "Invalid Request"));
    }
    let id = message.get("id")?.clone();
    if !id.is_string() && id.as_i64().is_none() && id.as_u64().is_none() {
        return Some(error(Value::Null, -32600, "Invalid Request"));
    }

    let params = message.get("params");
    if params.is_some_and(|params| !params.is_object()) {
        return Some(error(id, -32602, "Expected params object"));
    }
    let params = params.unwrap_or(&Value::Null);

    let result = match method {
        "initialize" => {
            let Some(requested_version) = params["protocolVersion"].as_str() else {
                return Some(error(id, -32602, "Expected protocolVersion in params"));
            };
            let protocol_version = match requested_version {
                "2025-06-18" => requested_version,
                _ => PROTOCOL_VERSION,
            };
            json!({
                "protocolVersion": protocol_version,
                "capabilities": { "tools": {} },
                "serverInfo": { "name": env!("CARGO_PKG_NAME"), "version": env!("CARGO_PKG_VERSION") }
            })
        }
        "ping" => json!({}),
        "tools/list" => json!({ "tools": tools::list() }),
        "tools/call" => {
            let Some(tool) = params["name"].as_str().and_then(Tool::find) else {
                return Some(error(id, -32602, "Unknown tool"));
            };
            let empty_arguments = json!({});
            let arguments = match params.get("arguments") {
                Some(arguments @ Value::Object(_)) => arguments,
                None => &empty_arguments,
                _ => return Some(error(id, -32602, "Expected arguments object")),
            };
            call_tool(tool.call(arguments, bridge))
        }
        _ => return Some(error(id, -32601, "Method not found")),
    };

    Some(json!({ "jsonrpc": "2.0", "id": id, "result": result }))
}

fn call_tool(outcome: ToolOutcome) -> Value {
    match outcome {
        ToolOutcome::Success(result) => success_result(result, false),
        ToolOutcome::Uncertain(result) => success_result(result, true),
        ToolOutcome::Failure(message) => tool_error(&message),
        ToolOutcome::Rejected { payload, message } => rejected_result(payload, &message),
    }
}

fn success_result(result: Value, bounded: bool) -> Value {
    let text = result.to_string();
    json!({
        "content": [{ "type": "text", "text": if bounded { bounded_text(&text) } else { text } }],
        "structuredContent": result
    })
}

fn rejected_result(payload: Value, message: &str) -> Value {
    let message = if message.is_empty() {
        "Domain request rejected."
    } else {
        message
    };
    json!({
        "content": [{ "type": "text", "text": bounded_text(message) }],
        "isError": true,
        "structuredContent": payload
    })
}

fn bounded_text(text: &str) -> String {
    if text.chars().count() <= MAX_TOOL_TEXT_CHARS {
        return text.to_owned();
    }
    // Keep the edit-outcome warning visible even when a bridge supplied a
    // large diagnostic: it sits at the end and must survive truncation.
    if let Some(prefix) = text.strip_suffix(EDIT_OUTCOME_UNCERTAIN) {
        let suffix_chars = EDIT_OUTCOME_UNCERTAIN.chars().count();
        let mut bounded: String = prefix
            .chars()
            .take(MAX_TOOL_TEXT_CHARS - suffix_chars)
            .collect();
        bounded.push_str(EDIT_OUTCOME_UNCERTAIN);
        return bounded;
    }
    text.chars().take(MAX_TOOL_TEXT_CHARS).collect()
}

fn tool_error(message: &str) -> Value {
    json!({
        "content": [{ "type": "text", "text": bounded_text(message) }],
        "isError": true
    })
}

fn error(id: Value, code: i32, message: &str) -> Value {
    json!({ "jsonrpc": "2.0", "id": id, "error": { "code": code, "message": message } })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn successful_results_preserve_the_published_shape() {
        let value = json!({"error": "legacy application field", "status": "failed"});
        let result = call_tool(ToolOutcome::Success(value.clone()));
        assert_eq!(result["structuredContent"], value);
        assert!(result.get("isError").is_none());
        assert_eq!(result["content"].as_array().unwrap().len(), 1);
        assert_eq!(
            serde_json::from_str::<Value>(result["content"][0]["text"].as_str().unwrap()).unwrap(),
            value
        );
    }

    #[test]
    fn generic_failures_keep_one_text_item_and_no_structured_content() {
        let result = call_tool(ToolOutcome::failure("Bridge unavailable"));
        assert_eq!(result["isError"], true);
        assert_eq!(result["content"][0]["text"], "Bridge unavailable");
        assert!(result.get("structuredContent").is_none());
    }

    #[test]
    fn generic_failure_text_is_bounded_without_structured_content() {
        let result = call_tool(ToolOutcome::failure("é".repeat(MAX_TOOL_TEXT_CHARS + 16)));
        assert_eq!(result["isError"], true);
        assert!(result.get("structuredContent").is_none());
        assert_eq!(
            result["content"][0]["text"]
                .as_str()
                .unwrap()
                .chars()
                .count(),
            MAX_TOOL_TEXT_CHARS
        );
    }

    #[test]
    fn bounded_text_keeps_the_edit_outcome_warning() {
        let message = format!(
            "{}{EDIT_OUTCOME_UNCERTAIN}",
            "x".repeat(MAX_TOOL_TEXT_CHARS + 64)
        );
        let result = call_tool(ToolOutcome::failure(message));
        let text = result["content"][0]["text"].as_str().unwrap();
        assert_eq!(text.chars().count(), MAX_TOOL_TEXT_CHARS);
        assert!(text.ends_with(EDIT_OUTCOME_UNCERTAIN), "{text}");
    }

    #[test]
    fn typed_rejections_are_errors_with_the_complete_payload_retained() {
        let payload = json!({
            "operation": "read_artifact",
            "error": {"code": "unavailable", "message": "Artifact lease expired."}
        });
        let result = call_tool(ToolOutcome::rejected(
            payload.clone(),
            "Artifact lease expired.",
        ));
        assert_eq!(result["isError"], true);
        assert_eq!(result["content"].as_array().unwrap().len(), 1);
        assert_eq!(result["content"][0]["text"], "Artifact lease expired.");
        assert_eq!(result["structuredContent"], payload);
    }

    #[test]
    fn uncertain_results_are_normal_results_with_a_text_mirror() {
        let payload = json!({
            "status": "uncertain",
            "possibly_changed": true,
            "observed": null,
            "host": {"provider": "core", "return_code": 0}
        });
        let result = call_tool(ToolOutcome::uncertain(payload.clone()));
        assert!(result.get("isError").is_none());
        assert_eq!(result["structuredContent"], payload);
        assert_eq!(
            serde_json::from_str::<Value>(result["content"][0]["text"].as_str().unwrap()).unwrap(),
            payload
        );
    }

    #[test]
    fn planned_diagnostic_text_is_bounded_without_truncating_the_payload() {
        let payload = json!({"status": "uncertain", "detail": "x".repeat(MAX_TOOL_TEXT_CHARS + 8)});
        let result = call_tool(ToolOutcome::uncertain(payload.clone()));
        let text = result["content"][0]["text"].as_str().unwrap();
        assert_eq!(text.chars().count(), MAX_TOOL_TEXT_CHARS);
        assert_eq!(result["structuredContent"], payload);

        let rejection = call_tool(ToolOutcome::rejected(
            json!({"status": "rejected", "error": {"code": "read_failed", "message": "bad"}}),
            &"é".repeat(MAX_TOOL_TEXT_CHARS + 4),
        ));
        assert_eq!(
            rejection["content"][0]["text"]
                .as_str()
                .unwrap()
                .chars()
                .count(),
            MAX_TOOL_TEXT_CHARS
        );
    }
}
