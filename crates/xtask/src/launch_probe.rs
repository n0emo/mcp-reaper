use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    env, fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

const PROBE_INTERVAL: Duration = Duration::from_millis(50);
const ACK_THRESHOLD_MS: f64 = 75.0;
const SUSTAINED_STREAK: usize = 5;
const DEFAULT_PAIRS: usize = 5;
const DEFAULT_WINDOW_SECONDS: u64 = 30;
const SHUTDOWN_GRACE: Duration = Duration::from_secs(3);

const VALID_CONFIGS: [&str; 4] = [
    "bare",
    "extension_autostart_off",
    "autostart_no_client",
    "autostart_with_client",
];

const STARTUP_PROBE_LUA: &str = r#"local resource = reaper.GetResourcePath()
local sep = package.config:sub(1, 1)
local probe_dir = resource .. sep .. "launch-probe"
local ping_path = probe_dir .. sep .. "ping.txt"
local ack_path = probe_dir .. sep .. "ack.txt"
local ack_tmp = probe_dir .. sep .. "ack.tmp"
local ready_path = probe_dir .. sep .. "probe-ready.txt"
local stop_path = probe_dir .. sep .. "stop.txt"
local last_seq = nil
local ready_written = false

local function read_text(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local s = f:read("*a")
    f:close()
    return s
end

local function write_atomic(path, tmp, data)
    local f = io.open(tmp, "wb")
    if not f then return false end
    f:write(data)
    f:close()
    os.remove(path)
    return os.rename(tmp, path) == true
end

local function exists(path)
    local f = io.open(path, "rb")
    if f then f:close(); return true end
    return false
end

local function loop()
    if not ready_written then
        ready_written = true
        write_atomic(ready_path, ready_path .. ".tmp", "ready\n")
    end
    if exists(stop_path) then
        reaper.Main_OnCommand(40004, 0)
        return
    end
    local ping = read_text(ping_path)
    if ping and ping ~= "" and ping ~= last_seq then
        local count = reaper.GetProjectStateChangeCount(0)
        if write_atomic(ack_path, ack_tmp, ping .. ":" .. tostring(count) .. "\n") then
            last_seq = ping
        end
    end
    reaper.defer(loop)
end

reaper.defer(loop)
"#;

#[derive(Clone, Debug)]
struct Options {
    reaper: PathBuf,
    package: Option<PathBuf>,
    pairs: usize,
    window_seconds: u64,
    configs: Vec<String>,
    output: Option<PathBuf>,
    self_test: bool,
}

#[derive(Clone, Debug, PartialEq)]
pub struct TraceSummary {
    pub event_count: usize,
    pub events: BTreeMap<String, u64>,
    pub prepare_skipped: bool,
    pub spawn_counts: BTreeMap<String, u64>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PingOutcome {
    pub first_ack_ms: Option<f64>,
    pub sustained_responsive_ms: Option<f64>,
    pub longest_stall_ms: f64,
    pub probe_count: usize,
    pub slow_probes: usize,
    pub timed_out: bool,
    pub exited_early: bool,
    pub exit_code: Option<i32>,
}

#[derive(Clone, Debug)]
pub struct ProbeRun {
    pub pair_index: usize,
    pub order_in_pair: usize,
    pub paired_with: Option<String>,
    pub config: String,
    pub success: bool,
    pub error: Option<String>,
    pub ping: PingOutcome,
    pub bridge_ready_ms: Option<f64>,
    pub trace: Option<TraceSummary>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct MetricSummary {
    pub count: usize,
    pub median_ms: f64,
    pub p95_ms: f64,
    pub max_ms: f64,
}

fn usage_error(message: &str) -> anyhow::Error {
    anyhow::anyhow!(
        "{message}\nusage: cargo xtask launch-probe [--reaper PATH] [--package PATH] [--pairs N] [--window-seconds S] [--configs CSV] [--output PATH] [--self-test]"
    )
}

fn parse_args<I>(args: I) -> Result<Options>
where
    I: IntoIterator<Item = String>,
{
    let mut reaper = env::var_os("REAPER_EXE")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            if cfg!(windows) {
                PathBuf::from(r"C:\Program Files\REAPER (x64)\reaper.exe")
            } else if cfg!(target_os = "macos") {
                PathBuf::from("/Applications/REAPER.app/Contents/MacOS/REAPER")
            } else {
                PathBuf::from("reaper")
            }
        });
    let mut package = None;
    let mut pairs = DEFAULT_PAIRS;
    let mut window_seconds = DEFAULT_WINDOW_SECONDS;
    let mut configs = vec![
        "extension_autostart_off".to_owned(),
        "autostart_no_client".to_owned(),
        "autostart_with_client".to_owned(),
    ];
    let mut output = None;
    let mut self_test = false;

    let mut iter = args.into_iter();
    while let Some(flag) = iter.next() {
        match flag.as_str() {
            "--reaper" => {
                let value = iter
                    .next()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| usage_error("--reaper requires a value"))?;
                reaper = PathBuf::from(value);
            }
            "--package" => {
                let value = iter
                    .next()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| usage_error("--package requires a value"))?;
                package = Some(PathBuf::from(value));
            }
            "--pairs" => {
                let value = iter
                    .next()
                    .ok_or_else(|| usage_error("--pairs requires a value"))?;
                pairs = value
                    .parse::<usize>()
                    .map_err(|_| usage_error("--pairs must be a positive integer"))?;
                ensure!(pairs >= 1, "--pairs must be >= 1");
            }
            "--window-seconds" => {
                let value = iter
                    .next()
                    .ok_or_else(|| usage_error("--window-seconds requires a value"))?;
                window_seconds = value
                    .parse::<u64>()
                    .map_err(|_| usage_error("--window-seconds must be a positive integer"))?;
                ensure!(window_seconds >= 1, "--window-seconds must be >= 1");
            }
            "--configs" => {
                let value = iter
                    .next()
                    .ok_or_else(|| usage_error("--configs requires a comma-separated list"))?;
                let parsed: Vec<String> = value
                    .split(',')
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
                    .collect();
                ensure!(!parsed.is_empty(), "--configs cannot be empty");
                for name in &parsed {
                    ensure!(
                        VALID_CONFIGS.contains(&name.as_str()),
                        "unknown config `{name}`; expected one of {}",
                        VALID_CONFIGS.join(", ")
                    );
                }
                configs = parsed;
            }
            "--output" => {
                let value = iter
                    .next()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| usage_error("--output requires a path"))?;
                output = Some(PathBuf::from(value));
            }
            "--self-test" => {
                self_test = true;
            }
            "-h" | "--help" => {
                println!(
                    "usage: cargo xtask launch-probe [--reaper PATH] [--package PATH] [--pairs N] [--window-seconds S] [--configs CSV] [--output PATH] [--self-test]"
                );
                std::process::exit(0);
            }
            unknown => return Err(usage_error(&format!("unknown option: {unknown}"))),
        }
    }

    Ok(Options {
        reaper,
        package,
        pairs,
        window_seconds,
        configs,
        output,
        self_test,
    })
}

