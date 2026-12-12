use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use sha2::{Digest, Sha256};

const MARKER: &str = "MCP_REAPER_BUILD_IDENTITY_V1\n";
const BRIDGE_MANIFEST_MARKER: &str = "MCP_REAPER_BRIDGE_MANIFEST_V1\n";
const BRIDGE_ENTRY: &str = "mcp_reaper_bridge.lua";
const MAX_IDENTITY_JSON: usize = 16 * 1024;
const SOURCE_DOMAIN: &[u8] = b"MCP_REAPER_SOURCE_TREE_V2\0";

fn main() {
    let manifest = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").expect("manifest directory"));
    let root = manifest
        .parent()
        .and_then(Path::parent)
        .expect("workspace root")
        .to_owned();
    println!("cargo:rustc-env=MCP_REAPER_ROOT={}", root.display());
    // Changes outside the server package also affect the embedded source identity.
    for path in [
        "Cargo.toml",
        "Cargo.lock",
        "crates",
        "bridge",
        "schemas",
        "docs",
        "scripts",
        "tests",
        ".github",
        ".cargo",
        "README.md",
        "SKILL.md",
        "AGENTS.md",
        "TODO.md",
        "justfile",
        "LICENSE",
        ".gitignore",
        ".gitattributes",
        ".git/HEAD",
        ".git/index",
        ".git/refs",
    ] {
        if root.join(path).exists() {
            println!("cargo:rerun-if-changed=../../{path}");
        }
    }
    let out = PathBuf::from(env::var("OUT_DIR").expect("build output directory"));
    let version = env::var("CARGO_PKG_VERSION").expect("package version");
    let target = env::var("TARGET").expect("build target");

    let git = git_state(&root);
    let paths = source_paths(&root, git.is_some());
    let mut bridge_files = bridge_source_files(&root, &paths);
    let source_sha256 = source_digest(&root, &paths, |relative, bytes| {
        if let Some(digest) = relative
            .strip_prefix("bridge/")
            .and_then(|name| bridge_files.get_mut(name))
        {
            *digest = Some(format!("{:x}", Sha256::digest(bytes)));
        }
    });
    let bridge_manifest_sha256 = bridge_manifest_digest(&version, &bridge_files);
    let base_commit = git
        .as_ref()
        .and_then(|state| state.head.as_deref())
        .filter(|head| is_commit(head));
    let dirty = git.as_ref().map_or(true, |state| state.dirty);

    let json = format!(
        "{{\"schema_version\":1,\"version\":{},\"target\":{},\"source\":{{\"kind\":\"git-worktree-sha256-v2\",\"sha256\":\"{}\",\"base_commit\":{},\"dirty\":{}}}}}",
        json_string(&version),
        json_string(&target),
        source_sha256,
        base_commit.map_or_else(|| "null".to_owned(), |commit| json_string(commit)),
        if dirty { "true" } else { "false" }
    );
    if json.len() > MAX_IDENTITY_JSON {
        panic!("build identity exceeds the bounded marker size");
    }
    let mut bytes =
        Vec::with_capacity(MARKER.len() + json.len() + 1 + BRIDGE_MANIFEST_MARKER.len() + 65);
    bytes.extend_from_slice(MARKER.as_bytes());
    bytes.extend_from_slice(json.as_bytes());
    bytes.push(b'\n');
    bytes.extend_from_slice(BRIDGE_MANIFEST_MARKER.as_bytes());
    bytes.extend_from_slice(bridge_manifest_sha256.as_bytes());
    bytes.push(b'\n');
    fs::write(out.join("build_identity.bin"), bytes).expect("write embedded build identity");
}

fn bridge_source_files(root: &Path, paths: &BTreeSet<String>) -> BTreeMap<String, Option<String>> {
    let directory = root.join("bridge");
    let metadata = fs::symlink_metadata(&directory).expect("stat bridge directory");
    assert!(metadata.is_dir(), "bridge must be a real directory");

    // Enumerate the shipping directory, not just the source set: an ignored
    // Lua file must fail the build rather than silently vanish from the digest.
    let mut files = BTreeMap::new();
    for entry in fs::read_dir(directory).expect("read bridge directory") {
        let entry = entry.expect("read bridge directory entry");
        let name = entry.file_name();
        if !name.as_encoded_bytes().ends_with(b".lua") {
            continue;
        }
        let name = name
            .into_string()
            .expect("bridge module name must be UTF-8");
        let mut stem = name[..name.len() - ".lua".len()].bytes();
        let is_name_byte = |byte: u8| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-');
        assert!(
            stem.next().is_some_and(is_name_byte)
                && stem.all(|byte| is_name_byte(byte) || byte == b'.'),
            "unsupported bridge module name: {name:?}"
        );
        assert!(
            entry.file_type().expect("stat bridge module").is_file(),
            "bridge/{name} must be a regular file"
        );
        assert!(
            paths.contains(&format!("bridge/{name}")),
            "bridge/{name} is absent from the authenticated source set"
        );
        files.insert(name, None);
    }
    assert!(
        files.contains_key(BRIDGE_ENTRY),
        "missing bridge/{BRIDGE_ENTRY}"
    );
    files
}

