#!/usr/bin/env python3
"""Offline regression tests for OwnedProcess H4 ownership/lifecycle contracts.

The tests import the real ``scripts/test-reaper.py`` module and exercise the real
``OwnedProcess`` class.  No REAPER, network, publication or foreign process is used.

The POSIX cases use injected identity failures and test-owned children in private
sessions. The fixture teardown uses only its own retained process handles.

Exit codes: 0 all contracts hold, 1 one or more contract failures.
"""

from __future__ import annotations

import argparse
import contextlib
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
COMMON_PATH = ROOT / "scripts/test-reaper.py"

FAILURE_TOKENS = ("unconfirmed", "unknown", "not proven", "not provable", "identity",
                  "reused", "ownership", "descendant")


def load_common():
    spec = importlib.util.spec_from_file_location("process_ownership_common", COMMON_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load_common()


class ContractFailure(AssertionError):
    pass


class FakeClock:
    """Small deterministic monotonic clock that cannot hang a broken terminate loop."""

    def __init__(self, limit=2000):
        self.now = 0.0
        self.limit = limit
        self.calls = 0

    def monotonic(self):
        self.calls += 1
        if self.calls > self.limit:
            raise ContractFailure("OwnedProcess terminate loop exceeded the deterministic clock guard.")
        self.now += 0.01
        return self.now

    def time(self):
        return 1_700_000_000.0

    def sleep(self, seconds):
        self.calls += 1
        if self.calls > self.limit:
            raise ContractFailure("OwnedProcess terminate loop exceeded the deterministic clock guard.")
        self.now += max(float(seconds), 0.05)


class FakeProcess:
    """A process handle model, never an actual OS process."""

    def __init__(self, pid=4242, *, running=False, returncode=0):
        self.pid = pid
        self.running = running
        self.returncode = None if running else returncode
        self.wait_calls = []
        self.terminate_calls = 0
        self.kill_calls = 0
        self._handle = 0x1234

    def poll(self):
        return None if self.running else self.returncode

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        self.running = False
        self.returncode = 0
        return 0

    def terminate(self):
        self.terminate_calls += 1
        self.running = False
        self.returncode = -signal.SIGTERM

    def kill(self):
        self.kill_calls += 1
        self.running = False
        self.returncode = -signal.SIGKILL


class FakeOS:
    """Injected POSIX identity and signal surface used by OwnedProcess."""

    def __init__(self, *, pgid=5500, current_pgid=1000, group_alive=True,
                 leader_missing=False, name="posix", sid=None):
        self.name = name
        self.pgid = pgid
        self.sid = pgid if sid is None else sid
        self.current_pgid = current_pgid
        self.group_alive = group_alive
        self.leader_missing = leader_missing
        self.killpg_calls = []
        self.delivered = []
        self.getpgid_calls = []

    def getpgid(self, pid):
        self.getpgid_calls.append(pid)
        if self.leader_missing:
            raise ProcessLookupError(pid)
        return self.pgid

    def getpgrp(self):
        return self.current_pgid

    def getsid(self, pid):
        if self.leader_missing:
            raise ProcessLookupError(pid)
        return self.sid

    def killpg(self, pgid, sig):
        self.killpg_calls.append((pgid, sig))
        if sig == 0:
            if self.group_alive:
                return
            raise ProcessLookupError(pgid)
        # A non-zero signal is a delivered signal to the recorded group. Record it
        # even though the fake has no real process behind the PGID.
        self.delivered.append(("pgid", pgid, sig))
        self.group_alive = False
        return None

    def kill(self, pid, sig):
        self.delivered.append(("pid", pid, sig))
        return None


class IdentityRows:
    """Mutable process-table identity returned to OwnedProcess by injection."""

    def __init__(self, rows):
        self.rows = rows

    def current(self, *, timeout=5.0):
        return self.rows


class FakeKernel32:
    def __init__(self, process, active=(0,)):
        self.process = process
        self.active = list(active)
        self.query_calls = []
        self.wait_calls = []
        self.terminate_calls = []
        self.close_calls = []

    def TerminateJobObject(self, job, code):
        self.terminate_calls.append((job, code))
        if self.process.running:
            self.process.running = False
            self.process.returncode = 1
        return 1

    def QueryInformationJobObject(self, job, info_class, accounting, size, returned_size):
        if self.close_calls or info_class != 1:
            raise ContractFailure("job accounting must use the live handle and basic accounting")
        self.query_calls.append(job)
        count = self.active.pop(0) if len(self.active) > 1 else self.active[0]
        if count is None:
            return 0
        accounting._obj.ActiveProcesses = count
        return 1

    def WaitForSingleObject(self, member, timeout):
        self.wait_calls.append((member, timeout))
        return 258 if len(self.wait_calls) == 1 else 0

    def CloseHandle(self, handle):
        self.close_calls.append(handle)
        return 1


def identity_rows(pid, *, pgid=5500, sid=5500, start_epoch=None, start_text=None):
    if start_epoch is None:
        start_epoch = time.time()
    if start_text is None:
        start_text = f"fixture-start-{start_epoch}"
    return {
        pid: {
            "pgid": pgid,
            "sid": sid,
            "start_epoch": start_epoch,
            "start_text": start_text,
        }
    }


@contextmanager
def owned_environment(fake_os, clock, rows, windows_job=None):
    patches = [
        mock.patch.object(common, "os", fake_os),
        mock.patch.object(common, "time", clock),
        mock.patch.object(common, "_posix_process_rows", rows.current, create=True),
    ]
    if windows_job is not None:
        patches.append(mock.patch.object(common, "_windows_job", windows_job, create=True))
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        yield


def assert_no_foreign_signal(fake_os, fake_process, disposition):
    if fake_os.delivered:
        raise ContractFailure(f"delivered a signal to the recorded PGID: {fake_os.delivered}")
    if fake_process.terminate_calls or fake_process.kill_calls:
        raise ContractFailure(
            "signalled a process handle after ownership was not proven: "
            f"terminate={fake_process.terminate_calls} kill={fake_process.kill_calls}")
    if disposition.get("term_sent") or disposition.get("kill_sent"):
        raise ContractFailure(f"disposition claims a signal was sent: {disposition}")
    if disposition.get("cleanup") == "confirmed":
        raise ContractFailure(f"unproven descendant state was reported as confirmed: {disposition}")
    reason = str(disposition.get("reason", "")).lower()
    if not any(token in reason for token in FAILURE_TOKENS):
        raise ContractFailure(f"unproven cleanup has no actionable reason: {disposition}")


def test_leader_exit_lost_group_alive_reports_unconfirmed():
    process = FakeProcess(running=False)
    fake_os = FakeOS(leader_missing=False, group_alive=True)
    rows = IdentityRows(identity_rows(process.pid))
    with owned_environment(fake_os, FakeClock(), rows):
        wrapper = common.OwnedProcess(process, label="lost-leader", group=True)
        if wrapper.scope != "private_process_group":
            raise ContractFailure(f"fixture did not create a private process group: {wrapper.scope}")
        fake_os.leader_missing = True
        rows.rows = None
        disposition = wrapper.terminate(grace_seconds=0.1)
    assert_no_foreign_signal(fake_os, process, disposition)


def test_leader_exit_group_missing_is_not_ownership_proof():
    process = FakeProcess(running=False)
    fake_os = FakeOS(leader_missing=False, group_alive=True)
    rows = IdentityRows(identity_rows(process.pid))
    with owned_environment(fake_os, FakeClock(), rows):
        wrapper = common.OwnedProcess(process, label="missing-group", group=True)
        fake_os.leader_missing = True
        fake_os.group_alive = False
        rows.rows = None
        disposition = wrapper.terminate(grace_seconds=0.1)
    assert_no_foreign_signal(fake_os, process, disposition)


def test_reused_pgid_with_changed_start_identity_is_not_signalled():
    process = FakeProcess(pid=4343, running=True)
    fake_os = FakeOS(pgid=5500, current_pgid=1000, group_alive=True)
    owned_rows = identity_rows(process.pid, pgid=5500, sid=5500)
    foreign_rows = identity_rows(process.pid, pgid=5500, sid=5500,
                                  start_epoch=time.time() + 1, start_text="foreign-start")
    rows = IdentityRows(owned_rows)
    with owned_environment(fake_os, FakeClock(), rows):
        wrapper = common.OwnedProcess(process, label="reused-pgid", group=True)
        rows.rows = foreign_rows
        disposition = wrapper.terminate(grace_seconds=0.1)
    assert_no_foreign_signal(fake_os, process, disposition)


def test_reused_sid_with_same_pgid_is_not_signalled():
    process = FakeProcess(pid=4444, running=True)
    fake_os = FakeOS(pgid=5500, current_pgid=1000, group_alive=True)
    owned_rows = identity_rows(process.pid, pgid=5500, sid=5500)
    foreign_rows = identity_rows(process.pid, pgid=5500, sid=6600)
    rows = IdentityRows(owned_rows)
    with owned_environment(fake_os, FakeClock(), rows):
        wrapper = common.OwnedProcess(process, label="reused-sid", group=True)
        fake_os.sid = 6600
        rows.rows = foreign_rows
        disposition = wrapper.terminate(grace_seconds=0.1)
    assert_no_foreign_signal(fake_os, process, disposition)


def test_false_group_alive_is_not_ownership():
    process = FakeProcess(running=True)
    fake_os = FakeOS(pgid=5500, current_pgid=1000, group_alive=False)
    rows = IdentityRows(identity_rows(process.pid))
    with owned_environment(fake_os, FakeClock(), rows):
        wrapper = common.OwnedProcess(process, label="false-group-alive", group=True)
        # A false liveness probe must not be used as ownership proof.  The retained
        # Popen handle is alive, but the recorded group identity is not proven.
        rows.rows = None
        disposition = wrapper.terminate(grace_seconds=0.1)
    assert_no_foreign_signal(fake_os, process, disposition)


def wait_for_marker(path):
    deadline = time.monotonic() + 2.0
    while not path.is_file():
        if time.monotonic() >= deadline:
            raise ContractFailure(f"fixture did not publish {path.name}")
        time.sleep(0.01)


def guard_popen_exit(patches, owned):
    """Make an implicit wait on this child fail promptly, even on a broken launcher."""
    original_exit = subprocess.Popen.__exit__

    def checked_exit(process, *exception):
        if process is owned._process:
            raise ContractFailure("run_process invoked Popen.__exit__ on its retained child")
        return original_exit(process, *exception)

    patches.enter_context(mock.patch.object(subprocess.Popen, "__exit__", checked_exit))


def stop_fixture(owned):
    # Teardown has the direct Popen handle of this test's known child. The
    # injected group-identity failure must not affect fixture teardown.
    if owned is not None:
        process = owned._process
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2.0)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