pub fn nearest_rank_percentile(samples: &[f64], percentile: f64) -> Option<f64> {
    if samples.is_empty() || !(0.0..=100.0).contains(&percentile) || percentile <= 0.0 {
        return None;
    }
    let mut ordered = samples.to_vec();
    ordered.sort_by(|left, right| left.total_cmp(right));
    let rank = ((percentile / 100.0) * ordered.len() as f64)
        .ceil()
        .clamp(1.0, ordered.len() as f64) as usize;
    ordered.get(rank - 1).copied()
}

pub fn summarize_metrics(samples: &[f64]) -> Option<MetricSummary> {
    if samples.is_empty() {
        return None;
    }
    Some(MetricSummary {
        count: samples.len(),
        median_ms: nearest_rank_percentile(samples, 50.0)?,
        p95_ms: nearest_rank_percentile(samples, 95.0)?,
        max_ms: *samples.iter().max_by(|left, right| left.total_cmp(right))?,
    })
}

pub fn parse_trace_jsonl(contents: &str) -> Result<TraceSummary> {
    let mut summary = TraceSummary {
        event_count: 0,
        events: BTreeMap::new(),
        prepare_skipped: false,
        spawn_counts: BTreeMap::new(),
    };
    for line in contents.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let value: Value = serde_json::from_str(trimmed)
            .with_context(|| format!("invalid trace JSON: {trimmed}"))?;
        let source = value["source"].as_str().unwrap_or("unknown");
        let event = value["event"].as_str().unwrap_or("unknown");
        let elapsed_us = value["elapsed_us"].as_u64().unwrap_or(0);
        summary.event_count += 1;
        summary
            .events
            .insert(format!("{source}.{event}"), elapsed_us);
        if source == "bootstrap" && event == "prepare_skipped" {
            summary.prepare_skipped = true;
        }
        if source == "lua_spawns"
            && event == "spawn_counts"
            && let Some(detail) = value["detail"].as_str()
        {
            for part in detail.split(',') {
                if let Some((key, raw_count)) = part.split_once('=')
                    && let Ok(count) = raw_count.trim().parse::<u64>()
                {
                    summary.spawn_counts.insert(key.trim().to_owned(), count);
                }
            }
        }
    }
    Ok(summary)
}

fn write_atomic(path: &Path, tmp: &Path, bytes: &[u8]) -> Result<()> {
    for attempt in 0..8 {
        let attempt_res = (|| -> std::io::Result<()> {
            fs::write(tmp, bytes)?;
            match fs::remove_file(path) {
                Ok(()) => {}
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
                Err(err) => return Err(err),
            }
            fs::rename(tmp, path)?;
            Ok(())
        })();
        match attempt_res {
            Ok(()) => return Ok(()),
            Err(err)
                if cfg!(windows)
                    && err.kind() == std::io::ErrorKind::PermissionDenied
                    && attempt < 7 =>
            {
                thread::sleep(Duration::from_millis(3));
            }
            Err(err) => return Err(err.into()),
        }
    }
    unreachable!()
}

