use super::Package;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path};

const FILE: &str = "artifact-worker.json";
const IDENTITY: &[u8] = b"MCP_REAPER_BUILD_IDENTITY_V1\n";
const BRIDGE: &[u8] = b"MCP_REAPER_BRIDGE_MANIFEST_V1\n";

fn binary_target(data: &[u8]) -> Option<&'static str> {
    let header = &data[..data.len().min(4096)];
    Some(match header {
        [0xcf, 0xfa, 0xed, 0xfe, 7, 0, 0, 1, ..] => "x86_64-apple-darwin",
        [0xcf, 0xfa, 0xed, 0xfe, 12, 0, 0, 1, ..] => "aarch64-apple-darwin",
        [0x7f, b'E', b'L', b'F', ..] => match header.get(18..20)? {
            [0x3e, 0] => "x86_64-unknown-linux-gnu",
            [0xb7, 0] => "aarch64-unknown-linux-gnu",
            _ => return None,
        },
        [b'M', b'Z', ..] => {
            let offset = u32::from_le_bytes(header.get(60..64)?.try_into().ok()?) as usize;
            match header.get(offset..)?.get(..6)? {
                b"PE\0\0\x64\x86" => "x86_64-pc-windows-msvc",
                b"PE\0\0\x64\xaa" => "aarch64-pc-windows-msvc",
                _ => return None,
            }
        }
        _ => return None,
    })
}

fn record<'a>(data: &'a [u8], marker: &[u8], limit: usize) -> Result<&'a [u8]> {
    let mut positions = data
        .windows(marker.len())
        .enumerate()
        .filter_map(|(i, bytes)| (bytes == marker).then_some(i + marker.len()));
    let name = String::from_utf8_lossy(marker);
    let start = positions
        .next()
        .with_context(|| format!("missing {}", name.trim()))?;
    ensure!(positions.next().is_none(), "duplicate {}", name.trim());
    let rest = &data[start..];
    let end = rest
        .iter()
        .take(limit + 1)
        .position(|&b| b == b'\n')
        .with_context(|| format!("unterminated or oversized {}", name.trim()))?;
    Ok(&rest[..end])
}

fn valid_version(version: &str) -> bool {
    let core = match version.split_once(['-', '+']) {
        Some((core, suffix))
            if !suffix.is_empty()
                && suffix
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b".-".contains(&b)) =>
        {
            core
        }
        Some(_) => return false,
        None => version,
    };
    let mut parts = core.split('.');
    (0..3).all(|_| {
        parts
            .next()
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
    }) && parts.next().is_none()
}

fn hex(value: &Value, size: usize) -> bool {
    value.as_str().is_some_and(|s| {
        s.len() == size
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

fn source(
    data: &[u8],
    target: &str,
    version: &str,
    commit: Option<&str>,
    expected: Option<&str>,
) -> Result<Value> {
    let id: Value = serde_json::from_slice(record(data, IDENTITY, 16 * 1024)?)
        .context("invalid embedded build identity JSON")?;
    ensure!(
        id["schema_version"] == 1,
        "unsupported build identity schema"
    );
    ensure!(
        valid_version(version) && id["version"] == version,
        "invalid or mismatched build version for {version}"
    );
    ensure!(
        id["target"] == target,
        "embedded target does not match {target}"
    );
    let src = &id["source"];
    ensure!(
        src["kind"] == "git-worktree-sha256-v2",
        "unsupported source kind"
    );
    ensure!(hex(&src["sha256"], 64), "invalid source sha256");
    ensure!(src["dirty"].is_boolean(), "invalid source dirty flag");
    let base = &src["base_commit"];
    ensure!(
        base.is_null() || hex(base, 40),
        "invalid source base_commit"
    );
    if let Some(commit) = commit {
        ensure!(
            base.as_str()
                .is_some_and(|s| s.eq_ignore_ascii_case(commit.trim())),
            "source commit does not match embedded base_commit"
        );
    }
    if let Some(expected) = expected {
        ensure!(
            src["sha256"] == expected,
            "embedded source sha256 does not match MCP_REAPER_EXPECTED_SOURCE_SHA256"
        );
    }
    Ok(
        json!({"kind": src["kind"], "sha256": src["sha256"], "base_commit": base, "dirty": src["dirty"]}),
    )
}

// Match the compact, sorted bridge manifest hashed by crates/server/build.rs.
fn bridge_digest(root: &Path, version: &str) -> Result<String> {
    let mut files = Vec::new();
    let mut has_entry = false;
    for item in fs::read_dir(root.join("bridge"))? {
        let item = item?;
        let name = item
            .file_name()
            .into_string()
            .ok()
            .context("invalid bridge filename")?;
        if !name.ends_with(".lua") {
            continue;
        }
        ensure!(item.file_type()?.is_file(), "invalid bridge module {name}");
        let kind = if name == "mcp_reaper_bridge.lua" {
            has_entry = true;
            "bridge_entry"
        } else {
            "bridge_module"
        };
        files.push(json!({
            "destination": format!("Scripts/mcp-reaper/{name}"),
            "kind": kind,
            "sha256": format!("{:x}", Sha256::digest(fs::read(item.path())?)),
        }));
    }
    ensure!(has_entry, "missing bridge/mcp_reaper_bridge.lua");
    files.sort_by(|a, b| a["destination"].as_str().cmp(&b["destination"].as_str()));
    let canonical =
        json!({"files": files, "name": "mcp-reaper", "schema_version": 1, "version": version});
    Ok(format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&canonical)?)
    ))
}

