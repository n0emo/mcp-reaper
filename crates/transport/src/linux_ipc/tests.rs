use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::json;

use crate::{Bridge, BridgeReply, prepare_directory};

#[test]
fn bridge_services_both_queues_with_one_claim_budget() {
    let lua = std::env::var_os("MCP_REAPER_LUA").unwrap_or_else(|| "lua5.4".into());
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let disk = tempfile::tempdir().unwrap();
    let ram = tempfile::tempdir().unwrap();
    let status = std::process::Command::new(&lua)
        .arg(root.join("tests/fixtures/transport-queues.lua"))
        .arg(&root)
        .arg(disk.path())
        .arg(ram.path())
        .env("MCP_REAPER_BRIDGE_DIR", disk.path())
        .status();
    if matches!(&status, Err(e) if e.kind() == std::io::ErrorKind::NotFound)
        && std::env::var_os("MCP_REAPER_LUA").is_none()
    {
        eprintln!("Lua 5.4 not installed, skipping the simulated bridge pump");
        return;
    }
    assert!(status.unwrap().success());

    let Ok(shm) = tempfile::tempdir_in("/dev/shm") else {
        return;
    };
    let spool = disk.path().join("real");
    let id = format!("{:032x}", std::process::id());
    let session = format!(
        "{:032x}",
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    );
    let instance = spool.join("instances").join(&id);
    prepare_directory(&instance).unwrap();
    let meta = fs::symlink_metadata(&instance).unwrap();
    let queue = format!(
        "/dev/shm/mcp-reaper-v1-{id}-{session}-{}-{}",
        meta.dev(),
        meta.ino()
    );
    let status = std::process::Command::new(lua)
        .arg(root.join("tests/fixtures/transport-queues.lua"))
        .arg(&root)
        .arg(&spool)
        .arg(shm.path())
        .args([queue, id, session])
        .env("MCP_REAPER_BRIDGE_DIR", &spool)
        .status()
        .unwrap();
    assert!(status.success());
}

#[test]
fn volatile_queue_is_private_and_pinned_until_reply_cleanup() {
    let Ok(parent) = tempfile::tempdir_in("/dev/shm") else {
        return; // hosts without writable shared memory use the disk transport
    };
    let path = parent.path().join("queue");
    prepare_directory(&path).unwrap();
    let link = parent.path().join("link");
    symlink(&path, &link).unwrap();
    assert!(super::private_tmpfs(&link).is_none());
    for mode in [0o755, 0o750, 0o500, 0o1700] {
        fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
        assert!(super::private_tmpfs(&path).is_none());
    }
    fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
    prepare_directory(&path.join(".active")).unwrap();
    let meta = fs::symlink_metadata(&path).unwrap();
    let identity = (meta.dev(), meta.ino());
    let pinned = super::Queue::open(path.clone(), identity).unwrap();
    let moved = parent.path().join("moved");
    fs::rename(&path, &moved).unwrap();
    prepare_directory(&path).unwrap();
    prepare_directory(&path.join(".active")).unwrap();
    assert!(super::Queue::open(path.clone(), identity).is_none());
    fs::remove_dir(path.join(".active")).unwrap();
    let bridge = Bridge::new(None, Duration::ZERO);
    let files = bridge.publish(&pinned.pinned_path(), "v2", "ping").unwrap();
    let base = moved.join(files.base.file_name().unwrap());
    assert_eq!(fs::read(base.with_extension("req")).unwrap(), b"ping");
    fs::write(base.with_extension("res"), "ok\npong").unwrap();
    assert!(matches!(bridge.wait_for_response(&files, Duration::ZERO),
        Ok(BridgeReply::Success(body)) if body == "pong"));
    fs::remove_dir(moved.join(".active")).unwrap();
    drop(files);
    drop(pinned);
    assert_eq!(fs::read_dir(moved).unwrap().count(), 0);
    assert_eq!(fs::read_dir(path).unwrap().count(), 0);
}

