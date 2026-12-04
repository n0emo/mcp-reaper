use std::io::{self, BufRead, Read, Write};

use serde_json::{Value, json};

use crate::bridge::Bridge;
use crate::tools::{self, Tool};

const PROTOCOL_VERSION: &str = "2025-11-25";
const MAX_LINE_BYTES: u64 = 1024 * 1024;

pub fn serve(mut input: impl BufRead, mut output: impl Write, bridge: &Bridge) -> io::Result<()> {
    let mut line = Vec::new();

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
            let empty_arguments = serde_json::Map::new();
            let arguments = match params.get("arguments") {
                Some(Value::Object(arguments)) => arguments,
                None => &empty_arguments,
                _ => return Some(error(id, -32602, "Expected arguments object")),
            };
            call_tool(tool.call(arguments, bridge))
        }
        _ => return Some(error(id, -32601, "Method not found")),
    };

    Some(json!({ "jsonrpc": "2.0", "id": id, "result": result }))
}

fn call_tool(result: Result<Value, String>) -> Value {
    match result {
        Ok(result) => json!({
            "content": [{ "type": "text", "text": result.to_string() }],
            "structuredContent": result
        }),
        Err(message) => tool_error(&message),
    }
}

fn tool_error(message: &str) -> Value {
    json!({
        "content": [{ "type": "text", "text": message }],
        "isError": true
    })
}

fn error(id: Value, code: i32, message: &str) -> Value {
    json!({ "jsonrpc": "2.0", "id": id, "error": { "code": code, "message": message } })
}
