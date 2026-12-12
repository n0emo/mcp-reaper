use crate::{enabled, run, setting};
use anyhow::{Context, Result, ensure};
use std::{
    path::{Path, PathBuf},
    process::Command,
};

fn rustc(args: &[&str]) -> Result<String> {
    let output = Command::new("rustc").args(args).output()?;
    ensure!(
        output.status.success(),
        "rustc failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    Ok(String::from_utf8(output.stdout)?.trim().to_owned())
}

pub fn host() -> Result<String> {
    rustc(&["-vV"])?
        .lines()
        .find_map(|line| line.strip_prefix("host: ").map(str::to_owned))
        .context("missing host in rustc -vV")
}

fn fetch_sdk(args: &[&str]) -> Result<()> {
    let mut cmd = Command::new(setting("C3C").unwrap_or_else(|| "c3c".into()));
    cmd.arg("fetch-sdk").args(args);
    if enabled("C3_SDK_ACCEPT_LICENSE") {
        cmd.arg("--accept-license");
    }
    run(&mut cmd).context("Install c3c or set C3C to its path to fetch the SDK.")
}

fn configure_cross(
    vars: &mut Vec<(&str, String)>,
    target: &str,
    cache: &Path,
    linker: &Path,
) -> Result<()> {
    let mut flags = vec![format!("-Clinker={}", linker.display())];
    match target {
        "x86_64-pc-windows-msvc" | "aarch64-pc-windows-msvc" => {
            let arch = if target.starts_with("aarch64-") {
                "arm64"
            } else {
                "x64"
            };
            let sdk = cache.join("msvc_sdk").join(arch);
            if ["kernel32.lib", "libcmt.lib", "libucrt.lib"]
                .iter()
                .any(|file| !sdk.join(file).is_file())
            {
                fetch_sdk(&["windows", "--arch", arch])?;
            }
            flags.extend([
                "-Clinker-flavor=lld-link".into(),
                "-Ctarget-feature=+crt-static".into(),
                format!("-Lnative={}", sdk.display()),
            ]);
        }
        "aarch64-apple-darwin" | "x86_64-apple-darwin" => {
            let sdk = cache.join("MacOSX.sdk");
            if !sdk.join("usr/lib/libSystem.tbd").is_file() {
                fetch_sdk(&["macos", "--sdk-version", "26.5"])?;
            }
            vars.push(("SDKROOT", sdk.display().to_string()));
            flags.push("-Clinker-flavor=ld64.lld".into());
        }
        _ => {
            eprintln!("Build {target} on a matching Rust host.");
            std::process::exit(2);
        }
    }
    #[cfg(unix)]
    let executable = {
        use std::os::unix::fs::PermissionsExt;
        linker
            .metadata()
            .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    };
    #[cfg(not(unix))]
    let executable = linker.is_file();
    ensure!(
        executable,
        "The Rust toolchain is missing its bundled linker at {}.",
        linker.display()
    );
    vars.push(("CARGO_ENCODED_RUSTFLAGS", flags.join("\x1f")));
    Ok(())
}

pub fn build(target: &str, dir: &Path) -> Result<()> {
    let host = host()?;
    let mut vars = Vec::new();
    if target != host {
        ensure!(
            host.contains("-linux-") || host.ends_with("-apple-darwin"),
            "Cross-building is supported from Linux and macOS."
        );
        let cache = setting("XDG_CACHE_HOME")
            .map(PathBuf::from)
            .or_else(|| setting("HOME").map(|p| PathBuf::from(p).join(".cache")))
            .context("set XDG_CACHE_HOME or HOME")?
            .join("c3");
        let linker = PathBuf::from(rustc(&["--print", "sysroot"])?)
            .join("lib/rustlib")
            .join(host)
            .join("bin/rust-lld");
        configure_cross(&mut vars, target, &cache, &linker)?;
    }
    let compile = |selection: [&str; 2]| {
        run(Command::new("cargo")
            .envs(vars.iter().map(|(key, value)| (*key, value)))
            .args(["build", "--locked", "--release"])
            .args(selection)
            .args(["--target", target, "--target-dir"])
            .arg(dir))
    };
    compile(["--bin", "mcp-reaper"])?;
    if target != "aarch64-pc-windows-msvc" {
        compile(["-p", "reaper_mcp_reaper"])?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cached_sdks_and_linker_paths_with_spaces() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let cache = temp.path().join("sdk cache");
        let linker = std::env::current_exe()?;
        for (target, arch) in [
            ("aarch64-pc-windows-msvc", "arm64"),
            ("x86_64-pc-windows-msvc", "x64"),
        ] {
            let sdk = cache.join("msvc_sdk").join(arch);
            std::fs::create_dir_all(&sdk)?;
            for lib in ["kernel32.lib", "libcmt.lib", "libucrt.lib"] {
                std::fs::write(sdk.join(lib), [])?;
            }
            let mut vars = Vec::new();
            configure_cross(&mut vars, target, &cache, &linker)?;
            assert_eq!(
                vars,
                [(
                    "CARGO_ENCODED_RUSTFLAGS",
                    format!(
                        "-Clinker={}\x1f-Clinker-flavor=lld-link\x1f-Ctarget-feature=+crt-static\x1f-Lnative={}",
                        linker.display(),
                        sdk.display()
                    )
                )]
            );
        }
        let sdk = cache.join("MacOSX.sdk");
        std::fs::create_dir_all(sdk.join("usr/lib"))?;
        std::fs::write(sdk.join("usr/lib/libSystem.tbd"), [])?;
        let mut vars = Vec::new();
        configure_cross(&mut vars, "aarch64-apple-darwin", &cache, &linker)?;
        assert_eq!(
            vars,
            [
                ("SDKROOT", sdk.display().to_string()),
                (
                    "CARGO_ENCODED_RUSTFLAGS",
                    format!("-Clinker={}\x1f-Clinker-flavor=ld64.lld", linker.display())
                )
            ]
        );
        Ok(())
    }
}