fn manifest(
    pkg: &Package,
    root: &Path,
    version: &str,
    commit: Option<&str>,
    expected: Option<&str>,
) -> Result<Value> {
    let path = root.join(pkg.exe);
    ensure!(
        path.symlink_metadata()?.is_file(),
        "expected regular worker executable"
    );
    let data = fs::read(path)?;
    let target = pkg.target;
    ensure!(
        binary_target(&data) == Some(target),
        "executable architecture does not match {target}"
    );
    ensure!(
        data.windows(b"artifact-worker".len())
            .any(|w| w == b"artifact-worker"),
        "missing artifact-worker command"
    );
    let source = source(&data, target, version, commit, expected)?;
    ensure!(
        record(&data, BRIDGE, 64)? == bridge_digest(root, version)?.as_bytes(),
        "embedded bridge digest does not match staged bridge"
    );
    Ok(json!({
        "schema_version": 1, "kind": "mcp-reaper-artifact-worker", "worker_protocol": 1,
        "bridge_version": version, "target": target, "path": pkg.exe,
        "bytes": data.len(), "sha256": format!("{:x}", Sha256::digest(&data)),
        "build": {"version": version, "source_commit": source["base_commit"], "target": target, "source": source},
        "owner": {"kind": "package-archive", "name": "mcp-reaper"}
    }))
}

pub(super) fn write(
    pkg: &Package,
    root: &Path,
    version: &str,
    commit: Option<&str>,
    expected: Option<&str>,
) -> Result<()> {
    let mut bytes = serde_json::to_vec_pretty(&manifest(pkg, root, version, commit, expected)?)?;
    bytes.push(b'\n');
    fs::write(root.join(FILE), bytes)?;
    verify(pkg, root, version, commit, expected)
}

// Derive all fields from the staged payload, never from a manifest-supplied path.
pub(super) fn verify(
    pkg: &Package,
    root: &Path,
    version: &str,
    commit: Option<&str>,
    expected: Option<&str>,
) -> Result<()> {
    let actual: Value = serde_json::from_slice(&fs::read(root.join(FILE))?)?;
    ensure!(
        actual == manifest(pkg, root, version, commit, expected)?,
        "{FILE} does not match staged worker"
    );
    Ok(())
}

