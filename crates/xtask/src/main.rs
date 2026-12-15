mod build_release;
mod launch_probe;
mod package;

use anyhow::{Context, Result, ensure};
use std::{env, path::PathBuf, process::Command};

fn setting(key: &str) -> Option<String> {
    env::var(key).ok().filter(|s| !s.is_empty())
}

fn enabled(key: &str) -> bool {
    setting(key).as_deref() == Some("1")
}

fn run(cmd: &mut Command) -> Result<()> {
    let program = cmd.get_program().to_string_lossy().into_owned();
    let status = cmd
        .status()
        .with_context(|| format!("starting {program}"))?;
    if !status.success() {
        std::process::exit(status.code().unwrap_or(1));
    }
    Ok(())
}

fn main() -> Result<()> {
    let mut args = env::args().skip(1);
    let task = args.next().unwrap_or_default();
    let workspace_root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    if workspace_root.is_dir() {
        env::set_current_dir(&workspace_root)?;
    }
    const USAGE: &str = "usage: cargo xtask <check|test|build-release [TARGET]|package [TARGET]|launch-probe [OPTIONS]>";
    match task.as_str() {
        "" | "-h" | "--help" => {
            println!("{USAGE}");
            return Ok(());
        }
        "launch-probe" => {
            return launch_probe::run_cli(args);
        }
        "check" | "test" => {
            ensure!(args.next().is_none(), "{USAGE}");
            if task == "check" {
                run(Command::new("cargo").args(["fmt", "--all", "--", "--check"]))?;
                return run(Command::new("cargo").args([
                    "check",
                    "--locked",
                    "--workspace",
                    "--all-targets",
                ]));
            }
            let mut tests = Command::new("cargo");
            tests.args(["test", "--locked", "--workspace"]);
            // Concurrent Windows ACL fixtures can outlive their own heartbeats.
            if cfg!(windows) && env::var_os("RUST_TEST_THREADS").is_none() {
                tests.env("RUST_TEST_THREADS", "1");
            }
            return run(&mut tests);
        }
        _ => {}
    }
    let target = args.next().filter(|s| !s.is_empty());
    ensure!(
        matches!(task.as_str(), "build-release" | "package") && args.next().is_none(),
        "{USAGE}"
    );
    let target = match target {
        Some(t) => t,
        None => build_release::host()?,
    };
    ensure!(
        target.starts_with(|c: char| c.is_ascii_alphanumeric())
            && target
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c)),
        "invalid target: {target}"
    );
    let dir = PathBuf::from(setting("CARGO_TARGET_DIR").unwrap_or_else(|| "target".into()));
    if task == "package" {
        package::package(&target, &dir)
    } else {
        build_release::build(&target, &dir)
    }
}
