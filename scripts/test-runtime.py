#!/usr/bin/env python3
"""Exercise v0.1.3 targeting, tagged values, resources and jobs in isolated REAPER hosts."""

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
common_spec = importlib.util.spec_from_file_location("reaper_test_common", ROOT / "scripts/test-reaper.py")
common = importlib.util.module_from_spec(common_spec)
common_spec.loader.exec_module(common)
STARTUP_CONTROL_LIMIT = 16384
BRIDGE_ID = re.compile(r"[0-9a-f]{32}\Z")


def _module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare_worker_source(resource, executable, *, bridge_dir=None, version=None, target=None,
                          source_commit=None, source_root=None, install_id=None):
    """Importable equivalent of the production private-worker provisioning helper.

    Delegates to ``install_bridge.provision_private_worker``; it never writes the
    repository bridge or a user-global resource directory.
    """
    resource = Path(resource)
    bridge_dir = Path(bridge_dir) if bridge_dir else ROOT / "bridge"
    installer = _module(ROOT / "scripts/install-bridge.py", "mcp_reaper_install_bridge")
    if os.name == "nt":
        resource.parent.mkdir(parents=True, exist_ok=True)
        try:
            installer._windows_filesystem().mkdir_private(resource)
        except FileExistsError:
            if not resource.is_dir():
                raise
    else:
        resource.mkdir(mode=0o700, parents=True, exist_ok=True)
    if version is None:
        text = (bridge_dir / "mcp_reaper_runtime_store.lua").read_text(encoding="utf-8")
        match = re.search(r'bridge_version\s*=\s*"([^"]+)"', text)
        if not match:
            raise RuntimeError("Could not read the bridge version for private provisioning.")
        version = match.group(1)
    target = target or common.host_target()
    if target not in installer.TARGETS:
        raise RuntimeError(f"No installer target for this host: {target!r}")
    if source_commit is None:
        identity = installer.extract_build_identity(
            Path(executable).read_bytes(), expected_version=version,
            expected_target=target)
        source_commit = (identity.get("source") or {}).get("base_commit")
        # Embedded base_commit may be null for a dirty/no-Git worktree. It is a
        # legacy assertion value, never a replacement for source.sha256.
    result = installer.provision_private_worker(
        resource, bridge_dir, executable, target=target, version=version,
        source_commit_value=source_commit, source_root=source_root, install_id=install_id)
    module_dir = Path(result["source_directory"])
    manifest = Path(result["manifest"])
    worker = resource / installer._worker_binary_relative(target)
    if not (module_dir / "mcp_reaper_bridge.lua").is_file() or not manifest.is_file() or not worker.is_file():
        raise RuntimeError("Production installer did not place the bridge, worker manifest and executable.")
    result.update({"module_dir": module_dir, "worker": worker, "manifest": manifest,
                   "receipt": Path(result["receipt"]) if result.get("receipt") else None,
                   "version": version, "target": target,
                   "source_commit": source_commit})
    return result


def read_build_identity(binary, *, version=None, target=None):
    """Read the embedded build identity statically; never execute an unverified binary."""
    installer = _module(ROOT / "scripts/install-bridge.py", "mcp_reaper_install_bridge")
    path = Path(binary)
    data = path.read_bytes()
    identity = installer.extract_build_identity(
        data, expected_version=version, expected_target=target)
    return {
        "binary_sha256": common.sha256_bytes(data),
        "binary_bytes": len(data),
        "embedded_build_identity": identity,
        "base_commit": (identity.get("source") or {}).get("base_commit"),
    }


def provision_private_bridge(resource, *, binary, bridge_dir=None, version=None, target=None,
                             source_commit=None, source_root=None):
    """Compatibility alias used by the isolation launcher and tests."""
    return prepare_worker_source(resource, binary, bridge_dir=bridge_dir, version=version,
                                 target=target, source_commit=source_commit,
                                 source_root=source_root)


def windows_worker_options(scratch, binary):
    """Run Windows job and journal tests with the packaged filesystem helper."""
    if os.name != "nt":
        return {}
    resource = scratch.with_name(scratch.name + "-resource")
    installed = prepare_worker_source(resource, binary)
    # Opt in to the packaged native APIs with an explicitly supplied DLL.
    # The verified probe starts the bridge itself after checking host identity.
    bootstrap = os.environ.get("MCP_REAPER_TEST_BOOTSTRAP")
    if bootstrap:
        plugins = resource / "UserPlugins"
        plugins.mkdir(exist_ok=True)
        shutil.copyfile(bootstrap, plugins / "reaper_mcp_reaper.dll")
        (resource / "reaper-extstate.ini").write_text("[mcp-reaper]\nautostart=0\n", encoding="ascii")
    return {"bridge_source": installed["module_dir"], "resource_path": resource}


def until(check, timeout=common.WAIT_SECONDS):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        value = check()
        if value:
            return value
        time.sleep(0.04)
    raise AssertionError(f"Condition did not pass within {timeout}s: {check}")