OWNED_DESCENDANT_FIXTURE = """
import os
from pathlib import Path
import sys, time

root = Path(sys.argv[1])
child = os.fork()
if child == 0:
    deadline = time.monotonic() + 10
    while not (root / "exit-child").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    os._exit(0)
(root / "pid.tmp").write_text(str(child), encoding="ascii")
(root / "pid.tmp").replace(root / "pid")
os.waitpid(child, 0)
(root / "reaped").touch()
time.sleep(10)
"""


def stop_descendant_fixture(owned, root):
    # Ask the known descendant to exit and let its own parent reap it.
    (root / "exit-child").touch()
    try:
        if (root / "pid").is_file() and owned is not None and owned.poll() is None:
            wait_for_marker(root / "reaped")
    finally:
        stop_fixture(owned)


def test_actual_own_child_and_descendant_cleanup():
    if os.name != "posix":
        raise SkipTest("POSIX process-group cleanup test")
    owned = None
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-owned-child-") as directory:
        root = Path(directory)
        try:
            with common.run_process([sys.executable, "-c", OWNED_DESCENDANT_FIXTURE, directory],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, grace_seconds=1.0) as owned:
                wait_for_marker(root / "pid")
                child = int((root / "pid").read_text(encoding="ascii"))
                if (owned.scope != "private_process_group" or not owned.verify_owned()
                        or os.getsid(child) != owned.session_id):
                    raise ContractFailure("fixture processes do not share the verified private session")
            disposition = owned.disposition
            if disposition["cleanup"] != "confirmed" or not disposition["term_sent"]:
                raise ContractFailure(f"owned child and descendant were not cleaned up: {disposition}")
            try:
                os.getsid(child)
            except ProcessLookupError:
                pass
            else:
                raise ContractFailure("owned descendant survived verified cleanup")
        finally:
            stop_descendant_fixture(owned, root)


