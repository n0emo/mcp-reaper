#!/usr/bin/env python3
"""Exercise unmodified render launchers with bounded, test-owned dummy processes."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "mcp-render-" + "a" * 32
BINDING = (f"version=2\ntoken={TOKEN}\ninstance_id={'1' * 32}\nsession_id={'2' * 32}\n"
           f"project_id={'3' * 32}\njob_id={'1' * 32}-{'4' * 32}\n")


def wait_for(predicate, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("Owned dummy renderer did not reach its expected condition")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def exercise(lua, launcher, platform, variant, root):
    root.mkdir(mode=0o700)
    stage = root / "results" / ("." + TOKEN) / "output.wav"
    snapshot = root / "project" / ("." + TOKEN + ".rpp")
    target = root / "results/output.wav"
    sentinel = root / "project/input.rpp"
    resource = root / "resources/Effects/sentinel"
    for folder in (sentinel.parent, root / "resources", root / "spool/render-workers-v1"):
        folder.mkdir(parents=True, mode=0o700)
    if platform == "posix":
        resource.parent.mkdir(mode=0o700)
        resource.write_bytes(b"resource sentinel")
    sentinel.write_bytes(b"project sentinel")
    (root / "reaper.ini").write_bytes(b"private settings")
    dummy = root / "reaper"
    dummy.write_text("""#!/bin/sh
printf '%s\\n' "$$" > "$DUMMY_ROOT/child.pid"
for attempt in $(seq 1 400); do
    [ ! -e "$DUMMY_ROOT/release" ] || exit "$DUMMY_EXIT"
    sleep 0.02
done
exit 18
""")
    dummy.chmod(0o700)
    base = root / "spool" / TOKEN
    path = lambda suffix: base.with_name(base.name + suffix)
    lock, done = path(".lock"), path(".done")
    owner = root / "spool/render-workers-v1" / (TOKEN + ".json")
    generator = [lua, ROOT / "tests/fixtures/render-launcher.lua", ROOT, root, platform]
    child_pid = None
    controller = None
    command = [*launcher, path(".ps1" if platform == "windows" else ".sh")]
    env = {**os.environ, "DUMMY_ROOT": str(root), "DUMMY_EXIT": "9" if variant == "malformed" else "0"}

    def lua_command(name):
        controller.stdin.write(name + "\n")
        controller.stdin.flush()
        return controller.stdout.readline().strip()

    try:
        if platform == "posix":
            controller = subprocess.Popen(generator, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            assert controller.stdout.readline().strip() == "ready"
        else:
            subprocess.run(generator, check=True, timeout=5)
        if variant == "publication":
            lock.write_bytes(b"contested lock sentinel")
        stage.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        stage.write_bytes(b"dummy rendered samples")
        target.write_bytes(b"existing output sentinel")
        worker = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if variant == "publication":
                raw = wait_for(lambda: path(".lock.tmp").read_text() if path(".lock.tmp").is_file() else None)
            else:
                raw = wait_for(lambda: lock.read_text() if lock.is_file() else None)
            assert raw.startswith(BINDING), raw
            lock_fields = dict(line.split("=", 1) for line in raw.splitlines())
            child_pid = int(lock_fields["pid"])
            assert not done.exists()
            if variant == "publication":
                stdout, stderr = worker.communicate(timeout=6)
                assert worker.returncode != 0, (stdout, stderr)
                assert lock.read_bytes() == b"contested lock sentinel" and not done.exists()
            elif variant == "cancel":
                assert alive(child_pid)
                path(".cancel").touch()
                worker.communicate(timeout=6)
                assert done.read_text() == BINDING + "exit_code=1\nsha256=\n"
                assert lock.is_file()
            elif variant == "malformed":
                assert alive(child_pid)
                for bad in (
                    "0\n" + "0" * 64 + "\n",
                    BINDING.replace("token=mcp-render-a", "token=mcp-render-b") + "exit_code=9\nsha256=\n",
                    BINDING.replace("instance_id=1", "instance_id=9") + "exit_code=9\nsha256=\n",
                    BINDING.replace("session_id=2", "session_id=9") + "exit_code=9\nsha256=\n",
                    BINDING.replace("project_id=3", "project_id=9") + "exit_code=9\nsha256=\n",
                    BINDING.replace("job_id=1", "job_id=9") + "exit_code=9\nsha256=\n",
                    BINDING + "exit_code=0\nsha256=\n",
                    BINDING + "exit_code=9\nsha256=\ntrailing\n",
                ):
                    done.write_text(bad)
                    assert lua_command("step") == "suspended"
                    assert json.loads(owner.read_text())["state"] == "running"
                assert lua_command("cleanup") == "cleanup"
                assert snapshot.is_file() and lock.is_file() and stage.is_file()
                assert json.loads(owner.read_text())["state"] == "running"
                done.unlink()
                (root / "release").touch()
                worker.communicate(timeout=6)
                assert done.read_text() == BINDING + "exit_code=1\nsha256=\n" or (
                    done.read_text() == BINDING + "exit_code=9\nsha256=\n")
                assert lua_command("step").startswith("error ")
                assert json.loads(owner.read_text())["state"] == "settled"
                assert lua_command("cleanup") == "cleanup"
                assert not any(file.exists() for file in (snapshot, stage, lock, owner))
            else:
                assert alive(child_pid)
                (root / "release").touch()
                stdout, stderr = worker.communicate(timeout=6)
                assert worker.returncode == 0, (stdout, stderr)
                digest = hashlib.sha256(stage.read_bytes()).hexdigest()
                assert done.read_text() == BINDING + f"exit_code=0\nsha256={digest}\n"
                assert lock.is_file(), "Launcher must leave child identity for Lua/collector"
                assert subprocess.run([*command, "publish"], capture_output=True, timeout=5).returncode != 0
            assert not alive(child_pid)
            assert target.read_bytes() == b"existing output sentinel" and sentinel.read_bytes() == b"project sentinel"
            if platform == "posix":
                assert resource.read_bytes() == b"resource sentinel"
        finally:
            (root / "release").touch(exist_ok=True)
            if worker.poll() is None:
                try:
                    worker.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    if child_pid and alive(child_pid):
                        os.kill(child_pid, signal.SIGKILL)
                    worker.kill()
                    worker.communicate(timeout=3)
    finally:
        if controller is not None:
            controller.stdin.close()
            controller.wait(timeout=5)


def exercise_multi(lua, launcher, platform, root, cancel=False):
    """Exercise the manifest-driven multi-output worker and publication modes."""
    root.mkdir(mode=0o700)
    results = root / "results"
    for folder in (root / "project", root / "resources", root / "spool/render-workers-v1", results):
        folder.mkdir(parents=True, mode=0o700)
    (root / "reaper.ini").write_bytes(b"private settings")
    dummy = root / "reaper"
    dummy.write_text("""#!/bin/sh
