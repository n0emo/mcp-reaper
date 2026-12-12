#!/usr/bin/env python3
"""RT-04/EVD-02 disposable-process watchdog, interruption and load measurement harness.

Offline mode (``--self-test``) proves the launcher, watchdog, percentile and record
validators without REAPER. The native mode starts exactly one launcher-owned ``-newinst``
process in a private ``-cfgfile`` directory, measures three load cells (one is honestly
blocked until ART-03 supplies its worker), exercises interruption journals, archives raw
monotonic samples, and writes ``isolation-run`` plus ``native-run`` records.

Exit codes: 0 passed measured cells, 1 violated budget/interruption invariant,
2 missing local test prerequisite (no REAPER, no server binary, no disposable host).
"""

import argparse
import array
import copy
from contextlib import ExitStack, contextmanager
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
import traceback
import wave


ROOT = Path(__file__).resolve().parents[1]
common_spec = importlib.util.spec_from_file_location("reaper_test_common", ROOT / "scripts/test-reaper.py")
common = importlib.util.module_from_spec(common_spec)
common_spec.loader.exec_module(common)
runtime_spec = importlib.util.spec_from_file_location("runtime_test", ROOT / "scripts/test-runtime.py")
runtime = importlib.util.module_from_spec(runtime_spec)
runtime_spec.loader.exec_module(runtime)


TARGET_SAMPLES = 200
INTERVAL_MS = 50
WARMUP_SAMPLES = 20
P95_BUDGET_MS = 250
MAX_BUDGET_MS = 1000
SCENARIO_WATCHDOG_SECONDS = 30
STARTUP_TIMEOUT_SECONDS = 90
SHUTDOWN_GRACE_SECONDS = 2.0
# Inventory capture can exceed the server default on a large local help catalog.
CLIENT_TIMEOUT_MS = 30000
MISSED_MULTIPLIER = 1.5
MEASURED_SCENARIOS = ("idle", "cooperative_jobs")
BULK_SCENARIO = "bulk_worker"
BULK_FRAMES = 720_000
BULK_RATE = 48_000
BULK_CHANNELS = 8
BULK_BINS = 2048
BULK_FIXTURE_SECONDS = 16
ARTIFACT_DEADLINE_SECONDS = 600
BULK_PCM_TOLERANCE = 2e-4
MAX_BULK_PROGRESS_GAP_SECONDS = 2
BULK_JOB_TIMEOUT = 180
TERMINAL_JOB_STATES = ("completed", "failed", "cancelled", "expired", "lost", "unreachable")
INTERRUPTION_CASES = ("disconnect", "cooperative_deadline", "cancel", "blocked_call",
                       "host_exit", "bridge_reload", "project_close")
ISOLATION_FIXTURES = (ROOT / "tests/fixtures/reaper_probe.lua", ROOT / "tests/fixtures/isolation_probe.lua")
ISOLATION_FIELDS = (
    "schema_version", "profile_id", "inventory_revision", "run_id", "instance_id", "session_id",
    "profile_is_private", "process_owned_by_test", "watchdog_ms", "shutdown_grace_ms", "load",
    "interruptions", "budget_outcome",
)


class HarnessError(RuntimeError):
    """A record or budget invariant was violated."""


class ScenarioTimeout(TimeoutError):
    """The external monotonic scenario watchdog expired."""


def nearest_rank_percentile_ms(samples, percentile):
    """Nearest-rank percentile over positive durations in seconds, rounded up in ms."""
    if not samples:
        raise HarnessError("Cannot compute a percentile without samples.")
    if not 0 < percentile <= 100:
        raise HarnessError(f"Invalid percentile {percentile}.")
    ordered = sorted(samples)
    rank = max(1, min(len(ordered), math.ceil(percentile / 100.0 * len(ordered))))
    return int(math.ceil(ordered[rank - 1] * 1000.0))


def count_missed(samples, interval_ms, multiplier=MISSED_MULTIPLIER):
    """Count scheduled intervals whose observed gap exceeded the documented tolerance."""
    threshold = interval_ms * multiplier / 1000.0
    return sum(1 for gap in samples if gap > threshold)


def summarize_series(samples, interval_ms, target_samples, budget_ms=P95_BUDGET_MS,
                     max_budget_ms=MAX_BUDGET_MS, missed=None, errors=()):
    if not samples:
        raise HarnessError("A measured series needs raw samples.")
    duration_ms = [max(0.0, value) * 1000.0 for value in samples]
    record = {
        "count": len(samples),
        "p50_ms": nearest_rank_percentile_ms(samples, 50),
        "p95_ms": nearest_rank_percentile_ms(samples, 95),
        "max_ms": int(math.ceil(max(duration_ms))),
        "missed": count_missed(samples, interval_ms) if missed is None else missed,
    }
    if not (record["p50_ms"] <= record["p95_ms"] <= record["max_ms"]):
        raise HarnessError(f"Percentiles are not monotone: {record}")
    passes = (record["count"] >= target_samples and record["missed"] == 0 and not errors
              and record["p95_ms"] <= budget_ms and record["max_ms"] <= max_budget_ms)
    record["_passes"] = passes
    record["_errors"] = list(errors)
    return record


def public_series(record):
    return {key: record[key] for key in ("count", "p50_ms", "p95_ms", "max_ms", "missed")}


class ScenarioWatchdog:
    """Independent monotonic watchdog that can fire while a transport call blocks.

    The expiry callback must terminate only a verified launcher-owned child (for example
    ``Mcp.poison(terminate=True)``); it must never search for or signal a foreign process.
    """

    def __init__(self, seconds=SCENARIO_WATCHDOG_SECONDS, on_expire=None,
                 clock=time.monotonic):
        self.seconds = seconds
        self.on_expire = on_expire
        self.clock = clock
        self.deadline = clock() + seconds
        self.fired = False
        self.error = None
        self.disposition = None
        self.done = Event()
        self._stop = Event()
        self._expire_lock = Lock()
        self._thread = Thread(target=self._run, daemon=True)

    def _expire(self):
        with self._expire_lock:
            if self.fired:
                return
            self.fired = True
        try:
            if self.on_expire is not None:
                try:
                    self.disposition = self.on_expire()
                except Exception as error:
                    self.error = f"{type(error).__name__}: {error}"
        finally:
            self.done.set()

    def _run(self):
        while not self._stop.is_set():
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                self._expire()
                return
            self._stop.wait(min(remaining, 0.05))

    def start(self):
        self._thread.start()
        return self

    def check(self):
        if self.fired or self.clock() >= self.deadline:
            self._expire()
            raise ScenarioTimeout(
                f"Scenario watchdog expired after {self.clock() - (self.deadline - self.seconds):.3f}s")

    def cancel(self):
        self._stop.set()
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, traceback):
        self.cancel()
        return False


def watch_until(predicate, watchdog_seconds=SCENARIO_WATCHDOG_SECONDS, *, clock=time.monotonic,
                interval=0.01, watchdog=None):
    """Poll a predicate against an external monotonic deadline."""
    started = clock()
    while True:
        if watchdog is not None:
            watchdog.check()
        value = predicate()
        if value:
            return value, clock() - started
        elapsed = clock() - started
        if elapsed >= watchdog_seconds:
            raise ScenarioTimeout(f"Watchdog expired after {elapsed:.3f}s (limit {watchdog_seconds}s).")
        time.sleep(interval)


def bounded_call(watchdog, operation):
    """Run an operation and translate a watchdog-unblocked transport failure."""
    try:
        return operation()
    except Exception as error:
        if watchdog.fired:
            raise ScenarioTimeout(
                f"Scenario watchdog expired while the client pipe was blocked "
                f"({type(error).__name__}: {error})") from error
        raise