def test_vanished_snapshot_member_does_not_prevent_cleanup():
    if os.name != "posix":
        raise SkipTest("POSIX process-table race")
    owned = None
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-vanished-member-") as directory:
        root = Path(directory)
        try:
            with contextlib.ExitStack() as patches:
                with common.run_process([sys.executable, "-c", OWNED_DESCENDANT_FIXTURE, directory],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE) as owned:
                    wait_for_marker(root / "pid")
                    child = int((root / "pid").read_text(encoding="ascii"))
                    if not owned.verify_owned() or os.getsid(child) != owned.session_id:
                        raise ContractFailure("fixture processes do not share the verified private session")
                    original_getsid = os.getsid
                    vanished = []

                    def reap_before_getsid(pid):
                        if pid == child and not vanished:
                            (root / "exit-child").touch()
                            wait_for_marker(root / "reaped")
                            try:
                                return original_getsid(pid)
                            except ProcessLookupError:
                                vanished.append(pid)
                                raise
                        return original_getsid(pid)

                    guard_popen_exit(patches, owned)
                    patches.enter_context(mock.patch.object(common.os, "getsid", reap_before_getsid))
                    started = time.monotonic()
                elapsed = time.monotonic() - started
            if vanished != [child]:
                raise ContractFailure("the descendant did not vanish between the snapshot and getsid")
            disposition = owned.disposition
            if (disposition["cleanup"] != "confirmed" or disposition["ownership"] != "confirmed"
                    or not disposition["term_sent"] or disposition["kill_sent"]
                    or disposition["exit_code"] is None or elapsed >= 2.0):
                raise ContractFailure(f"the live leader did not clean up within the grace: {disposition}, {elapsed}s")
            if not all(stream.closed for stream in (owned.stdin, owned.stdout, owned.stderr)):
                raise ContractFailure("confirmed cleanup left the child's pipes open")
        finally:
            stop_descendant_fixture(owned, root)