class Host:
    """One launcher-owned REAPER process and the private profile it must stay inside."""

    def __init__(self, process, ready, scratch, profile, project, spool, log, startup_log,
                 startup_error, phases, profile_sha256, preserved, resource_path,
                 startup_lua, identity, startup_deadline):
        self.process = process
        self.ready = ready
        self.scratch = scratch
        self.profile = profile
        self.project = project
        self.spool = spool
        self.log = log
        self.startup_log = startup_log
        self.startup_error = startup_error
        self.phases = phases
        self.profile_sha256 = profile_sha256
        self.preserved = preserved
        # REAPER derives the resource directory from the -cfgfile directory.
        self.resource_path = resource_path
        self.startup_lua = startup_lua
        self.identity = identity
        self.startup_deadline = startup_deadline

    def profile_unchanged(self):
        return self.preserved and self.profile.is_file() and common.sha256_file(self.profile) == self.profile_sha256

    def ini_identity(self):
        if not self.profile.is_file():
            return None
        return {"path": self.profile.name, "sha256": common.sha256_file(self.profile),
                "bytes": self.profile.stat().st_size}

    def stop(self, grace_seconds=2.0):
        return self.process.terminate(grace_seconds=grace_seconds)


def seed_private_profile(resource, *, registration_cleanup=None):
    """Create a disposable profile using only local registration as source data."""
    # A modal evaluation window can block startup scripts without registration.
    resource = Path(resource)
    if os.environ.get("REAPER_RESOURCE_DIR"):
        local_resources = Path(os.environ["REAPER_RESOURCE_DIR"])
    elif sys.platform == "darwin":
        local_resources = Path.home() / "Library/Application Support/REAPER"
    elif os.name == "nt":
        local_resources = Path(os.environ.get("APPDATA", Path.home())) / "REAPER"
    else:
        local_resources = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "REAPER"
    for name in ("reaper-license.rk", "reaper-reginfo2.ini"):
        source = local_resources / name
        if source.is_file():
            destination = resource / name
            with source.open("rb") as original:
                try:
                    copy = destination.open("xb")
                except FileExistsError:
                    continue
                with copy:
                    if registration_cleanup is not None:
                        registration_cleanup.callback(destination.unlink, missing_ok=True)
                    shutil.copyfileobj(original, copy)
    return common.write_private_profile(resource)