pub fn run_ping_loop(
    probe_dir: &Path,
    spawn_time: Instant,
    window: Duration,
    mut check_alive: impl FnMut() -> Result<Option<i32>>,
) -> Result<PingOutcome> {
    let ping_path = probe_dir.join("ping.txt");
    let ping_tmp = probe_dir.join("ping.tmp");
    let ack_path = probe_dir.join("ack.txt");

    let window_end = spawn_time + window;
    let mut seq = 0u64;
    let mut outstanding: Option<(u64, Instant, f64)> = None;
    let mut next_send = spawn_time;

    let mut first_ack_ms = None;
    let mut sustained_responsive_ms = None;
    let mut longest_stall_ms = 0.0f64;
    let mut probe_count = 0usize;
    let mut slow_probes = 0usize;
    let mut consecutive_ok = 0usize;
    let mut streak_start_ms = 0.0f64;
    let mut exited_early = false;
    let mut exit_code = None;

    while Instant::now() < window_end {
        if let Some(code) = check_alive()? {
            exited_early = true;
            exit_code = Some(code);
            break;
        }

        let now = Instant::now();
        if outstanding.is_none() && now >= next_send {
            seq += 1;
            let payload = format!("{seq}");
            write_atomic(&ping_path, &ping_tmp, payload.as_bytes())?;
            let sent_at = Instant::now();
            let sent_offset_ms = sent_at.duration_since(spawn_time).as_secs_f64() * 1000.0;
            outstanding = Some((seq, sent_at, sent_offset_ms));
            next_send = sent_at + PROBE_INTERVAL;
        }

        if let Some((expected_seq, sent_at, sent_offset_ms)) = outstanding {
            let prefix = format!("{expected_seq}:");
            if let Ok(ack) = fs::read_to_string(&ack_path)
                && ack.starts_with(&prefix)
            {
                let ack_time = Instant::now();
                let latency_ms = ack_time.duration_since(sent_at).as_secs_f64() * 1000.0;
                let ack_offset_ms = ack_time.duration_since(spawn_time).as_secs_f64() * 1000.0;
                probe_count += 1;
                if first_ack_ms.is_none() {
                    first_ack_ms = Some(ack_offset_ms);
                }
                if latency_ms > longest_stall_ms {
                    longest_stall_ms = latency_ms;
                }
                if latency_ms <= ACK_THRESHOLD_MS {
                    if consecutive_ok == 0 {
                        streak_start_ms = sent_offset_ms;
                    }
                    consecutive_ok += 1;
                    if consecutive_ok >= SUSTAINED_STREAK && sustained_responsive_ms.is_none() {
                        sustained_responsive_ms = Some(streak_start_ms);
                    }
                } else {
                    slow_probes += 1;
                    consecutive_ok = 0;
                }
                outstanding = None;
            }
        }

        thread::sleep(Duration::from_millis(2));
    }

    if let Some((_seq, sent_at, _offset)) = outstanding {
        let trailing_ms = Instant::now().duration_since(sent_at).as_secs_f64() * 1000.0;
        if trailing_ms > longest_stall_ms {
            longest_stall_ms = trailing_ms;
        }
    }

    let timed_out = first_ack_ms.is_none() || sustained_responsive_ms.is_none();
    Ok(PingOutcome {
        first_ack_ms,
        sustained_responsive_ms,
        longest_stall_ms,
        probe_count,
        slow_probes,
        timed_out,
        exited_early,
        exit_code,
    })
}

fn host_reaper_resource_dir() -> Option<PathBuf> {
    if let Some(dir) = env::var_os("REAPER_RESOURCE_DIR").filter(|s| !s.is_empty()) {
        return Some(PathBuf::from(dir));
    }
    if cfg!(target_os = "macos") {
        return env::var_os("HOME")
            .map(PathBuf::from)
            .map(|home| home.join("Library/Application Support/REAPER"));
    }
    if cfg!(windows) {
        return env::var_os("APPDATA")
            .or_else(|| env::var_os("USERPROFILE"))
            .map(PathBuf::from)
            .map(|base| base.join("REAPER"));
    }
    env::var_os("XDG_CONFIG_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| env::var_os("HOME").map(|h| PathBuf::from(h).join(".config")))
        .map(|base| base.join("REAPER"))
}

fn prepare_profile(profile_dir: &Path) -> Result<(PathBuf, PathBuf)> {
    fs::create_dir_all(profile_dir.join("Scripts"))?;
    fs::create_dir_all(profile_dir.join("launch-probe"))?;

    if let Some(existing) = host_reaper_resource_dir().filter(|p| p.is_dir()) {
        for name in [
            "reaper-license.rk",
            "reaper-reginfo2.ini",
            "reaper-install-rev.txt",
        ] {
            let src = existing.join(name);
            if src.is_file() {
                let _ = fs::copy(&src, profile_dir.join(name));
            }
        }
        if !cfg!(target_os = "macos")
            && let Ok(entries) = fs::read_dir(&existing)
        {
            for entry in entries.flatten() {
                let name = entry.file_name();
                let name_str = name.to_string_lossy();
                if (name_str.starts_with("reaper-vstplugins")
                    || name_str.starts_with("reaper-clap"))
                    && name_str.ends_with(".ini")
                    && entry.path().is_file()
                {
                    let _ = fs::copy(entry.path(), profile_dir.join(&*name_str));
                }
            }
        }
    }

    let mut settings = String::from("[reaper]\nnewprojdo=0\nofflineinact=0\nvstpathlinux=\n");
    if cfg!(target_os = "macos") {
        let vst_compat = 0x0345 | 0xe000;
        settings.push_str(&format!(
            "vstfullstate={vst_compat}\nvst_scan=0\nvstpath_arm64=\nvstpath64=\n\
             audiocfgopen=0\ncoreaudiobs=512\ncoreaudioindevnew=<none>\ncoreaudiooutdevnew=<none>\n"
        ));
        for bc in ["reaper-auplugins_arm64-bc.ini", "reaper-auplugins64-bc.ini"] {
            let _ = fs::OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(profile_dir.join(bc));
        }
    } else if cfg!(target_os = "linux") {
        settings.push_str(
            "linux_audio_mode=2\nlinux_audio_srate=44100\nlinux_audio_bsize=256\n\
             linux_audio_nch_in=2\nlinux_audio_nch_out=2\n",
        );
    } else if cfg!(windows) {
        settings.push_str(
            "audiocfgopen=0\n[audioconfig]\nmode=4\nallow_sr_override=1\n\
             dummy_srate=44100\ndummy_blocksize=1024\n",
        );
    }

    let ini_path = profile_dir.join("reaper.ini");
    fs::write(&ini_path, settings)?;

    let project_path = profile_dir.join("probe.rpp");
    fs::write(&project_path, "<REAPER_PROJECT 0.1 \"7.0\" 0\n>\n")?;

    fs::write(
        profile_dir.join("Scripts").join("__startup.lua"),
        STARTUP_PROBE_LUA,
    )?;

    Ok((ini_path, project_path))
}

fn built_extension_filename() -> &'static str {
    if cfg!(windows) {
        "reaper_mcp_reaper.dll"
    } else if cfg!(target_os = "macos") {
        "libreaper_mcp_reaper.dylib"
    } else {
        "libreaper_mcp_reaper.so"
    }
}

