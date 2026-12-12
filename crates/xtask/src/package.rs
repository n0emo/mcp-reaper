mod worker;

use crate::{build_release, enabled, run, setting};
use anyhow::{Context, Result, bail, ensure};
use flate2::{Compression, write::GzEncoder};
use sha2::{Digest, Sha256};
use std::{
    env,
    fs::{self, File},
    io,
    path::{Path, PathBuf},
    process::Command,
};
use walkdir::WalkDir;
use zip::{ZipWriter, write::SimpleFileOptions};

struct Package<'a> {
    target: &'a str,
    output: PathBuf,
    name: String,
    archive: String,
    exe: &'static str,
}

impl<'a> Package<'a> {
    fn new(target: &'a str, output: PathBuf) -> Self {
        let name = format!("mcp-reaper-{target}");
        let (exe, ext) = if target.contains("-pc-windows-") {
            ("mcp-reaper.exe", "zip")
        } else {
            ("mcp-reaper", "tar.gz")
        };
        Self {
            target,
            output,
            archive: format!("{name}.{ext}"),
            name,
            exe,
        }
    }

    fn clean(&self) -> Result<()> {
        fs::create_dir_all(&self.output)?;
        for (base, suffixes) in [
            (
                &self.archive,
                &[
                    "sig",
                    "minisig",
                    "sha256",
                    "signature-failure.log",
                    "openssl.verify-failure",
                    "minisign.verify-failure",
                    "codesign",
                    "notary",
                    "gatekeeper",
                ][..],
            ),
            (
                &self.name,
                &[
                    "signing.json",
                    "macos-signing.json",
                    "bootstrap.so",
                    "bootstrap.dylib",
                    "bootstrap.dll",
                ][..],
            ),
        ] {
            for suffix in suffixes {
                remove(&self.output.join(format!("{base}.{suffix}")))?;
            }
        }
        Ok(())
    }

    fn sign(&self, exe: &Path) -> Result<()> {
        if !self.target.ends_with("-apple-darwin") {
            eprintln!(
                "MCP_REAPER_SIGN_MACOS=1 applies only to *-apple-darwin; skipping for {}.",
                self.target
            );
            return Ok(());
        }
        let mut cmd = Command::new("bash");
        cmd.args(["scripts/sign-package.sh", "macos", "--executable"])
            .arg(exe)
            .arg("--record")
            .arg(
                self.output
                    .join(format!("{}.macos-signing.json", self.name)),
            )
            .arg("--allow-blocked");
        for (key, flag) in [
            ("MACOS_SIGN_IDENTITY", "--identity"),
            ("MACOS_KEYCHAIN", "--keychain"),
            ("NOTARY_PROFILE", "--notary-profile"),
            ("NOTARY_KEY_PATH", "--notary-key"),
            ("NOTARY_KEY_ID", "--notary-key-id"),
            ("NOTARY_ISSUER_ID", "--notary-issuer"),
        ] {
            if let Some(value) = setting(&format!("MCP_REAPER_{key}")) {
                cmd.arg(flag).arg(value);
            }
        }
        run(&mut cmd)
    }

    fn archive(&self, root: &Path, release: &Path) -> Result<()> {
        let staged = root.with_file_name(&self.archive);
        let file = File::create(&staged)?;
        if self.archive.ends_with(".zip") {
            let mut writer = ZipWriter::new(file);
            let options =
                SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated);
            for entry in WalkDir::new(root).sort_by_file_name() {
                let entry = entry?;
                let path = entry.path();
                let member = Path::new(&self.name).join(path.strip_prefix(root)?);
                if entry.file_type().is_dir() {
                    writer.add_directory_from_path(member, options)?;
                } else {
                    writer.start_file_from_path(member, options)?;
                    io::copy(&mut File::open(path)?, &mut writer)?;
                }
            }
            writer.finish()?;
        } else {
            let mut tar = tar::Builder::new(GzEncoder::new(file, Compression::default()));
            tar.append_dir_all(&self.name, root)?;
            tar.into_inner()?.finish()?;
        }
        let archive = self.output.join(&self.archive);
        fs::rename(staged, &archive)?;
        let mut hash = Sha256::new();
        io::copy(&mut File::open(&archive)?, &mut hash)?;
        fs::write(
            self.output.join(format!("{}.sha256", self.archive)),
            format!("{:x}  {}\n", hash.finalize(), self.archive),
        )?;