def read_private_control(path, limit=STARTUP_CONTROL_LIMIT):
    """Read one bounded, atomic-visible control file from the private launch/spool."""
    if path.is_symlink():
        raise RuntimeError(f"Unexpected linked control file {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise RuntimeError(f"Invalid control file {path.name}")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError(f"Oversized control file {path.name}")
        return data


def read_control_object(data):
    value = json.loads(data)
    if not isinstance(value, dict):
        raise RuntimeError("The startup handshake record must be an object")
    return value


def publish_private_control(path, data):
    pending = path.with_suffix(".tmp")
    descriptor = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    os.replace(pending, path)


def private_launch_directory(path):
    directory = Path(path)
    if directory.is_symlink():
        raise RuntimeError(f"Private launch directory cannot be a symbolic link: {directory.name}")
    directory.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix" and directory.stat().st_mode & 0o077:
        raise RuntimeError(f"Private launch directory must have mode 0700: {directory.name}")
    return directory.resolve(strict=True)


def canonical_match(observed, expected, label):
    if isinstance(observed, str) and Path(observed).is_absolute():
        try:
            if Path(observed).resolve(strict=True) == expected:
                return
        except (OSError, RuntimeError, ValueError):
            pass
    raise RuntimeError(f"The active REAPER {label} does not match the owned launch")


def checked_project_scope(reply, instance_id, session_id, project):
    if reply.get("instance_id") != instance_id or reply.get("session_id") != session_id:
        raise RuntimeError("Startup project response belongs to a different bridge session")
    active = [entry for entry in reply["projects"] if entry.get("active") is True]
    if len(active) != 1 or not BRIDGE_ID.fullmatch(active[0].get("project_id") or ""):
        raise RuntimeError("Startup bridge did not report a unique active project ID")
    canonical_match(active[0].get("path"), project, "bridge project")
    return active[0]["project_id"]


def is_live_startup_child(process):
    """Verify the retained leader; short-lived helpers need not survive a process-table scan."""
    if process.poll() is not None:
        return False
    if os.name == "nt":
        return process.scope == "windows_job_object"
    if process.scope != "private_process_group":
        return False
    try:
        return os.getpgid(process.pid) == process.pgid and os.getsid(process.pid) == process.session_id
    except (OSError, AttributeError):
        return False


def startup_process_identity(process, manifest, deadline):
    """Cross-check the bridge's own process start record against the retained child."""
    if not is_live_startup_child(process):
        raise RuntimeError("The startup host is no longer the owned child")
    if os.name == "nt":
        # The in-host PID was checked against Popen before bridge startup.
        # Match it again using the creation handle, not a new PID lookup.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetProcessId.argtypes = [wintypes.HANDLE]
        kernel.GetProcessId.restype = wintypes.DWORD
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        handle = wintypes.HANDLE(int(process._handle))
        times = [wintypes.FILETIME() for _ in range(4)]
        if kernel.GetProcessId(handle) != process.pid or not kernel.GetProcessTimes(
                handle, *(ctypes.byref(stamp) for stamp in times)):
            raise RuntimeError("The Windows startup child creation handle could not be verified")
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return {"process_id": process.pid, "process_start": str(created),
                "process_start_kind": "windows-creation-handle"}
    if manifest.get("process_id") != str(process.pid):
        raise RuntimeError("Startup bridge process does not match the owned child")
    if manifest.get("process_start_kind") == "linux-proc-start":
        data = read_private_control(Path(f"/proc/{process.pid}/stat"), 4096)
        started = data.decode().rpartition(") ")[2].split()[19] if data else None
    elif manifest.get("process_start_kind") == "posix-ps-start" and os.name == "posix":
        result = subprocess.run(
            ["/bin/ps", "-p", str(process.pid), "-o", "lstart="], capture_output=True,
            text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            timeout=max(0.001, min(5, deadline - time.monotonic())), check=False)
        started = result.stdout.strip() if result.returncode == 0 else None
    else:
        started = None
    if not started or manifest.get("process_start") != started:
        raise RuntimeError("Startup bridge process start does not match the owned child")
    return {"process_id": process.pid, "process_start": started,
            "process_start_kind": manifest["process_start_kind"]}


def verify_startup(scratch, resource, profile, project, spool, process, nonce, phases,
                   deadline, startup_timeout):
    """Authorize fixture edits only after in-host observations agree with this launch."""
    signed_error_prefix = (nonce + "\n").encode()

    def wait_for(filename):
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"REAPER exited with status {process.returncode}")
            error = read_private_control(scratch / "startup-error", limit=65536)
            if error and error.startswith(signed_error_prefix):
                raise RuntimeError(error[len(signed_error_prefix):].decode("utf-8", "replace"))
            data = read_private_control(filename)
            if data is not None:
                return data
            time.sleep(0.02)
        raise RuntimeError(
            f"REAPER did not write ready within {startup_timeout} seconds (waiting for {filename.name})")

    observed = read_control_object(wait_for(scratch / "host-identity.json"))
    approval = {"nonce": nonce, "process_id": str(process.pid)}
    if any(observed.get(key) != value for key, value in approval.items()) or not is_live_startup_child(process):
        raise RuntimeError("The in-host identity does not match the owned launch")
    for label, expected in (("resource", resource), ("ini", profile), ("project", project)):
        canonical_match(observed.get(label), expected, label)
    publish_private_control(scratch / "host-approval.json", json.dumps(approval).encode())

    bridge = read_control_object(wait_for(scratch / "host-bridge.json"))
    if any(bridge.get(key) != value for key, value in approval.items()):
        raise RuntimeError("The bridge handshake does not match the owned launch")
    instance, session = bridge.get("instance_id") or "", bridge.get("session_id") or ""
    if not BRIDGE_ID.fullmatch(instance) or not BRIDGE_ID.fullmatch(session):
        raise RuntimeError("Missing or invalid startup bridge instance/session")
    registry = spool / "instances"
    instance_dir = registry / instance
    if registry.is_symlink() or instance_dir.is_symlink():
        raise RuntimeError("Startup bridge registry is outside the private spool")
    manifest_path = registry / f"{instance}.json"
    manifest = read_control_object(wait_for(manifest_path))
    if (manifest.get("instance_id"), manifest.get("session_id")) != (instance, session):
        raise RuntimeError("Startup bridge manifest does not match its handshake")
    process_identity = startup_process_identity(process, manifest, deadline)

    # This read-only bridge request does not need a specific MCP executable:
    # launch_host also serves native suites that are passed their binary later.
    # Scope and generation are checked both here and again by the in-host probe.
    base = instance_dir / f"v2-{os.getpid()}-{time.time_ns()}-0"
    request = base.with_suffix(".req")
    response = base.with_suffix(".res")
    envelope = {"tool": "list_projects", "arguments": {}, "target": {"instance_id": instance}}
    publish_private_control(request, f"v013_json\n{json.dumps(envelope)}\n".encode())
    try:
        prefix, _, body = wait_for(response).partition(b"\n")
        if prefix != b"ok":
            raise RuntimeError("Startup bridge rejected the read-only project handshake")
        project_id = checked_project_scope(read_control_object(body), instance, session, project)
    finally:
        request.unlink(missing_ok=True)
        base.with_suffix(".run").unlink(missing_ok=True)
        response.unlink(missing_ok=True)
    approval.update(instance_id=instance, session_id=session, project_id=project_id)
    if time.monotonic() >= deadline or not is_live_startup_child(process):
        raise RuntimeError("Owned REAPER launch was no longer verified before fixture approval")
    publish_private_control(scratch / "fixture-approval.json", json.dumps(approval).encode())

    ready = read_control_object(wait_for(scratch / "ready"))
    if (any(ready.get(key) != value for key, value in approval.items())
            or not isinstance(ready.get("track_guid"), str) or not ready["track_guid"]
            or not is_live_startup_child(process)
            or read_private_control(scratch / "probe-started") != nonce.encode()):
        raise RuntimeError("The ready record does not match the verified fixture target")
    phases.record("profile_loaded", f"verified cfgfile {profile.name}")
    phases.record("probe_started", "verified private bridge and fixture target")
    phases.record("bridge_registered", f"verified bridge {instance} session {session}")
    identity = {**process_identity, "instance_id": instance, "session_id": session,
                "project_id": project_id, "ini": str(profile), "resource": str(resource),
                "project": str(project)}
    return ready["track_guid"], identity