fn installed_extension_filename() -> &'static str {
    if cfg!(windows) {
        "reaper_mcp_reaper.dll"
    } else if cfg!(target_os = "macos") {
        "reaper_mcp_reaper.dylib"
    } else {
        "reaper_mcp_reaper.so"
    }
}

fn server_filename() -> &'static str {
    if cfg!(windows) {
        "mcp-reaper.exe"
    } else {
        "mcp-reaper"
    }
}

fn package_os_prefix() -> Result<&'static str> {
    if cfg!(all(target_os = "linux", target_arch = "x86_64")) {
        Ok("os_linux_x86_64/")
    } else if cfg!(all(target_os = "linux", target_arch = "aarch64")) {
        Ok("os_linux_aarch64/")
    } else if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
        Ok("os_mac_arm64/")
    } else if cfg!(all(target_os = "macos", target_arch = "x86_64")) {
        Ok("os_mac_x86_64/")
    } else if cfg!(all(target_os = "windows", target_arch = "x86_64")) {
        Ok("os_win_x64/")
    } else if cfg!(all(target_os = "windows", target_arch = "aarch64")) {
        Ok("os_win_arm64ec/")
    } else {
        bail!("unsupported host platform for package extraction")
    }
}

fn find_built_artifact(filename: &str) -> Result<PathBuf> {
    let host_triple = crate::build_release::host().ok();
    let mut candidates = Vec::new();
    if let Some(ref triple) = host_triple {
        candidates.push(
            Path::new("target")
                .join(triple)
                .join("release")
                .join(filename),
        );
        candidates.push(
            Path::new("target")
                .join(triple)
                .join("debug")
                .join(filename),
        );
    }
    candidates.push(Path::new("target").join("release").join(filename));
    candidates.push(Path::new("target").join("debug").join(filename));
    candidates
        .into_iter()
        .find(|candidate| candidate.is_file())
        .with_context(|| {
            format!(
                "missing built artifact `{filename}`; build release/debug targets first or pass --package"
            )
        })
}

fn stage_extension(
    profile_dir: &Path,
    package: Option<&Path>,
    autostart_off: bool,
) -> Result<PathBuf> {
    let server_dest = if let Some(pkg_path) = package {
        let prefix = package_os_prefix()?;
        let file = fs::File::open(pkg_path)
            .with_context(|| format!("opening ReaperPkg {}", pkg_path.display()))?;
        let mut archive = zip::ZipArchive::new(file)?;
        for index in 0..archive.len() {
            let mut entry = archive.by_index(index)?;
            let name = entry.name().to_owned();
            if entry.is_dir() || name == "reaper-package-info.txt" {
                continue;
            }
            let relative = if let Some(stripped) = name.strip_prefix(prefix) {
                stripped
            } else if name.starts_with("os_") {
                continue;
            } else {
                name.as_str()
            };
            let rel_path = Path::new(relative);
            ensure!(
                !rel_path.is_absolute()
                    && !rel_path
                        .components()
                        .any(|c| matches!(c, std::path::Component::ParentDir)),
                "unsafe archive member path: {name}"
            );
            let dest = profile_dir.join(rel_path);
            if let Some(parent) = dest.parent() {
                fs::create_dir_all(parent)?;
            }
            let mut out = fs::File::create(&dest)?;
            std::io::copy(&mut entry, &mut out)?;
        }
        let bin_dir = profile_dir.join("Scripts/mcp-reaper/bin");
        let staged_win = bin_dir.join("mcp-reaper.bin");
        let server = bin_dir.join(server_filename());
        if cfg!(windows) && staged_win.is_file() && !server.exists() {
            fs::rename(&staged_win, &server)?;
        }
        #[cfg(unix)]
        if server.is_file() {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&server, fs::Permissions::from_mode(0o755))?;
        }
        server
    } else {
        let ext_src = find_built_artifact(built_extension_filename())?;
        let server_src = find_built_artifact(server_filename())?;
        let user_plugins = profile_dir.join("UserPlugins");
        let scripts_dir = profile_dir.join("Scripts").join("mcp-reaper");
        let bin_dir = scripts_dir.join("bin");
        fs::create_dir_all(&user_plugins)?;
        fs::create_dir_all(&bin_dir)?;
        fs::copy(&ext_src, user_plugins.join(installed_extension_filename()))?;
        for entry in fs::read_dir("bridge")? {
            let entry = entry?;
            let path = entry.path();
            if path.extension().and_then(|s| s.to_str()) == Some("lua") && path.is_file() {
                fs::copy(&path, scripts_dir.join(entry.file_name()))?;
            }
        }
        let server_dest = bin_dir.join(server_filename());
        fs::copy(&server_src, &server_dest)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&server_dest, fs::Permissions::from_mode(0o755))?;
        }
        server_dest
    };

    if autostart_off {
        fs::write(
            profile_dir.join("reaper-extstate.ini"),
            "[mcp-reaper]\nautostart=off\n",
        )?;
    }

    Ok(server_dest)
}