fn bridge_manifest_digest(version: &str, files: &BTreeMap<String, Option<String>>) -> String {
    // Match install-bridge.py:manifest_digest (compact JSON, sorted keys and
    // destinations). Every module hash comes from the same read as source V2.
    let records = files
        .iter()
        .map(|(name, digest)| {
            let digest = digest
                .as_deref()
                .unwrap_or_else(|| panic!("bridge/{name} was not read as a regular source file"));
            let kind = if name == BRIDGE_ENTRY {
                "bridge_entry"
            } else {
                "bridge_module"
            };
            format!(
                "{{\"destination\":\"Scripts/mcp-reaper/{name}\",\"kind\":\"{kind}\",\"sha256\":\"{digest}\"}}"
            )
        })
        .collect::<Vec<_>>()
        .join(",");
    let canonical = format!(
        "{{\"files\":[{records}],\"name\":\"mcp-reaper\",\"schema_version\":1,\"version\":{}}}",
        json_string(version)
    );
    format!("{:x}", Sha256::digest(canonical.as_bytes()))
}

struct GitState {
    head: Option<String>,
    dirty: bool,
}

fn git_state(root: &Path) -> Option<GitState> {
    let canonical_root = fs::canonicalize(root)
        .unwrap_or_else(|error| panic!("canonical manifest directory: {error}"));
    let top = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["rev-parse", "--show-toplevel"])
        .output()
        .ok()?;
    if !top.status.success() {
        return None;
    }
    let top = String::from_utf8(top.stdout).ok()?;
    let top = fs::canonicalize(top.trim()).ok()?;
    if top != canonical_root {
        // Never inherit an unrelated parent repository. Without a matching
        // repository top-level this build is an exact walked source tree.
        return None;
    }
    let head = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["rev-parse", "--verify", "HEAD"])
        .output()
        .ok()
        .filter(|output| output.status.success())
        .and_then(|output| String::from_utf8(output.stdout).ok())
        .map(|value| value.trim().to_owned())
        .filter(|value| is_commit(value));
    let status = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["status", "--porcelain=v1", "-z", "--untracked-files=all"])
        .output()
        .ok();
    let Some(status) = status else {
        return head.map(|head| GitState {
            head: Some(head),
            dirty: true,
        });
    };
    if !status.status.success() {
        return head.map(|head| GitState {
            head: Some(head),
            dirty: true,
        });
    }
    Some(GitState {
        head,
        dirty: !status.stdout.is_empty(),
    })
}

fn source_paths(root: &Path, have_git: bool) -> BTreeSet<String> {
    if have_git && let Some(paths) = git_paths(root) {
        return paths;
    }
    let mut paths = BTreeSet::new();
    walk(root, root, &mut paths);
    paths
}

