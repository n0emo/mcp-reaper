//! CLI entry point for the internal persistent bridge filesystem helper.
//!
//! The protocol and lifecycle are documented in
//! `docs/plans/windows-bridge-fs.md`.  This module only parses the fixed
//! supervisor invocation and delegates to the reviewed handle-relative
//! Windows backend.  It contains no shell invocation and no MCP tool surface.

use std::ffi::{OsStr, OsString};
use std::path::PathBuf;

use serde_json::{Value, json};

pub const SUBCOMMAND: &str = "bridge-fs";

#[derive(Debug)]
pub struct CliError {
    pub exit: u8,
    pub message: String,
}

impl CliError {
    fn usage(message: impl Into<String>) -> Self {
        Self {
            exit: 2,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for CliError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.message)
    }
}

struct Parsed {
    bridge_dir: PathBuf,
    instance_id: String,
    session_id: String,
    reaper_pid: u32,
    reaper_start_filetime: u64,
    nonce: String,
}

fn valid_hex32(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn decimal_u32(value: &OsStr, flag: &str) -> Result<u32, CliError> {
    let text = value
        .to_str()
        .ok_or_else(|| CliError::usage(format!("{flag} requires decimal ASCII")))?;
    if text.is_empty() || text.len() > 10 || !text.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(CliError::usage(format!(
            "{flag} requires a decimal integer"
        )));
    }
    let parsed = text
        .parse::<u64>()
        .map_err(|_| CliError::usage(format!("{flag} is out of range")))?;
    if parsed == 0 || parsed > i32::MAX as u64 {
        return Err(CliError::usage(format!("{flag} is out of range")));
    }
    Ok(parsed as u32)
}

fn decimal_u64(value: &OsStr, flag: &str) -> Result<u64, CliError> {
    let text = value
        .to_str()
        .ok_or_else(|| CliError::usage(format!("{flag} requires decimal ASCII")))?;
    if text.is_empty() || text.len() > 20 || !text.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(CliError::usage(format!(
            "{flag} requires a decimal integer"
        )));
    }
    let parsed = text
        .parse::<u64>()
        .map_err(|_| CliError::usage(format!("{flag} is out of range")))?;
    if parsed == 0 {
        return Err(CliError::usage(format!("{flag} must be nonzero")));
    }
    Ok(parsed)
}

