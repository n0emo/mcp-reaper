//! Opt-in bounded startup tracing for the REAPER bootstrap extension.
//!
//! Tracing is inactive unless `MCP_REAPER_STARTUP_TRACE` names a non-empty
//! file path. Events are buffered in bounded memory and flushed after
//! `startup_timer` finishes.

use std::fmt::Write as _;
use std::fs::OpenOptions;
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Instant;

const MAX_TRACE_ENTRIES: usize = 64;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TraceEntry {
    pub event: &'static str,
    pub elapsed_us: u64,
    pub detail: Option<String>,
}

pub struct StartupTrace {
    start: Instant,
    path: PathBuf,
    entries: Vec<TraceEntry>,
}

static TRACE: Mutex<Option<StartupTrace>> = Mutex::new(None);

fn escape_json_str(value: &str) -> String {
    let mut out = String::with_capacity(value.len() + 2);
    out.push('"');
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

impl StartupTrace {
    pub fn new(path: PathBuf, start: Instant) -> Self {
        Self {
            start,
            path,
            entries: Vec::with_capacity(16),
        }
    }

    pub fn record(&mut self, event: &'static str, detail: Option<String>) {
        if self.entries.len() >= MAX_TRACE_ENTRIES {
            return;
        }
        let elapsed_us = self.start.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
        self.entries.push(TraceEntry {
            event,
            elapsed_us,
            detail,
        });
    }

    #[cfg(test)]
    pub fn entries(&self) -> &[TraceEntry] {
        &self.entries
    }

    pub fn format_lines(&self, pid: u32) -> String {
        let mut out = String::new();
        for entry in &self.entries {
            let detail = match &entry.detail {
                Some(text) => escape_json_str(text),
                None => "null".to_owned(),
            };
            let _ = writeln!(
                out,
                "{{\"source\":\"bootstrap\",\"event\":{},\"elapsed_us\":{},\"pid\":{},\"detail\":{}}}",
                escape_json_str(entry.event),
                entry.elapsed_us,
                pid,
                detail
            );
        }
        out
    }

    pub fn flush(&mut self) -> std::io::Result<()> {
        if self.entries.is_empty() {
            return Ok(());
        }
        if let Some(parent) = self.path.parent()
            && !parent.as_os_str().is_empty()
        {
            let _ = std::fs::create_dir_all(parent);
        }
        let text = self.format_lines(std::process::id());
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)?;
        file.write_all(text.as_bytes())?;
        self.entries.clear();
        Ok(())
    }
}

pub fn init_from_path(path: Option<&Path>) {
    let next = path
        .filter(|value| !value.as_os_str().is_empty())
        .map(|value| StartupTrace::new(value.to_path_buf(), Instant::now()));
    if let Ok(mut guard) = TRACE.lock() {
        *guard = next;
    }
}

pub fn init_from_env() {
    let value = std::env::var_os("MCP_REAPER_STARTUP_TRACE");
    let path = value
        .as_deref()
        .filter(|raw| !raw.is_empty())
        .map(Path::new);
    init_from_path(path);
}

pub fn record(event: &'static str, detail: Option<&str>) {
    let Ok(mut guard) = TRACE.lock() else {
        return;
    };
    if let Some(trace) = guard.as_mut() {
        trace.record(event, detail.map(str::to_owned));
    }
}

pub fn flush() {
    let Ok(mut guard) = TRACE.lock() else {
        return;
    };
    if let Some(trace) = guard.as_mut() {
        let _ = trace.flush();
    }
}

#[cfg(test)]
mod tests {
    use super::{MAX_TRACE_ENTRIES, StartupTrace};
    use std::time::{Instant, SystemTime, UNIX_EPOCH};

    #[test]
    fn startup_trace_buffers_caps_and_flushes_jsonl() {
        let dir = std::env::temp_dir().join(format!(
            "reaper_mcp_reaper_trace_test_{}_{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        let path = dir.join("startup-trace.jsonl");
        let mut trace = StartupTrace::new(path.clone(), Instant::now());
        trace.record("entry", Some("hello \"world\"\nline2".to_owned()));
        for index in 0..MAX_TRACE_ENTRIES + 10 {
            trace.record("step", Some(format!("n={index}")));
        }
        assert_eq!(trace.entries().len(), MAX_TRACE_ENTRIES);
        trace.flush().expect("flush trace");
        assert!(trace.entries().is_empty());

        let contents = std::fs::read_to_string(&path).expect("read flushed trace");
        let lines: Vec<&str> = contents.lines().collect();
        assert_eq!(lines.len(), MAX_TRACE_ENTRIES);
        assert!(lines[0].contains("\"source\":\"bootstrap\""));
        assert!(lines[0].contains("\"event\":\"entry\""));
        assert!(lines[0].contains("\"detail\":\"hello \\\"world\\\"\\nline2\""));

        // Flushing an empty buffer does not append duplicates.
        trace.flush().expect("flush empty trace");
        assert_eq!(
            std::fs::read_to_string(&path)
                .expect("re-read trace")
                .lines()
                .count(),
            MAX_TRACE_ENTRIES
        );

        let _ = std::fs::remove_dir_all(&dir);
    }
}