fn spawn_client_readiness_probe(
    server_binary: PathBuf,
    bridge_dir: PathBuf,
    spawn_time: Instant,
    deadline: Instant,
    stop: Arc<AtomicBool>,
) -> thread::JoinHandle<Option<f64>> {
    thread::spawn(move || {
        while !stop.load(Ordering::Acquire) && Instant::now() < deadline {
            if !bridge_dir.join("instances").is_dir() {
                thread::sleep(Duration::from_millis(25));
                continue;
            }
            let Ok(mut child) = Command::new(&server_binary)
                .arg("--bridge-dir")
                .arg(&bridge_dir)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
            else {
                thread::sleep(Duration::from_millis(50));
                continue;
            };
            let (Some(mut stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            };
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            let init = json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "launch-probe", "version": "1"}
                }
            });
            let _ = writeln!(stdin, "{init}");
            let _ = stdin.flush();
            line.clear();
            if reader.read_line(&mut line).is_err() || line.is_empty() {
                let _ = child.kill();
                let _ = child.wait();
                thread::sleep(Duration::from_millis(50));
                continue;
            }
            let _ = writeln!(
                stdin,
                r#"{{"jsonrpc":"2.0","method":"notifications/initialized"}}"#
            );
            let _ = stdin.flush();

            let mut req_id = 2u64;
            let mut ready_ms = None;
            while !stop.load(Ordering::Acquire) && Instant::now() < deadline {
                let call = json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "get_project_name", "arguments": {}}
                });
                req_id += 1;
                if writeln!(stdin, "{call}").is_err() || stdin.flush().is_err() {
                    break;
                }
                line.clear();
                if reader.read_line(&mut line).is_err() || line.is_empty() {
                    break;
                }
                if let Ok(resp) = serde_json::from_str::<Value>(&line)
                    && resp["result"]["isError"] != Value::Bool(true)
                    && resp["result"]["structuredContent"]["name"]
                        .as_str()
                        .is_some()
                {
                    ready_ms = Some(spawn_time.elapsed().as_secs_f64() * 1000.0);
                    break;
                }
                thread::sleep(Duration::from_millis(25));
            }
            drop(stdin);
            let _ = child.kill();
            let _ = child.wait();
            if ready_ms.is_some() {
                return ready_ms;
            }
        }
        None
    })
}