/// Parse `bridge-fs --protocol 1 ...`. Only the fixed supervisor invocation is
/// accepted; every flag is required exactly once and no trailing argument is
/// allowed.
fn parse_argv<I>(args: I) -> Result<Parsed, CliError>
where
    I: IntoIterator<Item = OsString>,
{
    let mut args = args.into_iter();
    let command = args
        .next()
        .ok_or_else(|| CliError::usage("expected the internal 'bridge-fs' subcommand"))?;
    if command.to_str() != Some(SUBCOMMAND) {
        return Err(CliError::usage(format!(
            "expected the internal '{SUBCOMMAND}' subcommand; see --help"
        )));
    }
    let mut protocol = None;
    let mut bridge_dir = None;
    let mut instance_id = None;
    let mut session_id = None;
    let mut reaper_pid = None;
    let mut reaper_start_filetime = None;
    let mut nonce = None;
    while let Some(argument) = args.next() {
        let flag = argument
            .to_str()
            .ok_or_else(|| CliError::usage("unrepresentable bridge-fs argument"))?;
        let mut value = |name: &str| -> Result<OsString, CliError> {
            args.next()
                .filter(|value| !value.is_empty())
                .ok_or_else(|| CliError::usage(format!("{name} requires a value")))
        };
        match flag {
            "--protocol" => {
                if protocol.is_some() {
                    return Err(CliError::usage("--protocol may only be supplied once"));
                }
                let value = value("--protocol")?;
                if value.to_str() != Some("1") {
                    return Err(CliError::usage("--protocol requires the value 1"));
                }
                protocol = Some(1u32);
            }
            "--bridge-dir" => {
                if bridge_dir.is_some() {
                    return Err(CliError::usage("--bridge-dir may only be supplied once"));
                }
                let value = value("--bridge-dir")?;
                let path = PathBuf::from(value);
                if !path.is_absolute() {
                    return Err(CliError::usage("--bridge-dir must be an absolute path"));
                }
                bridge_dir = Some(path);
            }
            "--instance-id" => {
                if instance_id.is_some() {
                    return Err(CliError::usage("--instance-id may only be supplied once"));
                }
                let value = value("--instance-id")?
                    .into_string()
                    .map_err(|_| CliError::usage("--instance-id must be UTF-8"))?;
                if !valid_hex32(&value) {
                    return Err(CliError::usage(
                        "--instance-id requires 32 lowercase hexadecimal characters",
                    ));
                }
                instance_id = Some(value);
            }
            "--session-id" => {
                if session_id.is_some() {
                    return Err(CliError::usage("--session-id may only be supplied once"));
                }
                let value = value("--session-id")?
                    .into_string()
                    .map_err(|_| CliError::usage("--session-id must be UTF-8"))?;
                if !valid_hex32(&value) {
                    return Err(CliError::usage(
                        "--session-id requires 32 lowercase hexadecimal characters",
                    ));
                }
                session_id = Some(value);
            }
            "--nonce" => {
                if nonce.is_some() {
                    return Err(CliError::usage("--nonce may only be supplied once"));
                }
                let value = value("--nonce")?
                    .into_string()
                    .map_err(|_| CliError::usage("--nonce must be UTF-8"))?;
                if !valid_hex32(&value) {
                    return Err(CliError::usage(
                        "--nonce requires 32 lowercase hexadecimal characters",
                    ));
                }
                nonce = Some(value);
            }
            "--reaper-pid" => {
                if reaper_pid.is_some() {
                    return Err(CliError::usage("--reaper-pid may only be supplied once"));
                }
                let value = value("--reaper-pid")?;
                reaper_pid = Some(decimal_u32(&value, "--reaper-pid")?);
            }
            "--reaper-start-filetime" => {
                if reaper_start_filetime.is_some() {
                    return Err(CliError::usage(
                        "--reaper-start-filetime may only be supplied once",
                    ));
                }
                let value = value("--reaper-start-filetime")?;
                reaper_start_filetime = Some(decimal_u64(&value, "--reaper-start-filetime")?);
            }
            _ => {
                return Err(CliError::usage(format!(
                    "unknown bridge-fs argument {flag:?}; see --help"
                )));
            }
        }
    }
    if protocol != Some(1) {
        return Err(CliError::usage("--protocol 1 is required"));
    }
    Ok(Parsed {
        bridge_dir: bridge_dir.ok_or_else(|| CliError::usage("--bridge-dir is required"))?,
        instance_id: instance_id.ok_or_else(|| CliError::usage("--instance-id is required"))?,
        session_id: session_id.ok_or_else(|| CliError::usage("--session-id is required"))?,
        reaper_pid: reaper_pid.ok_or_else(|| CliError::usage("--reaper-pid is required"))?,
        reaper_start_filetime: reaper_start_filetime
            .ok_or_else(|| CliError::usage("--reaper-start-filetime is required"))?,
        nonce: nonce.ok_or_else(|| CliError::usage("--nonce is required"))?,
    })
}

fn build_generation() -> Value {
    let identity = crate::build_identity::identity();
    let source = identity
        .as_ref()
        .and_then(|value| value.get("source"))
        .cloned()
        .unwrap_or(Value::Null);
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "source": source,
        "bridge_manifest_sha256": crate::build_identity::bridge_manifest_sha256(),
    })
}

/// Wire-ready helper for `src/main.rs`.
pub fn run_from_args<I>(args: I) -> Result<(), CliError>
where
    I: IntoIterator<Item = OsString>,
{
    let parsed = parse_argv(args)?;
    #[cfg(windows)]
    {
        let config = crate::artifacts::windows_bridge_fs::BridgeFsConfig {
            bridge_dir: parsed.bridge_dir,
            instance_id: parsed.instance_id,
            session_id: parsed.session_id,
            reaper_pid: parsed.reaper_pid,
            reaper_start_filetime: parsed.reaper_start_filetime,
            nonce: parsed.nonce,
            build_generation: build_generation(),
        };
        let mut printed = false;
        let result = crate::artifacts::windows_bridge_fs::run(config, &mut |ready| {
            if !printed {
                printed = true;
                println!("{}", serde_json::to_string(ready).unwrap_or_default());
            }
        });
        result.map_err(|error| CliError {
            exit: error.exit,
            message: error.to_string(),
        })
    }
    #[cfg(not(windows))]
    {
        let _ = parsed;
        Err(CliError {
            exit: 3,
            message: "bridge-fs is unsupported on this platform; no files were created".to_owned(),
        })
    }
}
