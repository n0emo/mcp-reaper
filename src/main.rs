mod bridge;
mod mcp;
mod tools;

use std::env;
use std::io;
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use bridge::Bridge;

const TIMEOUT_MS: u64 = 3000;

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("mcp-reaper: {error}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    let mut directory = None;
    let mut timeout_ms = TIMEOUT_MS;

    while let Some(arg) = args.next() {
        match arg.to_str() {
            Some("--help" | "-h") => {
                println!(
                    "Usage: mcp-reaper [--bridge-dir PATH] [--timeout-ms MS]\n\n\
                     Inspect REAPER projects and edit MIDI over MCP stdio.\n\
                     The bridge directory defaults to MCP_REAPER_BRIDGE_DIR or ~/.mcp-reaper/bridge.\n\
                     The response timeout defaults to {TIMEOUT_MS} ms."
                );
                return Ok(());
            }
            Some("--version" | "-V") => {
                println!("mcp-reaper {}", env!("CARGO_PKG_VERSION"));
                return Ok(());
            }
            Some("--bridge-dir") => {
                let path = args
                    .next()
                    .filter(|value| !value.is_empty())
                    .ok_or("--bridge-dir requires a path")?;
                directory = Some(PathBuf::from(path));
            }
            Some("--timeout-ms") => {
                timeout_ms = args
                    .next()
                    .and_then(|value| value.to_str()?.parse().ok())
                    .filter(|value| *value > 0)
                    .ok_or("--timeout-ms requires a positive integer")?;
            }
            _ => return Err(format!("unknown argument {:?}; see --help", arg)),
        }
    }

    let bridge = Bridge::new(directory, Duration::from_millis(timeout_ms));
    mcp::serve(io::stdin().lock(), io::stdout().lock(), &bridge).map_err(|error| error.to_string())
}