        let bootstrap = match self.target {
            t if t.contains("-unknown-linux-") => Some(("libreaper_mcp_reaper.so", "so")),
            t if t.ends_with("-apple-darwin") => Some(("libreaper_mcp_reaper.dylib", "dylib")),
            "x86_64-pc-windows-msvc" => Some(("reaper_mcp_reaper.dll", "dll")),
            _ => None,
        };
        if let Some((file, ext)) = bootstrap {
            fs::copy(
                release.join(file),
                self.output.join(format!("{}.bootstrap.{ext}", self.name)),
            )
            .with_context(|| format!("copying {file}"))?;
        }
        Ok(())
    }

    fn reapack(&self, python: Option<&str>, version: &str, commit: Option<&str>) -> Result<()> {
        let (Some(python), Some(commit)) = (python, commit) else {
            let reason = if python.is_none() {
                "python3 is not installed"
            } else {
                "no source commit is available (set MCP_REAPER_SOURCE_COMMIT)"
            };
            if enabled("MCP_REAPER_REQUIRE_BRIDGE_PACKAGE") || enabled("release_build") {
                bail!("Cannot produce ReaPack package metadata: {reason}.");
            }
            eprintln!("Skipping ReaPack package metadata: {reason}.");
            return Ok(());
        };
        let mut cmd = Command::new(python);
        cmd.args([
            "scripts/package-bridge.py",
            "--format",
            "ReaPack",
            "--output",
        ])
        .arg(&self.output)
        .arg("--bridge-dir")
        .arg(env::current_dir()?.join("bridge"))
        .args([
            "--version",
            version,
            "--source-commit",
            commit,
            "--server-archive",
        ])
        .arg(self.output.join(&self.archive))
        .args(["--server-target", self.target]);
        if let Some(url) = setting("MCP_REAPER_REAPACK_URL_TEMPLATE") {
            cmd.arg("--url-template").arg(url);
        }
        if enabled("MCP_REAPER_REAPACK_PUBLIC") {
            cmd.arg("--public");
        }
        let report = self
            .output
            .join(format!("{}.bridge-package-report.json", self.name));
        run(cmd.stdout(File::create(report)?))
    }
}

fn remove(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Err(err) if err.kind() != io::ErrorKind::NotFound => {
            Err(err).with_context(|| format!("removing {}", path.display()))
        }
        _ => Ok(()),
    }
}

fn stage(source: &Path, root: &Path) -> Result<()> {
    fs::create_dir(root)?;
    for item in [
        "bridge",
        "docs",
        "schemas",
        "README.md",
        "TODO.md",
        "SKILL.md",
        "LICENSE",
    ] {
        for entry in WalkDir::new(source.join(item)) {
            let entry = entry?;
            let dest = root.join(entry.path().strip_prefix(source)?);
            if entry.file_type().is_dir() {
                fs::create_dir(dest)?;
            } else {
                ensure!(
                    entry.file_type().is_file(),
                    "expected a regular file: {}",
                    entry.path().display()
                );
                fs::copy(entry.path(), dest)?;
            }
        }
    }
    Ok(())
}

fn server_version(manifest: &toml::Table) -> Result<&str> {
    manifest
        .get("workspace")
        .and_then(|workspace| workspace.get("package"))
        .or_else(|| manifest.get("package"))
        .and_then(|package| package.get("version"))
        .and_then(|version| version.as_str())
        .context("missing workspace.package.version or package.version")
}