printf '%s\\n' "$$" > "$DUMMY_ROOT/child.pid"
for attempt in $(seq 1 400); do
    [ ! -e "$DUMMY_ROOT/release" ] || exit "$DUMMY_EXIT"
    sleep 0.02
done
exit 18
""")
    dummy.chmod(0o700)
    stage = results / ("." + TOKEN)
    names = ["Tone A Δ's.wav", "Tone B 漢.wav"]
    stage.mkdir(mode=0o700)
    payloads = [b"dummy rendered one", b"dummy rendered two"]
    for name, payload in zip(names, payloads):
        (stage / name).write_bytes(payload)
    manifest = stage / (".mcp-render-targets-" + TOKEN + ".txt")
    manifest.write_text("".join(name + "\n" for name in names))
    publish_manifest = stage / (".mcp-render-publish-" + TOKEN + ".txt")
    targets = [results / name for name in names]
    publish_manifest.write_text("".join(
        f"{stage / name}\t{target}\n" for name, target in zip(names, targets)))
    base = root / "spool" / TOKEN
    path = lambda suffix: base.with_name(base.name + suffix)
    lock, done = path(".lock"), path(".done")
    generator = [lua, ROOT / "tests/fixtures/render-multi-launcher.lua", ROOT, root, platform,
                 manifest, publish_manifest, stage, targets[0]]
    command = [*launcher, path(".ps1" if platform == "windows" else ".sh")]
    env = {**os.environ, "DUMMY_ROOT": str(root), "DUMMY_EXIT": "0"}
    controller = None
    child_pid = None
    try:
        if platform == "posix":
            controller = subprocess.Popen(generator, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            assert controller.stdout.readline().strip() == "ready"
        else:
            subprocess.run(generator, check=True, timeout=5)
        worker = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            raw = wait_for(lambda: lock.read_text() if lock.is_file() else None)
            assert raw.startswith(BINDING), raw
            child_pid = int(dict(line.split("=", 1) for line in raw.splitlines())["pid"])
            assert alive(child_pid) and not done.exists()
            if cancel:
                path(".cancel").touch()
            (root / "release").touch()
            stdout, stderr = worker.communicate(timeout=6)
            assert worker.returncode == 0, (stdout, stderr)
            digests = [hashlib.sha256(payload).hexdigest() for payload in payloads]
            expected = BINDING + "exit_code=0\nfiles=2\n" + "".join(
                f"sha256={digest}\n" for digest in digests)
            if cancel:
                expected = BINDING + "exit_code=1\nfiles=2\nsha256=\nsha256=\n"
            assert done.read_text() == expected, done.read_text()
            assert lock.is_file(), "Launcher must leave child identity for Lua/collector"
            assert not alive(child_pid)
            if cancel:
                assert not any(target.exists() for target in targets)
                return

            first = subprocess.run([*command, "publish-list"], capture_output=True, timeout=5)
            assert first.returncode == 0, (first.stdout, first.stderr)
            assert [target.read_bytes() for target in targets] == payloads
            assert all((stage / name).is_file() for name in names)
            if platform == "posix":
                assert all(os.stat(target).st_ino == os.stat(stage / name).st_ino
                           for target, name in zip(targets, names))
            unpublished = subprocess.run([*command, "unpublish-list"], capture_output=True, timeout=5)
            assert unpublished.returncode == 0 and not any(target.exists() for target in targets)
            assert all((stage / name).is_file() for name in names)

            targets[0].write_bytes(b"existing output sentinel")
            contested = subprocess.run([*command, "publish-list"], capture_output=True, timeout=5)
            assert contested.returncode != 0
            assert targets[0].read_bytes() == b"existing output sentinel" and not targets[1].exists()

            targets[0].unlink()
            published = subprocess.run([*command, "publish-list"], capture_output=True, timeout=5)
            assert published.returncode == 0 and [target.read_bytes() for target in targets] == payloads
            unpublished = subprocess.run([*command, "unpublish-list"], capture_output=True, timeout=5)
            assert unpublished.returncode == 0 and not any(target.exists() for target in targets)
            assert all((stage / name).read_bytes() == payload for name, payload in zip(names, payloads))
        finally:
            (root / "release").touch(exist_ok=True)
            if worker.poll() is None:
                try:
                    worker.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    if child_pid and alive(child_pid):
                        os.kill(child_pid, signal.SIGKILL)
                    worker.kill()
                    worker.communicate(timeout=3)
    finally:
        if controller is not None:
            controller.stdin.close()
            controller.wait(timeout=5)


def exercise_plan(lua, root):
    """Check planning for more targets than the public settings schema exposes."""
    root.mkdir(mode=0o700)
    directory = root / "render multi Δ's"
    directory.mkdir(mode=0o700)
    names = [f"role-{index:03d}" for index in range(1, 107)]
    names.append("role 107 Δ's")
    targets = [str(directory / (name + ".wav")) for name in names]
    target_file = root / "targets.txt"
    output = root / "plan.tsv"
    target_file.write_text("".join(target + "\n" for target in targets))
    result = subprocess.run(
        [lua, ROOT / "tests/fixtures/render-plan.lua", ROOT, str(directory), "$region", target_file, output],
        capture_output=True, text=True)
    assert result.returncode == 0, (result.stdout, result.stderr)
    rows = [line.split("\t", 1) for line in output.read_text().splitlines()]
    assert len(rows) == 107 and result.stdout.strip() == "107\t107\t107\tfalse"
    assert [relative for _, relative in rows] == [name + ".wav" for name in names]
    assert [target for target, _ in rows] == targets


def main():
    lua = shutil.which("lua5.4") or shutil.which("lua")
    assert lua, "Lua 5.4 is required"
    pwsh = shutil.which("pwsh")
    with tempfile.TemporaryDirectory(prefix="render-launcher-") as directory:
        scratch = Path(directory)
        for variant in ("success", "publication", "cancel", "malformed"):
            exercise(lua, ["/bin/sh"], "posix", variant, scratch / (f"posix {variant} Δ's"))
        for platform in ("posix",) + (("windows",) if pwsh else ()):
            exercise_multi(lua, ["/bin/sh"] if platform == "posix" else [pwsh, "-NoProfile", "-NonInteractive", "-File"],
                           platform, scratch / (f"multi {platform} Δ's"))
            exercise_multi(lua, ["/bin/sh"] if platform == "posix" else [pwsh, "-NoProfile", "-NonInteractive", "-File"],
                           platform, scratch / (f"multi cancel {platform} Δ's"), cancel=True)
        exercise_plan(lua, scratch / "plan Δ's")
        if pwsh:
            for variant in ("success", "publication", "cancel"):
                exercise(lua, [pwsh, "-NoProfile", "-NonInteractive", "-File"], "windows",
                         variant, scratch / (f"pwsh {variant} Δ's"))
    print("POSIX production launcher: success, cancel, occupied child lock, malformed live settlement and sentinels passed.")
    print("Multi-output launcher: manifest digests, cancellation, no-overwrite publication and inode-checked rollback passed.")
    print("Render planning: 107 targets (including spaces and non-ASCII paths) passed.")
    if pwsh:
        print("Production PowerShell script: dummy-child success, cancel and occupied lock passed on local pwsh.")
    else:
        print("PowerShell script was not exercised: pwsh is unavailable.")
    print("Windows PowerShell 5.1 and Windows junction behavior require a Windows runner.")


if __name__ == "__main__":
    main()