#[test]
fn only_the_current_advertised_generation_can_receive_volatile_requests() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path().join("spool");
    let registry = root.join("instances");
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    let id = format!("{:032x}", std::process::id());
    let session = format!("{:032x}", now.as_nanos());
    let disk = registry.join(&id);
    prepare_directory(&disk).unwrap();
    let stat = fs::read_to_string("/proc/self/stat").unwrap();
    let start = stat
        .rsplit_once(')')
        .unwrap()
        .1
        .split_whitespace()
        .nth(19)
        .unwrap();
    let mut manifest = json!({
        "instance_id": id, "session_id": session, "heartbeat_unix_ms": now.as_millis() as u64,
        "reaper_version": "fixture", "bridge_version": "fixture",
        "process_id": std::process::id().to_string(), "process_start": start,
        "process_start_kind": "linux-proc-start", "request_transport": "linux-shm-v1",
        "spool_directory": "/ignored", "request_directory": "/ignored"
    });
    let path = registry.join(format!("{id}.json"));
    let bridge = Bridge::new(Some(root.clone()), Duration::ZERO).with_instance(Some(id.clone()));
    let submit = |value: &serde_json::Value| {
        fs::write(&path, value.to_string()).unwrap();
        let destination = bridge.destination(None).unwrap();
        bridge.submit(&destination, "ping").unwrap()
    };
    let fallback = submit(&manifest); // missing queue
    assert!(fallback.base.starts_with(&disk));
    assert!(
        fallback
            .base
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with(&format!("v3-{session}-"))
    );
    drop(fallback);
    let metadata = fs::symlink_metadata(&disk).unwrap();
    let name = format!(
        "mcp-reaper-v1-{id}-{session}-{}-{}",
        metadata.dev(),
        metadata.ino()
    );
    let Ok(queue) = tempfile::Builder::new()
        .prefix(&name)
        .rand_bytes(0)
        .tempdir_in("/dev/shm")
    else {
        return;
    };
    fs::set_permissions(queue.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let active = queue.path().join(".active");
    prepare_directory(&active).unwrap();
    let meta = fs::symlink_metadata(queue.path()).unwrap();
    manifest["request_queue_dev"] = json!(meta.dev().to_string());
    manifest["request_queue_ino"] = json!(meta.ino().to_string());
    let files = submit(&manifest);
    assert!(files.directory.is_some());
    assert_eq!(fs::read_dir(queue.path()).unwrap().count(), 2);
    assert_eq!(fs::read_dir(&disk).unwrap().count(), 0);
    assert_eq!(
        bridge.inventory_directory(None).unwrap(),
        root.join("inventory")
    );
    let public = bridge.list_instances().unwrap();
    assert_eq!(
        public["instances"][0]["spool_directory"],
        disk.to_str().unwrap()
    );
    assert!(public["instances"][0].get("request_transport").is_none());
    drop(files);
    assert!(active.is_dir());

    // Same live PID, instance and session, but a different on-disk mailbox.
    let copy = scratch.path().join("copy");
    let other_disk = copy.join("instances").join(&id);
    prepare_directory(&other_disk).unwrap();
    fs::copy(&path, other_disk.with_extension("json")).unwrap();
    let other = Bridge::new(Some(copy), Duration::ZERO);
    let other_files = other
        .submit(&other.destination(None).unwrap(), "ping")
        .unwrap();
    assert!(other_files.base.starts_with(&other_disk));
    assert_eq!(fs::read_dir(queue.path()).unwrap().count(), 1);
    let before = bridge.sequence.get();
    assert!(
        bridge
            .request("edit", true)
            .unwrap_err()
            .contains(crate::EDIT_OUTCOME_UNCERTAIN)
    );
    assert_eq!(bridge.sequence.get(), before + 1);
    assert_eq!(fs::read_dir(queue.path()).unwrap().count(), 1);

    for (field, value) in [
        ("request_transport", "/untrusted/path"),
        ("session_id", "ffffffffffffffffffffffffffffffff"),
        ("process_start", "0"),
        ("process_id", "../self"),
        ("request_queue_ino", "0"),
        ("request_queue_dev", "0"),
    ] {
        let mut changed = manifest.clone();
        changed[field] = json!(value);
        assert!(submit(&changed).base.starts_with(&disk));
    }

    // S1 retires with both an unanswered request and an unread reply.
    // Only the last client may finish removing the original empty directory.
    fs::write(&path, manifest.to_string()).unwrap();
    let selected = bridge.destination(None).unwrap();
    let pending = bridge.submit(&selected, "pending").unwrap();
    let done = bridge.submit(&selected, "done").unwrap();
    assert!(pending.directory.is_some() && done.directory.is_some());
    fs::rename(done.path("req"), done.path("res")).unwrap();
    fs::remove_dir(active).unwrap();
    assert!(fs::remove_dir(queue.path()).is_err());
    drop(pending);
    assert_eq!(fs::read_to_string(done.path("res")).unwrap(), "done");
    drop(done);
    assert!(!queue.path().exists());

    // S2 has the same PID and instance but must never receive an untagged
    // request selected before S1's empty queue disappeared.
    let mut next = manifest.clone();
    next["session_id"] = json!("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
    fs::write(&path, next.to_string()).unwrap();
    let late = bridge.submit(&selected, "edit").unwrap();
    assert!(late.base.starts_with(&disk));
    assert!(
        late.base
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with(&format!("v3-{session}-"))
    );
    drop(late);

    let mut invalid = manifest.clone();
    invalid["session_id"] = json!("../escape");
    fs::write(&path, invalid.to_string()).unwrap();
    assert!(bridge.destination(None).is_err());
    manifest
        .as_object_mut()
        .unwrap()
        .remove("request_transport");
    let legacy = submit(&manifest);
    assert!(legacy.base.starts_with(&disk));
    assert!(
        legacy
            .base
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("v2-")
    );
    manifest["heartbeat_unix_ms"] = json!(0);
    fs::write(&path, manifest.to_string()).unwrap();
    assert!(bridge.destination(None).is_err());
}

#[test]
fn linux_publication_pause_diagnostics_and_recovery() {
    let lua = std::env::var_os("MCP_REAPER_LUA").unwrap_or_else(|| "lua5.4".into());
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let spool = tempfile::tempdir().unwrap();
    let status = std::process::Command::new(&lua)
        .arg(root.join("tests/fixtures/linux-publication-recovery.lua"))
        .arg(spool.path())
        .env("MCP_REAPER_ROOT", &root)
        .env("MCP_REAPER_TEST_SPOOL", spool.path())
        .status();
    if matches!(&status, Err(e) if e.kind() == std::io::ErrorKind::NotFound)
        && std::env::var_os("MCP_REAPER_LUA").is_none()
    {
        eprintln!("Lua 5.4 not installed, skipping Linux publication recovery test");
        return;
    }
    assert!(status.unwrap().success());
}