@contextmanager
def launch_host(reaper, scratch, spool, user_plugins=(), *, preserve_profile=False, reuse_profile=False,
                fixtures=(), env_extra=None, grace_seconds=2.0, phase_log=None,
                startup_timeout=common.STARTUP_WAIT_SECONDS, resource_path=None, startup_lua=None,
                bridge_source=None, registration_cleanup=None):
    """Launch a disposable REAPER inside a private profile and own its process group.

    ``preserve_profile``/``reuse_profile`` reopen an existing verified ``reaper.ini`` without
    reseeding it; callers that need a restart must use this path and compare the file digest.
    ``registration_cleanup`` may span multiple launches of the same private profile.
    """
    scratch = private_launch_directory(scratch)
    spool = Path(spool).resolve()
    preserve = preserve_profile or reuse_profile
    resource = private_launch_directory(resource_path) if resource_path is not None else scratch
    profile = resource / "reaper.ini"
    project = scratch / f"{scratch.name}.rpp"
    if profile.is_symlink() or project.is_symlink():
        raise RuntimeError("The private launch INI and project must not be links")
    phases = phase_log or common.PhaseLog()
    if phase_log is None:
        phases.record("prepare", f"private resource {resource.name}")
    if preserve and profile.is_file():
        profile_sha256 = common.sha256_file(profile)
    else:
        profile = seed_private_profile(resource, registration_cleanup=registration_cleanup)
        profile_sha256 = common.sha256_file(profile) if profile.is_file() else None
    if user_plugins and not preserve:
        plugins = resource / "UserPlugins"
        plugins.mkdir(mode=0o700, exist_ok=True)
        for plugin in user_plugins:
            shutil.copy2(plugin, plugins / plugin.name)
    startup_lua_path = None
    if startup_lua is not None:
        script_directory = resource / "Scripts"
        script_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        startup_lua_path = script_directory / "__startup.lua"
        if isinstance(startup_lua, bytes):
            startup_lua_path.write_bytes(startup_lua)
        else:
            startup_lua_path.write_text(startup_lua, encoding="utf-8")
    if not (preserve and project.is_file()):
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    startup = scratch / "start-bridge.lua"
    startup_error = scratch / "startup-error"
    for name in ("ready", "probe-started", "bootstrap-started", "startup-error", "host-identity.json",
                 "host-approval.json", "host-bridge.json", "fixture-approval.json"):
        marker = scratch / name
        marker.unlink(missing_ok=True)
        marker.with_name(name + ".tmp").unlink(missing_ok=True)
    for name in ("host-approval.tmp", "fixture-approval.tmp"):
        (scratch / name).unlink(missing_ok=True)
    if bridge_source is None:
        bridge_entry = ROOT / "bridge/mcp_reaper_bridge.lua"
    else:
        bridge_source = Path(bridge_source)
        bridge_entry = (bridge_source / "mcp_reaper_bridge.lua"
                        if bridge_source.is_dir() else bridge_source)
        # Only an installed/copied source inside this launcher-owned resource is valid.
        bridge_entry.resolve().relative_to(resource.resolve())
    if not bridge_entry.is_file():
        raise RuntimeError(f"Private bridge entry is missing: {bridge_entry}")
    nonce = os.urandom(16).hex()
    def literal(path):
        return json.dumps(str(path), ensure_ascii=False)

    fixtures_arg = ", ".join(literal(Path(path).resolve()) for path in fixtures)
    startup.write_text(f"""\
assert(loadfile({literal(ROOT / "tests/fixtures/reaper_probe.lua")})){{
    nonce = {literal(nonce)}, spool = {literal(spool)},
    json = {literal(ROOT / "bridge/mcp_reaper_json.lua")}, bridge = {literal(bridge_entry)},
    fixtures = {{{fixtures_arg}}}
}}
""", encoding="utf-8")
    env = {**os.environ, **(env_extra or {}), "MCP_REAPER_BRIDGE_DIR": str(spool),
           "MCP_REAPER_PROBE_DIR": str(scratch)}
    startup_log = scratch / "startup.log"
    startup_log.unlink(missing_ok=True)
    args = [reaper, "-newinst", "-nosplash", "-ignoreerrors", "-splashlog", startup_log,
            "-cfgfile", profile, project, startup]
    log = scratch / "reaper.log"
    try:
        deadline = time.monotonic() + startup_timeout
        with log.open("wb") as output, common.run_process(args, cwd=scratch, env=env,
                                                           stdout=output, stderr=subprocess.STDOUT,
                                                           label="reaper",
                                                           grace_seconds=grace_seconds) as process:
            phases.record("spawn", f"pid {process.pid} scope {process.scope or 'single_process'}")
            guid, identity = verify_startup(scratch, resource, profile, project, spool, process,
                                            nonce, phases, deadline, startup_timeout)
            yield Host(process, guid, scratch, profile, project, spool, log, startup_log,
                       startup_error, phases, profile_sha256, preserve, resource, startup_lua_path,
                       identity, deadline)
    except Exception as error:
        # Expose the launcher-owned child so an aborted suite can still record cleanup.
        error.owned_process = locals().get("process")
        raise