fn wait_or_kill(child: &mut Child, stop_file: &Path, stop_tmp: &Path) {
    let _ = write_atomic(stop_file, stop_tmp, b"stop\n");
    let deadline = Instant::now() + SHUTDOWN_GRACE;
    while Instant::now() < deadline {
        if let Ok(Some(_)) = child.try_wait() {
            return;
        }
        thread::sleep(Duration::from_millis(25));
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn run_single_config(
    options: &Options,
    pair_index: usize,
    order_in_pair: usize,
    paired_with: Option<&str>,
    config: &str,
) -> ProbeRun {
    let temp = match tempfile::Builder::new()
        .prefix(&format!("mcp-launch-probe-{config}-"))
        .tempdir()
    {
        Ok(dir) => dir,
        Err(error) => {
            return ProbeRun {
                pair_index,
                order_in_pair,
                paired_with: paired_with.map(str::to_owned),
                config: config.to_owned(),
                success: false,
                error: Some(format!("failed to create scratch directory: {error}")),
                ping: PingOutcome {
                    first_ack_ms: None,
                    sustained_responsive_ms: None,
                    longest_stall_ms: 0.0,
                    probe_count: 0,
                    slow_probes: 0,
                    timed_out: true,
                    exited_early: false,
                    exit_code: None,
                },
                bridge_ready_ms: None,
                trace: None,
            };
        }
    };

    #[cfg(target_os = "macos")]
    let base_dir = fs::canonicalize(temp.path()).unwrap_or_else(|_| temp.path().to_path_buf());
    #[cfg(not(target_os = "macos"))]
    let base_dir = temp.path().to_path_buf();
    let profile_dir = base_dir.join("profile");
    let bridge_dir = base_dir.join("spool");
    let trace_path = base_dir.join("startup-trace.jsonl");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::create_dir_all(&bridge_dir);
        let _ = fs::set_permissions(&bridge_dir, fs::Permissions::from_mode(0o700));
    }

    let (ini_path, project_path) = match prepare_profile(&profile_dir) {
        Ok(paths) => paths,
        Err(error) => {
            return ProbeRun {
                pair_index,
                order_in_pair,
                paired_with: paired_with.map(str::to_owned),
                config: config.to_owned(),
                success: false,
                error: Some(format!("failed to prepare profile: {error}")),
                ping: PingOutcome {
                    first_ack_ms: None,
                    sustained_responsive_ms: None,
                    longest_stall_ms: 0.0,
                    probe_count: 0,
                    slow_probes: 0,
                    timed_out: true,
                    exited_early: false,
                    exit_code: None,
                },
                bridge_ready_ms: None,
                trace: None,
            };
        }
    };

    let server_binary = if config != "bare" {
        match stage_extension(
            &profile_dir,
            options.package.as_deref(),
            config == "extension_autostart_off",
        ) {
            Ok(path) => Some(path),
            Err(error) => {
                return ProbeRun {
                    pair_index,
                    order_in_pair,
                    paired_with: paired_with.map(str::to_owned),
                    config: config.to_owned(),
                    success: false,
                    error: Some(format!("failed to stage extension: {error}")),
                    ping: PingOutcome {
                        first_ack_ms: None,
                        sustained_responsive_ms: None,
                        longest_stall_ms: 0.0,
                        probe_count: 0,
                        slow_probes: 0,
                        timed_out: true,
                        exited_early: false,
                        exit_code: None,
                    },
                    bridge_ready_ms: None,
                    trace: None,
                };
            }
        }
    } else {
        None
    };

    let startup_log = profile_dir.join("startup.log");
    let mut command = Command::new(&options.reaper);
    command
        .arg("-newinst")
        .arg("-nosplash")
        .arg("-ignoreerrors")
        .arg("-splashlog")
        .arg(&startup_log)
        .arg("-cfgfile")
        .arg(&ini_path)
        .arg(&project_path)
        .current_dir(&profile_dir)
        .env("MCP_REAPER_BRIDGE_DIR", &bridge_dir)
        .env("MCP_REAPER_STARTUP_TRACE", &trace_path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if cfg!(target_os = "macos") {
        command.arg("-ApplePersistence").arg("NO");
    }

    let spawn_time = Instant::now();
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            return ProbeRun {
                pair_index,
                order_in_pair,
                paired_with: paired_with.map(str::to_owned),
                config: config.to_owned(),
                success: false,
                error: Some(format!(
                    "failed to spawn {}: {error}",
                    options.reaper.display()
                )),
                ping: PingOutcome {
                    first_ack_ms: None,
                    sustained_responsive_ms: None,
                    longest_stall_ms: 0.0,
                    probe_count: 0,
                    slow_probes: 0,
                    timed_out: true,
                    exited_early: false,
                    exit_code: None,
                },
                bridge_ready_ms: None,
                trace: None,
            };
        }
    };

    let window = Duration::from_secs(options.window_seconds);
    let stop_client = Arc::new(AtomicBool::new(false));
    let client_handle = if config == "autostart_with_client" {
        server_binary.map(|bin| {
            spawn_client_readiness_probe(
                bin,
                bridge_dir.clone(),
                spawn_time,
                spawn_time + window,
                Arc::clone(&stop_client),
            )
        })
    } else {
        None
    };

    let probe_dir = profile_dir.join("launch-probe");
    let ping_res = run_ping_loop(&probe_dir, spawn_time, window, || {
        Ok(child.try_wait()?.map(|status| status.code().unwrap_or(-1)))
    });

    stop_client.store(true, Ordering::Release);
    wait_or_kill(
        &mut child,
        &probe_dir.join("stop.txt"),
        &probe_dir.join("stop.tmp"),
    );

    let bridge_ready_ms = client_handle.and_then(|handle| handle.join().ok().flatten());
    let trace = fs::read_to_string(&trace_path)
        .ok()
        .and_then(|text| parse_trace_jsonl(&text).ok());

    match ping_res {
        Ok(ping) => {
            let client_missing = config == "autostart_with_client" && bridge_ready_ms.is_none();
            let success = !ping.timed_out && !ping.exited_early && !client_missing;
            let error = if ping.exited_early {
                Some(format!(
                    "REAPER exited early with code {:?}",
                    ping.exit_code
                ))
            } else if ping.timed_out {
                Some("REAPER did not reach sustained responsiveness within window".to_owned())
            } else if client_missing {
                Some("MCP client did not complete initial targeted read within window".to_owned())
            } else {
                None
            };
            ProbeRun {
                pair_index,
                order_in_pair,
                paired_with: paired_with.map(str::to_owned),
                config: config.to_owned(),
                success,
                error,
                ping,
                bridge_ready_ms,
                trace,
            }
        }
        Err(error) => ProbeRun {
            pair_index,
            order_in_pair,
            paired_with: paired_with.map(str::to_owned),
            config: config.to_owned(),
            success: false,
            error: Some(error.to_string()),
            ping: PingOutcome {
                first_ack_ms: None,
                sustained_responsive_ms: None,
                longest_stall_ms: 0.0,
                probe_count: 0,
                slow_probes: 0,
                timed_out: true,
                exited_early: false,
                exit_code: None,
            },
            bridge_ready_ms,
            trace,
        },
    }
}

fn summarize_metric_field<'a>(
    runs: &'a [ProbeRun],
    config: &str,
    extract: impl Fn(&'a ProbeRun) -> Option<f64>,
) -> Value {
    let values: Vec<f64> = runs
        .iter()
        .filter(|run| run.config == config)
        .filter_map(extract)
        .collect();
    match summarize_metrics(&values) {
        Some(summary) => json!({
            "count": summary.count,
            "median_ms": (summary.median_ms * 100.0).round() / 100.0,
            "p95_ms": (summary.p95_ms * 100.0).round() / 100.0,
            "max_ms": (summary.max_ms * 100.0).round() / 100.0,
        }),
        None => Value::Null,
    }
}