#[cfg(test)]
pub(super) fn fixture(pkg: &Package, root: &Path) -> Result<Vec<u8>> {
    fs::create_dir_all(root.join("bridge"))?;
    fs::write(root.join("bridge/mcp_reaper_bridge.lua"), "entry")?;
    fs::write(root.join("bridge/module.lua"), "module")?;
    let arm = pkg.target.starts_with("aarch64");
    let mut data = if pkg.target.ends_with("linux-gnu") {
        let mut elf = vec![0; 20];
        elf[..4].copy_from_slice(b"\x7fELF");
        elf[18] = if arm { 183 } else { 62 };
        elf
    } else if pkg.target.ends_with("darwin") {
        vec![207, 250, 237, 254, if arm { 12 } else { 7 }, 0, 0, 1]
    } else {
        let mut pe = vec![0; 64];
        pe[..2].copy_from_slice(b"MZ");
        pe[60] = 64;
        pe.extend_from_slice(b"PE\0\0\x64");
        pe.push(if arm { 170 } else { 134 });
        pe
    };
    let id = json!({
        "schema_version": 1, "version": "1.2.3", "target": pkg.target,
        "source": {"kind": "git-worktree-sha256-v2", "sha256": "a".repeat(64),
                   "base_commit": "b".repeat(40), "dirty": true}
    });
    data.extend_from_slice(b"artifact-worker\0");
    data.extend_from_slice(IDENTITY);
    data.extend_from_slice(format!("{id}\n").as_bytes());
    data.extend_from_slice(BRIDGE);
    // Independent SHA-256 of the canonical manifest for the two fixture modules.
    data.extend_from_slice(b"306afae63135a0c946829bd851cd95edc704bacf3611e6d84d91565dc2449cfb");
    data.push(b'\n');
    fs::write(root.join(pkg.exe), &data)?;
    Ok(data)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_damaged_or_mismatched_executable() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path();
        let pkg = Package::new("x86_64-unknown-linux-gnu", root.into());
        let data = fixture(&pkg, root)?;
        let check = || write(&pkg, root, "1.2.3", None, None);
        assert!(write(&pkg, root, "1.2.4", None, None).is_err());
        assert!(write(&pkg, root, "1.2.3", Some(&"c".repeat(40)), None).is_err());
        assert!(write(&pkg, root, "1.2.3", None, Some(&"c".repeat(64))).is_err());
        for token in [
            IDENTITY,
            BRIDGE,
            b"artifact-worker",
            b"x86_64",
            b"git-worktree",
            b"true",
            b"\x3e\0",
        ] {
            let mut damaged = data.clone();
            let index = data.windows(token.len()).position(|w| w == token).unwrap();
            damaged[index] ^= 1;
            fs::write(root.join(pkg.exe), damaged)?;
            assert!(check().is_err(), "{token:?}");
        }
        for marker in [IDENTITY, BRIDGE] {
            fs::write(root.join(pkg.exe), [&data[..], marker].concat())?;
            assert!(check().is_err());
        }
        fs::write(root.join(pkg.exe), data)?;
        fs::write(root.join("bridge/module.lua"), "changed")?;
        assert!(check().is_err());
        assert!(!root.join(FILE).exists());
        Ok(())
    }

    #[test]
    fn verifies_staged_manifest_and_binary() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path();
        let pkg = Package::new("aarch64-pc-windows-msvc", root.into());
        let mut data = fixture(&pkg, root)?;
        write(
            &pkg,
            root,
            "1.2.3",
            Some(&"b".repeat(40)),
            Some(&"a".repeat(64)),
        )?;
        let path = root.join(FILE);
        let original: Value = serde_json::from_slice(&fs::read(&path)?)?;
        assert_eq!(original["path"], "mcp-reaper.exe");
        assert_eq!(original["build"]["source_commit"], "b".repeat(40));
        assert_eq!(original["sha256"], format!("{:x}", Sha256::digest(&data)));
        let check = || verify(&pkg, root, "1.2.3", None, None);
        for field in [
            "/schema_version",
            "/kind",
            "/worker_protocol",
            "/bridge_version",
            "/target",
            "/path",
            "/bytes",
            "/sha256",
            "/build/source_commit",
            "/build/source/dirty",
            "/owner/kind",
        ] {
            let mut changed = original.clone();
            *changed.pointer_mut(field).unwrap() = json!("../bad");
            fs::write(&path, serde_json::to_vec(&changed)?)?;
            assert!(check().is_err(), "{field}");
        }
        fs::write(&path, "{")?;
        assert!(check().is_err());
        fs::write(&path, serde_json::to_vec(&original)?)?;
        data.push(0);
        fs::write(root.join(pkg.exe), data)?;
        assert!(check().is_err());
        Ok(())
    }

    #[test]
    fn bounds_records_and_pe_offsets() {
        assert_eq!(record(b"tagabc\n", b"tag", 3).unwrap(), b"abc");
        assert!(record(b"tagabcd\n", b"tag", 3).is_err());
        assert!(record(b"tagabc", b"tag", 3).is_err());
        let mut pe = [255; 64];
        pe[..2].copy_from_slice(b"MZ");
        assert_eq!(binary_target(&pe), None);
        assert_eq!(binary_target(b"MZ"), None);
    }
}