@contextmanager
def start_host(reaper, scratch, spool, user_plugins=(), *, reuse_profile=False, **options):
    """Compatibility wrapper: yield ``(owned_process, ready_value)`` from :func:`launch_host`."""
    with launch_host(reaper, scratch, spool, user_plugins, reuse_profile=reuse_profile, **options) as host:
        yield host.process, host.ready


@contextmanager
def client(binary, spool, arguments=(), *, startup_deadline=None):
    with common.run_process([binary, "--bridge-dir", spool, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            encoding="utf-8") as process:
        mcp = common.Mcp(process)
        remaining = None if startup_deadline is None else startup_deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise RuntimeError("The startup deadline expired before MCP initialization")
        mcp.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "runtime-test", "version": "1"}},
                 timeout=remaining)
        mcp.send({"method": "notifications/initialized"}, deadline=startup_deadline)
        yield mcp


def instances(mcp):
    return {entry["instance_id"]: entry for entry in mcp.tool("list_instances", {})["instances"] if entry["available"]}


def only_instance(mcp, excluded=()):
    surviving = {key: value for key, value in instances(mcp).items() if key not in excluded}
    return next(iter(surviving.values())) if len(surviving) == 1 else None


def verified_mcp_target(mcp, host):
    """Recheck the pre-edit startup handshake through the shipped MCP routes."""
    instance, session = host.identity["instance_id"], host.identity["session_id"]
    target = {"instance_id": instance}
    entry = instances(mcp).get(instance)
    if not entry or entry["session_id"] != session:
        raise RuntimeError("MCP did not resolve the verified startup bridge session")
    reply = mcp.tool("list_projects", {"target": target})
    project_id = checked_project_scope(reply, instance, session, host.project)
    if project_id != host.identity["project_id"] or not is_live_startup_child(host.process):
        raise RuntimeError("MCP startup target no longer matches the owned launch")
    return entry, {**target, "project_id": project_id}


def value(kind, payload):
    return {"type": kind, "value": payload}


def execute(mcp, target, source, args=None, **options):
    if args is not None:
        options["args"] = args
    result = mcp.tool("execute_lua_typed", {"source": source, "target": target, **options})
    assert result["status"] == "ok", result
    return result


def projects(mcp, target):
    return mcp.tool("list_projects", {"target": target})["projects"]


def exercise_identity(mcp, first, track_guid):
    instance_id = first["instance_id"]
    target = {"instance_id": instance_id}
    initial, = projects(mcp, target)
    project = {**target, "project_id": initial["project_id"]}
    execute(mcp, target, "reaper.Main_OnCommand(40859, 0); reaper.Main_OnCommand(40859, 0)")
    tabs = projects(mcp, target)
    assert len(tabs) == 3 and len({tab['project_id'] for tab in tabs}) == 3, tabs
    assert tabs[1]["path"] == tabs[2]["path"] == "", tabs
    assert tabs[2]["active"], tabs
    tracks = mcp.tool("inspect_tracks", {"target": project})["tracks"]
    assert [row["track_guid"] for row in tracks] == [track_guid], tracks
    assert projects(mcp, target)[2]["active"]
    result = mcp.tool("select_project", {"target": target, "project_id": tabs[1]["project_id"]})
    assert result["project"]["active"] and result["session_id"] == first["session_id"], result
    assert projects(mcp, target)[1]["active"]
    mcp.tool("execute_lua_typed", {"source": "return 1", "target": project,
                                  "expected_revision": "stale"}, error=True)
    return project