pub fn package(target: &str, dir: &Path) -> Result<()> {
    let source = env::current_dir()?;
    let output = setting("MCP_REAPER_OUTPUT_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| source.join("dist"));
    let pkg = Package::new(target, output);
    pkg.clean()?;
    if enabled("MCP_REAPER_CLEAN_SIDECARS_ONLY") {
        println!("{}", pkg.output.display());
        return Ok(());
    }

    let manifest = fs::read_to_string("Cargo.toml")?.parse::<toml::Table>()?;
    let version = server_version(&manifest)?;
    let commit = setting("MCP_REAPER_SOURCE_COMMIT").or_else(|| {
        let git = Command::new("git")
            .args(["rev-parse", "HEAD"])
            .output()
            .ok()?;
        git.status
            .success()
            .then(|| String::from_utf8_lossy(&git.stdout).trim().to_owned())
    });
    build_release::build(target, dir)?;
    let release = dir.join(target).join("release");
    let exe = release.join(pkg.exe);
    if enabled("MCP_REAPER_SIGN_MACOS") {
        pkg.sign(&exe)?;
    }

    let staging = tempfile::Builder::new()
        .prefix(".package.")
        .tempdir_in(&pkg.output)?;
    let root = staging.path().join(&pkg.name);
    stage(&source, &root)?;
    fs::copy(&exe, root.join(pkg.exe)).with_context(|| format!("copying {}", exe.display()))?;
    worker::write(
        &pkg,
        &root,
        version,
        commit.as_deref(),
        setting("MCP_REAPER_EXPECTED_SOURCE_SHA256").as_deref(),
    )
    .context("validating artifact-worker.json")?;
    pkg.archive(&root, &release)?;
    staging.close()?;
    if enabled("MCP_REAPER_BUILD_REAPACK") && !enabled("MCP_REAPER_SKIP_BRIDGE_PACKAGE") {
        let python = ["python3", "python"].into_iter().find(|p| {
            (*p == "python3" || cfg!(windows))
                && Command::new(p)
                    .arg("--version")
                    .output()
                    .is_ok_and(|o| o.status.success())
        });
        pkg.reapack(python, version, commit.as_deref())?;
    }
    let archive = pkg.output.join(&pkg.archive);
    println!("{0}\n{0}.sha256", archive.display());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_server_version_from_workspace_or_root_package() -> Result<()> {
        for section in ["workspace.package", "package"] {
            let manifest = format!("[{section}]\nversion = '1.2.3'").parse()?;
            assert_eq!(server_version(&manifest)?, "1.2.3");
        }
        Ok(())
    }

    #[test]
    fn cleanup_preserves_archive_and_unrelated_files() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let pkg = Package::new("x86_64-pc-windows-msvc", temp.path().into());
        let stale = [
            format!("{}.sig", pkg.archive),
            format!("{}.sha256", pkg.archive),
            format!("{}.macos-signing.json", pkg.name),
            format!("{}.bootstrap.dll", pkg.name),
        ];
        let keep = [
            pkg.archive.clone(),
            format!("{}.sig.backup", pkg.archive),
            "mcp-reaper-other.zip.sig".into(),
        ];
        for name in stale.iter().chain(&keep) {
            fs::write(pkg.output.join(name), "original")?;
        }
        pkg.clean()?;
        pkg.clean()?;
        for name in stale {
            assert!(!pkg.output.join(name).exists());
        }
        for name in keep {
            assert_eq!(fs::read(pkg.output.join(name))?, b"original");
        }
        Ok(())
    }

    #[test]
    fn round_trip_release_archives() -> Result<()> {
        for (target, bootstrap) in [
            (
                "x86_64-unknown-linux-gnu",
                Some(("libreaper_mcp_reaper.so", "so")),
            ),
            (
                "aarch64-unknown-linux-gnu",
                Some(("libreaper_mcp_reaper.so", "so")),
            ),
            (
                "x86_64-apple-darwin",
                Some(("libreaper_mcp_reaper.dylib", "dylib")),
            ),
            (
                "aarch64-apple-darwin",
                Some(("libreaper_mcp_reaper.dylib", "dylib")),
            ),
            (
                "x86_64-pc-windows-msvc",
                Some(("reaper_mcp_reaper.dll", "dll")),
            ),
            ("aarch64-pc-windows-msvc", None),
        ] {
            let temp = tempfile::tempdir()?;
            let dir = temp.path();
            let pkg = Package::new(target, dir.join("dist with spaces"));
            pkg.clean()?;
            let root = dir.join(&pkg.name);
            let files = [
                "docs/nested/guide.md",
                "bridge/.hidden",
                "schemas/tool.json",
                "LICENSE",
                "TODO.md",
                "SKILL.md",
                "README.md",
            ];
            for file in files {
                let path = dir.join(file);
                fs::create_dir_all(path.parent().unwrap())?;
                fs::write(path, file)?;
            }
            stage(dir, &root)?;
            let binary = worker::fixture(&pkg, &root)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(root.join(pkg.exe), fs::Permissions::from_mode(0o755))?;
            }
            if let Some((file, _)) = bootstrap {
                fs::write(dir.join(file), "extension")?;
            }
            worker::write(&pkg, &root, "1.2.3", None, None)?;
            pkg.archive(&root, dir)?;
            let archive = pkg.output.join(&pkg.archive);
            let digest = Sha256::digest(fs::read(&archive)?);
            assert_eq!(
                fs::read_to_string(pkg.output.join(format!("{}.sha256", pkg.archive)))?,
                format!("{digest:x}  {}\n", pkg.archive)
            );
            assert_eq!(
                fs::read_dir(&pkg.output)?.count(),
                2 + usize::from(bootstrap.is_some())
            );
            if let Some((_, ext)) = bootstrap {
                assert_eq!(
                    fs::read(pkg.output.join(format!("{}.bootstrap.{ext}", pkg.name)))?,
                    b"extension"
                );
            }
            let dest = dir.join("unpacked");
            let file = File::open(archive)?;
            if target.contains("windows") {
                assert_eq!(pkg.archive, format!("mcp-reaper-{target}.zip"));
                assert_eq!(pkg.exe, "mcp-reaper.exe");
                zip::ZipArchive::new(file)?.extract(&dest)?;
            } else {
                assert_eq!(pkg.archive, format!("mcp-reaper-{target}.tar.gz"));
                tar::Archive::new(flate2::read::GzDecoder::new(file)).unpack(&dest)?;
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    assert_ne!(
                        dest.join(&pkg.name)
                            .join("mcp-reaper")
                            .metadata()?
                            .permissions()
                            .mode()
                            & 0o111,
                        0
                    );
                }
            }
            let unpacked = dest.join(&pkg.name);
            assert_eq!(fs::read(unpacked.join(pkg.exe))?, binary);
            worker::verify(&pkg, &unpacked, "1.2.3", None, None)?;
            for file in files {
                assert_eq!(fs::read_to_string(unpacked.join(file))?, file);
            }
        }
        Ok(())
    }
}