def stop_owned_pair(mcp, host, reason, grace_seconds=SHUTDOWN_GRACE_SECONDS):
    """Stop the owned MCP client and owned REAPER host in parallel on watchdog expiry."""
    started = time.monotonic()
    deadline = started + grace_seconds
    outcome = {"client": {}, "host": {}, "grace_seconds": grace_seconds,
               "shutdown_deadline_monotonic": deadline}

    def remaining():
        return max(0.0, deadline - time.monotonic())

    def stop_client():
        try:
            mcp.poison(reason, terminate=True, terminate_grace=remaining())
            outcome["client"] = {"poisoned": bool(getattr(mcp, "poisoned", False)),
                                 "reason": getattr(mcp, "poison_reason", None),
                                 "remaining_ms": int(round(remaining() * 1000))}
        except Exception as error:
            outcome["client"] = {"poisoned": bool(getattr(mcp, "poisoned", False)),
                                 "error": f"{type(error).__name__}: {error}"}

    def stop_host():
        try:
            budget = remaining()
            if host is None:
                outcome["host"] = {"cleanup": "no_process"}
            elif hasattr(host, "stop"):
                outcome["host"] = host.stop(grace_seconds=budget)
            elif hasattr(host, "process"):
                outcome["host"] = host.process.terminate(grace_seconds=budget)
            else:
                outcome["host"] = host.terminate(grace_seconds=budget)
            if isinstance(outcome["host"], dict):
                outcome["host"].setdefault("remaining_ms", int(round(remaining() * 1000)))
        except Exception as error:
            outcome["host"] = {"cleanup": "failed",
                               "error": f"{type(error).__name__}: {error}"}

    workers = [Thread(target=stop_client, daemon=True),
               Thread(target=stop_host, daemon=True)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
    outcome["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
    outcome["threads_alive"] = any(worker.is_alive() for worker in workers)
    outcome["unconfirmed"] = outcome["threads_alive"]
    return outcome


def run_phase(watchdog_events, label, mcp, operation,
              seconds=SCENARIO_WATCHDOG_SECONDS, host=None,
              grace_seconds=SHUTDOWN_GRACE_SECONDS):
    """Bound one scenario phase with an independent owned-transport watchdog.

    On expiry the callback stops both the retained MCP client and the verified
    launcher-owned REAPER host in parallel inside one shutdown grace window.
    Normal phase completion never stops the host.
    """
    watchdog = ScenarioWatchdog(
        seconds, lambda: stop_owned_pair(
            mcp, host, f"scenario watchdog: {label}", grace_seconds=grace_seconds))
    started = time.monotonic()
    watchdog.start()
    try:
        result = bounded_call(watchdog, operation)
        watchdog.check()
        return result
    finally:
        if watchdog.fired:
            watchdog.done.wait(timeout=grace_seconds + 0.5)
        watchdog.cancel()
        watchdog_events.append({
            "phase": label, "limit_seconds": seconds, "fired": watchdog.fired,
            "grace_seconds": grace_seconds,
            "started_monotonic": started, "finished_monotonic": time.monotonic(),
            "disposition": watchdog.disposition, "error": watchdog.error,
        })


def read_heartbeat(path, *, timing=None, committed=False):
    records = []
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        if committed:
            raise HarnessError("Missing heartbeat batch")
        return records
    if committed and not data.endswith("\n"):
        raise HarnessError("Incomplete heartbeat batch")
    for line in data.splitlines():
        try:
            sequence, timestamp, *extra = line.split("\t", 2)
            sequence = int(sequence)
            stamp = float(timestamp)
            if committed and (sequence != len(records) + 1 or not math.isfinite(stamp)
                              or (records and stamp <= records[-1][1]) or not extra):
                raise HarnessError("Invalid heartbeat sequence, timestamp or trace")
            records.append((sequence, stamp))
            # Keep the original two-column probe readable. Diagnostics never
            # determine whether a heartbeat itself is counted.
            if timing is not None and extra:
                polls, poll, tick, attempts, dispatch, probe = extra[0].split("\t")
                timing[sequence] = {
                    "polls": int(polls), "poll_seconds": float(poll), "tick_seconds": float(tick),
                    "attempts": int(attempts), "dispatch_seconds": float(dispatch),
                    "probe_seconds": float(probe),
                }
        except (ValueError, TypeError) as error:
            if committed:
                raise HarnessError("Malformed heartbeat batch") from error
            continue
    return records


def heartbeat_window_records(path, start_sequence, target_samples, watchdog_seconds, check=None,
                             *, end_sequence=None, timing=None):
    wanted = max(start_sequence + target_samples + 1, end_sequence or 0)
    def completed():
        if check is not None:
            check()
        rows = read_heartbeat(path)
        return rows if rows and rows[-1][0] >= wanted else None
    records, _ = watch_until(completed, watchdog_seconds)
    selected = [row for row in records if start_sequence < row[0] <= wanted]
    if [row[0] for row in selected] != list(range(start_sequence + 1, wanted + 1)):
        raise HarnessError("The heartbeat window did not contain every expected sequence")
    timestamps = [row[1] for row in selected]
    if any(not math.isfinite(stamp) for stamp in timestamps) or any(
            later <= earlier for earlier, later in zip(timestamps, timestamps[1:])):
        raise HarnessError("The heartbeat window did not contain increasing monotonic timestamps")
    if timing is not None:
        # Decode the extra fields once, outside the live polling loop.
        read_heartbeat(path, timing=timing)
    return selected


def heartbeat_window(path, start_sequence, target_samples, watchdog_seconds=SCENARIO_WATCHDOG_SECONDS):
    timestamps = [row[1] for row in heartbeat_window_records(
        path, start_sequence, target_samples, watchdog_seconds)]
    return [later - earlier for earlier, later in zip(timestamps, timestamps[1:])]


def rpc_miss_reasons(observation, interval_ms):
    observed_delay = observation["started"] - observation["scheduled"]
    duration = observation["finished"] - observation["started"]
    return {
        "error": not observation["ok"],
        "late_start": observed_delay * 1000 > interval_ms / 2,
        "slow_response": duration * 1000 > interval_ms * MISSED_MULTIPLIER,
    }


def rpc_sample_missed(observation, interval_ms):
    return any(rpc_miss_reasons(observation, interval_ms).values())


def timing_diagnostics(raw):
    """Partition host gaps and external probe delays on their own clocks."""
    def summary(samples):
        if not samples:
            return None
        return {"count": len(samples), "p50_ms": nearest_rank_percentile_ms(samples, 50),
                "p95_ms": nearest_rank_percentile_ms(samples, 95),
                "max_ms": nearest_rank_percentile_ms(samples, 100)}

    interval = raw["interval_ms"]
    threshold = interval * MISSED_MULTIPLIER / 1000
    polls, ticks, dispatches, probes, outside = [], [], [], [], []
    missing, missed_outside = 0, 0
    for gap, row in zip(raw["heartbeat_samples_seconds"], raw["bridge_observations"], strict=True):
        # A missing callback trace cannot establish a zero-cost bridge.
        if not row or row["polls"] < 1:
            missing += gap > threshold
            continue
        poll, tick = row["poll_seconds"], row["tick_seconds"]
        dispatch, probe = row["dispatch_seconds"], row["probe_seconds"]
        # Probe clocks are written to nine decimal places.
        if (not all(math.isfinite(x) and x >= 0 for x in (poll, tick, dispatch, probe))
                or not 0 <= row["attempts"] <= row["polls"]
                or tick + dispatch > poll + 1e-8 or poll + probe > gap + 1e-8):
            raise HarnessError("Inconsistent bridge timing observations")
        polls.append(poll)
        ticks.append(tick)
        if row["attempts"]:
            dispatches.append(dispatch)
        probes.append(probe)
        outside.append(max(0, gap - poll - probe))
        missed_outside += outside[-1] > threshold

    rpc = raw["rpc_observations"]
    if not rpc:
        raise HarnessError("No RPC observations for timing diagnostics")
    reasons = [rpc_miss_reasons(sample, interval) for sample in rpc]
    return {
        "heartbeat": {
            "bridge_poll": summary(polls), "runtime_tick": summary(ticks),
            "request_dispatch": summary(dispatches), "probe": summary(probes),
            "outside_poll_and_probe": summary(outside),
            "untraced_gaps": len(raw["heartbeat_samples_seconds"]) - len(polls),
            "untraced_misses": missing, "outside_over_threshold": missed_outside,
        },
        "rpc": {
            "start_delay": summary([sample["started"] - sample["scheduled"] for sample in rpc]),
            "missed_slots": sum(any(flags.values()) for flags in reasons),
            "reason_counts": {key: sum(flags[key] for flags in reasons) for key in reasons[0]},
        },
    }


def measure_rpc(probe, target_samples=TARGET_SAMPLES, interval_ms=INTERVAL_MS,
                watchdog_seconds=SCENARIO_WATCHDOG_SECONDS, *, observations=None, check=None):
    samples, errors = [], []
    missed = 0
    next_due = time.monotonic()
    started = time.monotonic()
    for _ in range(target_samples):
        now = time.monotonic()
        if now < next_due:
            time.sleep(next_due - now)
        if check is not None:
            check()
        if time.monotonic() - started >= watchdog_seconds:
            raise ScenarioTimeout("RPC series exceeded the scenario watchdog.")
        begin = time.monotonic()
        succeeded = False
        try:
            probe()
            succeeded = True
        except Exception as error:  # The caller records the error as a failed budget cell.
            errors.append(f"{type(error).__name__}: {error}"[:240])
        end = time.monotonic()
        observation = {"scheduled": next_due, "started": begin, "finished": end, "ok": succeeded}
        samples.append(end - begin)
        if observations is not None:
            observations.append(observation)
        # Count each missed slot once, including a fast RPC that started too late.
        missed += rpc_sample_missed(observation, interval_ms)
        next_due += interval_ms / 1000.0
    return samples, missed, errors


FULL_MEASURED = set(MEASURED_SCENARIOS) | {BULK_SCENARIO}


def classify_isolation_outcome(load, interruptions, *, raw_logs=None,
                               host_cleanup_confirmed=True,
                               worker_variant_failed=False,
                               primary_failure_failed=False):
    """Single source of truth for native and validator outcome classification."""
    measured = {item["scenario"] for item in load if item["status"] == "measured"}
    blocked = {item["scenario"] for item in load if item["status"] == "blocked"}
    reasons = []

    if primary_failure_failed:
        reasons.append("native primary exception occurred")
    if not host_cleanup_confirmed:
        reasons.append("owned host cleanup was not confirmed")
    if worker_variant_failed:
        reasons.append("worker-enabled analysis variant failed")

    for item in load:
        if item["status"] == "blocked":
            if item.get("_failed"):
                reasons.append(f"blocked {item.get('scenario')} failed: {item.get('reason', '')}")
            continue
        if item["status"] != "measured":
            continue
        if raw_logs is not None:
            raw = raw_logs.get(item["evidence_id"])
            if raw is None:
                reasons.append(f"measured {item['scenario']} has no raw evidence")
                continue
            flags = raw_pass_flags(item, raw)
            if not flags["heartbeat"]:
                reasons.append(f"{item['scenario']} heartbeat budget failed")
            if not flags["rpc"]:
                reasons.append(f"{item['scenario']} RPC budget failed")
        else:
            if not item.get("_heartbeat_passes", item["heartbeat"].get("_passes", True)):
                reasons.append(f"{item['scenario']} heartbeat budget failed")
            if not item.get("_rpc_passes", item["rpc"].get("_passes", True)):
                reasons.append(f"{item['scenario']} RPC budget failed")

    for row in interruptions:
        if row["request_replayed"]:
            reasons.append(f"{row['case']} replayed a request")
        if row["cleanup"] == "failed":
            reasons.append(f"{row['case']} cleanup failed")

    if reasons:
        return "failed", "; ".join(reasons)[:1024]
    if measured == FULL_MEASURED:
        return "passed", "All three load scenarios measured and within budget."
    if measured:
        missing = sorted(FULL_MEASURED - measured)
        if blocked:
            return "incomplete", (
                f"Measured scenarios passed; blocked: {', '.join(sorted(blocked))}.")
        return "incomplete", (
            f"Measured scenarios passed; missing measurements: {', '.join(missing)}.")
    return "failed", "No measured load scenario completed."


class OutcomeValidationFailure:
    """Original evidence for a classification or validation failure."""

    def __init__(self, stage, error, record_before, raw_error=None):
        self.stage = stage
        self.error = error
        self.record_before = record_before
        self.raw_error = raw_error

    def __str__(self):
        return f"{self.stage}: {type(self.error).__name__}: {self.error}"


_EXPECTED_OUTCOME_ERRORS = (AssertionError, HarnessError, json.JSONDecodeError,
                            KeyError, TypeError, ValueError)


def evaluate_isolation_record(record, *, raw_logs=None, host_cleanup_confirmed=True,
                              worker_variant_failed=False, require_raw=True,
                              raw_error=None, primary_failure_failed=False):
    """Classify and validate one record, returning an authoritative outcome tuple.

    The classifier runs inside the same expected-error boundary as validation. Any
    classification/raw-decode or validation failure is returned as ``failed`` with the
    untouched pre-mutation record retained for archiving.
    """
    original = copy.deepcopy(record)
    try:
        outcome, reason = classify_isolation_outcome(
            record["load"], record["interruptions"], raw_logs=raw_logs,
            host_cleanup_confirmed=host_cleanup_confirmed,
            worker_variant_failed=worker_variant_failed,
            primary_failure_failed=primary_failure_failed)
    except _EXPECTED_OUTCOME_ERRORS as error:
        record["budget_outcome"] = "failed"
        return ("failed", f"isolation classification failed: {error}",
                OutcomeValidationFailure("classification", error, original, raw_error))
    record["budget_outcome"] = outcome
    try:
        validate_isolation_run(record, raw_logs=raw_logs, require_raw=require_raw)
    except _EXPECTED_OUTCOME_ERRORS as error:
        record["budget_outcome"] = "failed"
        return ("failed", f"isolation record validation: {error}",
                OutcomeValidationFailure("validation", error, original, raw_error))
    return outcome, reason, None


def validate_raw_load_item(item, raw_bytes):
    """Verify a measured aggregate against the exact raw log bytes it cites.

    The persisted raw format carries the sample arrays, missed/error accounting and
    window parameters. Replay every published aggregate so a stale or substituted
    raw log cannot be paired with a passing item.
    """
    if item.get("status") != "measured":
        raise HarnessError("Only measured load items can be checked against a raw log.")
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode("utf-8")
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise HarnessError("validate_raw_load_item requires the raw log bytes.")
    raw_bytes = bytes(raw_bytes)
    if item.get("evidence_id") != common.sha256_bytes(raw_bytes):
        raise HarnessError("The load item evidence_id does not match the raw log bytes.")
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HarnessError(f"The raw load log is not valid UTF-8 JSON: {error}") from error
    if not isinstance(raw, dict):
        raise HarnessError("The raw load log must be a JSON object.")
    for key in ("heartbeat_samples_seconds", "rpc_samples_seconds", "missed", "errors",
                "target_samples", "interval_ms", "warmup_samples"):
        if key not in raw:
            raise HarnessError(f"The raw load log is missing {key}.")
    if raw["target_samples"] != item["target_samples"] or raw["interval_ms"] != item["interval_ms"]:
        raise HarnessError("The raw window parameters do not match the load item.")
    if item["scenario"] == BULK_SCENARIO:
        validate_bulk_raw(raw)
    elif "rpc_observations" in raw or "heartbeat_observations" in raw:
        validate_timing_window(raw)
    if "timing_diagnostics" in raw or "bridge_observations" in raw:
        if timing_diagnostics(raw) != raw["timing_diagnostics"]:
            raise HarnessError("Timing diagnostics do not replay from the raw observations.")
    missed = raw["missed"]
    errors = raw["errors"]
    if not isinstance(missed, dict) or not isinstance(errors, list):
        raise HarnessError("The raw missed/errors accounting is malformed.")
    for series, key in (("heartbeat", "heartbeat_samples_seconds"),
                        ("rpc", "rpc_samples_seconds")):
        samples = raw[key]
        if not isinstance(samples, list) or not samples:
            raise HarnessError(f"The raw {series} sample array is empty or malformed.")
        for sample in samples:
            if isinstance(sample, bool) or not isinstance(sample, (int, float)):
                raise HarnessError(f"The raw {series} series contains a non-numeric sample.")
            if not math.isfinite(sample) or sample < 0:
                raise HarnessError(f"The raw {series} series contains an invalid duration.")
        if series not in missed or isinstance(missed[series], bool) or not isinstance(missed[series], int):
            raise HarnessError(f"The raw {series} missed count is missing or malformed.")
        record = item[series]
        count = len(samples)
        p50 = nearest_rank_percentile_ms(samples, 50)
        p95 = nearest_rank_percentile_ms(samples, 95)
        maximum = int(math.ceil(max(samples) * 1000.0))
        if record["count"] != count:
            raise HarnessError(f"The {series} count does not match the raw samples.")
        if (record["p50_ms"], record["p95_ms"], record["max_ms"]) != (p50, p95, maximum):
            raise HarnessError(f"The {series} percentiles do not match the raw samples.")
        if record["missed"] != missed[series]:
            raise HarnessError(f"The {series} missed count does not match the raw log.")
        gap_misses = count_missed(samples, item["interval_ms"])
        if series == "heartbeat" and missed[series] != gap_misses:
            raise HarnessError("The heartbeat missed count does not replay from the raw gaps.")
        if series == "rpc" and missed[series] < gap_misses:
            raise HarnessError("The RPC missed count is below the raw gap misses.")
        private_errors = record.get("_errors")
        if private_errors is not None and list(private_errors) != errors:
            raise HarnessError(f"The {series} error accounting does not match the raw log.")
        expected_passes = (count >= item["target_samples"] and missed[series] == 0 and not errors
                           and p95 <= item["p95_budget_ms"] and maximum <= item["max_budget_ms"])
        flag = item.get(f"_{series}_passes")
        if flag is not None and bool(flag) != expected_passes:
            raise HarnessError(f"The {series} pass flag contradicts the raw samples.")
    return item


def raw_pass_flags(item, raw_bytes):
    """Recompute budget pass/fail from raw bytes without trusting stripped private flags."""
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode("utf-8")
    raw = json.loads(bytes(raw_bytes).decode("utf-8"))
    flags = {}
    for series, key in (("heartbeat", "heartbeat_samples_seconds"),
                        ("rpc", "rpc_samples_seconds")):
        samples = raw[key]
        missed = raw["missed"][series]
        errors = raw["errors"]
        flags[series] = (
            len(samples) >= item["target_samples"] and missed == 0 and not errors
            and nearest_rank_percentile_ms(samples, 95) <= item["p95_budget_ms"]
            and int(math.ceil(max(samples) * 1000.0)) <= item["max_budget_ms"])
    return flags


def validate_load_item(item, raw_bytes=None):
    required = ("scenario", "status", "target_samples", "interval_ms", "p95_budget_ms",
                "max_budget_ms", "heartbeat", "rpc", "evidence_id")
    if item["status"] == "blocked":
        assert item["scenario"] == BULK_SCENARIO and item.get("reason"), item
        assert set(item) <= {"scenario", "status", "reason", "_failed"}, item
        if "_failed" in item:
            assert item["_failed"] is True, item
        return item
    for key in required:
        assert key in item, f"load item missing {key}"
    assert item["scenario"] in ("idle", "cooperative_jobs", "bulk_worker"), item
    for series in ("heartbeat", "rpc"):
        value = item[series]
        assert value["p50_ms"] <= value["p95_ms"] <= value["max_ms"], (series, value)
        # A faster host can generate more beats than RPC slots. Only accept
        # the extended count with the full raw window to replay below.
        if series == "rpc" or raw_bytes is None:
            assert value["count"] <= item["target_samples"], (series, value)
        assert len(item["evidence_id"]) == 64 and all(c in "0123456789abcdef" for c in item["evidence_id"])
    if raw_bytes is not None:
        validate_raw_load_item(item, raw_bytes)
    return item


def validate_isolation_run(record, raw_logs=None, require_raw=False):
    """Semantic checks the JSON Schema cannot express across raw evidence and coverage.

    ``raw_logs`` optionally maps ``evidence_id`` to the exact raw log bytes; when provided,
    every measured item is replayed before a ``passed`` outcome can be returned. Production
    callers set ``require_raw=True`` so a stripped published record cannot pass on aggregate
    fields or private flags alone.
    """
    for field in ISOLATION_FIELDS:
        assert field in record, f"isolation record missing {field}"
    assert record["schema_version"] == 1
    assert record["profile_is_private"] is True and record["process_owned_by_test"] is True
    assert 1 <= len(record["load"]) <= 3 and 1 <= len(record["interruptions"]) <= 7
    scenarios = [item["scenario"] for item in record["load"]]
    assert len(scenarios) == len(set(scenarios)), f"duplicate load scenario: {scenarios}"
    recomputed = {}
    for item in record["load"]:
        raw = None
        if item["status"] == "measured":
            if require_raw and raw_logs is None:
                raise HarnessError("Production isolation validation requires raw logs.")
            if raw_logs is not None:
                assert item["evidence_id"] in raw_logs, "measured item has no supplied raw log"
                raw = raw_logs[item["evidence_id"]]
                recomputed[item["evidence_id"]] = raw_pass_flags(item, raw)
                if item["scenario"] == BULK_SCENARIO:
                    owner = json.loads(raw)["activity"]["owner"]
                    if any(owner[key] != record[key] for key in ("instance_id", "session_id")):
                        raise HarnessError("Bulk activity belongs to a different isolation run owner")
        validate_load_item(item, raw)
    cases = [item["case"] for item in record["interruptions"]]
    assert len(cases) == len(set(cases)), f"duplicate interruption case: {cases}"
    for item in record["interruptions"]:
        assert item["case"] in INTERRUPTION_CASES
        assert item["request_replayed"] is False
        assert len(item["evidence_id"]) == 64
    measured = {item["scenario"] for item in record["load"] if item["status"] == "measured"}
    blocked = {item["scenario"] for item in record["load"] if item["status"] == "blocked"}
    outcome = record["budget_outcome"]
    assert outcome in ("passed", "failed", "incomplete")
    expected, expected_reason = classify_isolation_outcome(
        record["load"], record["interruptions"], raw_logs=raw_logs)
    if outcome == "passed":
        assert expected == "passed", (
            f"A passing record contradicts classifier expectations: {expected_reason}")
    elif outcome == "incomplete":
        assert expected == "incomplete", (
            f"An incomplete record contradicts classifier expectations: {expected_reason}")
    else:
        # failed may represent external evidence (host cleanup or worker variants)
        # that the isolation schema cannot encode; it can never become a pass.
        assert outcome == "failed"
    return record


def striped_isolation_record(record):
    """Remove private aggregate-only keys before serializing an isolation run."""
    clean = json.loads(json.dumps(record))
    for item in clean["load"]:
        item.pop("_failed", None)
        if item["status"] == "measured":
            item.pop("_heartbeat_passes", None)
            item.pop("_rpc_passes", None)
            item["heartbeat"].pop("_passes", None)
            item["rpc"].pop("_passes", None)
            item["heartbeat"].pop("_errors", None)
            item["rpc"].pop("_errors", None)
    return clean


def client_timeout_observed(reply):
    """A bridge deadline returns an isError tool result, not a Python exception."""
    if not isinstance(reply, dict) or not reply.get("isError"):
        return False
    text = " ".join(part.get("text", "") for part in (reply.get("content") or [])
                    if isinstance(part, dict)).lower()
    return "timed out" in text or "timeout" in text


@contextmanager
def short_client(binary, spool, timeout_ms=120):
    with runtime.client(binary, spool, ("--timeout-ms", str(timeout_ms))) as mcp:
        yield mcp


def job(mcp, project, source, **options):
    return runtime.launch_job(mcp, project, source, **options)


def wait_job(mcp, project, job_id, state, timeout=SCENARIO_WATCHDOG_SECONDS):
    return runtime.until(lambda: runtime.job_status(mcp, project, job_id, state), timeout)


def write_interruption(evidence, folder, name, payload):
    return common.write_evidence(evidence, f"{folder}/{name}.json", payload, name)


def heartbeat_boundary(path, phase, check, watchdog_seconds=SCENARIO_WATCHDOG_SECONDS):
    """Bind the host sequence to an external monotonic interval without an edit RPC."""
    marker = path.with_name("heartbeat." + phase)
    pattern = marker.name + ".*"
    if any(path.parent.glob(pattern)):
        raise HarnessError("Stale heartbeat acknowledgement")
    started = time.monotonic()
    marker.touch(exist_ok=False)

    def acknowledged():
        check()
        try:
            marker.lstat()
        except FileNotFoundError:
            # The probe renames our empty request, never opens a controller
            # path for writing. A vanished request alone is not evidence.
            replies = list(path.parent.glob(pattern))
            if len(replies) != 1 or not re.fullmatch(
                    re.escape(marker.name) + r"\.[1-9][0-9]*", replies[0].name):
                raise HarnessError("Invalid heartbeat acknowledgement")
            return replies[0]
        return None

    reply, _ = watch_until(acknowledged, watchdog_seconds)
    finished = time.monotonic()
    reply.unlink()
    return int(reply.suffix[1:]), {"started": started, "finished": finished}


def check_measurement_client(mcp):
    if mcp.poisoned:
        raise HarnessError(f"The measurement client stopped: {mcp.poison_reason}")


def measure_scenario(mcp, project, heartbeat_path, scenario, *, session_id=None):
    def check():
        check_measurement_client(mcp)

    first, before = heartbeat_boundary(heartbeat_path, "warmup", check)
    if first <= WARMUP_SAMPLES:
        raise HarnessError("Incomplete heartbeat warmup")
    rpc_observations = []
    rpc_samples, rpc_missed, rpc_errors = measure_rpc(
        lambda: mcp.tool("get_project_details", {"target": project}),
        observations=rpc_observations, check=check)
    # Wait for a beat taken after the last reply, even on a fast host that
    # already supplied 200 gaps. Never infer the end from a buffered prefix.
    last, after = heartbeat_boundary(heartbeat_path, "finish", check)
    timing = {}
    records = read_heartbeat(heartbeat_path, timing=timing, committed=True)
    if len(records) != last or last - first < TARGET_SAMPLES:
        raise HarnessError("Incomplete or replaced heartbeat window")
    heartbeat_records = records[first - 1:]
    heartbeat_samples = [later[1] - earlier[1] for earlier, later in
                         zip(heartbeat_records, heartbeat_records[1:])]
    heartbeat = summarize_series(heartbeat_samples, INTERVAL_MS, TARGET_SAMPLES)
    rpc = summarize_series(rpc_samples, INTERVAL_MS, TARGET_SAMPLES, missed=rpc_missed, errors=rpc_errors)
    raw = {
        "scenario": scenario, "interval_ms": INTERVAL_MS, "target_samples": TARGET_SAMPLES,
        "warmup_samples": WARMUP_SAMPLES,
        "heartbeat_samples_seconds": heartbeat_samples,
        "rpc_samples_seconds": rpc_samples,
        "heartbeat_observations": heartbeat_records,
        "bridge_observations": [timing.get(sequence) for sequence, _ in heartbeat_records[1:]],
        "rpc_observations": rpc_observations,
        "missed": {"heartbeat": heartbeat["missed"], "rpc": rpc["missed"]},
        "errors": rpc_errors,
        "thresholds": {"missed_multiplier": MISSED_MULTIPLIER, "p95_budget_ms": P95_BUDGET_MS,
                       "max_budget_ms": MAX_BUDGET_MS},
        "measured_at_utc": common.utc_now(),
    }
    raw["timing_diagnostics"] = timing_diagnostics(raw)
    if session_id:
        before["host_monotonic"] = heartbeat_records[0][1]
        after["host_monotonic"] = heartbeat_records[-1][1]
        raw["worker_window"] = {"before": before, "after": after}
    return heartbeat, rpc, raw


def verify_measured_item(item, raw):
    """Recompute aggregates from the retained raw samples and require exact agreement."""
    for series, key in (("heartbeat", "heartbeat_samples_seconds"), ("rpc", "rpc_samples_seconds")):
        expected = summarize_series(
            raw[key], item["interval_ms"], item["target_samples"], item["p95_budget_ms"],
            item["max_budget_ms"], missed=item[series]["missed"])
        assert public_series(expected) == item[series], (series, public_series(expected), item[series])
        assert item[series]["missed"] == raw["missed"][series], (series, item[series]["missed"])
        if series == "heartbeat":
            assert item[series]["missed"] == count_missed(raw[key], item["interval_ms"])
    return item


def measured_load_item(evidence, run_id, scenario, heartbeat, rpc, raw, extra=None):
    raw = {**raw, **(extra or {})}
    path = f"isolation/{run_id}/{scenario}.raw.json"
    reference = common.write_evidence(evidence, path, raw, f"Raw monotonic samples for {scenario}")
    item = {
        "scenario": scenario, "status": "measured", "target_samples": TARGET_SAMPLES,
        "interval_ms": INTERVAL_MS, "p95_budget_ms": P95_BUDGET_MS, "max_budget_ms": MAX_BUDGET_MS,
        "heartbeat": public_series(heartbeat), "rpc": public_series(rpc),
        "evidence_id": reference["sha256"],
    }
    verify_measured_item(item, raw)
    # The persisted file is authoritative: verify the digest and recomputed aggregates.
    validate_raw_load_item(item, (Path(evidence) / path).read_bytes())
    # Keep private pass flags only in memory; the serialized item matches the schema.
    item["_heartbeat_passes"] = heartbeat["_passes"]
    item["_rpc_passes"] = rpc["_passes"]
    return item


def blocked_load_item(evidence, run_id, reason, *, failed=False, detail=None):
    common.write_evidence(evidence, f"isolation/{run_id}/{BULK_SCENARIO}.json",
                          {"scenario": BULK_SCENARIO, "reason": reason, "failed": failed,
                           "detail": detail or {}}, "Blocked bulk-worker cell")
    item = {"scenario": BULK_SCENARIO, "status": "blocked", "reason": reason}
    if failed:
        item["_failed"] = True
    return item


def start_cooperative_jobs(mcp, project, count=8):
    identifiers = []
    source = """
        local deadline = reaper.time_precise() + 60
        while reaper.time_precise() < deadline do
            mcp.sleep(0.1, 0.02)
        end
        return 'deadline'
    """
    for _ in range(count):
        identifiers.append(job(mcp, project, source, deadline_seconds=90))
    for identifier in identifiers:
        runtime.until(lambda identifier=identifier: runtime.job_status(
            mcp, project, identifier, "running"))
    return identifiers


def stop_cooperative_jobs(mcp, project, identifiers):
    for identifier in identifiers:
        mcp.tool("cancel_job", {"target": project, "job_id": identifier})
    for identifier in identifiers:
        record = wait_job(mcp, project, identifier, "cancelled")
        assert not record.get("cleanup_error"), record


def create_bulk_fixture(path):
    """Write deterministic PCM with different channel spectra, DC and bin envelopes."""
    samples = array.array("h")
    for frame in range(BULK_RATE):
        phase = 2 * math.pi * frame / BULK_RATE
        envelope = 0.75 + 0.20 * math.sin(3 * phase)
        for channel in range(BULK_CHANNELS):
            amplitude = (0.12 + 0.045 * channel) * envelope
            value = amplitude * math.sin((173 + 37 * channel) * phase) + (channel - 3.5) * 0.007
            samples.append(round(32768 * value))
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as output:
        output.setnchannels(BULK_CHANNELS)
        output.setsampwidth(2)
        output.setframerate(BULK_RATE)
        output.writeframes(samples.tobytes() * BULK_FIXTURE_SECONDS)
    return path


def pcm_waveform_oracle(path):
    """Compute each channel/bin from the original WAV, independently of REAPER and the helper."""
    with wave.open(str(path), "rb") as source:
        assert (source.getnchannels(), source.getsampwidth(), source.getframerate(),
                source.getnframes()) == (BULK_CHANNELS, 2, BULK_RATE, BULK_FIXTURE_SECONDS * BULK_RATE)
        captured = source.readframes(BULK_FRAMES)
    assert len(captured) == BULK_FRAMES * BULK_CHANNELS * 2
    pcm = array.array("h")
    pcm.frombytes(captured)
    if sys.byteorder != "little":
        pcm.byteswap()
    bins = bytearray()
    metrics = []
    for channel in range(BULK_CHANNELS):
        samples = pcm[channel::BULK_CHANNELS]
        peak = max(abs(min(samples)), abs(max(samples))) / 32768
        metrics.append({
            "peak": peak,
            "rms": math.sqrt(sum(sample * sample for sample in samples) / BULK_FRAMES) / 32768,
            "dc_offset": sum(samples) / (BULK_FRAMES * 32768),
            "clipped_samples": sum(abs(sample) == 32768 for sample in samples),
        })
        for bin_index in range(BULK_BINS):
            # The documented bin assignment is floor(frame * bins / frames).
            # Invert that assignment to obtain the original PCM slice independently.
            first = (bin_index * BULK_FRAMES + BULK_BINS - 1) // BULK_BINS
            stop = ((bin_index + 1) * BULK_FRAMES + BULK_BINS - 1) // BULK_BINS
            span = samples[first:stop]
            bins.extend(struct.pack("<ff", min(span) / 32768, max(span) / 32768))
    return bytes(bins), metrics


def decode_wire(node, references=None):
    """Decode the runtime wire-v1 subset needed for an artifact descriptor."""
    references = {} if references is None else references
    kind = node.get("type")
    if kind == "nil":
        return None
    if kind in ("string", "boolean"):
        return node["value"]
    if kind == "integer":
        return int(node["value"])
    if kind == "float":
        return struct.unpack(">d", bytes.fromhex(node["value"]))[0]
    if kind == "bytes":
        return bytes.fromhex(node["value"])
    if kind == "ref":
        return references[node["id"]]
    if kind == "handle":
        return {"handle": node.get("value")}
    if kind == "table":
        table = {}
        references[node["id"]] = table
        for entry in node.get("entries", []):
            table[decode_wire(entry["key"], references)] = decode_wire(entry["value"], references)
        if table and all(isinstance(key, int) for key in table):
            return [table[key] for key in sorted(table)]
        return table
    raise HarnessError(f"Unsupported wire value type: {kind!r}")


def decoded_job_artifact(record):
    if isinstance(record.get("artifact"), dict):
        return record["artifact"]
    for value in record.get("values") or []:
        try:
            decoded = decode_wire(value)
        except (KeyError, TypeError, ValueError, HarnessError):
            continue
        if isinstance(decoded, dict):
            candidate = decoded.get("staged_artifact") or decoded.get("artifact")
            if isinstance(candidate, dict):
                return candidate
    return None


def artifact_export_arguments(project, session_id, revision, source, *,
                              deadline_seconds=ARTIFACT_DEADLINE_SECONDS):
    return {
        "target": project, "expected_session_id": session_id, "expected_revision": revision,
        "request_id": os.urandom(16).hex(), "deadline_seconds": deadline_seconds, "source": source,
    }


def waveform_source(take_guid, *, frames=BULK_FRAMES, channels=BULK_CHANNELS, bins=BULK_BINS):
    return {"kind": "waveform", "source": {"take_guid": take_guid, "origin": "take_accessor_seconds"},
            "start_seconds": 0, "frame_count": frames, "sample_rate_hz": BULK_RATE,
            "channels": channels, "bins": bins}


def artifact_error_code(reply, operation):
    result = reply.get("structuredContent") or {}
    if reply.get("isError") is True and result.get("operation") == operation:
        return (result.get("error") or {}).get("code")
    return None


def poll_artifact_job(mcp, project, session_id, job_id, *states):
    row = mcp.tool("get_job", {"target": project, "job_id": job_id})["job"]
    owner = {**project, "session_id": session_id, "job_id": job_id}
    if any(row.get(key) != value for key, value in owner.items()):
        raise HarnessError("The export job response does not belong to the verified target")
    return row if row["state"] in states else None


def read_artifact_bytes(mcp, project, session_id, artifact):
    arguments = {"target": project, "expected_session_id": session_id,
                 "artifact_id": artifact["artifact_id"]}
    lease = mcp.tool("open_artifact", arguments)
    lease_id = lease["lease_id"]
    leased_arguments = {**arguments, "lease_id": lease_id}
    collected = bytearray()
    ranges = []
    try:
        opened_artifact = lease["artifact"]
        owner = opened_artifact["owner"]
        assert all(owner.get(key) == value for key, value in
                   {**project, "session_id": session_id}.items()), owner
        for key in ("artifact_id", "owner", "byte_count", "sha256", "format"):
            assert opened_artifact[key] == artifact[key], (key, opened_artifact)
        opened_expires = lease["lease_expires_unix_ms"]
        renewed = mcp.tool("renew_artifact", leased_arguments)
        assert renewed["lease_id"] == lease_id, renewed
        renewed_expires = renewed["lease_expires_unix_ms"]
        assert isinstance(renewed_expires, int) and renewed_expires >= opened_expires, renewed

        total = artifact["byte_count"]
        while True:
            offset = len(collected)
            limit = min(65536, max(1, total - offset))
            row = mcp.tool("read_artifact", {
                **leased_arguments, "offset_bytes": offset, "limit_bytes": limit,
            })
            assert (row["artifact_id"], row["offset_bytes"], row["total_bytes"]) == (
                artifact["artifact_id"], offset, total), row
            chunk = bytes.fromhex(row["data_hex"])
            assert (chunk or total == 0) and len(chunk) <= limit and offset + len(chunk) <= total, row
            collected.extend(chunk)
            assert row["eof"] == (len(collected) == total), row
            ranges.append({"offset_bytes": offset, "byte_count": len(chunk), "eof": row["eof"]})
            if row["eof"]:
                break
    finally:
        released = mcp.tool("release_artifact", leased_arguments)
        assert released == {"released": True}, released
    return bytes(collected), {"lease_id": lease_id, "opened_expires_unix_ms": opened_expires,
                              "renewed_expires_unix_ms": renewed_expires,
                              "renew_call": "ok", "ranges": ranges, "released": True}


def compare_waveform(raw, expected, metrics, expected_metrics):
    if len(raw) != len(expected) or len(raw) != BULK_BINS * BULK_CHANNELS * 8:
        raise HarnessError("The observed and expected waveform sizes must match the declared format")
    if not isinstance(metrics, list) or not isinstance(expected_metrics, list) \
            or len(metrics) != BULK_CHANNELS or len(expected_metrics) != BULK_CHANNELS:
        raise HarnessError("The waveform metrics must contain every channel")
    maximums = [0.0] * BULK_CHANNELS
    for index, (observed, wanted) in enumerate(zip(
            struct.iter_unpack("<ff", raw), struct.iter_unpack("<ff", expected), strict=True)):
        channel, bin_index = divmod(index, BULK_BINS)
        if not (all(math.isfinite(value) for value in (*observed, *wanted))
                and observed[0] <= observed[1]):
            raise HarnessError(f"Invalid waveform pair at channel {channel}, bin {bin_index}")
        error = max(abs(actual - oracle) for actual, oracle in zip(observed, wanted, strict=True))
        if error > BULK_PCM_TOLERANCE:
            raise HarnessError(f"Waveform mismatch at channel {channel}, bin {bin_index}: "
                               f"{observed} != PCM {wanted} (absolute tolerance {BULK_PCM_TOLERANCE})")
        maximums[channel] = max(maximums[channel], error)
    for channel, (observed, wanted) in enumerate(zip(metrics, expected_metrics, strict=True)):
        for metric in ("peak", "rms", "dc_offset"):
            if not (math.isfinite(observed[metric]) and math.isfinite(wanted[metric])
                    and math.isclose(observed[metric], wanted[metric], rel_tol=0, abs_tol=BULK_PCM_TOLERANCE)):
                raise HarnessError(f"Waveform channel {channel} {metric} differs from the PCM oracle")
        if observed["clipped_samples"] != wanted["clipped_samples"]:
            raise HarnessError(f"Waveform channel {channel} clipping count differs from the PCM oracle")
    return maximums


def verify_bulk_artifact(mcp, project, session_id, artifact, fixture):
    assert artifact.get("byte_count") == BULK_BINS * BULK_CHANNELS * 8, artifact
    fmt = artifact.get("format") or {}
    assert fmt.get("kind") == "waveform_minmax_f32le", fmt
    assert (fmt.get("frame_count"), fmt.get("sample_rate_hz"), fmt.get("channels"), fmt.get("bins")) == (
        BULK_FRAMES, BULK_RATE, BULK_CHANNELS, BULK_BINS), fmt
    assert fmt.get("signal_stage") == "pre_fx", fmt
    raw, renewal = read_artifact_bytes(mcp, project, session_id, artifact)
    if hashlib.sha256(raw).hexdigest() != artifact["sha256"]:
        raise HarnessError("The leased waveform bytes do not match the published digest")
    expected, expected_metrics = pcm_waveform_oracle(fixture)
    maximums = compare_waveform(raw, expected, fmt["metrics"], expected_metrics)
    return {"artifact_id": artifact["artifact_id"], "byte_count": len(raw),
            "owner": artifact["owner"], "sha256": artifact["sha256"], "bins": BULK_BINS,
            "channels": BULK_CHANNELS, "frame_count": fmt["frame_count"],
            "sample_rate_hz": fmt["sample_rate_hz"], "metrics": fmt["metrics"],
            "waveform_f32le_hex": raw.hex(), "pcm_oracle_f32le_hex": expected.hex(),
            "pcm_oracle_metrics": expected_metrics, "pcm_sha256": common.sha256_file(fixture),
            "absolute_tolerance": BULK_PCM_TOLERANCE, "max_bin_errors_by_channel": maximums,
            "lease": renewal}


def stable_revision(mcp, project, timeout=10):
    """Wait until import/accessor side effects stop changing the project revision."""
    deadline = time.monotonic() + timeout
    last, stable = None, 0
    while time.monotonic() < deadline:
        revision = mcp.tool("get_project_details", {"target": project})["revision"]
        if revision == last:
            stable += 1
            if stable >= 2:
                return revision
        else:
            last, stable = revision, 0
        time.sleep(0.2)
    if last is not None:
        return last
    raise HarnessError("The project revision did not become readable.")


class BulkActivity:
    """Observe the private producer journal and worker protocol on the external monotonic clock."""

    def __init__(self, spool, owner, submitted):
        self.owner = owner
        self.submitted = submitted
        self.events = []
        self.error = None
        self._previous = {}
        self._values = {}
        self._stop = Event()
        job_id = owner["job_id"]
        if not re.fullmatch(owner["instance_id"] + r"-[0-9a-f]{32}", job_id):
            raise HarnessError("The export job ID does not belong to the verified instance")
        instance = spool / "instances" / owner["instance_id"]
        self._job = instance / "jobs" / f"{job_id}.json"
        self._worker = instance / "artifact-workers-v1" / job_id
        self._thread = Thread(target=self._collect, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=SHUTDOWN_GRACE_SECONDS)
        if self._thread.is_alive():
            raise HarnessError("The bulk activity observer did not stop")

    def _record(self, event, window, **data):
        previous = self._values.get(event)
        if previous == data:
            return
        if previous is not None:
            if event not in ("capture_progress", "worker_progress"):
                raise HarnessError(f"The bulk worker changed its {event} record")
            if data["frame_count"] < previous["frame_count"] or (
                    event == "worker_progress" and data["sequence"] <= previous["sequence"]):
                raise HarnessError(f"The bulk worker went backwards in {event}")
        self._values[event] = data
        self.events.append({"event": event, "monotonic": window, **data})

    def _read(self, path, limit):
        started = time.monotonic()
        data = runtime.read_private_control(path, limit)
        observed = time.monotonic()
        before = self._previous.get(path, self.submitted)
        self._previous[path] = started
        return (runtime.read_control_object(data) if data is not None else None), [before, observed]

    def _collect(self):
        try:
            while not self._stop.is_set():
                if self._worker.is_symlink() or self._worker.parent.is_symlink() or self._job.parent.is_symlink():
                    raise HarnessError("The private bulk worker observation path is a link")
                journal, journal_window = self._read(self._job, 2 * 1024 * 1024)
                if journal is not None:
                    if any(journal.get(key) != value for key, value in self.owner.items()):
                        raise HarnessError("The bulk job journal belongs to another owner")
                    if journal.get("message") in ("Capturing pre-FX audio",
                                                   "Waiting for analysis worker acknowledgements",
                                                   "Waiting for the final analysis blocks"):
                        progress = journal.get("progress")
                        if not isinstance(progress, (int, float)) or not 0 <= progress <= 1:
                            raise HarnessError("The bulk job journal has invalid capture progress")
                        count = round(progress * BULK_FRAMES)
                        if count > 0:
                            self._record("capture_progress", journal_window, frame_count=count)
                for event in ("ready", "progress", "sealed", "finished"):
                    control, window = self._read(self._worker / f"{event}.json", 16 * 1024)
                    if control is None:
                        continue
                    if (control.get("owner") != self.owner or control.get("event") != event
                            or control.get("protocol") != 1):
                        raise HarnessError(f"The bulk worker {event} observation is not owner-bound")
                    if event == "progress":
                        frames, sequence = control["frame_count"], control["sequence"]
                        if type(frames) is not int or not 0 <= frames <= BULK_FRAMES \
                                or type(sequence) is not int or sequence < 1:
                            raise HarnessError("The bulk worker progress has invalid counts")
                        self._record("worker_progress", window, frame_count=frames, sequence=sequence)
                    elif event == "sealed":
                        if (control.get("frame_count"), control.get("byte_count")) != (
                                BULK_FRAMES, BULK_FRAMES * BULK_CHANNELS * 8):
                            raise HarnessError("The bulk worker sealed a different capture")
                        self._record("sealed", window, frame_count=control["frame_count"])
                    elif event == "finished":
                        self._record("finished", window, sha256=control["sha256"],
                                     byte_count=control["byte_count"])
                    else:
                        self._record("ready", window)
                if journal is not None and journal["state"] in TERMINAL_JOB_STATES:
                    self._record("terminal", journal_window, state=journal["state"])
                    return
                self._stop.wait(0.01)
        except Exception as error:
            self.error = str(error)

    def started_or_terminal(self):
        if self.error:
            raise HarnessError(self.error)
        # The first observation can span submission through job ID discovery.
        # Wait for a subsequent advance before warmup, keeping both intervals.
        first = None
        for row in self.events:
            if row["event"] == "terminal":
                return True
            if row["event"] == "capture_progress" and row["frame_count"] > 0:
                if first is None:
                    first = row["frame_count"]
                elif row["frame_count"] > first:
                    return True
        return False

    def evidence(self):
        return {"owner": self.owner, "submitted_monotonic": self.submitted,
                "events": list(self.events), "error": self.error}


def validate_bulk_activity(activity, raw):
    """Require positive work on both sides of the samples, with no long idle gap inside."""
    if activity.get("error"):
        raise HarnessError(f"Bulk owner observation failed: {activity['error']}")
    before, after = (raw["worker_window"][key] for key in ("before", "after"))
    start, end = before["started"], after["finished"]
    if start >= end or end - start < (TARGET_SAMPLES - 1) * INTERVAL_MS / 1000:
        raise HarnessError("Bulk measurement was shorter than the scheduled sample window")
    events = activity["events"]
    phases = {}
    work = []
    capture_work = []
    processing_work = []
    previous_capture = previous_processing = previous_sequence = 0
    for row in events:
        earliest, latest = row["monotonic"]
        if not activity["submitted_monotonic"] <= earliest <= latest or not math.isfinite(latest):
            raise HarnessError("Bulk evidence has an invalid monotonic event interval")
        event = row["event"]
        if event == "capture_progress":
            count = row["frame_count"]
            if not previous_capture < count <= BULK_FRAMES:
                raise HarnessError("Bulk capture progress is not increasing")
            previous_capture = count
            work.append((earliest, latest))
            capture_work.append((earliest, latest))
        elif event == "worker_progress":
            count, sequence = row["frame_count"], row["sequence"]
            if not previous_processing <= count <= BULK_FRAMES or sequence <= previous_sequence:
                raise HarnessError("Bulk processing progress is not increasing")
            if count > previous_processing:
                work.append((earliest, latest))
                processing_work.append((earliest, latest))
            previous_processing, previous_sequence = count, sequence
        elif event in ("ready", "sealed", "finished", "terminal") and event not in phases:
            phases[event] = row
        else:
            raise HarnessError(f"Unexpected bulk worker event {event}")
    if set(phases) != {"ready", "sealed", "finished", "terminal"} or not previous_capture \
            or previous_processing != BULK_FRAMES or phases["terminal"]["state"] != "completed":
        raise HarnessError("Bulk evidence lacks verified capture, seal, processing, finish or completion")
    if phases["finished"]["monotonic"][1] <= start:
        raise HarnessError("Bulk worker finished before sampling began")
    for earlier, following in (
            (phases["ready"]["monotonic"], capture_work[0]),
            (capture_work[-1], phases["sealed"]["monotonic"]),
            (phases["sealed"]["monotonic"], processing_work[0]),
            (processing_work[-1], phases["finished"]["monotonic"]),
            (phases["finished"]["monotonic"], phases["terminal"]["monotonic"])):
        if earlier[0] > following[1]:
            raise HarnessError("Bulk capture, seal, processing and finish observations contradict their order")
    # For a changed atomic record the event occurred between the previous read
    # and this read. Only an event whose whole interval is after the sample window
    # proves there was work past its end; an old progress record read late cannot.
    work.sort(key=lambda interval: interval[1])
    prior = [row for row in work if row[1] <= start]
    later = [row for row in work if row[0] >= end]
    if not prior or not later:
        raise HarnessError("Bulk capture/processing activity did not span the measured window")
    relevant = [prior[-1], *(row for row in work if start < row[1] < later[0][1]), later[0]]
    for earlier, following in zip(relevant, relevant[1:]):
        if following[1] - earlier[0] > MAX_BULK_PROGRESS_GAP_SECONDS:
            raise HarnessError("Bulk measurement included an unproven worker activity gap")
    return {
        "capture_interval_monotonic": [list(capture_work[0]), phases["sealed"]["monotonic"]],
        "processing_interval_monotonic": [phases["sealed"]["monotonic"], phases["finished"]["monotonic"]],
    }


def validate_timing_window(raw, start=-math.inf, end=math.inf):
    heartbeat = raw["heartbeat_observations"]
    rpc = raw["rpc_observations"]
    if (len(heartbeat) < TARGET_SAMPLES + 1 or len(rpc) != TARGET_SAMPLES
            or raw["interval_ms"] != INTERVAL_MS or raw["target_samples"] != TARGET_SAMPLES
            or raw["warmup_samples"] != WARMUP_SAMPLES):
        raise HarnessError("Timing evidence does not use the qualification window")
    heartbeat_gaps = []
    for earlier, latter in zip(heartbeat, heartbeat[1:]):
        if latter[0] != earlier[0] + 1 or latter[1] <= earlier[1]:
            raise HarnessError("Heartbeat observations are not consecutive")
        heartbeat_gaps.append(latter[1] - earlier[1])
    rpc_gaps = []
    prior = None
    for observation in rpc:
        if not start <= observation["scheduled"] <= observation["started"] \
                <= observation["finished"] <= end or type(observation["ok"]) is not bool:
            raise HarnessError("RPC observation is outside the measurement bounds")
        if prior is not None and (observation["started"] < prior["finished"] or not math.isclose(
                observation["scheduled"] - prior["scheduled"], INTERVAL_MS / 1000,
                rel_tol=0, abs_tol=0.000001)):
            raise HarnessError("RPC observations do not use one probe at a time on the requested cadence")
        rpc_gaps.append(observation["finished"] - observation["started"])
        prior = observation
    if heartbeat_gaps != raw["heartbeat_samples_seconds"] or rpc_gaps != raw["rpc_samples_seconds"]:
        raise HarnessError("Timestamps do not replay the retained sample arrays")
    if (sum(rpc_sample_missed(sample, INTERVAL_MS) for sample in rpc) != raw["missed"]["rpc"]
            or sum(not sample["ok"] for sample in rpc) != len(raw["errors"])):
        raise HarnessError("RPC slot and error observations do not replay")


def validate_bulk_raw(raw):
    if (raw.get("scenario"), raw["warmup_samples"], raw["target_samples"], raw["interval_ms"]) != (
            BULK_SCENARIO, WARMUP_SAMPLES, TARGET_SAMPLES, INTERVAL_MS):
        raise HarnessError("Bulk evidence does not use the qualification window")
    activity, readback = raw["activity"], raw["readback"]
    owner = activity["owner"]
    if (set(owner) != {"instance_id", "project_id", "session_id", "job_id"}
            or any(not runtime.BRIDGE_ID.fullmatch(owner[key])
                   for key in ("instance_id", "project_id", "session_id"))
            or not re.fullmatch(owner["instance_id"] + r"-[0-9a-f]{32}", owner["job_id"])
            or raw["job_id"] != owner["job_id"] or readback["owner"] != owner):
        raise HarnessError("Bulk evidence does not identify a single verified job owner")
    if raw["activity_intervals"] != validate_bulk_activity(activity, raw):
        raise HarnessError("Bulk activity intervals do not replay from the captured observations")
    before, after = (raw["worker_window"][key] for key in ("before", "after"))
    validate_timing_window(raw, before["finished"], after["started"])
    heartbeat = raw["heartbeat_observations"]
    rpc = raw["rpc_observations"]
    if (not before["host_monotonic"] <= heartbeat[0][1] <= heartbeat[-1][1] <= after["host_monotonic"]
            or not before["started"] <= before["finished"] <= rpc[0]["started"]
            or not rpc[-1]["finished"] <= after["started"] <= after["finished"]):
        raise HarnessError("Bulk sample observations are outside the verified clock boundaries")

    observed = bytes.fromhex(readback["waveform_f32le_hex"])
    expected = bytes.fromhex(readback["pcm_oracle_f32le_hex"])
    finish = next(row for row in activity["events"] if row["event"] == "finished")
    digest = common.sha256_bytes(observed)
    if (readback["artifact_id"] != raw["artifact_id"]
            or (readback["sha256"], readback["byte_count"]) != (digest, len(observed))
            or (finish["sha256"], finish["byte_count"]) != (digest, len(observed))
            or readback["absolute_tolerance"] != BULK_PCM_TOLERANCE):
        raise HarnessError("The bulk readback does not match the verified worker output")
    errors = compare_waveform(observed, expected, readback["metrics"], readback["pcm_oracle_metrics"])
    if errors != readback["max_bin_errors_by_channel"]:
        raise HarnessError("Bulk readback error statistics do not replay")
    lease = readback["lease"]
    offset = 0
    for row in lease["ranges"]:
        if row["offset_bytes"] != offset or not 1 <= row["byte_count"] <= 65536:
            raise HarnessError("The bulk lease did not return contiguous bytes")
        offset += row["byte_count"]
        if row["eof"] != (offset == len(observed)):
            raise HarnessError("The bulk lease reported an incorrect EOF")
    if (offset != len(observed) or lease["renew_call"] != "ok" or lease["released"] is not True
            or lease["opened_expires_unix_ms"] > lease["renewed_expires_unix_ms"]):
        raise HarnessError("The bulk lease readback was incomplete")


def exercise_bulk_worker(mcp, project, first, host, binary, evidence, run_id,
                         watchdog_events=None):
    """Import a 15 s 8-channel take, export its waveform and measure load while active."""
    fixture = host.scratch / "bulk-8ch-16s.wav"
    watchdog_events = [] if watchdog_events is None else watchdog_events
    session_id = first["session_id"]
    context, detail = {}, {}
    activity = None
    final = None
    missing_worker = False

    def setup_and_measure():
        nonlocal activity, final, missing_worker
        create_bulk_fixture(fixture)
        revision = stable_revision(mcp, project)
        imported = mcp.tool("import_audio_item", {
            "target": project, "track_guid": host.ready, "position_seconds": 0,
            "path": str(fixture), "expected_revision": revision,
        })
        take_guid = imported["take"]["take_guid"]
        context.update(take_guid=take_guid, fixture=str(fixture))
        # Let import and lazily built peak state settle, then force one accessor
        # read before the export's strict revision rechecks.
        revision = stable_revision(mcp, project)
        time.sleep(1.0)
        # Force one accessor read (max 512 frames) so lazy source/peak state settles
        # before the exporter takes its own strict revision snapshot.
        mcp.tool("read_audio_samples", {
            "target": project, "take_guid": take_guid, "sample_rate": BULK_RATE,
            "channels": BULK_CHANNELS, "start_seconds": 0, "frames": 512,
            "expected_revision": revision,
        })
        time.sleep(0.5)
        revision = stable_revision(mcp, project)
        arguments = artifact_export_arguments(project, session_id, revision, waveform_source(take_guid))
        detail["request"] = arguments
        submitted = time.monotonic()
        reply = mcp.tool_result("start_artifact_export", arguments)
        if reply.get("isError"):
            detail["export_rejection"] = reply
            missing_worker = artifact_error_code(reply, "start_artifact_export") == "worker_unavailable"
            message = (reply.get("content") or [{}])[0].get("text", "")
            raise HarnessError(f"Bulk waveform admission failed: {message}")
        job_id = reply["structuredContent"]["job_id"]
        owner = {**project, "session_id": session_id, "job_id": job_id}
        activity = BulkActivity(host.spool, owner, submitted)
        activity.start()

        def capture_started_or_terminal():
            check_measurement_client(mcp)
            return activity.started_or_terminal()
        watch_until(capture_started_or_terminal)
        final = poll_artifact_job(mcp, project, session_id, job_id, *TERMINAL_JOB_STATES)
        if final is not None:
            return None
        measured = measure_scenario(mcp, project, host.scratch / "heartbeat.jsonl", BULK_SCENARIO,
                                    session_id=session_id)
        detail["raw_window"] = measured[2]
        return measured

    try:
        measured = run_phase(watchdog_events, BULK_SCENARIO, mcp, setup_and_measure, host=host)
        job_id = activity.owner["job_id"]
        if final is None:
            # The post-window wait can continue during a legitimate long capture.
            # It has a separate bound and never adds time to the measured window.
            remaining = activity.submitted + ARTIFACT_DEADLINE_SECONDS - time.monotonic()
            final = run_phase(
                watchdog_events, "bulk_export_completion", mcp, lambda: runtime.until(
                    lambda: poll_artifact_job(mcp, project, session_id, job_id, *TERMINAL_JOB_STATES),
                    min(remaining, BULK_JOB_TIMEOUT)),
                seconds=min(remaining, BULK_JOB_TIMEOUT), host=host)
        activity.stop()
        detail["job"] = final
        detail["activity"] = activity.evidence()
        if final["state"] != "completed":
            error = final.get("artifact_error") or {}
            code = error.get("code")
            missing_worker = code == "worker_unavailable"
            raise HarnessError(f"Bulk waveform job ended {final['state']}: "
                               f"{code or 'producer_failed'}: {error.get('message') or final.get('error')}")
        if measured is None:
            raise HarnessError("The bulk waveform job completed before the load window")
        heartbeat, rpc, raw = measured
        intervals = validate_bulk_activity(detail["activity"], raw)
        artifact = decoded_job_artifact(final)
        if artifact is None or artifact["owner"] != activity.owner:
            raise HarnessError("The completed bulk export has no descriptor for the verified owner")
        readback = run_phase(watchdog_events, "bulk_artifact_readback", mcp,
                             lambda: verify_bulk_artifact(mcp, project, session_id, artifact, fixture),
                             host=host)
        extra = {
            "job_id": job_id, "artifact_id": artifact["artifact_id"], "readback": readback,
            "activity": detail["activity"], "activity_intervals": intervals,
            "capture_fixture": {"frames": BULK_FRAMES, "rate_hz": BULK_RATE,
                                "channels": BULK_CHANNELS, "bins": BULK_BINS,
                                "source_seconds": BULK_FIXTURE_SECONDS},
        }
        return measured_load_item(evidence, run_id, BULK_SCENARIO, heartbeat, rpc, raw, extra), None, False, context
    except Exception as error:
        if activity is not None:
            activity.stop()
            detail["activity"] = activity.evidence()
        reason = f"{type(error).__name__}: {error}"[:1024]
        common.write_evidence(evidence, f"isolation/{run_id}/{BULK_SCENARIO}-failure.json",
                              {**detail, "reason": reason}, "Bulk waveform qualification failure")
        if isinstance(error, ScenarioTimeout) or (activity is not None and final is None):
            # The host may have unresolved bulk work; do not start other measurements.
            raise
        return None, reason, not missing_worker, context


def exercise_analysis_worker_variants(mcp, project, first, host, evidence, run_id,
                                      bulk_context, provisioned):
    """Qualify worker-enabled and explicit no-helper analysis paths."""
    result = {"available": bool(provisioned and (provisioned["manifest"]).is_file()),
              "cases": [], "failures": []}
    if not bulk_context or not result["available"]:
        result["failures"].append("A provisioned worker and imported fixture are required.")
        reference = common.write_evidence(evidence, f"isolation/{run_id}/worker-variants.json",
                                          result, "Worker-enabled analysis variants")
        result["evidence_id"], result["evidence_path"] = reference["sha256"], reference["path"]
        return result
    take_guid = bulk_context["take_guid"]
    worker_root = (host.spool / "instances" / first["instance_id"] /
                   "artifact-workers-v1")

    def start(frames, channels, **options):
        arguments = {"target": project, "take_guid": take_guid, "sample_rate": 48000,
                     "channels": channels, "start_seconds": 0,
                     "end_seconds": frames / 48000.0, "bins": 8, **options}
        reply = mcp.tool_result("start_audio_analysis", arguments)
        if reply.get("isError"):
            text = (reply.get("content") or [{}])[0].get("text", "")
            return None, text
        return reply["structuredContent"]["job"]["job_id"], None

    def observe(job_id, timeout=BULK_JOB_TIMEOUT):
        seen = set()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            directory = worker_root / job_id
            if directory.is_dir():
                seen.update(path.name for path in directory.iterdir())
            record = mcp.tool("get_job", {"target": project, "job_id": job_id})["job"]
            if record["state"] in ("completed", "failed", "cancelled", "expired",
                                   "lost", "unreachable"):
                return seen, record
            time.sleep(0.02)
        raise HarnessError(f"Analysis job {job_id} did not reach a terminal state.")

    def note(name, record, seen, **extra):
        result["cases"].append({"case": name, "state": record["state"],
                                "error": record.get("error"),
                                "worker_files": sorted(seen),
                                **extra})

    try:
        # At the threshold the legacy inline path remains active; no worker directory.
        job_id, failure = start(65536, 1)
        assert job_id, failure
        seen, record = observe(job_id)
        assert record["state"] == "completed", record
        assert not (worker_root / job_id).exists(), "Legacy threshold job left a worker directory."
        note("threshold_65536", record, seen, legacy_inline=True)
        decoded = decode_wire(record["values"][0]) if record.get("values") else {}
        assert isinstance(decoded, dict) and decoded.get("frames") == 65536, decoded

        # Immediately above the threshold must use the verified worker protocol.
        job_id, failure = start(65537, 1)
        assert job_id, failure
        seen, record = observe(job_id)
        assert record["state"] == "completed", record
        assert "ready.json" in seen and ({"finished.json", "worker.exit"} & seen), seen
        assert not (worker_root / job_id).exists(), "Worker directory survived confirmed exit."
        note("threshold_65537_worker", record, seen, worker_protocol=True)
        decoded = decode_wire(record["values"][0]) if record.get("values") else {}
        assert isinstance(decoded, dict) and decoded.get("frames") == 65537, decoded
    except (AssertionError, HarnessError) as error:
        result["failures"].append(f"worker threshold: {error}"[:1024])

    try:
        # Cancellation must reach a confirmed worker exit, not a synthetic failure.
        job_id, failure = start(15 * 48000, 8)
        assert job_id, failure
        runtime.until(lambda: runtime.job_status(mcp, project, job_id, "running"), 30)
        runtime.until(lambda: (worker_root / job_id / "ready.json").is_file(), 30)
        mcp.tool("cancel_job", {"target": project, "job_id": job_id})
        seen, record = observe(job_id, 60)
        assert record["state"] == "cancelled", record
        assert not record.get("cleanup_error"), record
        assert "ready.json" in seen, seen
        assert not (worker_root / job_id).exists(), "Cancelled worker directory survived."
        note("cancel_worker", record, seen, worker_protocol=True)
    except (AssertionError, HarnessError) as error:
        result["failures"].append(f"worker cancellation: {error}"[:1024])

    try:
        # A project change after capture admission must retain source_changed semantics.
        job_id, failure = start(15 * 48000, 8)
        assert job_id, failure
        runtime.until(lambda: runtime.job_status(mcp, project, job_id, "running"), 30)
        runtime.until(lambda: (worker_root / job_id / "ready.json").is_file(), 30)
        revision = mcp.tool("get_project_details", {"target": project})["revision"]
        mcp.tool("set_project_notes", {"target": project, "expected_revision": revision,
                                       "notes": "worker source change"})
        seen, record = observe(job_id, 60)
        assert record["state"] == "failed", record
        assert "revision" in (record.get("error") or "").lower() or \
            "source" in (record.get("error") or "").lower(), record
        assert not record.get("cleanup_error"), record
        assert "ready.json" in seen, seen
        assert not (worker_root / job_id).exists(), "Source-changed worker directory survived."
        note("source_changed_worker", record, seen, worker_protocol=True)
    except (AssertionError, HarnessError) as error:
        result["failures"].append(f"worker source change: {error}"[:1024])

    # Explicit no-helper compatibility: both boundary and above-threshold
    # start_audio_analysis calls must retain the old cooperative inline result.
    # Only the new typed waveform artifact export may reject worker_unavailable.
    manifest = provisioned["manifest"]
    hidden = manifest.with_name(manifest.name + ".disabled")
    try:
        os.replace(manifest, hidden)
        fallback_results = {}
        for label, frames, expected_frames in (("65536", 65536, 65536),
                                               ("65537", 65537, 65537)):
            job_id, failure = start(frames, 1)
            assert job_id, failure
            seen, record = observe(job_id, 120)
            assert record["state"] == "completed", record
            decoded = decode_wire(record["values"][0]) if record.get("values") else {}
            assert isinstance(decoded, dict), decoded
            assert decoded.get("frames") == expected_frames, decoded
            assert decoded.get("channels") == 1 and decoded.get("signal_stage") == "pre_fx", decoded
            assert isinstance(decoded.get("metrics"), list) and decoded["metrics"], decoded
            assert not (worker_root / job_id).exists(), "Fallback left a worker directory."
            fallback_results[label] = {"frames": decoded.get("frames"),
                                       "channels": decoded.get("channels"),
                                       "signal_stage": decoded.get("signal_stage")}
            note(f"fallback_legacy_{label}", record, seen, legacy_inline=True,
                 worker_hidden=True)
        revision = stable_revision(mcp, project)
        arguments = artifact_export_arguments(
            project, first["session_id"], revision, waveform_source(take_guid, frames=8192, channels=1, bins=8))
        reply = mcp.tool_result("start_artifact_export", arguments)
        typed_job = None
        if reply.get("isError"):
            assert artifact_error_code(reply, "start_artifact_export") == "worker_unavailable", reply
        else:
            typed_job = reply["structuredContent"]["job_id"]
            seen, record = observe(typed_job, 60)
            assert record["state"] == "failed", record
            code = (record.get("artifact_error") or {}).get("code")
            assert code == "worker_unavailable", record
            assert not (worker_root / typed_job).exists(), "Rejected artifact left a worker directory."
        note("fallback_typed_waveform_unavailable", record if typed_job else {"state": "rejected"},
             set(), worker_hidden=True, worker_unavailable=True,
             typed_export_rejected=True, fallback_results=fallback_results)
    except (AssertionError, HarnessError) as error:
        result["failures"].append(f"worker fallback: {error}"[:1024])
    finally:
        if hidden.exists():
            os.replace(hidden, manifest)

    reference = common.write_evidence(evidence, f"isolation/{run_id}/worker-variants.json",
                                      result, "Worker-enabled and explicit fallback analysis variants")
    result["evidence_id"] = reference["sha256"]
    result["evidence_path"] = reference["path"]
    return result


def interruption(evidence, run_id, case, *, client, host, work, cleanup, elapsed_ms, detail):
    payload = {"case": case, "client": client, "host": host, "work": work, "cleanup": cleanup,
               "request_replayed": False, "elapsed_ms": int(elapsed_ms), "detail": detail}
    reference = common.write_evidence(evidence, f"isolation/{run_id}/interruption-{case}.json",
                                      payload, f"Interruption journal for {case}")
    return {"case": case, "client": client, "host": host, "work": work, "cleanup": cleanup,
            "request_replayed": False, "elapsed_ms": int(elapsed_ms),
            "evidence_id": reference["sha256"]}


def exercise_interruptions(binary, spool, mcp, host, project, evidence, run_id, first,
                           watchdog_events=None):
    results = []
    watchdog_events = [] if watchdog_events is None else watchdog_events

    def record(case, **values):
        results.append(interruption(evidence, run_id, case, **values))

    # Cooperative deadline: a repeatedly yielding job expires on its own deadline.
    began = time.monotonic()
    identifier = job(mcp, project, "mcp.sleep(30)", deadline_seconds=0.25)
    expired = wait_job(mcp, project, identifier, "expired", timeout=10)
    record("cooperative_deadline", client="connected", host="responsive", work="expired",
           cleanup="observed" if not expired.get("cleanup_error") else "failed",
           elapsed_ms=(time.monotonic() - began) * 1000, detail={"job_id": identifier})

    # Explicit cancellation and terminal owner-side state.
    began = time.monotonic()
    identifier = job(mcp, project, "mcp.sleep(60, 0.05)")
    runtime.until(lambda: runtime.job_status(mcp, project, identifier, "running"))
    mcp.tool("cancel_job", {"target": project, "job_id": identifier})
    cancelled = wait_job(mcp, project, identifier, "cancelled", timeout=15)
    record("cancel", client="connected", host="responsive", work="cancelled",
           cleanup="observed" if not cancelled.get("cleanup_error") else "failed",
           elapsed_ms=(time.monotonic() - began) * 1000, detail={"job_id": identifier})

    # A client disconnect leaves the job in the journal; a fresh client cancels it.
    began = time.monotonic()
    with runtime.client(binary, spool) as first_client:
        identifier = job(first_client, project, "mcp.sleep(60, 0.05)")
        runtime.until(lambda: runtime.job_status(first_client, project, identifier, "running"))
    with runtime.client(binary, spool) as second:
        resumed = runtime.job_status(second, project, identifier, "running")
        assert resumed, "The disconnected client's job was not recoverable."
        second.tool("cancel_job", {"target": project, "job_id": identifier})
        cancelled = wait_job(second, project, identifier, "cancelled", timeout=15)
    record("disconnect", client="disconnected", host="responsive", work="cancelled",
           cleanup="observed" if not cancelled.get("cleanup_error") else "failed",
           elapsed_ms=(time.monotonic() - began) * 1000, detail={"job_id": identifier})

    # A controlled blocking call outlives a short client deadline and completes exactly once.
    began = time.monotonic()
    key = "isolation-blocked-count"
    source = f"""
        local begun = reaper.time_precise()
        while reaper.time_precise() - begun < 0.5 do end
        local previous = tonumber(reaper.GetExtState('mcp-isolation-test', '{key}')) or 0
        reaper.SetExtState('mcp-isolation-test', '{key}', tostring(previous + 1), false)
        return previous + 1
    """
    timed_out = False
    timed_out_ms = None
    timeout_reply = None
    watchdog_fired = False
    short_watchdog = None
    with short_client(binary, spool, 120) as short:
        short_watchdog = ScenarioWatchdog(
            SCENARIO_WATCHDOG_SECONDS,
            lambda: stop_owned_pair(short, host, "scenario watchdog: blocked_call",
                                    grace_seconds=SHUTDOWN_GRACE_SECONDS))
        short_watchdog.start()
        started = time.monotonic()
        try:
            timeout_reply = short.call("tools/call", {"name": "execute_lua_typed", "arguments": {
                "target": project, "source": source}})
            timed_out_ms = int(round((time.monotonic() - started) * 1000))
            timed_out = client_timeout_observed(timeout_reply)
        except (RuntimeError, TimeoutError):
            timed_out = True
            timed_out_ms = int(round((time.monotonic() - started) * 1000))
        finally:
            watchdog_fired = short_watchdog.fired
            if watchdog_fired:
                short_watchdog.done.wait(timeout=SHUTDOWN_GRACE_SECONDS + 0.5)
            short_watchdog.cancel()
    if watchdog_fired:
        disposition = short_watchdog.disposition or {}
        host_cleanup = (disposition.get("host") or {}).get("cleanup")
        watchdog_events.append({"phase": "blocked_call", "limit_seconds": SCENARIO_WATCHDOG_SECONDS,
                                "grace_seconds": SHUTDOWN_GRACE_SECONDS, "fired": True,
                                "disposition": disposition, "error": short_watchdog.error})
        record("blocked_call", client="timed_out", host="terminated", work="unknown",
               cleanup="observed" if host_cleanup == "confirmed" else "unknown",
               elapsed_ms=(time.monotonic() - began) * 1000,
               detail={"watchdog_fired": True, "watchdog_seconds": SCENARIO_WATCHDOG_SECONDS,
                       "watchdog": disposition, "client_observed_ms": timed_out_ms})
        raise ScenarioTimeout(
            "The blocked-call scenario watchdog stopped the owned client and host; "
            "work outcome is unknown.")
    observed = runtime.execute(mcp, project,
                               "return reaper.GetExtState('mcp-isolation-test', args[1])",
                               [runtime.value("string", key)])["values"]
    assert timed_out, ("The short client did not observe its deadline.", timeout_reply)
    assert timed_out_ms is not None and (timed_out_ms < 5000 or watchdog_fired), timed_out_ms
    assert observed == [runtime.value("string", "1")], observed
    watchdog_events.append({"phase": "blocked_call", "limit_seconds": SCENARIO_WATCHDOG_SECONDS,
                            "fired": watchdog_fired,
                            "disposition": short_watchdog.disposition if short_watchdog else None,
                            "error": short_watchdog.error if short_watchdog else None})
    record("blocked_call", client="timed_out", host="responsive", work="completed",
           cleanup="observed", elapsed_ms=(time.monotonic() - began) * 1000,
           detail={"durable_counter": observed[0], "client_deadline_ms": 120,
                   "client_observed_ms": timed_out_ms, "watchdog_fired": watchdog_fired,
                   "watchdog_seconds": SCENARIO_WATCHDOG_SECONDS,
                   "client_error": bool(timeout_reply and timeout_reply.get("isError"))})

    # Project closure during a managed job must run the finalizer and fail the job.
    began = time.monotonic()
    runtime.execute(mcp, {"instance_id": project["instance_id"]}, "reaper.Main_OnCommand(40859, 0)")
    temporary = next(tab for tab in runtime.projects(mcp, {"instance_id": project["instance_id"]}) if tab["active"])
    temporary_target = {**project, "project_id": temporary["project_id"]}
    identifier = job(mcp, temporary_target, """
        mcp.finally(function()
            reaper.SetExtState('mcp-isolation-test', 'closed-finalizer', 'ran', false)
        end)
        mcp.sleep(60)
    """)
    runtime.until(lambda: runtime.job_status(mcp, temporary_target, identifier, "running"))
    runtime.execute(mcp, temporary_target, "reaper.Main_OnCommand(40860, 0)")
    failed = wait_job(mcp, temporary_target, identifier, "failed", timeout=15)
    finalizer = runtime.execute(mcp, project,
                                "return reaper.GetExtState('mcp-isolation-test', 'closed-finalizer')")["values"]
    record("project_close", client="connected", host="responsive", work="failed",
           cleanup="observed" if not failed.get("cleanup_error") and finalizer == [
               runtime.value("string", "ran")] else "unknown",
           elapsed_ms=(time.monotonic() - began) * 1000, detail={"job_id": identifier})

    # Bridge reload loses the old session's job; a finalizer proves owner-side cleanup.
    began = time.monotonic()
    identifier = job(mcp, project, """
        mcp.finally(function()
            local previous = tonumber(reaper.GetExtState('mcp-isolation-test', 'reload-finalizer')) or 0
            reaper.SetExtState('mcp-isolation-test', 'reload-finalizer', tostring(previous + 1), false)
        end)
        mcp.sleep(60)
    """)
    runtime.until(lambda: runtime.job_status(mcp, project, identifier, "running"))
    loader = host.scratch / "reload-bridge.lua"
    loader.write_text("dofile(" + repr(str(ROOT / "bridge/mcp_reaper_bridge.lua")) + ")\n", encoding="utf-8")
    runtime.execute(mcp, project, """
        local command = reaper.AddRemoveReaScript(true, 0, args[1], true)
        assert(command > 0)
        reaper.Main_OnCommand(command, 0)
    """, [runtime.value("string", str(loader))])
    # Re-resolve the instance after reload without assuming the former project identity.
    def replacement_instance():
        current = runtime.only_instance(mcp)
        return current if current and current["session_id"] != first["session_id"] else None

    replacement = runtime.until(replacement_instance, 15)
    new_instance = {"instance_id": replacement["instance_id"]}
    new_project = {**new_instance, "project_id": runtime.projects(mcp, new_instance)[0]["project_id"]}
    lost = runtime.until(lambda: runtime.job_status(mcp, new_instance, identifier, "lost", "unreachable"), 15)
    finalizer = runtime.execute(mcp, new_project,
                                "return reaper.GetExtState('mcp-isolation-test', 'reload-finalizer')")["values"]
    record("bridge_reload", client="connected", host="responsive",
           work="lost" if lost["state"] == "lost" else "unknown",
           cleanup="observed" if finalizer == [runtime.value("string", "1")] else "unknown",
           elapsed_ms=(time.monotonic() - began) * 1000,
           detail={"job_id": identifier, "old_instance": first["instance_id"]})

    # Abrupt owned-host exit is last: work and native cleanup stay unknown.
    began = time.monotonic()
    identifier = job(mcp, new_project, "mcp.sleep(60)")
    runtime.until(lambda: runtime.job_status(mcp, new_project, identifier, "running"))
    disposition = host.stop(grace_seconds=SHUTDOWN_GRACE_SECONDS)
    record("host_exit", client="connected", host="killed" if disposition["cleanup"] == "confirmed" else "lost",
           work="unknown", cleanup="unknown", elapsed_ms=(time.monotonic() - began) * 1000,
           detail={"job_id": identifier, "process_disposition": disposition})
    return results


def _strict_json(value):
    if isinstance(value, Path):
        raise TypeError(f"Path objects are not JSON-safe provisioning evidence: {value}")
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"Non-string provisioning evidence key: {key!r}")
            result[key] = _strict_json(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_strict_json(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported provisioning evidence value: {type(value).__name__}")


def make_provision_evidence(resource, provisioned):
    """Relative, strictly JSON-safe provisioning report derived from actual D return types."""
    resource = Path(resource).resolve()

    def relative(key):
        value = provisioned.get(key)
        if value is None:
            return None
        path = Path(value).resolve()
        try:
            return path.relative_to(resource).as_posix()
        except ValueError as error:
            raise ValueError(f"Provisioning path escapes the resource: {path}") from error

    companion = provisioned.get("companion") or {}
    installer = {}
    if isinstance(companion, dict):
        for key in ("state", "manifest", "executable", "manifest_sha256",
                    "executable_sha256", "target", "protocol", "bridge_version", "build"):
            if key in companion:
                installer[key] = companion[key]
    identity = runtime.read_build_identity(
        provisioned["worker"], version=provisioned.get("version"),
        target=provisioned.get("target"))
    evidence = {
        "module_dir": relative("module_dir"),
        "manifest": relative("manifest"),
        "worker": relative("worker"),
        "receipt": relative("receipt"),
        "version": str(provisioned.get("version")),
        "target": str(provisioned.get("target")),
        "source_commit": provisioned.get("source_commit"),
        "base_commit": identity["base_commit"],
        "binary_sha256": identity["binary_sha256"],
        "binary_bytes": identity["binary_bytes"],
        "embedded_build_identity": identity["embedded_build_identity"],
        "install_id": provisioned.get("install_id"),
        "resource_identity": provisioned.get("resource_identity"),
        "source_directory_relative": provisioned.get("source_directory_relative"),
        "installer": installer,
    }
    return _strict_json(evidence)


def verify_companion_build(observation, build_identity):
    observed = {**observation["embedded_build_identity"],
                "binary_sha256": observation["binary_sha256"]}
    if observed != build_identity:
        raise HarnessError("The private companion and MCP executable have different build identities")


STARTUP_DIAGNOSTIC_FILES = ("startup.log", "reaper.log", "startup-error",
                            "probe-started", "ready", "bootstrap-started")
def archive_startup_diagnostics(evidence, run_id, resource, folder="startup"):
    """Archive bounded startup diagnostics and explicit missing/unsafe-file state."""
    resource = Path(resource)
    entries = {}
    for name in STARTUP_DIAGNOSTIC_FILES:
        path = resource / name
        info = common.read_bounded_startup_file(path)
        if not info.get("exists"):
            entries[name] = {"exists": False, "bytes": 0,
                             "original_bytes": 0, "retained_bytes": 0}
            continue
        if "unsafe" in info:
            entries[name] = {"exists": True, "unsafe": info["unsafe"],
                             "bytes": info.get("original_bytes", 0),
                             "original_bytes": info.get("original_bytes", 0),
                             "retained_bytes": 0, "truncated": False}
            continue
        try:
            reference = common.write_evidence(
                evidence, f"isolation/{run_id}/{folder}/{name}", info["data"],
                f"Startup diagnostic {name}")
            reference["bytes"] = info["retained_bytes"]
        except Exception as error:
            entries[name] = {"exists": True, "bytes": info["original_bytes"],
                             "original_bytes": info["original_bytes"],
                             "retained_bytes": info["retained_bytes"],
                             "truncated": info["truncated"],
                             "concurrent_change": info["concurrent_change"],
                             "archive_error": f"{type(error).__name__}: {error}"}
            continue
        entries[name] = {
            "exists": True, "bytes": info["original_bytes"],
            "original_bytes": info["original_bytes"],
            "retained_bytes": info["retained_bytes"],
            "truncated": info["truncated"],
            "concurrent_change": info["concurrent_change"],
            "stat_before": info["stat_before"], "stat_after": info["stat_after"],
            "reference": reference,
        }
    summary = common.write_evidence(
        evidence, f"isolation/{run_id}/{folder}/diagnostics.json", entries,
        "Startup diagnostic existence and content references")
    return summary, entries


def verified_startup_target(mcp, host, watchdog_events):
    remaining = host.startup_deadline - time.monotonic()
    if remaining <= 0:
        raise ScenarioTimeout("Startup deadline expired before the MCP target was verified")
    return run_phase(watchdog_events, "mcp_startup_target", mcp,
                     lambda: runtime.verified_mcp_target(mcp, host), seconds=remaining, host=host)


def restart_attempt(evidence, reaper, binary, scratch, run_id, target, first_build_identity,
                    first_native_path, first_state, first_cleanup, *, registration_cleanup=None):
    """Launch a second clean process and archive its own phase/run evidence.

    This distinguishes first-use scanning from a full process restart. It uses a fresh
    private scratch/spool and a separately named native-run record, so it cannot overwrite
    or inherit the first attempt's evidence.
    """
    phases = common.PhaseLog()
    phases.record("prepare", f"clean restart scratch {scratch.name}")
    started = common.utc_now()
    state, cleanup = "failed", "no_process_created"
    reason = "second clean startup did not complete"
    disposition = None
    host_build = "unknown"
    report = None
    identity = None
    profile = None
    build_identity = None
    source_identity = None
    watchdogs = []
    startup_diagnostics = None
    startup_entries = {}
    try:
        build_identity = common.qualification.executable_build_record(binary, target=target)
        if first_build_identity is not None and build_identity != first_build_identity:
            raise HarnessError("The MCP executable changed between the first launch and the restart")
        installed_bridge = scratch / "Scripts" / "mcp-reaper"
        restart_worker = installed_bridge / "bin" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
        source_identity = runtime.read_build_identity(restart_worker, target=target,
                                                      version=build_identity["version"])
        verify_companion_build(source_identity, build_identity)
        with runtime.launch_host(reaper, scratch, scratch / "restart-bridge",
                                 fixtures=(ISOLATION_FIXTURES[1],), grace_seconds=SHUTDOWN_GRACE_SECONDS,
                                 phase_log=phases, preserve_profile=True,
                                  resource_path=scratch,
                                  bridge_source=installed_bridge,
                                  registration_cleanup=registration_cleanup,
                                 startup_timeout=STARTUP_TIMEOUT_SECONDS) as host:
            with runtime.client(binary, host.spool, ("--timeout-ms", str(CLIENT_TIMEOUT_MS)),
                                startup_deadline=host.startup_deadline) as mcp:
                first, project = verified_startup_target(mcp, host, watchdogs)
                identity = host.identity
                host_build = first.get("reaper_version", "unknown")
                phases.record("mcp_ready", f"restart instance {first['instance_id']} "
                                           f"session {first['session_id']} v{host_build}")
                profile = capture_isolation_profile(
                    mcp, binary, build_identity, host, project, evidence, watchdogs)
                phases.record("load", "restart idle load")
                heartbeat, rpc, raw = run_phase(
                    watchdogs, "restart_idle", mcp, lambda: measure_scenario(
                        mcp, project, host.scratch / "heartbeat.jsonl", "idle"), host=host)
                item = measured_load_item(evidence, f"{run_id}-restart", "idle", heartbeat, rpc, raw)
                report = {"attempt": "clean_process_restart", "instance_id": first["instance_id"],
                          "session_id": first["session_id"], "host_build": host_build,
                          "phase_events": phases.events, "idle": item}
                passed = item["_heartbeat_passes"] and item["_rpc_passes"]
                state = "passed" if passed else "failed"
                reason = ("Second clean process startup and idle load passed."
                          if passed else "Second clean process idle load missed its budget.")
            disposition = host.process.disposition or host.stop(grace_seconds=SHUTDOWN_GRACE_SECONDS)
        cleanup = disposition["cleanup"]
        phases.record("cleanup", f"restart cleanup {cleanup} in {disposition['elapsed_ms']} ms")
        if cleanup != "confirmed" and state == "passed":
            state, reason = "failed", "Second clean process cleanup was not confirmed."
    except Exception as error:
        owned = getattr(error, "owned_process", None)
        disposition = owned.disposition if owned is not None else None
        phases.record("cleanup", f"restart aborted: {type(error).__name__}")
        reason = f"{type(error).__name__}: {error}"[:1024]
        state = "failed"
        cleanup = ("confirmed" if disposition and disposition["cleanup"] == "confirmed"
                   else "no_process_created" if disposition is None else "failed")
        try:
            startup_diagnostics, startup_entries = archive_startup_diagnostics(
                evidence, f"{run_id}-restart", scratch)
        except Exception as archive_error:
            startup_entries = {"archive_error": f"{type(archive_error).__name__}: {archive_error}"}
    if report is None:
        report = {"attempt": "clean_process_restart", "reason": reason}
    report["final_phase_events"] = phases.events
    report["process_disposition"] = disposition
    report["startup_diagnostics"] = startup_diagnostics
    report["startup_files"] = startup_entries
    report["startup_identity"] = identity
    report["watchdog_events"] = watchdogs
    report["source_identity"] = source_identity
    report_ref = common.write_evidence(evidence, f"isolation/{run_id}-restart/restart-report.json",
                                       report, "Second clean process startup report")
    restart_log = common.write_evidence(
        evidence, f"isolation/{run_id}-restart/native-run.log",
        reason + "\n" + json.dumps({"startup_diagnostics": startup_diagnostics,
                                     "startup_files": startup_entries,
                                     "source_identity": source_identity},
                                    sort_keys=True) + "\n",
        "Restart reason and startup diagnostics")
    second = common.write_native_run(
        evidence, run_id=f"{run_id}-restart", phases=phases.events, target=target,
        host_build=host_build, state=state, cleanup=cleanup, reason=reason,
        profile_id=profile["profile_id"] if profile else None, build_identity=build_identity,
        attempt="restart", previous_run_id=run_id,
        load_report=report_ref, started_utc=started,
        process_scope=disposition["scope"] if disposition else None, log=restart_log)
    try:
        first_events = json.loads(first_native_path.read_text(encoding="utf-8"))["events"]
        first_reference = common.file_reference(evidence, first_native_path)
    except (OSError, ValueError, KeyError):
        first_events, first_reference = [], None
    comparison = {
        "first_run": first_reference,
        "second_run": common.file_reference(evidence, evidence / f"{run_id}-restart/native-run.json"),
        "first_state": first_state, "second_state": second["state"],
        "first_cleanup": first_cleanup, "second_cleanup": second["cleanup"],
        "first_phases": [event["phase"] for event in first_events],
        "second_phases": [event["phase"] for event in second["events"]],
        "note": "Separate clean private process; restart evidence is not joined to the first load record.",
    }
    common.write_evidence(evidence, f"isolation/{run_id}/startup-comparison.json", comparison,
                          "First and second startup phase comparison")
    return second


def capture_isolation_profile(mcp, binary, build_identity, host, project, evidence, watchdog_events):
    profile = run_phase(
        watchdog_events, "inventory_capture", mcp, lambda: common.associate_qualification_profile(
            mcp, binary, target={"instance_id": project["instance_id"]},
            fixture_paths=ISOLATION_FIXTURES, evidence_dir=evidence,
            spool=host.spool, profile_directory=host.resource_path), host=host)
    if profile is None:
        raise HarnessError("The verified host did not produce a qualification inventory")
    identity = common.qualification.profile_source_identity(
        build_identity, target=profile["target"], version=profile["bridge_version"])
    if profile["source_identity"] != identity:
        raise HarnessError("The qualification profile is bound to a different executable")
    return profile


def native_run(args):
    facts = common.host_facts()
    target = facts["target"]
    run_id = common.default_run_id()
    phases = common.PhaseLog()
    phases.record("prepare", f"target {target or 'unsupported'} private scratch")
    evidence = Path(args.evidence_dir) if args.evidence_dir else None
    reaper = shutil.which(args.reaper)
    binary = args.binary.resolve()
    missing = None
    if target is None:
        missing = f"The current host ({platform.platform()}) is not one of the five named targets."
    elif reaper is None:
        missing = f"REAPER executable not found: {args.reaper}"
    elif not binary.is_file():
        missing = f"Build mcp-reaper first: {binary}"
    if missing:
        if evidence is not None:
            build_identity = None
            if target and binary.is_file():
                try:
                    build_identity = common.qualification.executable_build_record(binary, target=target)
                except common.qualification.QualificationError:
                    pass
            log = common.write_evidence(evidence, f"isolation/{run_id}/prerequisite.log", missing + "\n")
            common.write_native_run(
                evidence, run_id=run_id, phases=phases.events,
                target=target or common.nearest_native_target(facts),
                host_build="unknown", state="blocked", cleanup="no_process_created", reason=missing,
                log=log, started_utc=common.utc_now(), profile_id=None,
                build_identity=build_identity, attempt="main")
            common.write_target_matrix(evidence, target or common.nearest_native_target(facts),
                                       "blocked", missing)
        print(f"Native isolation prerequisite missing: {missing}", file=sys.stderr)
        return 2

    scratch = Path(tempfile.mkdtemp(prefix="mcp-reaper-isolation-"))
    if evidence is None:
        evidence = scratch / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    with ExitStack() as registration_cleanup:
        return native_attempts(
            evidence, reaper, binary, scratch, run_id, target, phases, registration_cleanup)


def native_attempts(evidence, reaper, binary, scratch, run_id, target, phases, registration_cleanup):
    spool = scratch / "bridge"
    started_utc = common.utc_now()
    profile = None
    build_identity = None
    disposition = None
    load = []
    interruptions = []
    first = {}
    worker_variant_failed = False
    variants = None
    watchdog_events = []
    raw_logs = {}
    raw_error = None
    host_confirmed = False
    primary_failure = None
    primary_reason = None
    primary_failure_evidence = None
    startup_diagnostics = None
    startup_entries = {}
    provision_evidence = None
    startup_identity = None
    host = None
    host_created = False
    budget_outcome = "incomplete"
    reason = "native isolation run did not complete"
    try:
        resource = scratch / "host"
        build_identity = common.qualification.executable_build_record(binary, target=target)
        provisioned = runtime.provision_private_bridge(resource, binary=binary)
        provision_evidence = make_provision_evidence(resource, provisioned)
        verify_companion_build(provision_evidence, build_identity)
        with runtime.launch_host(reaper, resource, spool,
                                  fixtures=(ISOLATION_FIXTURES[1],),
                                 grace_seconds=SHUTDOWN_GRACE_SECONDS, phase_log=phases,
                                  startup_timeout=STARTUP_TIMEOUT_SECONDS,
                                  resource_path=resource,
                                  registration_cleanup=registration_cleanup,
                                  bridge_source=provisioned["module_dir"]) as host:
            with runtime.client(binary, host.spool, ("--timeout-ms", str(CLIENT_TIMEOUT_MS)),
                                startup_deadline=host.startup_deadline) as mcp:
                first, project = verified_startup_target(mcp, host, watchdog_events)
                startup_identity = host.identity
                phases.record("mcp_ready", f"instance {first['instance_id']} session {first['session_id']} v{first['reaper_version']}")
                profile = capture_isolation_profile(
                    mcp, binary, build_identity, host, project, evidence, watchdog_events)
                phases.record("load", "isolated load and interruption scenarios")

                # Idle cell.
                heartbeat_path = host.scratch / "heartbeat.jsonl"
                heartbeat, rpc, raw = run_phase(
                    watchdog_events, "idle", mcp,
                    lambda: measure_scenario(mcp, project, heartbeat_path, "idle"),
                    host=host)
                load.append(measured_load_item(evidence, run_id, "idle", heartbeat, rpc, raw))

                # Eight cooperative jobs cell with a fresh window.
                def cooperative_load():
                    identifiers = start_cooperative_jobs(mcp, project)
                    try:
                        return measure_scenario(mcp, project, heartbeat_path, "cooperative_jobs")
                    finally:
                        stop_cooperative_jobs(mcp, project, identifiers)
                heartbeat, rpc, raw = run_phase(
                    watchdog_events, "cooperative_jobs", mcp, cooperative_load, host=host)
                load.append(measured_load_item(evidence, run_id, "cooperative_jobs", heartbeat, rpc, raw))

                bulk_item, bulk_reason, bulk_failed, bulk_context = exercise_bulk_worker(
                    mcp, project, first, host, binary, evidence, run_id,
                    watchdog_events=watchdog_events)
                if bulk_item is not None:
                    load.append(bulk_item)
                else:
                    assert bulk_reason
                    load.append(blocked_load_item(evidence, run_id, bulk_reason,
                                                  failed=bulk_failed,
                                                  detail={"cell": BULK_SCENARIO}))
                variants = exercise_analysis_worker_variants(
                    mcp, project, first, host, evidence, run_id, bulk_context, provisioned)
                worker_variant_failed = bool(variants["failures"])

                interruptions = exercise_interruptions(
                    binary, spool, mcp, host, project, evidence, run_id, first,
                    watchdog_events=watchdog_events)
            disposition = host.process.disposition or host.process.terminate(grace_seconds=SHUTDOWN_GRACE_SECONDS)
        phases.record("cleanup", f"owned process cleanup {disposition['cleanup']} in {disposition['elapsed_ms']} ms")
        raw_logs = {}
        raw_error = None
        for item in load:
            if item["status"] != "measured":
                continue
            raw_path = Path(evidence) / "isolation" / run_id / f"{item['scenario']}.raw.json"
            try:
                raw_bytes = raw_path.read_bytes()
                if common.sha256_bytes(raw_bytes) != item["evidence_id"]:
                    raise HarnessError(
                        f"Raw evidence digest changed before production validation: {raw_path}")
                raw_logs[item["evidence_id"]] = raw_bytes
            except (OSError, HarnessError) as error:
                raw_error = f"{type(error).__name__}: {error}"
                break
        host_confirmed = bool(disposition and disposition["cleanup"] == "confirmed")
    except Exception as error:
        owned = getattr(error, "owned_process", None)
        disposition = owned.disposition if owned is not None else None
        retained_host = locals().get("host")
        host_created = retained_host is not None or owned is not None
        if disposition is None and retained_host is not None:
            retained_process = getattr(retained_host, "process", None)
            disposition = (retained_process.disposition
                           if retained_process is not None else None)
        host_confirmed = bool(disposition and disposition.get("cleanup") == "confirmed")
        primary_phase = phases.last_phase
        primary_reason = (f"{type(error).__name__}: {error} "
                          f"(phase {primary_phase})")[:1024]
        startup_resource = locals().get("resource", scratch / "host")
        try:
            startup_diagnostics, startup_entries = archive_startup_diagnostics(
                evidence, run_id, startup_resource)
        except Exception as archive_error:
            startup_diagnostics = None
            startup_entries = {"archive_error": f"{type(archive_error).__name__}: {archive_error}"}
        primary_failure = _strict_json({
            "stage": "native_run",
            "phase": primary_phase,
            "exception_type": type(error).__name__,
            "message": str(error),
            "traceback": traceback.format_exc(),
            "owned_process_disposition": disposition,
            "cleanup_state": (
                "confirmed" if disposition and disposition.get("cleanup") == "confirmed"
                else "no_process_created" if disposition is None else "failed"),
            "host_created": host_created,
            "startup_diagnostics": startup_diagnostics,
            "startup_files": startup_entries,
        })
        try:
            reference = common.write_evidence(
                evidence, f"isolation/{run_id}/primary-failure.json", primary_failure,
                "Original native-run primary failure before classifier evaluation")
            primary_failure_evidence = reference
        except Exception as archive_error:
            primary_failure["archive_error"] = f"{type(archive_error).__name__}: {archive_error}"
        phases.record("cleanup", f"run aborted: {type(error).__name__} at {primary_phase}")
        reason = primary_reason
        budget_outcome = "failed"

    if provision_evidence is not None:
        common.write_evidence(evidence, f"isolation/{run_id}/provision.json", provision_evidence,
                              "Private copied bridge and verified companion provision")
    # A failure before the host was created still needs a bounded record.
    if not load:
        load = [blocked_load_item(evidence, run_id, "No load window ran.")]
    if not interruptions:
        interruptions = [interruption(evidence, run_id, "blocked_call", client="disconnected",
                                      host="lost", work="unknown", cleanup="unknown", elapsed_ms=0,
                                      detail={"reason": reason})]
    watchdog_ref = common.write_evidence(
        evidence, f"isolation/{run_id}/watchdogs.json",
        {"watchdog_ms": SCENARIO_WATCHDOG_SECONDS * 1000,
         "shutdown_grace_ms": int(SHUTDOWN_GRACE_SECONDS * 1000),
         "events": watchdog_events}, "RT-04 independent scenario watchdog evidence")

    isolation_path = None
    isolation_validated = False
    if profile is None:
        budget_outcome, reason = classify_isolation_outcome(
            load, interruptions, raw_logs=raw_logs, host_cleanup_confirmed=host_confirmed,
            primary_failure_failed=primary_failure is not None)
    else:
        # The profile and process assertions describe the verified two-stage
        # startup handshake. Pre-handshake failures have only native-run evidence.
        isolation = {
            "schema_version": 1, "profile_id": profile["profile_id"],
            "inventory_revision": profile["inventory_revision"],
            "run_id": run_id, "instance_id": startup_identity["instance_id"],
            "session_id": startup_identity["session_id"],
            "profile_is_private": True, "process_owned_by_test": True,
            "watchdog_ms": SCENARIO_WATCHDOG_SECONDS * 1000,
            "shutdown_grace_ms": int(SHUTDOWN_GRACE_SECONDS * 1000),
            "load": load, "interruptions": interruptions, "budget_outcome": budget_outcome,
        }
        authoritative_outcome, reason, validation_failure = evaluate_isolation_record(
            isolation, raw_logs=raw_logs, host_cleanup_confirmed=host_confirmed,
            worker_variant_failed=worker_variant_failed, require_raw=True,
            raw_error=raw_error, primary_failure_failed=primary_failure is not None)
        budget_outcome = authoritative_outcome
    if profile is not None and validation_failure is not None:
        failure_ref = common.write_evidence(
            evidence, f"isolation/{run_id}/validation-failure.json", {
                "stage": validation_failure.stage,
                "error": str(validation_failure),
                "raw_error": validation_failure.raw_error,
                "record_before_repair": validation_failure.record_before,
                "raw_references": [
                    {"scenario": item["scenario"], "evidence_id": item["evidence_id"]}
                    for item in load if item["status"] == "measured"],
            }, "Isolation record validation failure before publication")
        isolation_path = failure_ref
    elif profile is not None:
        clean_isolation = striped_isolation_record(isolation)
        candidate = common.write_evidence(
            evidence, f"isolation/{run_id}/isolation-candidate.json", clean_isolation,
            "RT-04 isolation candidate")
        published = json.loads(
            (Path(evidence) / candidate["path"]).read_text(encoding="utf-8"))
        # Published validation is validation-only. It uses the same immutable
        # external-failure context and may never upgrade the authoritative outcome.
        published_outcome, published_reason, published_failure = evaluate_isolation_record(
            published, raw_logs=raw_logs, host_cleanup_confirmed=host_confirmed,
            worker_variant_failed=worker_variant_failed, require_raw=True,
            raw_error=raw_error, primary_failure_failed=primary_failure is not None)
        if published_failure is not None:
            validation_failure = published_failure
        elif (published_outcome != authoritative_outcome
              or published.get("budget_outcome") != authoritative_outcome):
            validation_failure = OutcomeValidationFailure(
                "outcome-mismatch",
                f"serialized outcome {published.get('budget_outcome')!r} / "
                f"classified {published_outcome!r} != authoritative {authoritative_outcome!r}",
                copy.deepcopy(published), raw_error)
        if validation_failure is not None:
            failure_ref = common.write_evidence(
                evidence, f"isolation/{run_id}/published-validation-failure.json", {
                    "stage": validation_failure.stage,
                    "error": str(validation_failure),
                    "raw_error": validation_failure.raw_error,
                    "record_before_repair": validation_failure.record_before,
                    "raw_references": [
                        {"scenario": item["scenario"], "evidence_id": item["evidence_id"]}
                        for item in load if item["status"] == "measured"],
                }, "Published isolation record validation failure")
            budget_outcome = "failed"
            reason = f"published isolation validation failed: {validation_failure}"
            isolation_path = failure_ref
        else:
            final_path = Path(evidence) / "isolation" / run_id / "isolation-run.json"
            os.replace(Path(evidence) / candidate["path"], final_path)
            isolation_path = {
                "path": final_path.relative_to(evidence).as_posix(),
                "sha256": common.sha256_file(final_path),
                "description": "RT-04 isolation run",
            }
            budget_outcome = authoritative_outcome
            isolation_validated = True
    classification_reason = reason
    if primary_reason is not None:
        reason = primary_reason
    report = {
        "run_id": run_id, "target": target, "profile_id": profile["profile_id"] if profile else None,
        "process_scope": disposition["scope"] if disposition else None,
        "process_disposition": disposition, "isolation_record": isolation_path,
        "isolation_validated": isolation_validated,
        "budget_outcome": budget_outcome, "reason": reason,
        "classification_reason": classification_reason,
        "primary_failure": primary_failure,
        "primary_failure_evidence": primary_failure_evidence,
        "startup_diagnostics": startup_diagnostics,
        "startup_files": startup_entries,
        "startup_identity": startup_identity,
        "source_identity": provision_evidence,
        "worker_variants": variants, "watchdogs": watchdog_ref,
        "raw_samples": [item.get("evidence_id") for item in load
                        if item["status"] == "measured"],
    }
    report_ref = common.write_evidence(evidence, f"isolation/{run_id}/load-report.json", report,
                                       "RT-04 load and cleanup report")
    # A missing ART-03 bulk-worker cell is not a pass: report the target as blocked
    # (and exit 2) while retaining the measured idle/cooperative results.
    if budget_outcome == "passed":
        state = "passed"
    elif budget_outcome == "failed":
        state = "failed"
    else:
        state = "blocked"
    cleanup = "confirmed" if disposition and disposition["cleanup"] == "confirmed" else (
        "failed" if host_created or disposition is not None else "no_process_created")
    log_parts = [reason]
    if primary_failure is not None:
        log_parts.extend(["", "PRIMARY FAILURE", json.dumps(primary_failure, sort_keys=True)])
    if startup_diagnostics is not None:
        log_parts.extend(["", "STARTUP DIAGNOSTICS", json.dumps(startup_diagnostics, sort_keys=True)])
    if provision_evidence is not None:
        log_parts.extend(["", "SOURCE IDENTITY",
                          json.dumps(provision_evidence.get("embedded_build_identity"),
                                     sort_keys=True),
                          "BINARY SHA256 " + str(provision_evidence.get("binary_sha256"))])
    native_log = common.write_evidence(
        evidence, f"isolation/{run_id}/native-run.log", "\n".join(log_parts) + "\n",
        "Native run reason, primary failure and startup diagnostics")
    native = common.write_native_run(
        evidence, run_id=run_id, phases=phases.events, target=target,
        host_build=first.get("reaper_version", "unknown"),
        state=state, cleanup=cleanup, reason=reason, profile_id=profile["profile_id"] if profile else None,
        build_identity=build_identity, attempt="main",
        load_report=report_ref, started_utc=started_utc,
        process_scope=disposition["scope"] if disposition else None,
        log=native_log)
    first_native_path = evidence / run_id / "native-run.json"
    # Let the OS settle after the forced host exit, then reopen the same verified
    # private resource directory in a new process (a full process restart).
    time.sleep(0.5)
    try:
        restart = restart_attempt(
            evidence, reaper, binary, scratch / "host", run_id, target, build_identity,
            first_native_path, native["state"], native["cleanup"],
            registration_cleanup=registration_cleanup)
    except Exception as error:
        # The first attempt's evidence is already archived; never lose it because the
        # diagnostic restart could not record its own attempt.
        restart = {"state": "failed", "cleanup": "no_process_created",
                   "reason": f"restart evidence failed: {type(error).__name__}: {error}"[:1024]}
    if native["state"] == "passed" and restart["state"] == "passed":
        combined = "passed"
    elif native["state"] == "failed" or restart["state"] == "failed":
        combined = "failed"
    else:
        combined = "blocked"
    common.write_target_matrix(
        evidence, target, combined,
        f"first: {native['reason'][:400]}; restart: {restart['reason'][:300]}")
    print(json.dumps({"run_id": run_id, "state": native["state"], "budget_outcome": budget_outcome,
                      "cleanup": cleanup, "restart_state": restart["state"],
                      "restart_cleanup": restart["cleanup"],
                      "target_outcome": combined,
                      "native_run": str(first_native_path),
                      "restart_run": str(evidence / f"{run_id}-restart/native-run.json")},
                     sort_keys=True))
    if combined == "passed":
        return 0
    return 1 if combined == "failed" else 2


def _python_executable():
    """Return an interpreter that does not re-launch itself on Windows.

    A venv ``python.exe`` on Windows is a launcher that spawns the base
    interpreter as a child.  Tests that own the returned PID must execute the
    base interpreter directly.
    """
    if os.name == "nt":
        return getattr(sys, "_base_executable", None) or sys.executable
    return sys.executable


def private_provisioning_blocker(binary, installer):
    """Return a missing prerequisite; let corrupt embedded identities fail."""
    try:
        data = binary.read_bytes()
    except FileNotFoundError:
        return "selected binary is missing"
    if installer.BUILD_IDENTITY_MARKER not in data:
        return "embedded build identity is absent"
    identity = installer.extract_build_identity(data)
    if common.host_target() is None:
        return "host has no installer target"
    current_source = installer.source_provenance.canonical_source_digest(ROOT)
    if identity["source"]["sha256"] != current_source:
        return "selected binary source identity does not match the current source tree"
    return None


def self_test_route_log(scratch):
    coverage_path = scratch / "coverage.jsonl"
    os.environ["MCP_REAPER_COVERAGE_FILE"] = str(coverage_path)

    class OfflineMcp(common.Mcp):
        def __init__(self):
            pass

        def call(self, method, params=None):
            return {"structuredContent": {"job_id": "a" * 32 + "-" + "b" * 32}}

    mcp = OfflineMcp()
    result = mcp.tool_result("start_artifact_export", {})
    assert result["structuredContent"]["job_id"].endswith("-" + "b" * 32)
    assert json.loads(coverage_path.read_text(encoding="utf-8").splitlines()[0]) == {
        "tool": "start_artifact_export"}
    malformed_coverage = scratch / "coverage-malformed.jsonl"
    os.environ["MCP_REAPER_COVERAGE_FILE"] = str(malformed_coverage)

    class MalformedMcp(common.Mcp):
        def __init__(self):
            pass

        def call(self, method, params=None):
            return {"structuredContent": {}}

    try:
        MalformedMcp().tool_result("start_artifact_export", {})
    except common.McpProtocolError:
        pass
    else:
        raise AssertionError("A malformed successful tool payload earned coverage.")
    assert not malformed_coverage.exists() or malformed_coverage.stat().st_size == 0

    class TooManyPropertiesMcp(common.Mcp):
        def __init__(self):
            pass

        def call(self, method, params=None):
            return {"structuredContent": {
                "status": "ok", "started": True,
                "values": [{f"k{index}": index for index in range(4097)}],
                "log": "", "log_truncated": False}}

    try:
        TooManyPropertiesMcp().tool_result("execute_lua", {})
    except common.McpProtocolError:
        pass
    else:
        raise AssertionError("A maxProperties-invalid execute_lua payload earned coverage.")
    assert not malformed_coverage.exists() or malformed_coverage.stat().st_size == 0
    os.environ.pop("MCP_REAPER_COVERAGE_FILE", None)

    def rejects(schema, value):
        try:
            common._validate_tool_schema(value, schema, schema)
        except AssertionError:
            return True
        return False

    assert rejects({"type": "object", "properties": {"x": {"const": False}},
                    "required": ["x"]}, {"x": 0})
    assert not rejects({"type": "object", "properties": {"x": {"const": False}},
                        "required": ["x"]}, {"x": False})
    assert rejects({"type": "array", "uniqueItems": True}, [1, 1])
    assert rejects({"type": "object", "properties": {"x": {}},
                    "if": {"required": ["kind"], "properties": {"kind": {"const": "a"}}},
                    "then": {"required": ["a"]}}, {"kind": "a"})
    assert rejects({"type": "object", "not": {"required": ["x"]}}, {"x": 1})
    assert rejects({"$defs": {"base": {"type": "object", "required": ["x"]}},
                    "$ref": "#/$defs/base", "required": ["y"]}, {"x": 1})


def self_test_heartbeat_probe(lua, scratch, mode):
    scratch.mkdir()
    result = subprocess.run(
        [lua, str(ROOT / "tests/fixtures/isolation-timing.lua"), str(ROOT), mode],
        env={**os.environ, "MCP_REAPER_PROBE_DIR": str(scratch), "MCP_REAPER_BRIDGE_DIR": str(scratch)},
        capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    rows = read_heartbeat(scratch / "heartbeat.jsonl", committed=True)
    assert len(rows) == 444 and rows[20][1] - rows[19][1] > 0.6
    assert rows[242][1] - rows[241][1] > 0.6
    second = heartbeat_window(scratch / "heartbeat.jsonl", 242, TARGET_SAMPLES, 1)
    assert summarize_series(second, INTERVAL_MS, TARGET_SAMPLES)["_passes"]
    records = rows[WARMUP_SAMPLES:222]
    gaps = [later[1] - earlier[1] for earlier, later in zip(records, records[1:])]
    assert summarize_series(gaps[:-1], INTERVAL_MS, TARGET_SAMPLES)["_passes"]
    assert count_missed(gaps, INTERVAL_MS) == 1
    assert not summarize_series(gaps, INTERVAL_MS, TARGET_SAMPLES)["_passes"]
    timing = {}
    assert heartbeat_window_records(
        scratch / "heartbeat.jsonl", WARMUP_SAMPLES, TARGET_SAMPLES, 1, end_sequence=222, timing=timing) == records
    assert timing[4] == {"polls": 1, "poll_seconds": 0.005, "tick_seconds": 0.002,
                         "attempts": 1, "dispatch_seconds": 0.003, "probe_seconds": 0}
    assert timing[21]["probe_seconds"] == 0.6
    assert timing[222]["poll_seconds"] == 0.002


def self_test(native_binary):
    """Deterministic offline coverage for the watchdog, percentiles and record validators."""
    results = []
    fixture = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c",
    "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(120)
"""
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-isolation-offline-") as temporary:
        scratch = Path(temporary)
        lua = (os.environ.get("MCP_REAPER_LUA") or shutil.which("lua5.4")
               or shutil.which("lua"))
        heartbeat_probe_skipped = not lua
        if lua:
            for mode in ("sync", "async"):
                self_test_heartbeat_probe(lua, scratch / mode, mode)
            results.append("bounded request scans, reply ordering and heartbeat stall detection")
        pid_file = scratch / "child.pid"
        with common.run_process([_python_executable(), "-c", fixture, str(pid_file)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                grace_seconds=0.2) as fixture_process:
            watch_until(lambda: pid_file.is_file() and pid_file.read_text().strip(), 5)
            child_pid = int(pid_file.read_text().strip())
            assert fixture_process.verify_owned()
            disposition = fixture_process.terminate(grace_seconds=0.2)
            assert disposition["cleanup"] == "confirmed", disposition
            if os.name == "nt":
                # Job cleanup is only confirmed after the whole tree is gone.
                assert disposition["scope"] == "windows_job_object", disposition
                assert disposition["term_sent"] or disposition["kill_sent"], disposition
                assert not _pid_alive(child_pid), disposition
            else:
                assert disposition["kill_sent"], disposition
                watch_until(lambda: not _pid_alive(child_pid), 3)
        # A leader that exits while a child remains must still resolve the owned group,
        # rather than reporting success solely because the direct child was reaped.
        orphan_fixture = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(0.05)
"""
        orphan_file = scratch / "orphan.pid"
        with common.run_process([_python_executable(), "-c", orphan_fixture, str(orphan_file)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                grace_seconds=0.2) as orphan_process:
            watch_until(lambda: orphan_file.is_file() and orphan_file.read_text().strip(), 5)
            orphan_child = int(orphan_file.read_text().strip())
            watch_until(lambda: orphan_process.poll() is not None, 3)
            if os.name == "nt":
                assert _pid_alive(orphan_child), "orphan fixture exited before termination"
            orphan_disposition = orphan_process.terminate(grace_seconds=0.2)
            assert orphan_disposition["cleanup"] == "confirmed", orphan_disposition
            if os.name == "nt":
                assert not _pid_alive(orphan_child), orphan_disposition
            else:
                watch_until(lambda: not _pid_alive(orphan_child), 3)
        if os.name == "posix":
            rows = common._posix_process_rows()
            assert rows is not None and os.getpid() in rows, "macOS/POSIX process identity is unavailable"
            assert rows[os.getpid()]["pgid"] == os.getpgid(os.getpid())
            assert os.getsid(os.getpid()) == os.getsid(0)
        results.append("owned process group and descendants cleaned")

        try:
            watch_until(lambda: False, 0.15)
        except ScenarioTimeout as timeout:
            assert "0.15" in str(timeout), timeout
        else:
            raise AssertionError("The scenario watchdog did not expire.")
        fired = Event()
        watchdog = ScenarioWatchdog(0.05, fired.set)
        watchdog.start()
        assert fired.wait(1.0), "The independent watchdog thread did not fire."
        watchdog.cancel()
        assert watchdog.fired
        try:
            watchdog.check()
        except ScenarioTimeout:
            pass
        else:
            raise AssertionError("The fired watchdog did not report a timeout.")
        if os.name == "posix":
            events = []
            with common.run_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    grace_seconds=0.2) as client_process, common.run_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    grace_seconds=0.2) as host_process, common.run_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    grace_seconds=0.2) as decoy_process:
                class FakeHost:
                    def __init__(self, process):
                        self.process = process

                    def stop(self, grace_seconds=0.2):
                        return self.process.terminate(grace_seconds=grace_seconds)

                blocked_mcp = common.Mcp(client_process)
                started = time.monotonic()
                try:
                    run_phase(
                        events, "watchdog-pair", blocked_mcp,
                        lambda: blocked_mcp.call("blocked-send", {"blob": "x" * (512 * 1024)}),
                        seconds=0.1, host=FakeHost(host_process), grace_seconds=0.2)
                except ScenarioTimeout:
                    pass
                else:
                    raise AssertionError("The two-owned-process watchdog did not expire.")
                elapsed = time.monotonic() - started
                assert elapsed < 1.0, elapsed
                assert client_process.poll() is not None, "Owned MCP client survived watchdog stop."
                assert host_process.poll() is not None, "Owned REAPER host survived watchdog stop."
                assert decoy_process.poll() is None, "Decoy in another owned group was signalled."
                assert events and events[-1]["fired"], events
                host_disposition = (events[-1]["disposition"] or {}).get("host") or {}
                assert host_disposition.get("cleanup") == "confirmed", (host_disposition, events[-1])
                assert (events[-1]["disposition"] or {}).get("elapsed_ms", 9999) < 1000, events[-1]
        results.append("external scenario watchdog")

        assert nearest_rank_percentile_ms([0.010, 0.020, 0.030], 50) == 20
        assert nearest_rank_percentile_ms([0.010, 0.020, 0.030], 95) == 30
        assert nearest_rank_percentile_ms([0.0004], 100) == 1
        assert count_missed([0.050, 0.060, 0.200], 50) == 1
        series = summarize_series([0.050] * 200, 50, 200)
        assert series["_passes"] and series["p50_ms"] == 50 and series["max_ms"] == 50
        assert not summarize_series([0.050] * 199, 50, 200)["_passes"]
        assert not summarize_series([0.050] * 199 + [0.300], 50, 200)["_passes"]
        results.append("nearest-rank percentiles and missed-sample counters")

        raw = {"scenario": "idle", "samples": [0.05] * 200}
        reference = common.write_evidence(scratch / "evidence", "isolation/self/idle.raw.json", raw)
        assert reference["sha256"] == common.sha256_file(scratch / "evidence/isolation/self/idle.raw.json")
        raw_window = {"heartbeat_samples_seconds": [0.05] * 200,
                      "rpc_samples_seconds": [0.05] * 200,
                      "missed": {"heartbeat": 0, "rpc": 0}, "errors": [],
                      "target_samples": 200, "interval_ms": 50, "warmup_samples": 20}
        consistent = {"interval_ms": 50, "target_samples": 200, "p95_budget_ms": 250,
                      "max_budget_ms": 1000, "heartbeat": public_series(summarize_series(
                          raw_window["heartbeat_samples_seconds"], 50, 200)),
                      "rpc": public_series(summarize_series(raw_window["rpc_samples_seconds"], 50, 200))}
        verify_measured_item(consistent, raw_window)
        tampered = json.loads(json.dumps(consistent))
        tampered["rpc"]["p95_ms"] = 1
        try:
            verify_measured_item(tampered, raw_window)
        except AssertionError:
            pass
        else:
            raise AssertionError("Tampered aggregate was accepted against its raw samples.")
        raw_bytes = json.dumps(raw_window, sort_keys=True, separators=(",", ":")).encode("utf-8")
        raw_item = {"scenario": "idle", "status": "measured", "target_samples": 200,
                    "interval_ms": 50, "p95_budget_ms": 250, "max_budget_ms": 1000,
                    "heartbeat": consistent["heartbeat"], "rpc": consistent["rpc"],
                    "evidence_id": common.sha256_bytes(raw_bytes)}
        validate_raw_load_item(raw_item, raw_bytes)
        # A faster host produces more heartbeats across the same RPC window.
        extended_raw = copy.deepcopy(raw_window)
        extended_raw["heartbeat_samples_seconds"] = [0.04] * 300
        extended_bytes = json.dumps(extended_raw, sort_keys=True).encode("utf-8")
        extended_item = {
            **raw_item,
            "heartbeat": public_series(summarize_series([0.04] * 300, 50, 200)),
            "evidence_id": common.sha256_bytes(extended_bytes),
        }
        validate_load_item(extended_item, extended_bytes)
        stale = dict(raw_item, evidence_id=common.sha256_bytes(b"different"))
        try:
            validate_raw_load_item(stale, raw_bytes)
        except HarnessError:
            pass
        else:
            raise AssertionError("A stale raw-log digest was accepted.")
        def load_item(scenario="idle", count=200, missed=0, evidence_id=None):
            series = summarize_series([0.05] * count, 50, 200, missed=missed)
            return {"scenario": scenario, "status": "measured", "target_samples": 200,
                    "interval_ms": 50, "p95_budget_ms": 250, "max_budget_ms": 1000,
                    "heartbeat": public_series(series), "rpc": public_series(series),
                    "evidence_id": evidence_id or reference["sha256"],
                    "_heartbeat_passes": series["_passes"], "_rpc_passes": series["_passes"]}

        def base_record(load, interruptions, outcome):
            return {"schema_version": 1, "profile_id": "self-test", "inventory_revision": "fixture",
                    "run_id": "self", "instance_id": "instance", "session_id": "session",
                    "profile_is_private": True, "process_owned_by_test": True,
                    "watchdog_ms": 30000, "shutdown_grace_ms": 2000, "load": load,
                    "interruptions": interruptions, "budget_outcome": outcome}

        def stop(case="cancel", cleanup="observed", replayed=False):
            return {"case": case, "client": "connected", "host": "responsive", "work": "cancelled",
                    "cleanup": cleanup, "request_replayed": replayed, "elapsed_ms": 5,
                    "evidence_id": reference["sha256"]}

        blocked = {"scenario": "bulk_worker", "status": "blocked", "reason": "fixture worker absent"}
        # Published stripped records must still fail from raw evidence, without _passes.
        slow_heartbeat = [0.3] + [0.05] * 199
        slow_raw = {"heartbeat_samples_seconds": slow_heartbeat,
                    "rpc_samples_seconds": [0.05] * 200,
                    "missed": {"heartbeat": count_missed(slow_heartbeat, 50),
                               "rpc": 0},
                    "errors": [], "target_samples": 200, "interval_ms": 50,
                    "warmup_samples": 20}
        slow_bytes = json.dumps(slow_raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
        slow_item = {"scenario": "idle", "status": "measured", "target_samples": 200,
                     "interval_ms": 50, "p95_budget_ms": 250, "max_budget_ms": 1000,
                     "heartbeat": public_series(summarize_series(slow_heartbeat, 50, 200)),
                     "rpc": public_series(summarize_series([0.05] * 200, 50, 200)),
                     "evidence_id": common.sha256_bytes(slow_bytes)}
        stripped_fail = base_record([slow_item, blocked], [stop()], "failed")
        validate_isolation_run(stripped_fail, {slow_item["evidence_id"]: slow_bytes},
                               require_raw=True)
        try:
            validate_isolation_run({**stripped_fail, "budget_outcome": "incomplete"},
                                   {slow_item["evidence_id"]: slow_bytes}, require_raw=True)
        except AssertionError:
            pass
        else:
            raise AssertionError("A stripped slow series passed without private flags.")
        try:
            validate_isolation_run(stripped_fail, require_raw=True)
        except HarnessError:
            pass
        else:
            raise AssertionError("Production validation accepted missing raw logs.")
        assert client_timeout_observed({"isError": True,
                                        "content": [{"text": "tools/call timed out after 120 ms"}]})
        assert not client_timeout_observed({"structuredContent": {"status": "ok"}})
        assert not client_timeout_observed({"isError": True,
                                            "content": [{"text": "native failure"}]})
        complete = base_record([load_item(), load_item("cooperative_jobs"), blocked], [stop()], "incomplete")
        validate_isolation_run(complete)
        passed = base_record([load_item(), load_item("cooperative_jobs"),
                              load_item("bulk_worker")], [stop()], "passed")
        validate_isolation_run(passed)
        for broken in (
            base_record([load_item(), load_item()], [stop()], "incomplete"),
            base_record([load_item(), load_item("cooperative_jobs"), blocked],
                        [stop(), stop()], "incomplete"),
            base_record([load_item(missed=1), load_item("cooperative_jobs"), blocked], [stop()], "incomplete"),
            base_record([load_item(), load_item("cooperative_jobs"), blocked], [stop(cleanup="failed")],
                        "incomplete"),
        ):
            try:
                validate_isolation_run(broken)
            except AssertionError:
                continue
            raise AssertionError(f"A broken isolation record was accepted: {broken}")
        failed_cleanup = base_record([load_item(), load_item("cooperative_jobs"), blocked],
                                     [stop(cleanup="failed")], "failed")
        validate_isolation_run(failed_cleanup)
        failed_bulk = dict(blocked, _failed=True)
        bulk_failure = base_record([load_item(), load_item("cooperative_jobs"), failed_bulk],
                                   [stop()], "failed")
        validate_isolation_run(bulk_failure)
        try:
            validate_isolation_run({**bulk_failure, "budget_outcome": "incomplete"})
        except AssertionError:
            pass
        else:
            raise AssertionError("A failed bulk cell was accepted as incomplete.")
        all_three = base_record(
            [load_item(), load_item("cooperative_jobs"), load_item("bulk_worker")],
            [stop()], "failed")
        outcome, _, failure = evaluate_isolation_record(
            all_three, raw_logs=None, require_raw=False)
        assert outcome == "passed" and failure is None, (outcome, failure)

        two_blocked = base_record(
            [load_item(), load_item("cooperative_jobs"), blocked], [stop()], "passed")
        outcome, _, failure = evaluate_isolation_record(
            two_blocked, raw_logs=None, require_raw=False)
        assert outcome == "incomplete" and failure is None, (outcome, failure)

        no_measured = base_record([blocked], [stop()], "passed")
        outcome, _, failure = evaluate_isolation_record(
            no_measured, raw_logs=None, require_raw=False)
        assert outcome == "failed" and failure is None, (outcome, failure)

        for label, record, kwargs in (
            ("blocked-failed", base_record(
                [load_item(), load_item("cooperative_jobs"), dict(blocked, _failed=True)],
                [stop()], "incomplete"), {}),
            ("budget-failed", base_record(
                [load_item(missed=1), load_item("cooperative_jobs"), blocked],
                [stop()], "incomplete"), {}),
            ("variant-failed", all_three, {"worker_variant_failed": True}),
            ("primary-failed-confirmed-cleanup", all_three,
             {"host_cleanup_confirmed": True, "primary_failure_failed": True}),
            ("ownership-failed", all_three, {"host_cleanup_confirmed": False}),
            ("cleanup-failed", base_record(
                [load_item(), load_item("cooperative_jobs"), blocked],
                [stop(cleanup="failed")], "incomplete"), {}),
        ):
            outcome, _, failure = evaluate_isolation_record(
                record, raw_logs=None, require_raw=False, **kwargs)
            assert outcome == "failed" and failure is None, (label, outcome, failure)

        raw_mismatch = base_record(
            [load_item(), load_item("cooperative_jobs"), load_item("bulk_worker")],
            [stop()], "failed")
        wrong_raw = {item["evidence_id"]: slow_bytes
                     for item in raw_mismatch["load"] if item["status"] == "measured"}
        outcome, _, failure = evaluate_isolation_record(
            raw_mismatch, raw_logs=wrong_raw, require_raw=True)
        assert outcome == "failed" and failure is not None, (outcome, failure)
        assert raw_mismatch["budget_outcome"] == "failed"

        published_mismatch = striped_isolation_record(base_record(
            [load_item(), load_item("cooperative_jobs"), load_item("bulk_worker")],
            [stop()], "passed"))
        outcome, _, failure = evaluate_isolation_record(
            published_mismatch, raw_logs=wrong_raw, require_raw=True)
        assert outcome == "failed" and failure is not None, (outcome, failure)
        assert published_mismatch["budget_outcome"] == "failed"

        malformed_raw = b"{not-json"
        malformed_item = dict(load_item(), evidence_id=common.sha256_bytes(malformed_raw))
        malformed_record = base_record(
            [malformed_item, load_item("cooperative_jobs"), load_item("bulk_worker")],
            [stop()], "passed")
        outcome, _, failure = evaluate_isolation_record(
            malformed_record, raw_logs={malformed_item["evidence_id"]: malformed_raw},
            require_raw=True)
        assert outcome == "failed" and failure is not None, (outcome, failure)
        assert failure.stage == "classification", failure.stage
        assert malformed_record["budget_outcome"] == "failed"
        results.append("isolation-run coverage, aggregate and failure-precedence checks")

        blocked_run = common.write_native_run(
            scratch / "evidence", run_id="self", phases=[{"phase": "prepare", "elapsed_ms": 0,
                                                          "detail": "fixture"}],
            target="aarch64-apple-darwin", host_build="fixture", state="blocked",
            cleanup="no_process_created", reason="fixture missing prerequisite")
        assert blocked_run["last_phase"] == "prepare" and blocked_run["cleanup"] == "no_process_created"
        matrix = common.write_target_matrix(scratch / "evidence", "aarch64-apple-darwin", "blocked",
                                            "fixture")
        slots = json.loads(matrix.read_text())["targets"]
        assert len(slots) == 5 and slots[0]["status"] == "blocked"
        assert common.host_target() in common.NATIVE_TARGETS or common.host_target() is None
        results.append("native-run and five-slot target-matrix records")

        # Observation cards: passed cards require evidence and observed prerequisites; blocked
        # cards require an explicit missing/unknown prerequisite and no fabricated cleanup.
        os.environ["MCP_REAPER_EVIDENCE_DIR"] = str(scratch / "evidence")
        os.environ["MCP_REAPER_RUN_ID"] = "self-card"
        card = common.emit_workflow_card(
            case_id="WF.ITEM.01", area="items_takes_sources", route="domain", status="passed",
            prerequisites=[common.prerequisite("host", "fixture", "observed", "fixture host")],
            procedure="Offline fixture card.", observations=["fixture observed"],
            evidence_rows={"readback": common.workflow_readback(
                {"value": 1}, {"value": 1}, source="offline independent fixture")})
        assert card["cleanup"] == "verified" and card["evidence"]
        payload = json.loads((Path(os.environ["MCP_REAPER_EVIDENCE_DIR"])
                              / card["evidence"][0]["path"]).read_text(encoding="utf-8"))
        assert "expected" in payload and "observed" in payload and payload["independent"] is True
        try:
            common.emit_workflow_card(
                case_id="WF.ITEM.01", area="items_takes_sources", route="domain",
                status="passed",
                prerequisites=[common.prerequisite("host", "fixture", "observed", "fixture host")],
                procedure="Narrative without independent readback.", observations=["fixture"],
                evidence_rows={"native-readback": {"value": 1}})
        except ValueError:
            pass
        else:
            raise AssertionError("A passed workflow card accepted narrative-only evidence.")
        try:
            common.emit_workflow_card(
                case_id="WF.ITEM.01", area="items_takes_sources", route="domain",
                status="passed",
                prerequisites=[common.prerequisite("host", "fixture", "observed", "fixture host")],
                procedure="Independent oracle disagrees.", observations=["fixture"],
                evidence_rows={"readback": common.workflow_readback(
                    {"value": 1}, {"value": 2}, source="offline independent fixture")})
        except ValueError:
            pass
        else:
            raise AssertionError("A passed workflow card accepted a readback mismatch.")
        failed_card = common.emit_workflow_card(
            case_id="WF.ITEM.01", area="items_takes_sources", route="domain",
            status="failed",
            prerequisites=[common.prerequisite("host", "fixture", "observed", "fixture host")],
            procedure="Independent oracle disagrees.", observations=["fixture"],
            reason="expected item count was not observed",
            evidence_rows={"readback": common.workflow_readback(
                {"value": 1}, {"value": 2}, source="offline independent fixture")})
        assert failed_card["evidence"] and failed_card["cleanup"] == "failed"

        blocked_card = common.emit_workflow_card(
            case_id="WF.LIVE.01", area="transport_input", route="manual", status="blocked",
            prerequisites=[common.prerequisite("midi_device", "loopback", "missing", "none")],
            procedure="Offline fixture card.", reason="fixture missing")
        assert blocked_card["cleanup"] == "unrun" and not blocked_card["evidence"]
        for environment in ("MCP_REAPER_EVIDENCE_DIR", "MCP_REAPER_RUN_ID"):
            os.environ.pop(environment, None)
        output_schemas = common._load_tool_output_schemas()
        assert output_schemas
        for schema_name, schema_value in output_schemas.items():
            common._check_schema_keywords(schema_value, schema_name)
        results.append("workflow observation cards and evidence references")
        self_test_route_log(scratch)
        results.append("route log and output schema validation")

        # H2.4: production installer provisions private copied bridge + verified companion.
        installer = runtime._module(ROOT / "scripts/install-bridge.py", "offline_install_bridge")
        provisioning_blocked = provisioning_failed = None
        try:
            provisioning_blocked = private_provisioning_blocker(native_binary, installer)
        except installer.Conflict as error:
            provisioning_failed = str(error)
        if provisioning_blocked is None and provisioning_failed is None:
            provision_root = scratch / "provisioned-resource"
            provisioned = runtime.provision_private_bridge(provision_root, binary=native_binary)
            provision_evidence = make_provision_evidence(provision_root, provisioned)
            json.dumps(provision_evidence, sort_keys=True)
            assert all(not isinstance(provision_evidence[key], Path)
                       for key in ("module_dir", "manifest", "worker", "receipt"))
            assert provision_evidence["module_dir"] == "Scripts/mcp-reaper"
            assert provision_evidence["receipt"].endswith(
                ".mcp-reaper/artifact-worker-receipt.json")
            verified = installer._verify_worker_source(
                provisioned["manifest"], provisioned["manifest"].parent,
                expected_version=provisioned["version"], companion=provisioned["worker"])
            assert verified["target"] == provisioned["target"]
            assert verified["manifest_sha256"] == common.sha256_file(provisioned["manifest"])
            assert verified["binary_sha256"] == common.sha256_file(provisioned["worker"])
            assert verified["owner"]["kind"] == "mcp-reaper-install"
            mutated = scratch / "mutated-worker"
            mutated_worker = mutated / provisioned["worker"].relative_to(provisioned["module_dir"])
            mutated_worker.parent.mkdir(parents=True)
            shutil.copy2(provisioned["manifest"], mutated / "artifact-worker.json")
            shutil.copy2(provisioned["worker"], mutated_worker)
            with mutated_worker.open("ab") as handle:
                handle.write(b"tampered")
            try:
                installer._verify_worker_source(
                    mutated / "artifact-worker.json", mutated,
                    expected_version=provisioned["version"],
                    companion=mutated_worker)
            except installer.Conflict as error:
                assert "executable digest does not match" in str(error), error
            else:
                raise AssertionError("A mutated companion digest was accepted.")
            results.append("private production provisioning and verified manifest")
            lua = shutil.which("lua")
            worker_status_skipped = not lua or os.name != "posix"
            if not worker_status_skipped:
                script = f"""\
local module_dir = {json.dumps(str(provisioned["module_dir"]))} .. "/"
local json = dofile(module_dir .. "mcp_reaper_json.lua")
reaper = {{
    GetResourcePath = function() return {json.dumps(str(provision_root))} end,
    file_exists = function(path)
        local file = io.open(path, "rb")
        if not file then return false end
        file:close()
        return true
    end,
}}
local store = {{bridge_version = {json.dumps(provisioned["version"])}, artifact_worker_protocol = 1}}
local common = {{integer = function(value) return value end, finite = function() return true end}}
local analysis = assert(loadfile(module_dir .. "mcp_reaper_analysis_worker.lua"))(
    json, function(condition, message) assert(condition, message) end,
    common, {{source_directory = module_dir, store = store, runtime = {{}}}})
local status = analysis._worker_status()
print(status.available and "AVAILABLE" or "UNAVAILABLE", status.code or "", status.message or "")
"""
                status_script = scratch / "worker-status.lua"
                status_script.write_text(script, encoding="utf-8")
                valid = subprocess.run([lua, str(status_script)], cwd=ROOT,
                                       capture_output=True, text=True, check=False, timeout=15)
                assert valid.returncode == 0 and valid.stdout.startswith("AVAILABLE"), (
                    valid.returncode, valid.stdout, valid.stderr)
                manifest = provisioned["manifest"]
                mutated_manifest = dict(json.loads(manifest.read_bytes()), sha256="0" * 64)
                manifest.write_text(json.dumps(mutated_manifest), encoding="utf-8")
                rejected = subprocess.run([lua, str(status_script)], cwd=ROOT,
                                          capture_output=True, text=True, check=False, timeout=15)
                assert rejected.returncode == 0 and rejected.stdout.startswith("UNAVAILABLE") \
                    and "digest" in rejected.stdout.lower(), (
                        rejected.returncode, rejected.stdout, rejected.stderr)
                results.append("Lua worker status and manifest tamper rejection")
        diag_root = scratch / "startup-diagnostics"
        diag_root.mkdir()
        (diag_root / "startup.log").write_text("startup phase\n", encoding="utf-8")
        (diag_root / "reaper.log").write_bytes(b"r" * 70000)
        (diag_root / "probe-started").write_text("probe\n", encoding="utf-8")
        diag_ref, diag_entries = archive_startup_diagnostics(
            scratch / "evidence", "self-diagnostics", diag_root)
        assert diag_entries["startup.log"]["exists"]
        assert diag_entries["reaper.log"]["truncated"]
        assert diag_entries["startup-error"]["exists"] is False
        assert (scratch / "evidence" / diag_ref["path"]).is_file()
        results.append("bounded startup diagnostic archive")

    for result in results:
        print(f"ok - {result}")
    if provisioning_failed is not None:
        print(f"fail - private production provisioning: {provisioning_failed}")
        return 1
    if provisioning_blocked is not None:
        print(f"blocked - private production provisioning: {provisioning_blocked}")
        return 2
    if heartbeat_probe_skipped:
        print("skip - heartbeat probe check requires Lua")
    if worker_status_skipped:
        print("skip - synchronous worker status and manifest tamper check requires POSIX and Lua")
    print("RT-04 offline harness self-test passed.")
    return 0


def _pid_alive(pid):
    if os.name == "nt":
        # os.kill(pid, 0) is not a probe on Windows: it terminates the process.
        # Query the handle instead.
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    parser.add_argument("--binary", type=Path,
                        default=ROOT / os.environ.get("CARGO_TARGET_DIR", "target") / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    parser.add_argument("--evidence-dir", type=Path,
                        default=Path(os.environ["MCP_REAPER_EVIDENCE_DIR"])
                        if os.environ.get("MCP_REAPER_EVIDENCE_DIR") else None)
    parser.add_argument("--self-test", action="store_true",
                        help="Run deterministic offline watchdog/validator checks without REAPER.")
    args = parser.parse_args()
    if args.self_test:
        return self_test(args.binary.resolve())
    return native_run(args)


if __name__ == "__main__":
    sys.exit(main())