def exercise_values(mcp, project):
    source = """
        local table_value = {[true] = 'bool key', [5] = 'integer key'}
        table_value.self = table_value
        table_value[table_value] = 'table key'
        -- Some Windows hosts fold the literal -0.0 to positive zero.
        local negative_zero = string.unpack(">d", string.char(128,0,0,0,0,0,0,0))
        return math.maxinteger, nil, math.mininteger, 'A\\0\\255Z', negative_zero, math.huge,
            -math.huge, 0/0, table_value, table_value, function(x) return x + 3 end,
            coroutine.create(function() coroutine.yield(8) end), reaper.new_array(5)
    """
    result = execute(mcp, project, source)
    values = result["values"]
    assert result["wire_version"] == 1
    assert [item["type"] for item in values] == [
        "integer", "nil", "integer", "bytes", "float", "float", "float", "float", "table", "ref",
        "handle", "handle", "handle",
    ], values
    assert values[0:4] == [value("integer", "9223372036854775807"), {"type": "nil"},
                           value("integer", "-9223372036854775808"), value("bytes", "4100ff5a")]
    assert [row["value"] for row in values[4:7]] == ["8000000000000000", "7ff0000000000000", "fff0000000000000"]
    checked = execute(mcp, project, """
        local a, b, c, s, zero, pos, neg, nan, graph, alias, fn, thread, array = ...
        assert(a == math.maxinteger and b == nil and c == math.mininteger and s == 'A\\0\\255Z')
        assert(1/zero == -math.huge and pos == math.huge and neg == -math.huge and nan ~= nan)
        assert(alias == graph and graph.self == graph and graph[graph] == 'table key')
        assert(graph[true] == 'bool key' and graph[5] == 'integer key')
        local ok, yielded = coroutine.resume(thread)
        assert(ok and yielded == 8 and array.get_alloc() == 5)
        return fn(4)
    """, values)["values"]
    assert checked == [value("integer", "7")], checked
    blob, = execute(mcp, project, "return string.rep('\\255', 80000)")["values"]
    assert execute(mcp, project, "return #args[1]", [blob])["values"] == [value("integer", "80000")]
    for tag in values[-3:]:
        assert mcp.tool("release_resource", {"target": project, "handle": tag["value"]}) == {"released": True}


def exercise_resources(mcp, project, track_guid):
    resource = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    assert resource["guid"] == track_guid and resource["ownership"] == "borrowed", resource
    handle = value("handle", resource["handle"])
    declared = execute(mcp, project, """
        local track = args[1]
        reaper.InsertTrackAtIndex(0, false)
        return math.tointeger(reaper.GetMediaTrackInfo_Value(track, 'IP_TRACKNUMBER')), reaper.GetTrackGUID(track)
    """, [handle])["values"]
    assert declared == [value("integer", "2"), value("string", track_guid)], declared
    mcp.tool("execute_lua_typed", {"target": {"instance_id": project["instance_id"]},
                                  "source": "return args[1]", "args": [handle]}, error=True)

    accessor, = execute(mcp, project, """
        local resource = assert(reaper.CreateTrackAudioAccessor(args[1]))
        return mcp.own(resource, function(a)
            reaper.DestroyAudioAccessor(a)
            local count = tonumber(reaper.GetExtState('runtime-test', 'resource-freed')) or 0
            reaper.SetExtState('runtime-test', 'resource-freed', tostring(count+1), false)
        end)
    """, [handle])["values"]
    owned = next(row for row in mcp.tool("list_resources", {"target": project})["resources"]
                 if row["handle"] == accessor["value"])
    assert owned["ownership"] == "owned", owned
    mcp.tool("release_resource", {"target": project, "handle": accessor["value"]})
    mcp.tool("release_resource", {"target": project, "handle": accessor["value"]}, error=True)
    assert execute(mcp, project, "return reaper.GetExtState('runtime-test', 'resource-freed')")["values"] == [
        value("string", "1")]
    borrowed, = execute(mcp, project, """
        local array = reaper.new_array(1)
        reaper.SetExtState('runtime-test', 'borrow-valid', 'yes', false)
        return mcp.borrow(array, function()
            return reaper.GetExtState('runtime-test', 'borrow-valid') == 'yes'
        end)
    """)["values"]
    execute(mcp, project, "reaper.SetExtState('runtime-test', 'borrow-valid', 'no', false)")
    mcp.tool("execute_lua_typed", {"target": project, "source": "return args[1]", "args": [borrowed]}, error=True)

    fx_guids = execute(mcp, project, """
        local track = args[1]
        local a = reaper.TrackFX_AddByName(track, 'ReaEQ (Cockos)', false, -1)
        local b = reaper.TrackFX_AddByName(track, 'ReaEQ (Cockos)', false, -1)
        assert(a == 0 and b == 1)
        return reaper.TrackFX_GetFXGUID(track, a), reaper.TrackFX_GetFXGUID(track, b)
    """, [handle])["values"]
    fx_handles = []
    for guid in fx_guids:
        row = mcp.tool("resolve_resource", {"target": project, "kind": "track_fx", "guid": guid["value"],
                                            "owner_guid": track_guid})["resource"]
        fx_handles.append(value("handle", row["handle"]))
    execute(mcp, project, "reaper.TrackFX_CopyToTrack(args[1], 0, args[1], 1, true)", [handle])
    fx_check = execute(mcp, project, "return reaper.TrackFX_GetFXGUID(args[1].owner, args[1].address)", [fx_handles[0]])
    assert fx_check["values"] == [fx_guids[0]], fx_check
    mcp.tool("release_resource", {"target": project, "handle": handle["value"]})
    for fx in fx_handles:
        mcp.tool("release_resource", {"target": project, "handle": fx["value"]})

    recreated = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    original = value("handle", recreated["handle"])
    execute(mcp, project, """
        reaper.Undo_OnStateChangeEx2(mcp.project, 'Before test deletion', -1, -1)
        reaper.Undo_BeginBlock2(mcp.project)
        reaper.DeleteTrack(args[1])
        reaper.Undo_EndBlock2(mcp.project, 'Test track deletion', -1)
    """, [original])
    mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid}, error=True)
    execute(mcp, project, "assert(reaper.Undo_DoUndo2(mcp.project) > 0)")
    new = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    assert new["handle"] != original["value"], new
    mcp.tool("execute_lua_typed", {"target": project, "source": "return args[1]", "args": [original]}, error=True)


