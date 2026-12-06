#!/usr/bin/env python3
"""Offline transport deadline regression tests for the actual common.Mcp client.

The test imports the real ``scripts/test-reaper.py`` Mcp class.  It does not copy
the client algorithm and does not start REAPER.  The only child processes are test
owned local Python sleepers; the rescue guard kills only those retained Popen
objects after recording the old blocked-send failure.

Exit codes: 0 fixed/verified, 1 reproducible transport failure, 2 missing H API.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
COMMON_PATH = ROOT / "scripts/test-reaper.py"
SEND_GUARD_SECONDS = 0.5
TRANSPORT_TIMEOUT = 0.1
READ_TIMEOUT = 0.2


class Failure(AssertionError):
    pass


class Blocked(RuntimeError):
    def __init__(self, missing):
        super().__init__("missing H API")
        self.missing = missing


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load_module("transport_deadline_common", COMMON_PATH)


def require(condition, message):
    if not condition:
        raise Failure(message)


def start_owned_child(script):
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        start_new_session=(os.name == "posix"),
    )
    return process, common.OwnedProcess(process, label="transport-deadline-child", group=True)


def cleanup_child(owned, stream_owner):
    try:
        owned.terminate(grace_seconds=0.5)
    finally:
        target = getattr(stream_owner, "process", stream_owner)
        for stream in (getattr(target, "stdin", None),
                       getattr(target, "stdout", None)):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


def reader_threads(mcp):
    target = getattr(mcp, "read_replies", None)
    found = []
    for name in ("reader_thread", "_reader", "_reader_thread"):
        thread = getattr(mcp, name, None)
        if isinstance(thread, threading.Thread) and thread not in found:
            found.append(thread)
    if target is not None:
        for thread in threading.enumerate():
            if thread is threading.current_thread():
                continue
            if getattr(thread, "_target", None) == target and thread not in found:
                found.append(thread)
    return found


def mcp_threads(mcp):
    threads = reader_threads(mcp)
    writer = getattr(mcp, "_writer", None)
    if isinstance(writer, threading.Thread) and writer not in threads:
        threads.append(writer)
    return threads


def capture_call(mcp, method, params=None):
    result = {}

    def execute():
        started = time.monotonic()
        try:
            result["value"] = mcp.call(method, params or {})
        except Exception as error:
            result["error"] = error
            result["error_type"] = type(error).__name__
        result["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=execute, name="transport-deadline-call", daemon=True)
    thread.start()
    return thread, result


def timeout_patch(seconds=TRANSPORT_TIMEOUT):
    return mock.patch.object(common, "WAIT_SECONDS", seconds)


def blocked_send_repro():
    """Prove the old synchronous send blocks before Queue.get can time out."""
    process, owned = start_owned_child("import time; time.sleep(60)")
    mcp = common.Mcp(owned)
    payload = {"blob": "x" * (512 * 1024)}  # < 1 MiB server request bound, > pipe buffer
    with timeout_patch():
        thread, outcome = capture_call(mcp, "blocked-send", payload)
        thread.join(SEND_GUARD_SECONDS)
        alive = thread.is_alive()
        rescued = False
        if alive:
            # This is the external guard only for cleanup.  It does not make the old
            # blocked call pass; the case records the reproduced bug.
            rescued = True
            owned.terminate(grace_seconds=0.5)
            thread.join(5.0)
    elapsed = outcome.get("elapsed")
    cleanup_child(owned, mcp)
    if rescued:
        raise Failure(
            "OLD BUG REPRODUCED: actual common.Mcp.call did not time out within "
            f"{SEND_GUARD_SECONDS:.1f}s while the owned child ignored stdin; "
            "the synchronous send blocked before the reply timeout. Rescue cleanup was required.")
    require(not alive, "actual common.Mcp.call remained blocked after the bounded timeout")
    require(outcome.get("error_type") in ("RuntimeError", "McpTransportError"),
            f"bounded send did not raise a transport timeout: {outcome}")
    require("timed out" in str(outcome.get("error", "")).lower(),
            f"bounded send raised the wrong error: {outcome}")
    require(elapsed is not None and elapsed <= SEND_GUARD_SECONDS,
            f"bounded send exceeded the guard: {elapsed!r}s")
    return {"elapsed": elapsed, "error": outcome.get("error_type"), "rescued": False}


def partial_send_poison():
    """A partial/short send must poison the client and not queue a replay."""
    class RecordingStdin:
        def __init__(self):
            self.writes = []
            self.full_writes = []

        def write(self, data):
            self.full_writes.append(data)
            self.writes.append(data[:17])
            raise BrokenPipeError("partial write")

        def flush(self):
            pass

    class FakeProcess:
        def __init__(self):
            self.stdin = RecordingStdin()
            self.stdout = iter(())

    process = FakeProcess()
    mcp = common.Mcp(process)
    with timeout_patch():
        first_thread, first = capture_call(mcp, "first-request", {"value": 1})
        first_thread.join(0.5)
        require(not first_thread.is_alive(), "partial-send first call did not return")
        require(first.get("error") is not None,
                f"partial send did not surface the transport failure: {first}")
        first_writes = list(process.stdin.writes)
        require(len(first_writes) == 1, f"first request wrote {len(first_writes)} times")
        require(getattr(mcp, "poisoned", False), "partial send did not poison the client")
        second_thread, second = capture_call(mcp, "second-request", {"value": 2})
        second_thread.join(0.5)
        require(not second_thread.is_alive(), "poisoned client blocked a second request")
        require(second.get("error") is not None, f"poisoned client unexpectedly succeeded: {second}")
    writes = process.stdin.writes
    require(len(writes) == 1,
            f"partial-send failure did not poison/close the client; writes={len(writes)}")
    full = "".join(process.stdin.full_writes)
    require('"first-request"' in full and '"second-request"' not in full,
            "a second request was queued after a partial send failure")
    require(len(process.stdin.full_writes) == 1,
            f"partial-send failure issued {len(process.stdin.full_writes)} writes")
    return {"first_error": first.get("error_type"), "second_error": second.get("error_type"),
            "writes": len(writes), "poisoned": bool(getattr(mcp, "poisoned", False))}


def read_timeout_budget():
    """With a fast send, the read timeout must use one budget, not send+read twice."""
    process, owned = start_owned_child("import sys\nfor line in sys.stdin: pass")
    mcp = common.Mcp(owned)
    with timeout_patch(READ_TIMEOUT):
        thread, outcome = capture_call(mcp, "read-timeout", {"value": 1})
        thread.join(1.0)
        require(not thread.is_alive(), "read-timeout call remained blocked")
    elapsed = outcome.get("elapsed")
    cleanup_child(owned, mcp)
    require(outcome.get("error_type") in ("RuntimeError", "McpTransportError"),
            f"read-timeout did not raise the transport timeout: {outcome}")
    require("timed out" in str(outcome.get("error", "")).lower(),
            f"read-timeout raised the wrong error: {outcome}")
    require(elapsed is not None and elapsed <= READ_TIMEOUT + 0.25,
            f"read timeout appears to double the budget: {elapsed!r}s")
    return {"elapsed": elapsed, "budget": READ_TIMEOUT}


def writer_thread_stops_after_child_close():
    """Actual Mcp worker threads must stop after their owned child closes."""
    process, owned = start_owned_child("import time; time.sleep(60)")
    mcp = common.Mcp(owned)
    deadline = time.monotonic() + 2.0
    initial = []
    while time.monotonic() < deadline:
        initial = mcp_threads(mcp)
        if len(initial) >= 2:
            break
        time.sleep(0.01)
    require(initial, "actual Mcp did not expose observable transport threads")
    cleanup_child(owned, mcp)
    deadline = time.monotonic() + 3.0
    remaining = initial
    while time.monotonic() < deadline:
        remaining = [thread for thread in initial if thread.is_alive()]
        if not remaining:
            break
        time.sleep(0.02)
    require(not remaining, f"Mcp transport thread survived owned child closure: {remaining}")
    return {"threads": len(initial)}


def find_watchdog_api():
    """Find the H-owned external ScenarioWatchdog/stop_owned_pair API."""
    modules = [common]
    isolation_path = ROOT / "scripts/test-runtime-isolation.py"
    if isolation_path.is_file():
        try:
            modules.append(load_module("transport_deadline_isolation", isolation_path))
        except Exception:
            pass
    for module in modules:
        for name in ("ScenarioWatchdog", "RunWatchdog", "scenario_watchdog"):
            value = getattr(module, name, None)
            if value is not None:
                return module, name, value
    return None, None, None


def watchdog_race_once():
    """check() and the watchdog thread meeting the deadline must run the callback once."""
    module, name, factory = find_watchdog_api()
    if factory is None:
        raise Blocked([{"kind": "api", "needed_api":
                        "ScenarioWatchdog external watchdog with fired/done/disposition"}])
    now = [100.0]
    calls = []

    def expire():
        calls.append(len(calls) + 1)
        return {"call": len(calls)}

    timeout_type = getattr(module, "ScenarioTimeout", Exception)
    watchdog = factory(1.0, expire, clock=lambda: now[0])
    watchdog.start()
    now[0] = 101.0
    try:
        watchdog.check()
    except timeout_type:
        pass
    else:
        raise Failure("ScenarioWatchdog.check() did not raise at the deadline")
    require(watchdog.done.wait(1.0), "ScenarioWatchdog did not set its completion event")
    require(watchdog.fired is True, "ScenarioWatchdog did not retain fired state")
    require(len(calls) == 1, f"watchdog callback fired {len(calls)} times at the race")
    require(watchdog.disposition == {"call": 1},
            f"watchdog callback evidence was overwritten: {watchdog.disposition!r}")
    watchdog.cancel()
    return {"api": f"{module.__name__}.{name}", "callbacks": len(calls),
            "fired": watchdog.fired, "done": watchdog.done.is_set()}


class OwnedHostStub:
    """Minimal disposable-host substitute using the actual retained OwnedProcess."""

    def __init__(self, owned):
        self.owned = owned
        self.process = owned
        self.stop_calls = []

    def stop(self, grace_seconds=2.0):
        self.stop_calls.append(grace_seconds)
        return self.owned.terminate(grace_seconds=grace_seconds)


def stop_owned_pair_contract():
    """Watchdog must stop the owned MCP and host pair in parallel, not the decoy."""
    module, name, factory = find_watchdog_api()
    if factory is None:
        raise Blocked([{"kind": "api", "needed_api": "ScenarioWatchdog"}])
    stop_pair = getattr(module, "stop_owned_pair", None)
    if stop_pair is None:
        raise Blocked([{"kind": "api", "needed_api":
                        "ScenarioWatchdog.stop_owned_pair(mcp, host, reason, grace_seconds)"}])

    mcp_process, mcp_owned = start_owned_child("import time; time.sleep(60)")
    host_process, host_owned = start_owned_child("import time; time.sleep(60)")
    decoy_process, decoy_owned = start_owned_child("import time; time.sleep(60)")
    mcp = common.Mcp(mcp_owned)
    host = OwnedHostStub(host_owned)
    allowed_pids = {mcp_owned.pid, host_owned.pid}
    allowed_groups = {mcp_owned.pgid, host_owned.pgid}
    decoy_pid = decoy_owned.pid
    signals = []
    real_kill = common.os.kill
    real_killpg = getattr(common.os, "killpg", None)
    rescue_cleanup = False
    decoy_alive_at_assertion = False
    watchdog = None
    thread = None

    def guard(pid, sig):
        signals.append(("pid", pid, sig))
        if pid == decoy_pid or pid not in allowed_pids:
            raise Failure(f"stop_owned_pair signalled a foreign/decoy process: {pid}")
        return real_kill(pid, sig)

    def guard_group(pgid, sig):
        signals.append(("pgid", pgid, sig))
        if pgid not in allowed_groups:
            raise Failure(f"stop_owned_pair signalled a foreign/decoy process group: {pgid}")
        return real_killpg(pgid, sig)

    grace = 0.3
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(common.os, "kill", side_effect=guard))
            if real_killpg is not None:
                stack.enter_context(mock.patch.object(common.os, "killpg", side_effect=guard_group))
            # Deliberately block the main operation before the watchdog is started.
            thread, outcome = capture_call(mcp, "watchdog-pair-blocked",
                                           {"blob": "x" * (512 * 1024)})
            time.sleep(0.05)
            require(thread.is_alive(), "main operation was not blocked before the watchdog")
            watchdog = factory(
                0.2, lambda: stop_pair(mcp, host, "scenario watchdog: transport pair",
                                       grace_seconds=grace))
            started = time.monotonic()
            watchdog.start()
            require(watchdog.done.wait(2.0), "stop_owned_pair watchdog did not complete")
            thread.join(2.0)
            require(not thread.is_alive(), "blocked main operation survived the watchdog")
            require(watchdog.fired is True, "watchdog did not retain fired state")
            disposition = watchdog.disposition
            require(isinstance(disposition, dict), f"watchdog lost its disposition: {disposition!r}")
            require(disposition.get("grace_seconds") == grace,
                    f"stop_owned_pair did not retain one shared grace: {disposition!r}")
            require(len(host.stop_calls) == 1,
                    f"host substitute was not stopped exactly once: {host.stop_calls!r}")
            require(0 < host.stop_calls[0] <= grace,
                    f"host substitute did not receive the shared remaining grace: {host.stop_calls!r}")
            require(disposition.get("threads_alive") is False,
                    f"stop_owned_pair left a stop worker alive: {disposition!r}")
            require(disposition.get("unconfirmed") is False,
                    f"stop_owned_pair reported unconfirmed shutdown: {disposition!r}")
            require(disposition.get("elapsed_ms", grace * 1000 + 1) <= grace * 1000 + 250,
                    f"stop_owned_pair stacked grace windows: {disposition!r}")
            require(disposition.get("client", {}).get("poisoned") is True,
                    f"stop_owned_pair did not poison the MCP client: {disposition!r}")
            client_reason = str(disposition.get("client", {}).get("reason", ""))
            require("scenario watchdog: transport pair" in client_reason,
                    f"stop_owned_pair lost the watchdog reason: {disposition!r}")
            require(disposition.get("host", {}).get("cleanup") == "confirmed",
                    f"stop_owned_pair host cleanup was not confirmed: {disposition!r}")
            require(mcp.poisoned is True, "actual MCP client is not poisoned after stop_owned_pair")
            require(all(pid in allowed_pids for kind, pid, _ in signals if kind == "pid"),
                    f"foreign/decoy PID signal observed: {signals!r}")
            require(all(group in allowed_groups for kind, group, _ in signals if kind == "pgid"),
                    f"foreign/decoy process-group signal observed: {signals!r}")
            deadline = time.monotonic() + grace + 1.0
            while time.monotonic() < deadline and (mcp_owned.poll() is None or host_owned.poll() is None):
                time.sleep(0.02)
            require(mcp_owned.poll() is not None, "owned MCP child was not stopped")
            require(host_owned.poll() is not None, "owned host substitute was not stopped")
            require(decoy_owned.poll() is None, "retained unrelated decoy was stopped")
            decoy_alive_at_assertion = decoy_owned.poll() is None
            total_elapsed = time.monotonic() - started
            require(total_elapsed <= 0.2 + grace + 1.0,
                    f"stop_owned_pair exceeded one deadline+grace budget: {total_elapsed:.3f}s")
    except Exception:
        rescue_cleanup = True
        if watchdog is not None:
            watchdog.cancel()
        if thread is not None:
            thread.join(1.0)
        raise
    finally:
        if rescue_cleanup:
            for owned in (mcp_owned, host_owned, decoy_owned):
                if owned.poll() is None:
                    owned.terminate(grace_seconds=0.5)
        cleanup_child(mcp_owned, mcp)
        cleanup_child(host_owned, host)
        cleanup_child(decoy_owned, decoy_owned)
        if watchdog is not None:
            watchdog.cancel()
    return {
        "api": f"{module.__name__}.{name}",
        "fired": bool(watchdog.fired),
        "grace_seconds": grace,
        "client": disposition.get("client"),
        "host": disposition.get("host"),
        "signals": signals,
        "decoy_alive_at_assertion": decoy_alive_at_assertion,
        "host_stop_calls": host.stop_calls,
    }


def scenario_watchdog_contract():
    """Exercise the H ScenarioWatchdog against a genuinely blocked owned transport."""
    module, name, factory = find_watchdog_api()
    if factory is None:
        raise Blocked([{"kind": "api", "needed_api":
                        "ScenarioWatchdog external watchdog with owned-stop/event/evidence"}])
    if not hasattr(factory, "start") or not hasattr(factory, "__call__"):
        raise Blocked([{"kind": "api", "needed_api":
                        "ScenarioWatchdog(seconds, on_expire).start()/fired/disposition"}])
    process, owned = start_owned_child("import time; time.sleep(60)")
    mcp = common.Mcp(owned)
    fired = threading.Event()
    foreign_pid = owned.pid + 100000
    signals = []
    real_kill = common.os.kill
    real_killpg = getattr(common.os, "killpg", None)

    def guard(pid, sig):
        signals.append(("pid", pid, sig))
        if pid not in (owned.pid, owned.pgid):
            raise Failure(f"watchdog signalled a foreign process: pid={pid} sig={sig}")
        return real_kill(pid, sig)

    def guard_group(pgid, sig):
        signals.append(("pgid", pgid, sig))
        if pgid not in (owned.pgid, owned.pid):
            raise Failure(f"watchdog signalled a foreign process group: pgid={pgid} sig={sig}")
        return real_killpg(pgid, sig)

    def expire():
        try:
            mcp.poison("scenario-watchdog-regression", terminate=True)
        finally:
            fired.set()
        return {"action": "poison-owned-child", "owned_pid": owned.pid,
                "poisoned": bool(getattr(mcp, "poisoned", False))}

    original_secs = 0.2
    watchdog = factory(original_secs, expire)
    original_deadline = watchdog.deadline
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(common.os, "kill", side_effect=guard))
            if real_killpg is not None:
                stack.enter_context(mock.patch.object(common.os, "killpg", side_effect=guard_group))
            watchdog.start()
            thread, outcome = capture_call(mcp, "watchdog-blocked",
                                           {"blob": "x" * (512 * 1024)})
            require(fired.wait(2.0), "ScenarioWatchdog did not fire its expiry event")
            thread.join(2.0)
            require(not thread.is_alive(), "watchdog-unblocked call did not finish")
            require(watchdog.fired is True, "ScenarioWatchdog did not retain fired state")
            require(watchdog.seconds == original_secs, "ScenarioWatchdog changed its timeout")
            require(watchdog.deadline == original_deadline,
                    "ScenarioWatchdog changed its original deadline/evidence")
            require(isinstance(watchdog.disposition, dict)
                    and watchdog.disposition.get("action") == "poison-owned-child",
                    f"ScenarioWatchdog lost its disposition evidence: {watchdog.disposition!r}")
            require(outcome.get("error") is not None,
                    f"watchdog-unblocked transport call unexpectedly succeeded: {outcome}")
            require(all(pid in (owned.pid, owned.pgid) for _, pid, _ in signals),
                    f"watchdog signalled a foreign process: {signals}")
            deadline = time.monotonic() + 2.0
            while owned.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            require(owned.poll() is not None, "ScenarioWatchdog did not stop its owned child")
    finally:
        watchdog.cancel()
        cleanup_child(owned, mcp)
    return {
        "api": f"{module.__name__}.{name}",
        "fired": bool(watchdog.fired),
        "owned_pid": owned.pid,
        "signals": signals,
        "remaining_timeout": watchdog.seconds,
        "disposition": watchdog.disposition,
        "error": watchdog.error,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    results = {}
    failures = []
    missing = []
    cases = (
        ("blocked_send", blocked_send_repro),
        ("partial_send", partial_send_poison),
        ("read_timeout", read_timeout_budget),
        ("writer_thread", writer_thread_stops_after_child_close),
        ("watchdog_race", watchdog_race_once),
        ("stop_owned_pair", stop_owned_pair_contract),
        ("watchdog", scenario_watchdog_contract),
    )
    for name, case in cases:
        try:
            results[name] = case()
        except Blocked as error:
            missing.extend(error.missing)
        except Failure as error:
            failures.append({"case": name, "reason": str(error)})
            if args.verbose:
                traceback.print_exc()
        except Exception as error:
            failures.append({"case": name, "reason": f"{type(error).__name__}: {error}",
                             "traceback": traceback.format_exc()[-4000:]})
    if failures:
        payload = {"status": "failed", "failures": failures, "results": results}
        if missing:
            payload["missing"] = missing
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 1
    if missing:
        print(json.dumps({"status": "blocked", "reason": "missing H external watchdog API",
                          "missing": missing, "results": results},
                         ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps({"status": "passed", "results": results}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