fn git_paths(root: &Path) -> Option<BTreeSet<String>> {
    let output = Command::new("git")
        .arg("-C")
        .arg(root)
        .args([
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let mut paths = BTreeSet::new();
    for raw in output.stdout.split(|byte| *byte == 0) {
        if raw.is_empty() {
            continue;
        }
        let path = std::str::from_utf8(raw)
            .unwrap_or_else(|_| panic!("git reported a non-UTF-8 source path"));
        if path.contains('\\') {
            panic!("source path contains an unsupported backslash: {path:?}");
        }
        if !excluded(path) {
            paths.insert(path.to_owned());
        }
    }
    Some(paths)
}

fn walk(root: &Path, directory: &Path, paths: &mut BTreeSet<String>) {
    let entries = fs::read_dir(directory)
        .unwrap_or_else(|error| panic!("read source directory {}: {error}", directory.display()));
    for entry in entries {
        let entry = entry.unwrap_or_else(|error| {
            panic!(
                "read source directory entry in {}: {error}",
                directory.display()
            )
        });
        let path = entry.path();
        let relative = path.strip_prefix(root).unwrap_or_else(|_| {
            panic!(
                "source path {} is outside the manifest directory",
                path.display()
            )
        });
        let relative = relative.to_str().unwrap_or_else(|| {
            panic!("source path is not valid UTF-8: {:?}", relative.as_os_str())
        });
        if relative.contains('\\') {
            panic!("source path contains an unsupported backslash: {relative:?}");
        }
        if excluded(relative) {
            continue;
        }
        let metadata = fs::symlink_metadata(&path)
            .unwrap_or_else(|error| panic!("stat source path {relative}: {error}"));
        if metadata.is_dir() {
            walk(root, &path, paths);
        } else if metadata.is_file() || metadata.is_symlink() {
            paths.insert(relative.to_owned());
        } else {
            panic!("source path {relative} is a special file");
        }
    }
}

fn excluded(path: &str) -> bool {
    let path = path.trim_start_matches("./");
    let generated = [
        ".git",
        "target",
        "dist",
        "native-evidence",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "venv",
        "htmlcov",
    ];
    if generated
        .iter()
        .any(|name| path == *name || path.starts_with(&format!("{name}/")))
    {
        return true;
    }
    path.ends_with(".pyc")
        || path.ends_with(".pyo")
        || path == ".coverage"
        || path == ".DS_Store"
        || path.ends_with("/.DS_Store")
        || path
            .split('/')
            .any(|component| component == "__pycache__" || component == "node_modules")
}

fn source_digest(
    root: &Path,
    paths: &BTreeSet<String>,
    mut record_regular_file: impl FnMut(&str, &[u8]),
) -> String {
    let canonical_root =
        fs::canonicalize(root).unwrap_or_else(|error| panic!("canonical source root: {error}"));
    let mut hasher = Sha256::new();
    hasher.update(SOURCE_DOMAIN);
    for relative in paths {
        let path = root.join(relative);
        hasher.update((relative.len() as u64).to_le_bytes());
        hasher.update(relative.as_bytes());
        match fs::symlink_metadata(&path) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                let target = fs::read_link(&path)
                    .unwrap_or_else(|error| panic!("read source symlink {relative}: {error}"));
                let resolved = if target.is_absolute() {
                    target
                } else {
                    path.parent()
                        .map_or_else(|| target.clone(), |parent| parent.join(&target))
                };
                let canonical = fs::canonicalize(&resolved)
                    .unwrap_or_else(|error| panic!("resolve source symlink {relative}: {error}"));
                if !canonical.starts_with(&canonical_root) {
                    panic!("source symlink {relative} escapes the repository");
                }
                let target_metadata = fs::metadata(&canonical).unwrap_or_else(|error| {
                    panic!("stat source symlink target {relative}: {error}")
                });
                if !target_metadata.is_file() {
                    panic!(
                        "source symlink {relative} must target a regular file in the repository"
                    );
                }
                let target_relative = canonical
                    .strip_prefix(&canonical_root)
                    .expect("contained source symlink target")
                    .to_str()
                    .unwrap_or_else(|| panic!("source symlink {relative} targets a non-UTF-8 path"))
                    .to_owned();
                if target_relative.contains('\\') {
                    panic!("source symlink {relative} targets a path with a backslash");
                }
                let bytes = fs::read(&canonical).unwrap_or_else(|error| {
                    panic!("read source symlink target {relative}: {error}")
                });
                hasher.update([b'L']);
                hasher.update((target_relative.len() as u64).to_le_bytes());
                hasher.update(target_relative.as_bytes());
                hasher.update((file_mode(&target_metadata)).to_le_bytes());
                hasher.update((bytes.len() as u64).to_le_bytes());
                hasher.update(&bytes);
            }
            Ok(metadata) if metadata.is_file() => {
                let bytes = fs::read(&path)
                    .unwrap_or_else(|error| panic!("read source file {relative}: {error}"));
                hasher.update([b'F']);
                hasher.update(file_mode(&metadata).to_le_bytes());
                hasher.update((bytes.len() as u64).to_le_bytes());
                hasher.update(&bytes);
                record_regular_file(relative, &bytes);
            }
            Ok(_) => {
                panic!("source path {relative} is not a regular file or contained symlink");
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                // A tracked path removed from the worktree is part of the exact
                // dirty source state. The dirty flag still records the change.
                hasher.update([b'D']);
            }
            Err(error) => panic!("stat source path {relative}: {error}"),
        }
    }
    let digest = hasher.finalize();
    let mut value = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        write!(value, "{byte:02x}").expect("hex digest");
    }
    value
}

fn file_mode(metadata: &fs::Metadata) -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        return metadata.permissions().mode() & 0o777;
    }
    #[cfg(not(unix))]
    {
        let _ = metadata;
        0
    }
}

fn is_commit(value: &str) -> bool {
    value.len() == 40
        && value
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
}

fn json_string(value: &str) -> String {
    let mut encoded = String::with_capacity(value.len() + 2);
    encoded.push('"');
    for character in value.chars() {
        match character {
            '"' => encoded.push_str("\\\""),
            '\\' => encoded.push_str("\\\\"),
            '\n' => encoded.push_str("\\n"),
            '\r' => encoded.push_str("\\r"),
            '\t' => encoded.push_str("\\t"),
            character if character < ' ' => {
                use std::fmt::Write as _;
                write!(encoded, "\\u{:04x}", character as u32).expect("json escape");
            }
            character => encoded.push(character),
        }
    }
    encoded.push('"');
    encoded
}