pub fn paired_deltas(
    pairs: &[(Option<&ProbeRun>, Option<&ProbeRun>)],
    extract: impl Fn(&ProbeRun) -> Option<f64>,
) -> Vec<f64> {
    pairs
        .iter()
        .filter_map(|(bare, target)| {
            let b = (*bare).and_then(&extract)?;
            let t = (*target).and_then(&extract)?;
            Some(t - b)
        })
        .collect()
}

fn build_report(options: &Options, runs: &[ProbeRun]) -> Value {
    let mut per_config = serde_json::Map::new();
    let mut seen_configs: Vec<&str> = Vec::new();
    for run in runs {
        if !seen_configs.contains(&run.config.as_str()) {
            seen_configs.push(run.config.as_str());
        }
    }

    for config in &seen_configs {
        let total = runs.iter().filter(|r| r.config == *config).count();
        let failures = runs
            .iter()
            .filter(|r| r.config == *config && !r.success)
            .count();
        per_config.insert(
            (*config).to_owned(),
            json!({
                "total_runs": total,
                "failed_runs": failures,
                "first_ack_ms": summarize_metric_field(runs, config, |r| r.ping.first_ack_ms),
                "sustained_responsive_ms": summarize_metric_field(runs, config, |r| r.ping.sustained_responsive_ms),
                "longest_stall_ms": summarize_metric_field(runs, config, |r| Some(r.ping.longest_stall_ms)),
                "bridge_ready_ms": summarize_metric_field(runs, config, |r| r.bridge_ready_ms),
            }),
        );
    }

    let mut deltas = serde_json::Map::new();
    for config in &seen_configs {
        if *config == "bare" {
            continue;
        }
        let mut pairs = Vec::new();
        for pair_idx in 0..options.pairs {
            let bare = runs.iter().find(|r| {
                r.pair_index == pair_idx
                    && r.config == "bare"
                    && r.paired_with.as_deref() == Some(*config)
            });
            let target = runs.iter().find(|r| {
                r.pair_index == pair_idx
                    && r.config == *config
                    && r.paired_with.as_deref() == Some(*config)
            });
            if bare.is_some() || target.is_some() {
                pairs.push((bare, target));
            }
        }
        let sustain_deltas = paired_deltas(&pairs, |r| r.ping.sustained_responsive_ms);
        let stall_deltas = paired_deltas(&pairs, |r| Some(r.ping.longest_stall_ms));
        deltas.insert(
            format!("{config}_minus_bare"),
            json!({
                "sustained_responsive_ms": summarize_metrics(&sustain_deltas).map(|s| json!({
                    "count": s.count,
                    "median_ms": (s.median_ms * 100.0).round() / 100.0,
                    "p95_ms": (s.p95_ms * 100.0).round() / 100.0,
                    "max_ms": (s.max_ms * 100.0).round() / 100.0,
                })),
                "longest_stall_ms": summarize_metrics(&stall_deltas).map(|s| json!({
                    "count": s.count,
                    "median_ms": (s.median_ms * 100.0).round() / 100.0,
                    "p95_ms": (s.p95_ms * 100.0).round() / 100.0,
                    "max_ms": (s.max_ms * 100.0).round() / 100.0,
                })),
            }),
        );
    }

    let run_rows: Vec<Value> = runs
        .iter()
        .map(|run| {
            json!({
                "pair_index": run.pair_index,
                "order_in_pair": run.order_in_pair,
                "config": run.config,
                "success": run.success,
                "error": run.error,
                "first_ack_ms": run.ping.first_ack_ms,
                "sustained_responsive_ms": run.ping.sustained_responsive_ms,
                "longest_stall_ms": run.ping.longest_stall_ms,
                "probe_count": run.ping.probe_count,
                "slow_probes": run.ping.slow_probes,
                "timed_out": run.ping.timed_out,
                "exited_early": run.ping.exited_early,
                "exit_code": run.ping.exit_code,
                "bridge_ready_ms": run.bridge_ready_ms,
                "trace": run.trace.as_ref().map(|t| json!({
                    "event_count": t.event_count,
                    "prepare_skipped": t.prepare_skipped,
                    "events": t.events,
                    "spawn_counts": t.spawn_counts,
                })),
            })
        })
        .collect();

    json!({
        "schema_version": 1,
        "pairs": options.pairs,
        "window_seconds": options.window_seconds,
        "configs": per_config,
        "paired_deltas": deltas,
        "runs": run_rows,
    })
}