def test_unconfirmed_live_leader_returns_without_wait_or_signal():
    if os.name != "posix":
        raise SkipTest("POSIX group-identity failure")
    owned = None
    original_error = RuntimeError("offline fixture startup failed")
    try:
        with contextlib.ExitStack() as patches:
            try:
                with common.run_process([sys.executable, "-c", "import time; time.sleep(10)"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE) as owned:
                    if not owned.verify_owned():
                        raise ContractFailure("fixture leader did not start in its own verified session")
                    guard_popen_exit(patches, owned)
                    original_getsid = os.getsid

                    def deny_leader_identity(pid):
                        if pid == owned.pid:
                            raise PermissionError("fixture cannot establish the live leader's session")
                        return original_getsid(pid)

                    patches.enter_context(mock.patch.object(common.os, "getsid", deny_leader_identity))
                    direct_signal = patches.enter_context(mock.patch.object(common.os, "kill"))
                    group_signal = patches.enter_context(mock.patch.object(common.os, "killpg"))
                    waited = patches.enter_context(mock.patch.object(
                        owned._process, "wait",
                        side_effect=ContractFailure("cleanup waited on a live unconfirmed child"),
                    ))
                    original_error.owned_process = owned
                    started = time.monotonic()
                    raise original_error
            except RuntimeError as error:
                if error is not original_error or error.owned_process is not owned:
                    raise ContractFailure("cleanup replaced the original failure or lost its owned handle") from error
            elapsed = time.monotonic() - started
            direct_signal.assert_not_called()
            group_signal.assert_not_called()
            waited.assert_not_called()
        disposition = owned.disposition
        if (disposition["cleanup"] != "failed" or disposition["ownership"] != "unconfirmed"
                or disposition["term_sent"] or disposition["kill_sent"]
                or disposition["exit_code"] is not None or elapsed >= 2.0):
            raise ContractFailure(f"unconfirmed cleanup did not return promptly: {disposition}, {elapsed}s")
        if owned.poll() is not None or owned.stdin.closed or owned.stdout.closed:
            raise ContractFailure("cleanup did not leave the live child and its handle available")
    finally:
        stop_fixture(owned)


def test_windows_job_object_uses_retained_handle():
    process = FakeProcess(pid=4545, running=False)
    kernel = FakeKernel32(process, active=(2, 1, 0))
    job = object()
    fake_os = FakeOS(name="nt")
    rows = IdentityRows({})
    member = object()
    with owned_environment(fake_os, FakeClock(), rows,
                           windows_job=lambda proc: (kernel, job)), mock.patch.object(
            common, "_windows_job_shutdown_handles", return_value=contextlib.nullcontext([member])):
        wrapper = common.OwnedProcess(process, label="windows-job", group=True)
        if wrapper.scope != "windows_job_object":
            raise ContractFailure(f"Windows job object scope was not recorded: {wrapper.scope}")
        disposition = wrapper.terminate(grace_seconds=0.1)
    if kernel.terminate_calls != [(job, 1)]:
        raise ContractFailure(f"job termination did not use the retained job handle: {kernel.terminate_calls}")
    if kernel.close_calls != [job]:
        raise ContractFailure(f"job handle was not closed exactly once: {kernel.close_calls}")
    if kernel.query_calls != [job, job, job, job]:
        raise ContractFailure(f"cleanup did not wait for all job members: {kernel.query_calls}")
    if kernel.wait_calls != [(member, 0), (member, 0)]:
        raise ContractFailure(f"zero accounting did not wait for the retained member: {kernel.wait_calls}")
    if disposition.get("cleanup") != "confirmed":
        raise ContractFailure(f"proven own job cleanup was not confirmed: {disposition}")
    if fake_os.delivered:
        raise ContractFailure(f"Windows job branch signalled a POSIX group: {fake_os.delivered}")


def test_windows_job_requires_empty_accounting():
    for count, message in ((None, "cannot be verified"), (1, "not empty at the shutdown deadline")):
        process = FakeProcess(pid=4545, running=False)
        kernel = FakeKernel32(process, active=(count,))
        job = object()
        with owned_environment(FakeOS(name="nt"), FakeClock(), IdentityRows({}),
                               windows_job=lambda proc: (kernel, job)), mock.patch.object(
                common, "_windows_job_shutdown_handles", return_value=contextlib.nullcontext([])):
            disposition = common.OwnedProcess(process).terminate(grace_seconds=0.1)
        if (disposition["cleanup"] != "failed" or message not in disposition.get("reason", "")
                or kernel.close_calls != [job]):
            raise ContractFailure(f"job cleanup failure did not preserve the evidence: {disposition}")


def test_windows_without_job_proof_fails_closed():
    process = FakeProcess(pid=4646, running=True)
    fake_os = FakeOS(name="nt")
    rows = IdentityRows({})
    with owned_environment(fake_os, FakeClock(), rows, windows_job=lambda proc: None):
        wrapper = common.OwnedProcess(process, label="windows-no-job", group=True)
        if wrapper.scope == "windows_job_object":
            raise ContractFailure("missing Windows job handle was reported as a proven job object.")
        disposition = wrapper.terminate(grace_seconds=0.1)
    if disposition.get("cleanup") == "confirmed":
        raise ContractFailure(f"descendant state was not proven but cleanup claimed confirmed: {disposition}")
    reason = str(disposition.get("reason", "")).lower()
    if not any(token in reason for token in FAILURE_TOKENS):
        raise ContractFailure(f"missing job proof has no actionable reason: {disposition}")


class SkipTest(Exception):
    pass


TESTS = (
    ("leader exit / lost identity / live reused group", test_leader_exit_lost_group_alive_reports_unconfirmed),
    ("leader exit / group absent is not ownership proof", test_leader_exit_group_missing_is_not_ownership_proof),
    ("reused PGID / changed start identity", test_reused_pgid_with_changed_start_identity_is_not_signalled),
    ("reused SID / same PGID", test_reused_sid_with_same_pgid_is_not_signalled),
    ("false group_alive is not ownership", test_false_group_alive_is_not_ownership),
    ("actual own child and descendant cleanup", test_actual_own_child_and_descendant_cleanup),
    ("vanished snapshot member still allows verified cleanup", test_vanished_snapshot_member_does_not_prevent_cleanup),
    ("unconfirmed live leader returns without waiting or signalling", test_unconfirmed_live_leader_returns_without_wait_or_signal),
    ("Windows retained job object cleanup", test_windows_job_object_uses_retained_handle),
    ("Windows job accounting failure and timeout", test_windows_job_requires_empty_accounting),
    ("Windows missing job proof fails closed", test_windows_without_job_proof_fails_closed),
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true",
                        help="Accepted for the repository's offline self-test convention.")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    passed, skipped, failures = [], [], []
    for name, test in TESTS:
        try:
            test()
        except SkipTest as error:
            skipped.append({"test": name, "reason": str(error)})
        except Exception as error:
            failures.append({
                "test": name,
                "error": f"{type(error).__name__}: {error}",
                "traceback": traceback.format_exc()[-4000:],
            })
        else:
            passed.append(name)

    for name in passed:
        print(f"PASS  {name}")
    for item in skipped:
        print(f"SKIP  {item['test']} ({item['reason']})")
    for item in failures:
        print(f"FAIL  {item['test']}: {item['error']}")
        if args.verbose:
            print(item["traceback"])

    summary = {
        "tests": len(TESTS),
        "passed": len(passed),
        "skipped": len(skipped),
        "failed": len(failures),
        "skips": skipped,
        "failures": failures,
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
