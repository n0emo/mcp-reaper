#!/usr/bin/env python3
"""Exercise unmodified render launchers with bounded, test-owned dummy processes."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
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


def wait_for_lock(worker, lock, platform):
    def published():
        if lock.is_file():
            return lock.read_text()
        if worker.poll() is not None:
            raise AssertionError("Launcher exited before publishing the child lock")

    try:
        return wait_for(published)
    except AssertionError as error:
        log = lock.with_suffix(".log.err")
        detail = log.read_bytes()[-2048:] if log.is_file() else b""
        stderr = worker.stderr.read()[-2048:] if worker.poll() is not None else b""
        raise AssertionError(
            f"{platform} launcher {worker.args[0]} (exit {worker.returncode}): "
            f"{error}. stderr={stderr!r}, log={detail!r}"
        ) from error


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def exercise(lua, launcher, platform, variant, root, package=ROOT):
    root.mkdir(mode=0o700)
    stage = (root / "spool" / (TOKEN + ".transaction") / "audio" / "output.wav"
             if platform == "posix" else root / "results" / ("." + TOKEN) / "output.wav")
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
    stage.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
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
    generator = [lua, ROOT / "tests/fixtures/render-launcher.lua", package, root, platform]
    if platform == "windows":
        generator.append("launcher-only")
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
        stage.write_bytes(b"dummy rendered samples")
        target.write_bytes(b"existing output sentinel")
        worker = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if variant == "publication":
                raw = wait_for(lambda: path(".lock.tmp").read_text() if path(".lock.tmp").is_file() else None)
            else:
                raw = wait_for_lock(worker, lock, platform)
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
                assert lua_command("publisher-failed") == "publisher-failed"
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
    """Exercise the manifest-driven multi-output renderer."""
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
    targets = [results / name for name in names]
    base = root / "spool" / TOKEN
    path = lambda suffix: base.with_name(base.name + suffix)
    lock, done = path(".lock"), path(".done")
    generator = [lua, ROOT / "tests/fixtures/render-multi-launcher.lua", ROOT, root, platform,
                 manifest, stage, targets[0]]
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
        if cancel == "prelaunch":
            path(".cancel").touch()
            subprocess.run(command, env=env, check=True, timeout=5)
            assert done.read_text() == BINDING + "exit_code=1\nfiles=2\nsha256=\nsha256=\n"
            assert not lock.exists() and not (root / "child.pid").exists()
            return
        worker = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            raw = wait_for_lock(worker, lock, platform)
            assert raw.startswith(BINDING), raw
            child_pid = int(dict(line.split("=", 1) for line in raw.splitlines())["pid"])
            assert alive(child_pid) and not done.exists()
            if cancel:
                path(".cancel").touch()
            if cancel != "running":
                # Let a clean child exit compete with cancellation polling.
                (root / "release").touch()
            stdout, stderr = worker.communicate(timeout=6)
            assert worker.returncode == 0, (stdout, stderr)
            digests = [hashlib.sha256(payload).hexdigest() for payload in payloads]
            expected = BINDING + "exit_code=0\nfiles=2\n" + "".join(
                f"sha256={digest}\n" for digest in digests)
            if cancel:
                expected = BINDING + "exit_code=1\nfiles=2\nsha256=\nsha256=\n"
            assert done.read_text() == expected, (platform, cancel, done.read_text())
            assert lock.is_file(), "Launcher must leave child identity for Lua/collector"
            assert not alive(child_pid)
            if cancel:
                assert not any(target.exists() for target in targets)
                return

            targets[1].write_bytes(payloads[1])
            for mode in ("publish-list", "unpublish-list"):
                assert subprocess.run([*command, mode], capture_output=True, timeout=5).returncode != 0
                assert not targets[0].exists() and targets[1].read_bytes() == payloads[1]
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
    directory = root / ("render multi's" if os.name == "nt" else "render multi Δ's")
    directory.mkdir(mode=0o700)
    names = [f"role-{index:03d}" for index in range(1, 107)]
    names.append("role 107 Δ's")
    targets = [str(directory / (name + ".wav")) for name in names]
    target_file = root / "targets.txt"
    output = root / "plan.tsv"
    target_file.write_text("".join(target + "\n" for target in targets), encoding="utf-8")
    result = subprocess.run(
        [lua, ROOT / "tests/fixtures/render-plan.lua", ROOT, str(directory), "$region", target_file, output],
        capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, (result.stdout, result.stderr)
    rows = [line.split("\t", 1) for line in output.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 107 and result.stdout.strip() == "107\t107\t107\tfalse"
    assert [relative for _, relative in rows] == [name + ".wav" for name in names]
    assert [target for target, _ in rows] == targets


def exercise_verified_launch(lua, package, scratch):
    """Run the actual generated launcher with an empty inherited PATH."""
    fixture = ROOT / "tests/fixtures/render-publisher-launch.lua"
    worker = package / "mcp-reaper"
    for case in ("cancel", "tampered", "linked"):
        tx = scratch / f"launch {case}"
        tx.mkdir(mode=0o700)
        (tx / "request.json").write_text(json.dumps({
            "directory": str(tx / "output"), "relative": ["file.wav"],
            "token": TOKEN, "binding": BINDING, "journal": str(tx / "job.json"),
            "deadline": time.time() + 15,
        }))
        with (tx / "publisher.sh").open("wb") as stream:
            subprocess.run([lua, fixture, package / "bridge", tx, BINDING],
                           stdout=stream, check=True, timeout=5)
        if case == "tampered":
            with worker.open("r+b") as stream:
                stream.seek(-1, 2)
                byte = stream.read(1)
                stream.seek(-1, 2)
                stream.write(bytes([byte[0] ^ 1]))
        elif case == "linked":
            worker.rename(package / "moved")
            worker.symlink_to(package / "moved")
        status = tx / "status"
        with subprocess.Popen(["/bin/sh", tx / "publisher.sh"], env={"PATH": "/nonexistent"}) as process:
            try:
                first = wait_for(lambda: status.read_text() if status.is_file() else None)
                if case == "cancel":
                    assert first == BINDING + "ready\n", first
                    (tx / "cancel").touch()
                    assert process.wait(timeout=5) == 0
                    assert status.read_text().startswith(BINDING + "failed\n")
                    assert not (tx / "audio").exists()
                else:
                    assert first.startswith(BINDING + "failed\n"), first
                    assert process.wait(timeout=5) != 0
                    assert not (tx / "output").exists()
            finally:
                if process.poll() is None:
                    process.kill()
        if case == "tampered":
            with worker.open("r+b") as stream:
                stream.seek(-1, 2)
                stream.write(byte)
    print("Verified launcher: empty PATH, cancellation, modified and linked executables passed.")


def exercise_publisher(binary, root):
    root.mkdir()
    command = [str(binary), "render-publisher"]
    env = {"PATH": "/nonexistent"}
    payloads = [b"first rendered samples", b"second rendered samples"]
    for case in ("commit", "root-link", "child-link", "replaced", "identical",
                 "digest", "cancel", "timeout", "journal", "retry"):
        case_root = root / case
        txn, output, outside = (case_root / name for name in ("transaction", "output", "outside"))
        for path in (txn, outside):
            path.mkdir(parents=True)
        sentinel = outside / "first.wav"
        sentinel.write_bytes(b"foreign sentinel")
        child = output / "child"
        if case == "root-link":
            output.symlink_to(outside, target_is_directory=True)
        elif case == "child-link":
            output.mkdir()
            child.symlink_to(outside, target_is_directory=True)
        journal = case_root / "job.json"
        owner = {"render_transaction": TOKEN, "job_id": "job", "session_id": "session",
                 "instance_id": "instance", "project_id": "project"}
        if case == "journal":
            journal.mkdir()
        else:
            journal.write_text(json.dumps({**owner, "state": "running"}))
        relatives = ["child/first.wav", "child/second.wav"]
        (txn / "request.json").write_text(json.dumps({
            "directory": str(output), "relative": relatives, "token": TOKEN, "binding": BINDING,
            "journal": str(journal), "deadline": time.time() + (1 if case == "timeout" else 12),
        }))
        status = txn / "status"
        with subprocess.Popen([*command, txn], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            first_status = wait_for(lambda: status.read_text() if status.is_file() else None)
            assert first_status.startswith(BINDING), (case, first_status)
            if case not in ("root-link", "child-link"):
                assert first_status == BINDING + "ready\n", (case, first_status)
                if case == "replaced":
                    child.rename(child.with_name("moved"))
                    child.symlink_to(outside)
                if case == "identical":
                    (child / "second.wav").write_bytes(payloads[1])
                stage = txn / "audio"
                for relative, data in zip(relatives, payloads):
                    (stage / relative).write_bytes(data)
                (stage / "unexpected.wav").write_bytes(b"owned unexpected output")
                (stage / "foreign-link").symlink_to(outside)
                files = [{"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for data in payloads]
                if case in ("digest", "retry"):
                    files[1]["sha256"] = "0" * 64
                record = {**owner, "state": "completed", "render_files": files,
                          "values": [{"type": "string", "value": "durable result"}]}
                (txn / "candidate.json").write_text(json.dumps(record))
                (txn / "release").touch()
                if case == "cancel":
                    (txn / "cancel").touch()
                if case != "timeout":
                    (txn / "go").touch()
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, (case, stdout, stderr)
        assert sentinel.read_bytes() == b"foreign sentinel" and list(outside.iterdir()) == [sentinel]
        final = status.read_text().removeprefix(BINDING)
        assert not (txn / "audio").exists(), (case, final)
        assert not list(case_root.rglob("." + TOKEN)), (case, final)
        if case == "identical":
            assert (child / "second.wav").read_bytes() == payloads[1]
        if case == "commit":
            assert final == "committed\n" and json.loads(journal.read_bytes()) == record
            assert [(output / name).read_bytes() for name in relatives] == payloads
        else:
            assert final.startswith("failed\n"), (case, final)
            if case == "replaced":
                assert not (child.with_name("moved") / "first.wav").exists(), case
            elif case not in ("child-link", "root-link"):
                assert not (child / "first.wav").exists(), case
        if case not in ("commit", "journal"):
            assert json.loads(journal.read_bytes())["state"] == "running", case
        if case == "retry":
            status.unlink()
            (txn / "go").unlink()
            with subprocess.Popen([*command, txn], env=env) as process:
                assert wait_for(lambda: status.read_text() if status.is_file() else None) == BINDING + "ready\n"
                for relative, data in zip(relatives, payloads):
                    (txn / "audio" / relative).write_bytes(data)
                files[1]["sha256"] = hashlib.sha256(payloads[1]).hexdigest()
                (txn / "candidate.json").write_text(json.dumps(record))
                (txn / "go").touch()
                assert process.wait(timeout=10) == 0
            assert status.read_text() == BINDING + "committed\n" and json.loads(journal.read_bytes()) == record
    print("Publisher: Rust symlink/rename checks, identical collision, journal failure, cancel, timeout and retry passed.")


def _make_windows_junction(link_path, target_path):
    result = subprocess.run(
        ["cmd.exe", "/D", "/C", "mklink", "/J", str(link_path), str(target_path)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def exercise_windows_publisher(lua, root):
    """Exercise the Windows handle-pinned, reparse-safe render publisher with real NTFS syscalls."""
    root.mkdir(parents=True)
    module = ROOT / "bridge/mcp_reaper_render_publisher_windows.lua"
    source = subprocess.check_output(
        [lua, "-e", "io.write(dofile(arg[1])); os.exit()", "--", "-", str(module)],
        stdin=subprocess.DEVNULL,
    )
    worker = root / "publisher.ps1"
    worker.write_bytes(b"\xef\xbb\xbf" + source)
    powershell = str(
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    payloads = [b"first rendered samples", b"second rendered samples"]
    for case in ("commit", "root-link", "child-link", "replaced", "raced", "identical",
                 "digest", "cancel", "timeout", "journal", "uncertain", "retry"):
        case_root = root / case
        txn, output, outside = (case_root / name for name in ("transaction", "output", "outside"))
        for path in (txn, outside):
            path.mkdir(parents=True)
        sentinel = outside / "first.wav"
        sentinel.write_bytes(b"foreign sentinel")
        child = output / "child"
        if case == "root-link":
            _make_windows_junction(output, outside)
        elif case == "child-link":
            output.mkdir()
            _make_windows_junction(child, outside)
        journal = case_root / "job.json"
        owner = {"render_transaction": TOKEN, "job_id": "job", "session_id": "session",
                 "instance_id": "instance", "project_id": "project"}
        if case == "journal":
            journal.mkdir()
        else:
            journal.write_text(json.dumps({**owner, "state": "running"}), encoding="utf-8")
        relatives = (
            ["child/Tone A Δ's.wav", "child/Tone B 漢.wav"]
            if case == "commit"
            else ["child/first.wav", "child/second.wav"]
        )
        deadline_offset = 0.0 if case == "timeout" else 20.0
        (txn / "request.json").write_text(json.dumps({
            "directory": str(output), "relative": relatives, "token": TOKEN, "binding": BINDING,
            "journal": str(journal), "deadline": time.time() + (20.0 if case != "timeout" else 20.0),
        }), encoding="utf-8")

        driver = case_root / "driver.ps1"
        ps_quote = lambda s: "'" + str(s).replace("'", "''") + "'"
        driver.write_text(
            f". {ps_quote(worker)} -Transaction {ps_quote(txn)}\n"
            f"$case = {ps_quote(case)}\n"
            f"$txnPath = {ps_quote(txn)}\n"
            f"$childPath = {ps_quote(child)}\n"
            f"$movedPath = {ps_quote(child.with_name('moved'))}\n"
            f"$outsidePath = {ps_quote(outside)}\n"
            f"$script:timedOut = $false\n"
            "$hook = [Action[string,string]]{\n"
            "    param($stage, $name)\n"
            "    if ($stage -eq 'before_link' -and $name -eq 'first.wav' -and $case -eq 'raced') {\n"
            "        [IO.Directory]::Move($childPath, $movedPath)\n"
            "        $null = & cmd.exe /D /C mklink /J $childPath $outsidePath\n"
            "    }\n"
            "    if ($stage -eq 'after_link' -and $name -eq 'first.wav') {\n"
            "        if ($case -eq 'cancel') { [IO.File]::WriteAllText((Join-Path $txnPath 'cancel'), '') }\n"
            "        if ($case -eq 'timeout') { $script:timedOut = $true }\n"
            "    }\n"
            "    if ($stage -eq 'checkpoint' -and $script:timedOut) {\n"
            "        throw (New-Object TimeoutException 'Injected deadline expiration')\n"
            "    }\n"
            "    if ($stage -eq 'before_rollback_rename' -and $case -eq 'uncertain') {\n"
            "        throw (New-Object UnauthorizedAccessException 'injected rollback uncertainty')\n"
            "    }\n"
            "}\n"
            "[McpWindowsRenderPublisher]::PublishWithHook($txnPath, $hook)\n",
            encoding="utf-8-sig",
        )
        status = txn / "status"
        with subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            first_status = wait_for(lambda: status.read_text(encoding="utf-8") if status.is_file() else None, seconds=15)
            assert first_status.startswith(BINDING), (case, first_status)
            if case not in ("root-link", "child-link"):
                assert first_status == BINDING + "ready\n", (case, first_status)
                if case == "replaced":
                    child.rename(child.with_name("moved"))
                    _make_windows_junction(child, outside)
                if case in ("identical", "uncertain"):
                    (child / "second.wav").write_bytes(payloads[1])
                stage = txn / "audio"
                for relative, data in zip(relatives, payloads):
                    (stage / relative).write_bytes(data)
                (stage / "unexpected.wav").write_bytes(b"owned unexpected output")
                _make_windows_junction(stage / "foreign-link", outside)
                files = [{"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for data in payloads]
                if case in ("digest", "retry"):
                    files[1]["sha256"] = "0" * 64
                record = {**owner, "state": "completed", "render_files": files,
                          "values": [{"type": "string", "value": "durable result"}]}
                (txn / "candidate.json").write_text(json.dumps(record), encoding="utf-8")
                (txn / "release").touch()
                (txn / "go").touch()
            stdout, stderr = process.communicate(timeout=20)
            assert process.returncode == 0, (case, stdout, stderr)
        assert sentinel.read_bytes() == b"foreign sentinel" and list(outside.iterdir()) == [sentinel], case
        final = status.read_text(encoding="utf-8").removeprefix(BINDING)
        if case == "uncertain":
            assert final.startswith("uncertain\n") and (txn / "audio").is_dir(), (case, final)
            assert (child / "first.wav").read_bytes() == payloads[0]
        else:
            assert not (txn / "audio").exists(), (case, final)
            assert not list(case_root.rglob("." + TOKEN)), (case, final)
        if case in ("identical", "uncertain"):
            assert (child / "second.wav").read_bytes() == payloads[1]
        if case == "commit":
            assert final == "committed\n" and json.loads(journal.read_bytes()) == record, (case, final)
            assert [(output / name).read_bytes() for name in relatives] == payloads
        elif case != "uncertain":
            assert final.startswith("failed\n"), (case, final)
            if case in ("raced", "replaced"):
                assert not (child.with_name("moved") / "first.wav").exists(), case
            elif case not in ("child-link", "root-link"):
                assert not (child / "first.wav").exists(), case
        if case not in ("commit", "journal"):
            assert json.loads(journal.read_bytes())["state"] == "running", case
        if case == "retry":
            status.unlink()
            (txn / "go").unlink()
            with subprocess.Popen(
                [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(worker), str(txn)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process:
                assert wait_for(
                    lambda: status.read_text(encoding="utf-8") if status.is_file() else None, seconds=15
                ) == BINDING + "ready\n"
                for relative, data in zip(relatives, payloads):
                    (txn / "audio" / relative).write_bytes(data)
                files[1]["sha256"] = hashlib.sha256(payloads[1]).hexdigest()
                (txn / "candidate.json").write_text(json.dumps(record), encoding="utf-8")
                (txn / "go").touch()
                stdout, stderr = process.communicate(timeout=20)
                assert process.returncode == 0, (stdout, stderr)
            assert status.read_text(encoding="utf-8") == BINDING + "committed\n"
            assert json.loads(journal.read_bytes()) == record
    print("Windows publisher: handle-pinned junction/rename races, identical collision, journal failure, cancel, timeout, retained uncertainty and retry passed.")


def main():
    lua = (os.environ.get("MCP_REAPER_LUA") or os.environ.get("LUA")
           or shutil.which("lua5.4") or shutil.which("lua"))
    assert lua, "Lua 5.4 is required"
    pwsh = shutil.which("pwsh")
    with tempfile.TemporaryDirectory(prefix="render-launcher-") as directory:
        scratch = Path(directory)
        if os.name == "nt":
            exercise_plan(lua, scratch / "plan space's")
            windows_contract = scratch / "windows contract"
            (windows_contract / "spool" / (TOKEN + ".transaction")).mkdir(parents=True)
            (windows_contract / "spool" / "render-workers-v1").mkdir(parents=True)
            (windows_contract / "project").mkdir(parents=True)
            subprocess.run([lua, ROOT / "tests/fixtures/render-launcher.lua", ROOT, windows_contract, "windows"],
                           check=True, timeout=10)
            assert b"unpublish-list" not in (windows_contract / "spool" / (TOKEN + ".ps1")).read_bytes()
            exercise_windows_publisher(lua, scratch / "winpub")
            print("Render planning: 107 targets (including spaces and non-ASCII paths) passed.")
            print("Windows managed render contract and handle-pinned reparse-safe publisher passed.")
            return
        binary = Path(os.environ.get("MCP_REAPER_STATIC_BINARY") or
                      Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "release/mcp-reaper").resolve()
        assert binary.is_file(), f"Build the release binary or set MCP_REAPER_STATIC_BINARY: {binary}"
        package = scratch / "archive with a space's"
        shutil.copytree(ROOT / "bridge", package / "bridge")
        worker = package / "mcp-reaper"
        shutil.copy2(binary, worker)
        worker.chmod(0o700)
        identity = json.loads(subprocess.check_output([worker, "build-info"]))
        manifest = {"schema_version": 1, "kind": "mcp-reaper-artifact-worker", "worker_protocol": 1,
                    "bridge_version": identity["version"], "target": identity["target"], "build": identity,
                    "path": "mcp-reaper", "bytes": worker.stat().st_size,
                    "sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
                    "owner": {"kind": "package-archive", "name": "mcp-reaper"}}
        (package / "artifact-worker.json").write_text(json.dumps(manifest))
        for variant in ("success", "publication", "cancel", "malformed"):
            exercise(lua, ["/bin/sh"], "posix", variant, scratch / (f"posix {variant} Δ's"), package)
        for platform in ("posix",) + (("windows",) if pwsh else ()):
            launcher = ["/bin/sh"] if platform == "posix" else [pwsh, "-NoProfile", "-NonInteractive", "-File"]
            exercise_multi(lua, launcher, platform, scratch / f"multi {platform} Δ's")
            for mode in ("prelaunch", "running", "exiting"):
                exercise_multi(lua, launcher, platform, scratch / f"multi cancel {mode} {platform} Δ's",
                               cancel=mode)
        exercise_plan(lua, scratch / "plan Δ's")
        exercise_publisher(worker, scratch / "publisher")
        exercise_verified_launch(lua, package, scratch)
        windows_contract = scratch / "windows contract"
        (windows_contract / "spool" / (TOKEN + ".transaction")).mkdir(parents=True)
        (windows_contract / "spool" / "render-workers-v1").mkdir(parents=True)
        (windows_contract / "project").mkdir(parents=True)
        subprocess.run([lua, ROOT / "tests/fixtures/render-launcher.lua", ROOT, windows_contract, "windows"],
                       check=True, timeout=5)
        assert b"unpublish-list" not in (windows_contract / "spool" / (TOKEN + ".ps1")).read_bytes()
        if pwsh:
            for variant in ("success", "publication", "cancel"):
                exercise(lua, [pwsh, "-NoProfile", "-NonInteractive", "-File"], "windows",
                         variant, scratch / (f"pwsh {variant} Δ's"))
    print("POSIX production launcher: success, cancel, occupied child lock, malformed live settlement and sentinels passed.")
    print("Multi-output launcher: manifest digests, cancellation and refusal of legacy publication commands passed.")
    print("Render planning: 107 targets (including spaces and non-ASCII paths) passed.")
    if pwsh:
        print("Production PowerShell script: dummy-child success, cancel and occupied lock passed on local pwsh.")
    else:
        print("PowerShell script was not exercised: pwsh is unavailable.")
    print("Windows managed render contract emits the handle-pinned publisher; native Windows execution runs on Windows hosts.")


if __name__ == "__main__":
    main()
