#!/usr/bin/env python3
"""Offline RT-04 / EVD-02 checks for the isolation harness.

This suite imports the real harness (``scripts/test-runtime-isolation.py`` by
default) without starting its CLI. It exercises only deterministic fake Python
children and pure record/statistics helpers: no REAPER, no user profile and no
process selected by name, title, arbitrary PID or spool entry.

Exit codes follow RT-04: 0 pass, 1 failed check, 2 missing harness/API or local
fake-child prerequisite.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import importlib.util
import inspect
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/isolation-offline"
FAKE_CHILD = FIXTURES / "fake_child.py"
INTERFACE = FIXTURES / "INTERFACE.md"
DEFAULT_HARNESS = ROOT / "scripts/test-runtime-isolation.py"
STARTUP_FIXTURES = ROOT / "tests/fixtures/startup-evidence"

EXPECTED_MEASURED = ("idle", "cooperative_jobs")
EXPECTED_BULK = "bulk_worker"
EXPECTED_INTERRUPTIONS = (
    "disconnect",
    "cooperative_deadline",
    "cancel",
    "blocked_call",
    "host_exit",
    "bridge_reload",
    "project_close",
)
EXPECTED_PHASES = (
    "prepare",
    "spawn",
    "profile_loaded",
    "probe_started",
    "bridge_registered",
    "mcp_ready",
    "load",
    "cleanup",
)
EXPECTED_TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "aarch64-apple-darwin",
)


class Blocked(Exception):
    """A required local prerequisite or harness API is unavailable."""


class SkipTest(Exception):
    """A platform-specific check is not applicable."""


class ContractFailure(AssertionError):
    pass


class FakeClock:
    def __init__(self, seconds=100.0):
        self.seconds = float(seconds)

    def __call__(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += float(seconds)


TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def _assert(condition, message):
    if not condition:
        raise ContractFailure(message)


def _raises(types, function, label):
    try:
        function()
    except types as error:
        return error
    except Exception as error:  # pragma: no cover - diagnostic path
        raise ContractFailure(f"{label}: raised {type(error).__name__}, expected {types}") from error
    raise ContractFailure(f"{label}: did not raise {types}")


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _wait_file(path, timeout=5.0):
    _assert(_wait_until(lambda: Path(path).exists(), timeout), f"fake child did not create {path}")


def _python_executable():
    """Use the base interpreter on Windows so the owned PID is not a venv shim."""
    if os.name == "nt":
        return getattr(sys, "_base_executable", None) or sys.executable
    return sys.executable


def _pid_alive(pid):
    if os.name == "nt":
        # os.kill(pid, 0) terminates a process on Windows instead of probing it.
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists
            try:
                return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _group_alive(pgid):
    if os.name != "posix":
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_group_gone(pgid, timeout=3.0):
    return _wait_until(lambda: not _group_alive(pgid), timeout)


def _canonical_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


class Case:
    def __init__(self, harness, root, verbose=False, binary=None):
        self.h = harness
        self.root = Path(root)
        self.verbose = verbose
        self.binary = binary
        self._cleanups = []

    def directory(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def add_cleanup(self, function):
        self._cleanups.append(function)

    def launch_fake(self, name, *arguments):
        directory = self.directory(name)
        command = [_python_executable(), str(FAKE_CHILD), "hold", "--dir", str(directory),
                   *arguments]
        manager = self.h.common.run_process(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            grace_seconds=1.0,
        )
        owned = manager.__enter__()
        self.add_cleanup(lambda manager=manager: self._exit_manager(manager))
        _wait_file(directory / "ready")
        return owned, directory

    def launch_decoy(self, name, *arguments):
        directory = self.directory(name)
        command = [_python_executable(), str(FAKE_CHILD), "hold", "--dir", str(directory),
                   *arguments]
        options = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "posix":
            options["start_new_session"] = True
        process = subprocess.Popen(command, **options)
        self.add_cleanup(lambda: self._cleanup_decoy(process))
        _wait_file(directory / "ready")
        return process, directory

    @staticmethod
    def _exit_manager(manager):
        try:
            manager.__exit__(None, None, None)
        except Exception:
            pass

    @staticmethod
    def _cleanup_decoy(process):
        try:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.wait(timeout=2)
        except Exception:
            pass

    def cleanup(self):
        while self._cleanups:
            function = self._cleanups.pop()
            try:
                function()
            except Exception as error:  # pragma: no cover - cleanup diagnostics
                print(f"cleanup warning: {type(error).__name__}: {error}", file=sys.stderr)


def _stat_item(
    h,
    scenario,
    *,
    heartbeat=None,
    rpc=None,
    heartbeat_missed=None,
    rpc_missed=None,
    heartbeat_errors=(),
    rpc_errors=(),
    target_samples=None,
    interval_ms=None,
    p95_budget_ms=None,
    max_budget_ms=None,
    evidence_id=None,
):
    target = h.TARGET_SAMPLES if target_samples is None else target_samples
    interval = h.INTERVAL_MS if interval_ms is None else interval_ms
    p95_budget = h.P95_BUDGET_MS if p95_budget_ms is None else p95_budget_ms
    max_budget = h.MAX_BUDGET_MS if max_budget_ms is None else max_budget_ms
    heartbeat = [0.05] * h.TARGET_SAMPLES if heartbeat is None else heartbeat
    rpc = [0.05] * h.TARGET_SAMPLES if rpc is None else rpc
    heartbeat_record = h.summarize_series(
        heartbeat,
        interval,
        target,
        p95_budget,
        max_budget,
        missed=heartbeat_missed,
        errors=heartbeat_errors,
    )
    rpc_record = h.summarize_series(
        rpc,
        interval,
        target,
        p95_budget,
        max_budget,
        missed=rpc_missed,
        errors=rpc_errors,
    )
    identifier = evidence_id or h.common.sha256_bytes(
        _canonical_bytes({"scenario": scenario, "heartbeat": heartbeat, "rpc": rpc})
    )
    return {
        "scenario": scenario,
        "status": "measured",
        "target_samples": target,
        "interval_ms": interval,
        "p95_budget_ms": p95_budget,
        "max_budget_ms": max_budget,
        "heartbeat": h.public_series(heartbeat_record),
        "rpc": h.public_series(rpc_record),
        "evidence_id": identifier,
        "_heartbeat_passes": heartbeat_record["_passes"],
        "_rpc_passes": rpc_record["_passes"],
    }


def _blocked_item(h, reason="ART-03 worker is not available"):
    return {"scenario": h.BULK_SCENARIO, "status": "blocked", "reason": reason}


def _interruption(h, case, **overrides):
    defaults = {
        "case": case,
        "client": "connected",
        "host": "responsive",
        "work": "completed",
        "cleanup": "observed",
        "request_replayed": False,
        "elapsed_ms": 100,
    }
    defaults.update(overrides)
    defaults["evidence_id"] = h.common.sha256_bytes(_canonical_bytes(defaults))
    return defaults


def _record(h, load, interruptions, outcome):
    return {
        "schema_version": 1,
        "profile_id": "offline-fixture",
        "inventory_revision": "offline-inventory",
        "run_id": "offline-run",
        "instance_id": "offline-instance",
        "session_id": "offline-session",
        "profile_is_private": True,
        "process_owned_by_test": True,
        "watchdog_ms": int(h.SCENARIO_WATCHDOG_SECONDS * 1000),
        "shutdown_grace_ms": int(h.SHUTDOWN_GRACE_SECONDS * 1000),
        "load": load,
        "interruptions": interruptions,
        "budget_outcome": outcome,
    }


def _raw_load(h, scenario, heartbeat, rpc, *, heartbeat_missed=None, rpc_missed=None, errors=()):
    missed = {
        "heartbeat": h.count_missed(heartbeat, h.INTERVAL_MS)
        if heartbeat_missed is None
        else heartbeat_missed,
        "rpc": h.count_missed(rpc, h.INTERVAL_MS) if rpc_missed is None else rpc_missed,
    }
    value = {
        "scenario": scenario,
        "interval_ms": h.INTERVAL_MS,
        "target_samples": h.TARGET_SAMPLES,
        "warmup_samples": h.WARMUP_SAMPLES,
        "heartbeat_samples_seconds": list(heartbeat),
        "rpc_samples_seconds": list(rpc),
        "missed": missed,
        "errors": list(errors),
        "thresholds": {
            "missed_multiplier": h.MISSED_MULTIPLIER,
            "p95_budget_ms": h.P95_BUDGET_MS,
            "max_budget_ms": h.MAX_BUDGET_MS,
        },
        "measured_at_utc": h.common.utc_now(),
    }
    return _canonical_bytes(value)


@test
def compiled_artifact_wire_and_lease_cleanup(case):
    """Use the native argument builders through the shipping stdio and bridge paths."""
    h = case.h
    lua = shutil.which("lua")
    binary = case.binary
    target = h.common.host_target()
    if os.name != "posix" or target is None or lua is None or not binary.is_file():
        raise SkipTest("A named POSIX target, Lua and a compiled executable are required")
    fresh = case.directory("artifact-wire")
    executable = fresh / "fake-reaper"
    executable.write_text((STARTUP_FIXTURES / "fake_reaper.py").read_text(encoding="utf-8"),
                          encoding="utf-8", newline="\n")
    executable.chmod(0o700)
    platform = "OSX64 arm64" if target.endswith("-darwin") else f"Linux {target.split('-')[0]}"
    env = {"STARTUP_EVIDENCE_MODE": "lua_artifacts", "STARTUP_EVIDENCE_LUA": lua,
           "STARTUP_EVIDENCE_PLATFORM": platform,
           "STARTUP_EVIDENCE_LUA_DRIVER": str(STARTUP_FIXTURES / "reaper_api.lua")}

    @contextmanager
    def finish_fixture(host):
        try:
            yield
        finally:
            (host.scratch / "fixture-stop").touch()
            host.process.wait(timeout=5)

    with h.runtime.launch_host(executable, fresh / "host", fresh / "spool", env_extra=env,
                               startup_timeout=10) as host, finish_fixture(host), \
            h.runtime.client(binary, host.spool) as client:
        first, project = h.runtime.verified_mcp_target(client, host)
        session = first["session_id"]
        build = h.common.qualification.executable_build_record(binary, target=target)
        evidence = case.directory("captured-profile")
        profile = h.capture_isolation_profile(client, binary, build, host, project, evidence, [])
        variant = evidence / "variants" / f"{profile['profile_id']}.json"
        _assert(variant.is_file() and profile["reaper_build"] == first["reaper_version"], profile)
        _assert(profile["source_identity"]["binary_sha256"] == h.common.sha256_file(binary), profile)
        details = client.tool("get_project_details", {"target": project})
        source = {"kind": "midi", "take_guid": "{18C2502A-642F-43C7-8578-97A86344ABCD}"}
        arguments = h.artifact_export_arguments(project, session, details["revision"], source)

        def schema_rejected(operation, arguments):
            reply = client.tool_result(operation, arguments)
            _assert(reply.get("isError") is True
                    and "Invalid arguments" in reply["content"][0]["text"], (operation, reply))

        for value in (0, -0.01, 600.0001, 601, "30", None):
            schema_rejected("start_artifact_export", {**arguments, "deadline_seconds": value})
        schema_rejected("start_artifact_export", {**arguments, "extra": True})
        schema_rejected("start_artifact_export", {**arguments, "target": {**project, "extra": True}})
        instance = {"instance_id": project["instance_id"]}
        other, = [row for row in h.runtime.projects(client, instance) if not row["active"]]
        wrong_scope = {**instance, "project_id": other["project_id"]}
        reply = client.tool_result("start_artifact_export", {
            **arguments, "target": {**instance, "project_id": "f" * 32}})
        _assert(h.artifact_error_code(reply, "start_artifact_export") == "unavailable", reply)
        job_id = client.tool("start_artifact_export", arguments)["job_id"]
        final = h.runtime.until(lambda: h.poll_artifact_job(
            client, project, session, job_id, *h.TERMINAL_JOB_STATES))
        _assert(final["state"] == "completed", final)
        artifact = h.decoded_job_artifact(final)
        _assert(artifact and artifact["owner"] == {**project, "session_id": session, "job_id": job_id}, artifact)

        raw, lease = h.read_artifact_bytes(client, project, session, artifact)
        _assert(raw == (host.scratch / "midi-source.bin").read_bytes()
                and len(lease["ranges"]) >= 2 and lease["ranges"][-1]["eof"]
                and lease["released"] is True, lease)
        lease_args = {"target": project, "expected_session_id": session,
                      "artifact_id": artifact["artifact_id"], "lease_id": lease["lease_id"]}
        opened_args = {key: value for key, value in lease_args.items() if key != "lease_id"}
        wrong_open = client.tool_result("open_artifact", {**opened_args, "target": wrong_scope})
        _assert(h.artifact_error_code(wrong_open, "open_artifact") == "unavailable", wrong_open)
        schema_rejected("open_artifact", {**opened_args, "extra": True})
        schema_rejected("open_artifact", {key: value for key, value in opened_args.items() if key != "target"})

        def read_rejected(arguments):
            reply = client.tool_result("read_artifact", {**arguments, "offset_bytes": 0, "limit_bytes": 8})
            _assert(h.artifact_error_code(reply, "read_artifact") == "unavailable", reply)

        read_rejected(lease_args)

        calls = []

        class FailRenewal:
            def tool(self, operation, arguments):
                calls.append((operation, dict(arguments)))
                if operation == "renew_artifact":
                    reply = client.tool_result(operation, {**arguments, "expected_session_id": "f" * 32})
                    _assert(h.artifact_error_code(reply, operation) == "unavailable", reply)
                    raise h.HarnessError("compiled renewal rejection")
                return client.tool(operation, arguments)

        failure = _raises(h.HarnessError, lambda: h.read_artifact_bytes(
            FailRenewal(), project, session, artifact), "failed lease renewal")
        _assert(str(failure) == "compiled renewal rejection", failure)
        _assert([operation for operation, _ in calls] == [
            "open_artifact", "renew_artifact", "release_artifact"], calls)
        _assert(all(arguments["target"] == project and arguments["expected_session_id"] == session
                    for _, arguments in calls), calls)
        _assert(calls[1][1] == calls[2][1], calls)
        read_rejected(calls[-1][1])

        take_guid = "{28C2502A-642F-43C7-8578-97A86344ABCD}"
        waveform = h.waveform_source(take_guid, frames=8192, channels=1, bins=8)
        for deadline, source in ((600, h.waveform_source(take_guid)), (7.5, waveform), (None, waveform)):
            waveform_args = h.artifact_export_arguments(project, session, details["revision"], source,
                                                         deadline_seconds=deadline)
            if deadline is None:
                del waveform_args["deadline_seconds"]
            reply = client.tool_result("start_artifact_export", waveform_args)
            if reply.get("isError"):
                _assert(h.artifact_error_code(reply, "start_artifact_export") == "worker_unavailable", reply)
            else:
                job_id = reply["structuredContent"]["job_id"]
                final = h.runtime.until(lambda: h.poll_artifact_job(
                    client, project, session, job_id, *h.TERMINAL_JOB_STATES))
                _assert(final["state"] == "failed"
                        and final.get("artifact_error", {}).get("code") == "worker_unavailable", final)
                _assert(h.decoded_job_artifact(final) is None, final)
    _assert(host.process.disposition["cleanup"] == "confirmed", host.process.disposition)


@test
def bulk_readiness_waits_for_capture_advance(case):
    h = case.h
    instance = "1" * 32
    owner = {"instance_id": instance, "job_id": instance + "-" + "4" * 32}
    activity = h.BulkActivity(case.root, owner, submitted=97.1)
    with mock.patch.object(h.runtime, "read_private_control", return_value=None), \
            mock.patch.object(h.time, "monotonic", side_effect=[99.49, 99.5, 99.6, 99.61, 99.89, 99.9]):
        for count, ready in [(512, False), (512, False), (1024, True)]:
            _, window = activity._read(activity._job, 1024)
            activity._record("capture_progress", window, frame_count=count)
            _assert(activity.started_or_terminal() is ready, activity.events)
    evidence = activity.evidence()
    _assert(evidence["submitted_monotonic"] == 97.1 and evidence["events"] == [
        {"event": "capture_progress", "monotonic": [97.1, 99.5], "frame_count": 512},
        {"event": "capture_progress", "monotonic": [99.6, 99.9], "frame_count": 1024},
    ], evidence)

    early = h.BulkActivity(case.root, owner, submitted=97.1)
    early._record("worker_progress", [97.1, 99.4], frame_count=512, sequence=1)
    early._record("capture_progress", [97.1, 99.5], frame_count=512)
    _assert(not early.started_or_terminal(), early.events)
    early._record("terminal", [99.5, 99.6], state="failed")
    _assert(early.started_or_terminal(), early.events)
    early.error = "observer failed"
    _raises(h.HarnessError, early.started_or_terminal, "observer error takes precedence")


@test
def bulk_requires_spanning_activity_and_all_pcm_bins(case):
    h = case.h
    pcm_fixture = case.root / "source.wav"
    spec = importlib.util.spec_from_file_location("bulk_measurement", FIXTURES / "bulk_measurement.py")
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    raw = fixture.recorded_bulk(h, pcm_fixture)
    evidence = case.directory("bulk-evidence")

    def publish(observations):
        heartbeat = h.summarize_series(observations["heartbeat_samples_seconds"], 50, 200)
        rpc = h.summarize_series(observations["rpc_samples_seconds"], 50, 200)
        return h.measured_load_item(evidence, "test", h.BULK_SCENARIO, heartbeat, rpc, observations)

    _assert(publish(raw)["status"] == "measured", "full bulk window and PCM oracle should pass")
    delayed = copy.deepcopy(raw["activity"])
    delayed["submitted_monotonic"] = 97.1
    first = next(row for row in delayed["events"] if row["event"] == "capture_progress")
    first.update(monotonic=[97.1, 99.5], frame_count=512)
    h.validate_bulk_activity(delayed, raw)
    delayed["events"] = [row for row in delayed["events"]
                         if not (row["event"] == "capture_progress" and 104 <= row["monotonic"][1] <= 107)]
    error = _raises(h.HarnessError, lambda: h.validate_bulk_activity(delayed, raw),
                    "missing progress during measurement")
    _assert("unproven worker activity gap" in str(error), error)

    for retained_until in (100.85, 103.5):
        early = copy.deepcopy(raw)
        # Keep a complete successful producer timeline and perfect RPC/heartbeat arrays.
        # Compress only the real work to end in warmup or early measurement.
        for event in early["activity"]["events"]:
            event["monotonic"] = [98 + (stamp - 98) * (retained_until - 98) / 14.7
                                  for stamp in event["monotonic"]]
        _raises(h.HarnessError, lambda: publish(early), "a worker finished before the sample window ended")

    wrong = copy.deepcopy(raw)
    changed = bytearray.fromhex(wrong["readback"]["waveform_f32le_hex"])
    bin_offset = (5 * h.BULK_BINS + 123) * 8
    minimum, = struct.unpack_from("<f", changed, bin_offset)
    struct.pack_into("<f", changed, bin_offset, minimum - 0.04)
    digest = h.common.sha256_bytes(changed)
    wrong["readback"].update(waveform_f32le_hex=changed.hex(), sha256=digest)
    next(event for event in wrong["activity"]["events"] if event["event"] == "finished")["sha256"] = digest
    error = _raises(h.HarnessError, lambda: publish(wrong), "wrong bin with self-consistent digest")
    _assert("channel 5, bin 123" in str(error), error)

    channels_swapped = copy.deepcopy(raw)
    actual = bytes.fromhex(channels_swapped["readback"]["waveform_f32le_hex"])
    width = h.BULK_BINS * 8
    changed = actual[width:2 * width] + actual[:width] + actual[2 * width:]
    digest = h.common.sha256_bytes(changed)
    channels_swapped["readback"].update(waveform_f32le_hex=changed.hex(), sha256=digest)
    next(event for event in channels_swapped["activity"]["events"] if event["event"] == "finished")["sha256"] = digest
    _raises(h.HarnessError, lambda: publish(channels_swapped), "channel order changed")


@test
def contract_constants_and_targets(case):
    h = case.h
    _assert(h.TARGET_SAMPLES == 200, h.TARGET_SAMPLES)
    _assert(h.INTERVAL_MS == 50, h.INTERVAL_MS)
    _assert(h.WARMUP_SAMPLES == 20, h.WARMUP_SAMPLES)
    _assert(h.P95_BUDGET_MS == 250, h.P95_BUDGET_MS)
    _assert(h.MAX_BUDGET_MS == 1000, h.MAX_BUDGET_MS)
    _assert(h.SCENARIO_WATCHDOG_SECONDS == 30, h.SCENARIO_WATCHDOG_SECONDS)
    _assert(h.SHUTDOWN_GRACE_SECONDS == 2.0, h.SHUTDOWN_GRACE_SECONDS)
    _assert(tuple(h.MEASURED_SCENARIOS) == EXPECTED_MEASURED, h.MEASURED_SCENARIOS)
    _assert(h.BULK_SCENARIO == EXPECTED_BULK, h.BULK_SCENARIO)
    _assert(tuple(h.INTERRUPTION_CASES) == EXPECTED_INTERRUPTIONS, h.INTERRUPTION_CASES)
    _assert(tuple(h.common.NATIVE_PHASES) == EXPECTED_PHASES, h.common.NATIVE_PHASES)
    _assert(tuple(h.common.NATIVE_TARGETS) == EXPECTED_TARGETS, h.common.NATIVE_TARGETS)


@test
def nearest_rank_percentiles(case):
    h = case.h
    _raises(h.HarnessError, lambda: h.nearest_rank_percentile_ms([], 50), "empty percentile")
    _raises(h.HarnessError, lambda: h.nearest_rank_percentile_ms([0.1], 0), "percentile 0")
    _raises(h.HarnessError, lambda: h.nearest_rank_percentile_ms([0.1], 101), "percentile 101")
    _assert(h.nearest_rank_percentile_ms([0.007], 50) == 7, "single sample p50")
    _assert(h.nearest_rank_percentile_ms([0.0072], 95) == 8, "single fractional sample rounds up")
    values = [value / 1000.0 for value in range(1, 201)]
    _assert(h.nearest_rank_percentile_ms(list(reversed(values)), 50) == 100, "unsorted p50")
    _assert(h.nearest_rank_percentile_ms(values, 95) == 190, "200-sample p95")
    _assert(h.nearest_rank_percentile_ms(values, 100) == 200, "200-sample max percentile")
    _assert(h.nearest_rank_percentile_ms([0.00101] * 200, 50) == 2, "fractional round-up")
    _assert(h.nearest_rank_percentile_ms([0.0004] * 200, 95) == 1, "round up to at least 1 ms")
    _assert(h.count_missed([0.05, 0.06, 0.2], 50) == 1, "missed scheduled interval")


@test
def summaries_and_budget_rules(case):
    h = case.h
    passing = h.summarize_series([0.05] * h.TARGET_SAMPLES, h.INTERVAL_MS, h.TARGET_SAMPLES)
    _assert(passing["count"] == 200, passing)
    _assert(passing["p50_ms"] == 50 and passing["p95_ms"] == 50 and passing["max_ms"] == 50, passing)
    _assert(passing["missed"] == 0 and passing["_passes"] is True, passing)
    public = h.public_series(passing)
    _assert(set(public) == {"count", "p50_ms", "p95_ms", "max_ms", "missed"}, public)

    short = h.summarize_series([0.05] * 199, h.INTERVAL_MS, h.TARGET_SAMPLES)
    _assert(short["_passes"] is False, "insufficient samples cannot pass")
    missed = h.summarize_series(
        [0.05] * 199 + [0.3], h.INTERVAL_MS, h.TARGET_SAMPLES
    )
    _assert(missed["missed"] >= 1 and missed["_passes"] is False, missed)
    errored = h.summarize_series(
        [0.05] * 200, h.INTERVAL_MS, h.TARGET_SAMPLES, errors=["read failed"]
    )
    _assert(errored["_passes"] is False and errored["_errors"] == ["read failed"], errored)
    explicit_missed = h.summarize_series(
        [0.05] * 200, h.INTERVAL_MS, h.TARGET_SAMPLES, missed=1
    )
    _assert(explicit_missed["_passes"] is False, explicit_missed)
    over_budget = h.summarize_series(
        [0.3] * 20 + [0.05] * 180, h.INTERVAL_MS, h.TARGET_SAMPLES
    )
    _assert(over_budget["p95_ms"] > h.P95_BUDGET_MS, over_budget)
    _assert(over_budget["_passes"] is False, "p95 over budget cannot pass")
    _raises(
        h.HarnessError,
        lambda: h.summarize_series([], h.INTERVAL_MS, h.TARGET_SAMPLES),
        "empty series",
    )


@test
def warmup_window_excludes_warmup(case):
    h = case.h
    directory = case.directory("heartbeat")
    path = directory / "heartbeat.jsonl"
    lines = []
    timestamp = 0.0
    for sequence in range(h.WARMUP_SAMPLES):
        lines.append(f"{sequence}\t{timestamp:.6f}")
        timestamp += 1.0  # Deliberately huge warm-up gaps.
    for sequence in range(h.WARMUP_SAMPLES, h.WARMUP_SAMPLES + h.TARGET_SAMPLES + 1):
        lines.append(f"{sequence}\t{timestamp:.6f}")
        timestamp += 0.05
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _assert(len(h.read_heartbeat(path)) == h.WARMUP_SAMPLES + h.TARGET_SAMPLES + 1, "heartbeat parse")
    gaps = h.heartbeat_window(
        path,
        h.WARMUP_SAMPLES - 1,
        h.TARGET_SAMPLES,
        watchdog_seconds=2.0,
    )
    _assert(len(gaps) == h.TARGET_SAMPLES, len(gaps))
    _assert(min(gaps) > 0.04 and max(gaps) < 0.075, (min(gaps), max(gaps)))
    series = h.summarize_series(gaps, h.INTERVAL_MS, h.TARGET_SAMPLES)
    _assert(series["_passes"] is True and series["missed"] == 0, series)


@test
def heartbeat_batch_failure_detection(case):
    h = case.h
    directory = case.directory("heartbeat-failure")
    path = directory / "heartbeat.jsonl"
    _raises(h.ScenarioTimeout, lambda: h.heartbeat_boundary(path, "finish", lambda: None, 0),
            "missing flush acknowledgement")
    _raises(FileExistsError, lambda: h.heartbeat_boundary(path, "finish", lambda: None, 0),
            "overwriting a pending request")

    def read():
        return h.read_heartbeat(path, timing={}, committed=True)

    def row(sequence):
        return f"{sequence}\t{sequence * 0.05}\t1\t0\t0\t0\t0\t0\n"

    for broken in (row(1) + row(3), row(1) * 2, row(1)[:-1], row(1) + "bad\n"):
        path.write_text(broken, encoding="utf-8")
        _raises(h.HarnessError, read, "malformed committed batch")

    # A complete-looking prefix of 200 good gaps cannot hide a missing tail.
    path.write_text("".join(row(i) for i in range(1, 222)), encoding="utf-8")
    with mock.patch.object(h, "heartbeat_boundary", side_effect=[(21, {}), (222, {})]), \
            mock.patch.object(h, "measure_rpc", return_value=([0.01] * 200, 0, [])):
        _raises(h.HarnessError, lambda: h.measure_scenario(mock.Mock(poisoned=False), {}, path, "idle"),
                "truncated final batch")


@test
def timing_diagnostics_preserve_misses(case):
    h = case.h
    directory = case.directory("timing")
    path = directory / "heartbeat.jsonl"

    def wait(predicate, *args):
        _assert(not predicate(), "unacknowledged heartbeat boundary")
        if not path.exists():
            path.write_text("".join(f"{i}\t{480+i}\t0\t0\t0\t0\t0\t0\n" for i in range(1, 21)),
                            encoding="utf-8")
            (directory / "heartbeat.warmup").rename(directory / "heartbeat.warmup.21")
        else:
            (directory / "heartbeat.finish").rename(directory / "heartbeat.finish.221")
        return predicate(), 0

    def probes(probe, *, observations, check):
        # Two long gaps, one mostly outside poll and one with a long tick.
        # The third miss has no instrumentation and must remain unclassified.
        stamp = 500.0
        with path.open("a", encoding="utf-8") as file:
            for index in range(201):
                stamp += 0.090 if index in (1, 2, 3) else 0.050
                trace = "1\t0.002\t0.001\t1\t0.001\t0.001"
                if index == 2:
                    trace = "1\t0.051\t0.050\t1\t0.001\t0.001"
                if index == 3:
                    trace = "0\t0\t0\t0\t0\t0.001"
                file.write(f"{21 + index}\t{stamp:.9f}\t{trace}\n")
        for index in range(200):
            due = 10 + index * 0.05
            start = due if index != 199 else due + 0.030
            observations.append({"scheduled": due, "started": start, "ok": index != 199,
                                 "finished": start + (0.080 if index == 199 else 0.005)})
        return [r["finished"] - r["started"] for r in observations], 1, ["read failed"]

    client = mock.Mock(poisoned=False)
    with mock.patch.object(h, "watch_until", side_effect=wait), \
            mock.patch.object(h, "measure_rpc", side_effect=probes):
        heartbeat, rpc, raw = h.measure_scenario(client, {}, path, "idle")
    _assert(raw["missed"] == {"heartbeat": 3, "rpc": 1}, raw["missed"])
    info = raw["timing_diagnostics"]
    _assert(info["heartbeat"]["outside_over_threshold"] == 1, info)
    _assert(info["heartbeat"]["untraced_misses"] == 1, info)
    _assert(info["heartbeat"]["runtime_tick"]["max_ms"] == 50, info)
    _assert(info["rpc"]["reason_counts"] == {"late_start": 1, "slow_response": 1, "error": 1}, info)
    item = h.measured_load_item(directory, "test", "idle", heartbeat, rpc, raw)
    _assert(not item["_heartbeat_passes"] and not item["_rpc_passes"], item)
    info["heartbeat"]["outside_over_threshold"] = 0
    tampered = _canonical_bytes(raw)
    item["evidence_id"] = h.common.sha256_bytes(tampered)
    _raises(h.HarnessError, lambda: h.validate_raw_load_item(item, tampered), "timing replay")
    _assert(not h.rpc_sample_missed({"scheduled": -0.025, "started": 0, "finished": 0.075,
                                     "ok": True}, 50), "exact tolerance boundary")
    _assert(h.rpc_sample_missed({"scheduled": -0.025001, "started": 0, "finished": 0.001,
                                 "ok": True}, 50), "fast late probe")


@test
def raw_log_aggregate_crosscheck(case):
    h = case.h
    heartbeat = [0.05] * h.TARGET_SAMPLES
    rpc = [0.05] * h.TARGET_SAMPLES
    raw = _raw_load(h, "idle", heartbeat, rpc)
    item = _stat_item(
        h,
        "idle",
        heartbeat=heartbeat,
        rpc=rpc,
        evidence_id=h.common.sha256_bytes(raw),
    )

    validator = getattr(h, "validate_raw_load_item", None)
    if validator is None:
        validate_load = inspect.signature(h.validate_load_item)
        if len(validate_load.parameters) >= 2:
            validator = h.validate_load_item
    if validator is None:
        raise ContractFailure(
            "The harness exposes no raw-log aggregate cross-check. Add "
            "`validate_raw_load_item(item, raw_bytes)` (or an optional raw argument on "
            "`validate_load_item`) that verifies evidence_id == sha256(raw_bytes), "
            "replays heartbeat_samples_seconds/rpc_samples_seconds through "
            "nearest_rank_percentile_ms, and rejects mismatched counts, missed counts, "
            "or digest. The current API cannot reject a stale aggregate paired with a "
            "different raw log, which RT-04 requires."
        )

    def validate(candidate, candidate_raw):
        try:
            result = validator(candidate, candidate_raw)
        except (h.HarnessError, AssertionError, ValueError):
            raise
        if isinstance(result, list):
            _assert(not result, f"raw aggregate rejected: {result}")
        return result

    validate(item, raw)

    changed = list(heartbeat)
    changed[0] = 0.5
    changed_raw = _raw_load(h, "idle", changed, rpc)
    _raises(
        (h.HarnessError, AssertionError, ValueError),
        lambda: validate(item, changed_raw),
        "aggregate/raw sample mismatch",
    )
    _raises(
        (h.HarnessError, AssertionError, ValueError),
        lambda: validate(item, raw + b"\n"),
        "aggregate/raw digest mismatch",
    )


@test
def isolation_record_uniqueness_coverage_and_precedence(case):
    h = case.h
    idle = _stat_item(h, "idle")
    cooperative = _stat_item(h, "cooperative_jobs")
    measured_bulk = _stat_item(h, "bulk_worker")
    blocked = _blocked_item(h)
    stop = _interruption(h, "cancel")

    complete = _record(h, [idle, cooperative, blocked], [stop], "incomplete")
    _assert(h.validate_isolation_run(complete) is complete, "incomplete record")
    passed = _record(h, [idle, cooperative, measured_bulk], [stop], "passed")
    _assert(h.validate_isolation_run(passed) is passed, "passed record")

    duplicate_scenario = _record(
        h, [idle, copy.deepcopy(idle), cooperative], [stop], "incomplete"
    )
    _raises(AssertionError, lambda: h.validate_isolation_run(duplicate_scenario), "duplicate scenario")

    duplicate_case = _record(
        h, [idle, cooperative, blocked], [stop, copy.deepcopy(stop)], "incomplete"
    )
    _raises(AssertionError, lambda: h.validate_isolation_run(duplicate_case), "duplicate interruption")

    missing_measured = _record(h, [idle, blocked], [stop], "passed")
    _raises(AssertionError, lambda: h.validate_isolation_run(missing_measured), "missing scenarios")

    failing = _stat_item(
        h,
        "idle",
        heartbeat=[0.3] * 20 + [0.05] * 180,
    )
    precedence = _record(h, [failing, blocked], [stop], "incomplete")
    _raises(AssertionError, lambda: h.validate_isolation_run(precedence), "failed precedence")
    precedence_failed = _record(h, [failing, blocked], [stop], "failed")
    _assert(h.validate_isolation_run(precedence_failed) is precedence_failed, "failed outcome")

    cleanup_failed = _interruption(h, "cancel", cleanup="failed")
    cleanup_incomplete = _record(h, [idle, cooperative, blocked], [cleanup_failed], "incomplete")
    _raises(AssertionError, lambda: h.validate_isolation_run(cleanup_incomplete), "cleanup failure")
    cleanup_record = _record(h, [idle, cooperative, blocked], [cleanup_failed], "failed")
    _assert(h.validate_isolation_run(cleanup_record) is cleanup_record, "cleanup failed record")

    replayed = _interruption(h, "cancel", request_replayed=True)
    replay_record = _record(h, [idle, cooperative, blocked], [replayed], "failed")
    _raises(AssertionError, lambda: h.validate_isolation_run(replay_record), "request replay")

    bad_order = copy.deepcopy(idle)
    bad_order["heartbeat"] = {
        **bad_order["heartbeat"],
        "p50_ms": 200,
        "p95_ms": 100,
    }
    _raises(AssertionError, lambda: h.validate_load_item(bad_order), "percentile order")

    over_count = copy.deepcopy(idle)
    over_count["heartbeat"] = {**over_count["heartbeat"], "count": h.TARGET_SAMPLES + 1}
    _raises(AssertionError, lambda: h.validate_load_item(over_count), "count over target")

    bad_digest = copy.deepcopy(idle)
    bad_digest["evidence_id"] = "0" * 63
    _raises(AssertionError, lambda: h.validate_load_item(bad_digest), "short evidence id")


@test
def phase_log_monotonic_clamp(case):
    h = case.h
    clock = FakeClock(10.0)
    phases = h.common.PhaseLog(clock=clock)
    first = phases.record("prepare", "private profile")
    _assert(first["elapsed_ms"] == 0, first)
    clock.advance(0.007)
    second = phases.record("spawn", "fixture child")
    _assert(second["elapsed_ms"] == 7, second)
    clock.advance(0.014)
    third = phases.record("profile_loaded", "startup stopped before probe")
    _assert(third["elapsed_ms"] in (20, 21), third)
    _assert(phases.last_phase == "profile_loaded", phases.last_phase)
    clock.advance(-10.0)
    fourth = phases.record("probe_started", "fixture")
    _assert(fourth["elapsed_ms"] >= third["elapsed_ms"], "phase clock moved backwards")

    limit = h.common.PhaseLog(clock=FakeClock())
    for index in range(64):
        _assert(limit.record("prepare", f"event {index}") is not None, index)
    _assert(limit.record("spawn", "overflow") is None, "phase transcript must stay bounded")
    _assert(len(limit.events) == 64, len(limit.events))


@test
def native_run_and_evidence_archive(case):
    h = case.h
    clock = FakeClock(10.0)
    phases = h.common.PhaseLog(clock=clock)
    phases.record("prepare", "private profile")
    clock.advance(0.007)
    phases.record("spawn", "fixture child")
    clock.advance(0.014)
    phases.record("profile_loaded", "startup stopped before probe")

    evidence = case.directory("native-evidence")
    blocked_events = phases.events
    blocked = h.common.write_native_run(
        evidence,
        run_id="blocked",
        phases=blocked_events,
        target="aarch64-apple-darwin",
        host_build="fixture",
        state="blocked",
        cleanup="no_process_created",
        reason="startup blocked before the probe",
    )
    _assert(blocked["state"] == "blocked", blocked)
    _assert(blocked["last_phase"] == "profile_loaded", blocked)
    _assert(blocked["events"] == blocked_events, blocked["events"])
    blocked_path = evidence / "blocked/native-run.json"
    _assert(blocked_path.is_file(), blocked_path)

    timed_out = h.common.write_native_run(
        evidence,
        run_id="timed-out",
        phases=phases.events,
        target="aarch64-apple-darwin",
        host_build="fixture",
        state="timed_out",
        cleanup="failed",
        reason="scenario watchdog expired and cleanup failed",
    )
    _assert(timed_out["state"] == "timed_out" and timed_out["cleanup"] == "failed", timed_out)

    passed_phases = h.common.PhaseLog(clock=FakeClock(20.0))
    for phase in h.common.NATIVE_PHASES:
        passed_phases.record(phase, phase)
    load_report = h.common.write_evidence(evidence, "load-report.json", {"budget_outcome": "passed"})
    passed = h.common.write_native_run(
        evidence,
        run_id="passed",
        phases=passed_phases.events,
        target="aarch64-apple-darwin",
        host_build="fixture",
        state="passed",
        cleanup="confirmed",
        reason="complete",
        load_report=load_report,
    )
    _assert(passed["last_phase"] == "cleanup", passed)
    _assert(passed["cleanup"] == "confirmed", passed)
    _raises(
        AssertionError,
        lambda: h.common.write_native_run(
            evidence,
            run_id="invalid-passed",
            phases=passed_phases.events,
            target="aarch64-apple-darwin",
            host_build="fixture",
            state="passed",
            cleanup="confirmed",
            reason="missing load report",
        ),
        "passed without load report",
    )

    scratch = case.directory("journal-scratch")
    journal = scratch / "journal.jsonl"
    journal.write_bytes(_canonical_bytes({"phase": "profile_loaded", "result": "blocked"}) + b"\n")
    original = journal.read_bytes()
    archive_root = case.directory("archive")
    reference = h.common.write_evidence(archive_root, "blocked/journal.jsonl", original, "blocked journal")
    _assert(reference["sha256"] == h.common.sha256_bytes(original), reference)
    shutil.rmtree(scratch)
    archived = archive_root / reference["path"]
    _assert(archived.read_bytes() == original, "journal was not preserved before scratch removal")
    _assert(h.common.sha256_file(archived) == reference["sha256"], "archived digest")
    blocked_archived = evidence / "blocked/native-run.json"
    _assert(blocked_archived.is_file(), "blocked native-run evidence was removed with scratch")

    outside = case.root / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    _raises(
        ValueError,
        lambda: h.common.file_reference(archive_root, outside),
        "file reference path escape",
    )


@test
def owned_process_deadline_and_grace(case):
    h = case.h
    owned, directory = case.launch_fake("natural", "--exit-after", "0.15")
    started = time.monotonic()
    value, elapsed = h.watch_until(lambda: owned.poll() is not None, 2.0)
    _assert(value is not None and elapsed < 1.5, (value, elapsed))
    natural = owned.terminate(grace_seconds=0.5)
    _assert(natural["cleanup"] == "confirmed", natural)
    if owned.scope == "windows_job_object":
        # Job objects have no TERM/KILL grace sequence; cleanup is atomic.
        _assert(natural["scope"] == "windows_job_object", natural)
    else:
        _assert(natural["term_sent"] is False and natural["kill_sent"] is False, natural)
    _assert(natural["exit_code"] == 0, natural)

    graceful, _ = case.launch_fake("graceful")
    started = time.monotonic()
    try:
        h.watch_until(lambda: graceful.poll() is not None, 0.1)
    except h.ScenarioTimeout as timeout:
        _assert("0.1" in str(timeout), timeout)
        timed_out = True
    else:
        timed_out = False
    _assert(timed_out, "graceful child should outlive the 0.1 s watchdog")
    term_started = time.monotonic()
    disposition = graceful.terminate(grace_seconds=1.0)
    total = time.monotonic() - started
    _assert(disposition["cleanup"] == "confirmed", disposition)
    if graceful.scope == "windows_job_object":
        _assert(disposition["term_sent"] or disposition["kill_sent"], disposition)
        _assert(disposition["exit_code"] != 0, disposition)
    else:
        _assert(disposition["term_sent"] is True, disposition)
        _assert(disposition["kill_sent"] is False, disposition)
        _assert(disposition["exit_code"] == 0, disposition)
    _assert(total >= 0.09, total)
    _assert(disposition["elapsed_ms"] <= 1500, disposition)
    _assert(term_started >= started, "termination timing was not monotonic")
    _assert(not graceful.group_alive(), "graceful process group survived")

    monotonic, _ = case.launch_fake("monotonic", "--ignore-term")
    time.sleep(0.25)
    started = time.monotonic()
    try:
        h.watch_until(lambda: monotonic.poll() is not None, 0.15)
    except h.ScenarioTimeout:
        timed_out = True
    else:
        timed_out = False
    watchdog_elapsed = time.monotonic() - started
    _assert(timed_out, "ignore-TERM child should outlive the watchdog")
    disposition = monotonic.terminate(grace_seconds=0.15)
    total = time.monotonic() - started
    _assert(disposition["cleanup"] == "confirmed", disposition)
    if monotonic.scope == "windows_job_object":
        _assert(disposition["term_sent"] or disposition["kill_sent"], disposition)
    else:
        _assert(disposition["kill_sent"] is True, disposition)
    _assert(disposition["exit_code"] != 0, disposition)
    _assert(watchdog_elapsed >= 0.10, watchdog_elapsed)
    # The 250 ms spent after readiness must not count against the watchdog.
    if monotonic.scope == "windows_job_object":
        # A job object terminates immediately; only the watchdog interval and
        # call overhead remain.
        _assert(total >= 0.10, total)
    else:
        _assert(total >= 0.20, total)
    _assert(total <= 2.0, total)


@test
def windows_shim_descendant_cannot_start_before_job_assignment(case):
    if os.name != "nt":
        raise SkipTest("Windows job-object launch ordering")

    directory = case.directory("fast-shim")
    shim = directory / "spawn.cmd"
    shim.write_text(
        '@"%ISOLATION_TEST_PYTHON%" "%ISOLATION_TEST_CHILD%" '
        'hold --dir "%ISOLATION_TEST_DIRECTORY%" --exit-after 8\n',
        encoding="ascii",
    )
    env = {**os.environ, "ISOLATION_TEST_PYTHON": _python_executable(),
           "ISOLATION_TEST_CHILD": str(FAKE_CHILD), "ISOLATION_TEST_DIRECTORY": str(directory)}
    ready = directory / "ready"
    common = case.h.common
    assign_job = common._windows_job
    ran_before_assignment = False

    def delay_assignment(process):
        nonlocal ran_before_assignment
        # Widen the original race without holding the child back. A running cmd
        # can launch its Python child here; a suspended cmd cannot run at all.
        ran_before_assignment = _wait_until(ready.is_file, 2.0)
        return assign_job(process)

    with mock.patch.object(common, "_windows_job", delay_assignment), common.run_process(
            [os.environ["COMSPEC"], "/d", "/v:off", "/c", str(shim)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, grace_seconds=1.0) as owned:
        _wait_file(ready)
        child_pid = int((directory / "pid").read_text(encoding="utf-8"))
        _assert(child_pid != owned.pid and _pid_alive(child_pid), (child_pid, owned.pid))
    _assert(owned.disposition["scope"] == "windows_job_object", owned.disposition)
    _assert(owned.disposition["cleanup"] == "confirmed", owned.disposition)
    _assert(not ran_before_assignment, "Windows command shim spawned a descendant before job assignment")
    _assert(not _pid_alive(child_pid),
            f"shim descendant {child_pid} survived job termination")


@test
def still_owned_group_kill_only(case):
    h = case.h
    owned, directory = case.launch_fake("group", "--ignore-term", "--descendants", "2")
    pid = int((directory / "pid").read_text(encoding="utf-8"))
    _assert(owned.pid == pid, (owned.pid, pid))
    _assert(owned.verify_owned() is True, "owned child is not verifiably owned")
    if os.name == "posix":
        _assert(owned.scope == "private_process_group", owned.scope)
        _assert(owned.pgid == owned.pid, owned.pgid)
    descendants = [
        int(value)
        for value in (directory / "descendants").read_text(encoding="utf-8").split()
    ]
    _assert(len(descendants) == 2, descendants)

    decoy, decoy_directory = case.launch_decoy("decoy")
    disposition = owned.terminate(grace_seconds=0.15)
    _assert(disposition["cleanup"] == "confirmed", disposition)
    if owned.scope == "windows_job_object":
        _assert(disposition["term_sent"] or disposition["kill_sent"], disposition)
    else:
        _assert(disposition["term_sent"] is True, disposition)
        _assert(disposition["kill_sent"] is True, disposition)
    _assert(disposition["exit_code"] != 0, disposition)
    _assert(owned.verify_owned() is False, "terminated child still verifies as owned")
    if os.name == "posix":
        _assert(_wait_group_gone(owned.pgid), f"owned group {owned.pgid} survived")
        for descendant in descendants:
            _assert(
                not _pid_alive(descendant),
                f"still-owned descendant {descendant} survived the group kill",
            )
    else:
        _assert(all(not _pid_alive(pid) for pid in descendants),
                f"still-owned descendants {descendants} survived the job object termination")
    _assert(decoy.poll() is None, "decoy outside the owned group was terminated")
    _assert(not (decoy_directory / "term").exists(), "decoy received a termination signal")


@test
def rejects_arbitrary_pid_name_title_and_spool(case):
    h = case.h
    owned, _ = case.launch_fake("owned", "--ignore-term")
    decoy, directory = case.launch_decoy("foreign")

    forbidden = ("pid", "name", "title", "window", "window_title", "spool", "selector")
    run_parameters = inspect.signature(h.common.run_process).parameters
    for parameter in forbidden:
        _assert(parameter not in run_parameters, f"run_process exposes {parameter}")
    terminate_parameters = list(inspect.signature(h.common.OwnedProcess.terminate).parameters)
    _assert(terminate_parameters == ["self", "grace_seconds"], terminate_parameters)

    for selector in (
        decoy.pid,
        str(decoy.pid),
        "reaper",
        "REAPER",
        "fake_child.py",
        {"pid": decoy.pid, "pgid": decoy.pid},
        {"spool": str(directory)},
        {"window_title": "REAPER"},
        directory,
        None,
        object(),
    ):
        _raises(
            (TypeError, ValueError),
            lambda selector=selector: owned.terminate(selector, grace_seconds=0.05),
            f"positional selector {selector!r}",
        )
        _raises(
            (TypeError, ValueError),
            lambda selector=selector: owned.terminate(pid=selector, grace_seconds=0.05),
            f"keyword PID selector {selector!r}",
        )
        _raises(
            (TypeError, ValueError),
            lambda selector=selector: owned.terminate(name=selector, grace_seconds=0.05),
            f"keyword name selector {selector!r}",
        )
        _raises(
            (TypeError, ValueError),
            lambda selector=selector: owned.terminate(title=selector, grace_seconds=0.05),
            f"keyword title selector {selector!r}",
        )

    stale, _ = case.launch_fake("stale", "--exit-after", "0.05")
    h.watch_until(lambda: stale.poll() is not None, 2.0)
    _assert(stale.verify_owned() is False, "exited child still verifies as owned")
    stale_disposition = stale.terminate(grace_seconds=0.1)
    _assert(stale_disposition["cleanup"] == "confirmed", stale_disposition)
    if stale.scope == "windows_job_object":
        _assert(stale_disposition["scope"] == "windows_job_object", stale_disposition)
    else:
        _assert(stale_disposition["term_sent"] is False, stale_disposition)
        _assert(stale_disposition["kill_sent"] is False, stale_disposition)

    time.sleep(0.2)
    _assert(decoy.poll() is None, "foreign process was terminated by a rejected selector")
    _assert(not (directory / "term").exists(), "foreign process received a termination signal")


def load_harness(path):
    if not path.is_file():
        raise Blocked(f"harness not found: {path}")
    spec = importlib.util.spec_from_file_location("mcp_reaper_isolation_harness", path)
    if spec is None or spec.loader is None:
        raise Blocked(f"cannot import harness: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        raise Blocked(f"harness import failed: {type(error).__name__}: {error}") from error
    return module


def required_api():
    return [
        "TARGET_SAMPLES",
        "INTERVAL_MS",
        "WARMUP_SAMPLES",
        "P95_BUDGET_MS",
        "MAX_BUDGET_MS",
        "SCENARIO_WATCHDOG_SECONDS",
        "SHUTDOWN_GRACE_SECONDS",
        "MISSED_MULTIPLIER",
        "MEASURED_SCENARIOS",
        "BULK_SCENARIO",
        "INTERRUPTION_CASES",
        "HarnessError",
        "ScenarioTimeout",
        "nearest_rank_percentile_ms",
        "count_missed",
        "summarize_series",
        "public_series",
        "validate_load_item",
        "validate_isolation_run",
        "watch_until",
        "read_heartbeat",
        "heartbeat_window",
        "common",
    ]


def required_common_api():
    return [
        "run_process",
        "OwnedProcess",
        "PhaseLog",
        "write_native_run",
        "write_evidence",
        "file_reference",
        "sha256_file",
        "sha256_bytes",
        "utc_now",
        "NATIVE_PHASES",
        "NATIVE_TARGETS",
    ]


def check_api(harness):
    missing = [name for name in required_api() if not hasattr(harness, name)]
    if missing:
        raise Blocked("harness API missing: " + ", ".join(missing))
    common = getattr(harness, "common", None)
    if common is None:
        raise Blocked("harness.common is missing")
    missing_common = [name for name in required_common_api() if not hasattr(common, name)]
    if missing_common:
        raise Blocked("harness.common API missing: " + ", ".join(missing_common))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--harness",
        type=Path,
        default=Path(os.environ.get("MCP_REAPER_ISOLATION_HARNESS", DEFAULT_HARNESS)),
        help="path to scripts/test-runtime-isolation.py",
    )
    parser.add_argument("--filter", default="", help="only run tests whose name contains this text")
    parser.add_argument("--binary", type=Path, default=(
        ROOT / os.environ.get("CARGO_TARGET_DIR", "target") / "release" / "mcp-reaper"),
        help="compiled MCP executable for the artifact wire regression")
    parser.add_argument("--list", action="store_true", help="list test names and exit")
    parser.add_argument("--verbose", action="store_true", help="print tracebacks for failures")
    arguments = parser.parse_args()

    selected = [fn for fn in TESTS if arguments.filter.lower() in fn.__name__.lower()]
    if arguments.list:
        for fn in selected:
            print(fn.__name__)
        return 0
    if not selected:
        print(f"No offline tests matched {arguments.filter!r}", file=sys.stderr)
        return 2

    try:
        harness = load_harness(arguments.harness)
        check_api(harness)
    except Blocked as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        print(f"Interface requirements: {INTERFACE}", file=sys.stderr)
        return 2

    if not FAKE_CHILD.is_file():
        print(f"BLOCKED: fake child is missing: {FAKE_CHILD}", file=sys.stderr)
        return 2

    results = []
    started = time.monotonic()
    for function in selected:
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-isolation-offline-") as temporary:
            case = Case(harness, temporary, arguments.verbose, arguments.binary.resolve())
            test_started = time.monotonic()
            try:
                function(case)
            except SkipTest as error:
                results.append((function.__name__, "SKIP", str(error), time.monotonic() - test_started))
            except Exception as error:  # noqa: BLE001 - report every check failure
                detail = f"{type(error).__name__}: {error}"
                if arguments.verbose:
                    detail += "\n" + traceback.format_exc()
                results.append((function.__name__, "FAIL", detail, time.monotonic() - test_started))
            else:
                results.append((function.__name__, "PASS", "", time.monotonic() - test_started))
            finally:
                case.cleanup()

    for name, status, detail, duration in results:
        if status == "PASS":
            print(f"PASS {name} ({duration:.2f}s)")
        elif status == "SKIP":
            print(f"SKIP {name}: {detail}")
        else:
            print(f"FAIL {name} ({duration:.2f}s)")
            print(f"     {detail}")
    failures = sum(1 for _name, status, _detail, _duration in results if status == "FAIL")
    skips = sum(1 for _name, status, _detail, _duration in results if status == "SKIP")
    passes = len(results) - failures - skips
    elapsed = time.monotonic() - started
    print(
        f"\n{passes} passed, {failures} failed, {skips} skipped in {elapsed:.2f}s "
        f"using {arguments.harness}"
    )
    if failures:
        print("Fix the harness or the offline fixture; see INTERFACE.md for the required API.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