pub fn self_test() -> Result<()> {
    let summary = summarize_metrics(&[10.0, 20.0, 30.0, 40.0, 100.0]).context("non-empty stats")?;
    ensure!((summary.median_ms - 30.0).abs() < 1e-6);
    ensure!((summary.p95_ms - 100.0).abs() < 1e-6);
    ensure!((summary.max_ms - 100.0).abs() < 1e-6);

    let trace = parse_trace_jsonl(
        r#"{"source":"bootstrap","event":"plugin_entry","elapsed_us":120,"pid":42,"detail":null}
{"source":"bootstrap","event":"prepare_skipped","elapsed_us":450,"pid":42,"detail":"autostart=off"}
{"source":"lua","event":"bridge_entry","elapsed_us":1500,"detail":null}
{"source":"lua_spawns","event":"spawn_counts","elapsed_us":2200,"detail":"capture=0,launch=0,native_launch=1,native_publish=2"}
"#,
    )?;
    ensure!(trace.event_count == 4);
    ensure!(trace.prepare_skipped);
    ensure!(trace.spawn_counts.get("native_publish") == Some(&2));
    ensure!(trace.events.get("bootstrap.plugin_entry") == Some(&120));

    let temp = tempfile::tempdir()?;
    let probe_dir = temp.path();
    let ping_path = probe_dir.join("ping.txt");
    let ack_path = probe_dir.join("ack.txt");
    let ack_tmp = probe_dir.join("ack.tmp");
    let done = Arc::new(AtomicBool::new(false));
    let done_responder = Arc::clone(&done);

    let responder = thread::spawn(move || {
        let mut last = String::new();
        while !done_responder.load(Ordering::Acquire) {
            if let Ok(seq) = fs::read_to_string(&ping_path)
                && !seq.is_empty()
                && seq != last
            {
                if seq == "1" {
                    thread::sleep(Duration::from_millis(120));
                }
                let _ = write_atomic(&ack_path, &ack_tmp, format!("{seq}:1\n").as_bytes());
                last = seq;
            }
            thread::sleep(Duration::from_millis(2));
        }
    });

    let start = Instant::now();
    let outcome = run_ping_loop(probe_dir, start, Duration::from_millis(550), || Ok(None))?;
    done.store(true, Ordering::Release);
    let _ = responder.join();

    ensure!(outcome.first_ack_ms.is_some());
    ensure!(outcome.sustained_responsive_ms.is_some());
    ensure!(
        outcome.slow_probes == 1,
        "expected 1 initial slow probe, got {}",
        outcome.slow_probes
    );
    ensure!(outcome.longest_stall_ms >= 100.0);
    ensure!(outcome.probe_count >= 6);
    ensure!(!outcome.timed_out);
    println!(
        "launch-probe self-test passed ({} probes, longest_stall={:.1}ms)",
        outcome.probe_count, outcome.longest_stall_ms
    );
    Ok(())
}

pub fn run_cli<I>(args: I) -> Result<()>
where
    I: IntoIterator<Item = String>,
{
    let options = parse_args(args)?;
    if options.self_test {
        return self_test();
    }

    let mut runs = Vec::new();
    for pair_idx in 0..options.pairs {
        for config in &options.configs {
            if config == "bare" {
                runs.push(run_single_config(&options, pair_idx, 0, None, "bare"));
                continue;
            }
            let pair_order = if pair_idx % 2 == 0 {
                ["bare", config.as_str()]
            } else {
                [config.as_str(), "bare"]
            };
            for (order, entry) in pair_order.into_iter().enumerate() {
                runs.push(run_single_config(
                    &options,
                    pair_idx,
                    order,
                    Some(config.as_str()),
                    entry,
                ));
            }
        }
    }

    let report = build_report(&options, &runs);
    let rendered = serde_json::to_string_pretty(&report)?;
    if let Some(ref output) = options.output {
        if let Some(parent) = output.parent()
            && !parent.as_os_str().is_empty()
        {
            fs::create_dir_all(parent)?;
        }
        fs::write(output, format!("{rendered}\n"))?;
    }
    println!("{rendered}");
    if runs.iter().any(|r| !r.success) {
        bail!("one or more launch-probe runs failed or timed out");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nearest_rank_percentiles_and_paired_deltas() {
        let stats = summarize_metrics(&[10.0, 20.0, 30.0, 40.0, 50.0, 120.0]).unwrap();
        assert_eq!(stats.count, 6);
        assert_eq!(stats.median_ms, 30.0);
        assert_eq!(stats.p95_ms, 120.0);
        assert_eq!(stats.max_ms, 120.0);

        let bare = ProbeRun {
            pair_index: 0,
            order_in_pair: 0,
            paired_with: Some("autostart_no_client".into()),
            config: "bare".into(),
            success: true,
            error: None,
            ping: PingOutcome {
                first_ack_ms: Some(200.0),
                sustained_responsive_ms: Some(250.0),
                longest_stall_ms: 40.0,
                probe_count: 10,
                slow_probes: 0,
                timed_out: false,
                exited_early: false,
                exit_code: None,
            },
            bridge_ready_ms: None,
            trace: None,
        };
        let target = ProbeRun {
            pair_index: 0,
            order_in_pair: 1,
            paired_with: Some("autostart_no_client".into()),
            config: "autostart_no_client".into(),
            success: true,
            error: None,
            ping: PingOutcome {
                first_ack_ms: Some(220.0),
                sustained_responsive_ms: Some(285.0),
                longest_stall_ms: 55.0,
                probe_count: 10,
                slow_probes: 0,
                timed_out: false,
                exited_early: false,
                exit_code: None,
            },
            bridge_ready_ms: None,
            trace: None,
        };
        let deltas = paired_deltas(&[(Some(&bare), Some(&target))], |r| {
            r.ping.sustained_responsive_ms
        });
        assert_eq!(deltas, vec![35.0]);
    }

    #[test]
    fn self_test_passes_ping_ack_and_trace_parsing() -> Result<()> {
        self_test()
    }
}