def job_status(mcp, project, identifier, *states):
    record = mcp.tool("get_job", {"target": project, "job_id": identifier})["job"]
    return record if record["state"] in states else None


def launch_job(mcp, project, source, **options):
    reply = mcp.tool("start_lua_job", {"target": project, "source": source, **options})["job"]
    assert reply["state"] == "queued", reply
    return reply["job_id"]


def exercise_jobs(binary, spool, project):
    with client(binary, spool) as mcp:
        identifier = launch_job(mcp, project, """
            local resource = mcp.own({}, function()
                print('resource finalizer')
                local n = tonumber(reaper.GetExtState('runtime-test', 'job-resource')) or 0
                reaper.SetExtState('runtime-test', 'job-resource', tostring(n + 1), false)
            end)
            mcp.finally(function()
                print('registered finalizer')
                local n = tonumber(reaper.GetExtState('runtime-test', 'job-finalizer')) or 0
                reaper.SetExtState('runtime-test', 'job-finalizer', tostring(n + 1), false)
            end)
            print('waiting for the next client')
            mcp.sleep(30, 0.25, 'ready to cancel')
            error('This job should have been cancelled')
        """)
        started = until(lambda: job_status(mcp, project, identifier, "running"))
        # Running can be recorded immediately before the first resume.
        if started.get("progress") != 0.25:
            until(lambda: (job_status(mcp, project, identifier, "running") or {}).get("progress") == 0.25)
    with client(binary, spool) as reconnected:
        resumed = job_status(reconnected, project, identifier, "running")
        assert resumed and resumed["progress"] == 0.25 and "next client" in resumed["log"], resumed
        requested = reconnected.tool("cancel_job", {"target": project, "job_id": identifier})["job"]
        # Asynchronous journal publication can finish before the reply.
        assert requested["state"] in ("cancelling", "cancelled"), requested
        cancelled = until(lambda: job_status(reconnected, project, identifier, "cancelled"))
        assert not cancelled.get("cleanup_error"), cancelled
        assert cancelled["log"].endswith("registered finalizer\nresource finalizer\n"), cancelled
        count = execute(reconnected, project, """
            return reaper.GetExtState('runtime-test', 'job-resource'),
                reaper.GetExtState('runtime-test', 'job-finalizer')
        """)["values"]
        assert count == [value("string", "1"), value("string", "1")], count
        completed_id = launch_job(reconnected, project, """
            mcp.yield(0.5)
            return mcp.main(function(number, empty, text)
                local _, main = coroutine.running()
                assert(main and reaper.EnumProjects(-1) == mcp.project)
                return number, empty, text
            end, 42, nil, 'done')
        """)
        completed = until(lambda: job_status(reconnected, project, completed_id, "completed", "failed"))
        assert completed["state"] == "completed" and completed["values"] == [value("integer", "42"),
                            {"type": "nil"}, value("string", "done")], completed
        expired_id = launch_job(reconnected, project, "mcp.sleep(30)", deadline_seconds=0.25)
        assert until(lambda: job_status(reconnected, project, expired_id, "expired"))
        failed_id = launch_job(reconnected, project, "while true do end", instruction_limit=10000)
        failed = until(lambda: job_status(reconnected, project, failed_id, "failed"))
        assert "instruction limit" in failed["error"], failed
        owned_id = launch_job(reconnected, project, """
            print(string.rep('\\255', 32768))
            return mcp.own({}, function() end)
        """)
        owned_result = until(lambda: job_status(reconnected, project, owned_id, "failed"))
        assert owned_result["log_truncated"] and "job-owned resource" in owned_result["error"], owned_result
        assert "values" not in owned_result, owned_result
        # A producer marker alone is an invalid completed job: the artifact
        # commit must have a real staged payload behind it. Publish one through
        # the same writer API, then re-register its ID to prove idempotence.
        marker_id = launch_job(reconnected, project, """
            local writer = mcp.artifact_begin(4)
            mcp.artifact_append(writer, 'test')
            local descriptor = mcp.artifact_finish(writer)
            local confirmation = mcp.register_artifact(descriptor.artifact_id, 'binary')
            assert(confirmation.registered and confirmation.version == 1)
            return true
        """)
        marker = until(lambda: job_status(reconnected, project, marker_id, "completed", "failed"))
        assert marker["state"] == "completed" and "artifact_producer" not in marker, marker
        raw_journal = json.loads((Path(spool) / "instances" / project["instance_id"] / "jobs"
                                  / f"{marker_id}.json").read_text(encoding="utf-8"))
        producer = raw_journal["artifact_producer"]
        assert producer["version"] == 1 and producer["kind"] == "binary", raw_journal
        assert len(producer["artifact_ids"]) == 1, raw_journal
        assert producer["artifact_ids"][0].startswith("art1_"), raw_journal
        # The artifact is committed, so its retention evidence is settled and
        # the terminal job is forgettable. A producer marker without a committed
        # artifact is invalid and remains pinned by the job-read projection.
        reconnected.tool("forget_job", {"target": project, "job_id": marker_id})
        reconnected.tool("get_job", {"target": project, "job_id": marker_id}, error=True)
        jobs = reconnected.tool("list_jobs", {"target": project})["jobs"]
        assert {job["job_id"] for job in jobs} >= {identifier, completed_id, expired_id, failed_id}, jobs
        reconnected.tool("forget_job", {"target": project, "job_id": completed_id})
        reconnected.tool("get_job", {"target": project, "job_id": completed_id}, error=True)
        instance = {"instance_id": project["instance_id"]}
        execute(reconnected, instance, "reaper.Main_OnCommand(40859, 0)")
        temporary = next(tab for tab in projects(reconnected, instance) if tab["active"])
        short_project = {**instance, "project_id": temporary["project_id"]}
        closed_id = launch_job(reconnected, short_project, "mcp.finally(function() print('closed') end); mcp.sleep(30)")
        assert until(lambda: job_status(reconnected, short_project, closed_id, "running"))
        execute(reconnected, short_project, "reaper.Main_OnCommand(40860, 0)")
        closed = until(lambda: job_status(reconnected, short_project, closed_id, "failed"))
        assert "tab closed" in closed["error"] and closed["log"] == "closed\n", closed
        # A cold second host can take longer than 30 seconds to register.
        # Only terminating the first host should end the recovery fixture.
        lost = launch_job(reconnected, project, "while true do mcp.sleep(30, 0.5) end")
        assert until(lambda: job_status(reconnected, project, lost, "running"))
        return lost


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    reaper = shutil.which(args.reaper)
    binary = args.binary.resolve()
    if reaper is None or not binary.is_file():
        parser.exit(2, "Build mcp-reaper and supply the REAPER executable before running this test.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-runtime-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        with launch_host(reaper, scratch / "first", spool,
                         **windows_worker_options(scratch / "first", binary)) as first_host:
            with client(binary, spool) as mcp:
                first, startup_project = verified_mcp_target(mcp, first_host)
                project = exercise_identity(mcp, first, first_host.ready)
                assert project == startup_project
                exercise_values(mcp, project)
                exercise_resources(mcp, project, first_host.ready)
                old_handle, = execute(mcp, project, "return function() return 'old session' end")["values"]
            lost = exercise_jobs(binary, spool, project)
            with launch_host(reaper, scratch / "second", spool,
                             **windows_worker_options(scratch / "second", binary)) as second_host:
                with client(binary, spool) as mcp:
                    second, _ = verified_mcp_target(mcp, second_host)
                    second_target = {"instance_id": second["instance_id"]}
                    assert second["session_id"] != first["session_id"], (first, second)
                    mcp.tool("inspect_tracks", {}, error=True)
                    second_tracks = mcp.tool("inspect_tracks", {"target": second_target})["tracks"]
                    assert [row["track_guid"] for row in second_tracks] == [second_host.ready], second_tracks
                    assert mcp.tool("get_project_name", {"target": project})["name"] == "first.rpp"
                    assert job_status(mcp, project, lost, "running")
                    first_host.process.kill()
                    first_host.process.wait(timeout=5)
                    recovered = mcp.tool("get_job", {"target": second_target, "job_id": lost})["job"]
                    if os.path.isfile("/proc/self/stat"):
                        assert recovered["state"] == "lost", recovered
                    else:
                        recovered = until(lambda: job_status(mcp, second_target, lost, "lost", "unreachable"), 12)
                    assert recovered["session_id"] == first["session_id"], recovered
                    mcp.tool("execute_lua_typed", {"target": second_target, "source": "return args[1]",
                                                  "args": [old_handle]}, error=True)
    print("REAPER runtime integration passed. Instance and project targeting, tagged values, resources, and job recovery verified.")


if __name__ == "__main__":
    main()
