# RT-04 / EVD-02 offline harness contract

Consumer: `scripts/test-isolation-offline.py`.
Harness: `scripts/test-runtime-isolation.py` plus
`scripts/test-reaper.py` common helpers.

The offline suite imports the harness **without running its CLI**. Importing the
module must not start REAPER, open a profile, touch a spool, or parse
`sys.argv`. The suite loads `scripts/test-runtime-isolation.py` by default, or
the path in `--harness` / `MCP_REAPER_ISOLATION_HARNESS`:

```sh
python3 scripts/test-isolation-offline.py
python3 scripts/test-isolation-offline.py --filter process --verbose
```

Exit codes: `0` all checks pass, `1` a check failed, `2` the harness API or the
local fake-child prerequisite is missing. The suite never launches REAPER and
never signals a process it did not start.

## Current public API used by the suite

``scripts/test-runtime-isolation.py``:

```python
TARGET_SAMPLES = 200
INTERVAL_MS = 50
WARMUP_SAMPLES = 20
P95_BUDGET_MS = 250
MAX_BUDGET_MS = 1000
SCENARIO_WATCHDOG_SECONDS = 30
SHUTDOWN_GRACE_SECONDS = 2.0
MISSED_MULTIPLIER = 1.5
MEASURED_SCENARIOS = ("idle", "cooperative_jobs")
BULK_SCENARIO = "bulk_worker"
INTERRUPTION_CASES = (...)
HarnessError
ScenarioTimeout

nearest_rank_percentile_ms(samples_seconds, percentile) -> int
count_missed(samples_seconds, interval_ms, multiplier=MISSED_MULTIPLIER) -> int
summarize_series(samples_seconds, interval_ms, target_samples,
                 budget_ms=P95_BUDGET_MS, max_budget_ms=MAX_BUDGET_MS,
                 missed=None, errors=()) -> record
public_series(record) -> {count, p50_ms, p95_ms, max_ms, missed}
validate_load_item(item) -> item
validate_isolation_run(record) -> record
watch_until(predicate, watchdog_seconds=SCENARIO_WATCHDOG_SECONDS, *,
            clock=time.monotonic, interval=0.01) -> (value, elapsed_seconds)
read_heartbeat(path) -> [(sequence, seconds)]
heartbeat_window(path, start_sequence, target_samples,
                 watchdog_seconds=SCENARIO_WATCHDOG_SECONDS) -> [gaps_seconds]
common  # imported scripts/test-reaper.py module
```

``harness.common``:

```python
run_process(command, *, owned=True, label="", grace_seconds=2.0, **options)
    # context manager; POSIX start_new_session=True, Windows job object
    # yields OwnedProcess

class OwnedProcess:
    pid
    pgid / scope
    verify_owned() -> bool
    group_alive() -> bool
    terminate(grace_seconds=2.0) -> {
        "scope", "term_sent", "kill_sent", "exit_code", "cleanup", "elapsed_ms"
    }
    # accepts only `grace_seconds`; no PID, name, title or spool selector

class PhaseLog:
    __init__(clock=time.monotonic)
    record(phase, detail) -> event | None   # None after 64 events
    events: list[{phase, elapsed_ms, detail}]
    last_phase

write_native_run(directory, *, run_id, phases, target, host_build, state,
                 cleanup, reason, profile_id=None, budgets=None,
                 load_report=None, log=None, started_utc=None,
                 process_scope=None) -> native-run record
write_evidence(root, relative, data, description="") -> {path, sha256, description}
file_reference(root, path, description="", relative=None) -> {path, bytes, sha256, description}
sha256_file(path), sha256_bytes(data), utc_now()
NATIVE_PHASES, NATIVE_TARGETS
```

The suite composes the real deadline and shutdown grace as the harness does:
`watch_until(...)` on the external monotonic clock, then
`OwnedProcess.terminate(grace_seconds=...)`. The fake children ignore SIGTERM
and start descendants in the launcher-owned group to exercise TERM → grace →
SIGKILL. A decoy started in a different session must survive.

## Requested harness fixes reported by the offline suite

1. **Raw-log aggregate cross-check.** `validate_load_item` and
   `validate_isolation_run` currently check only that `evidence_id` is 64 hex
   characters. A stale aggregate can therefore be paired with a different raw
   log. Add:

   ```python
   def validate_raw_load_item(item, raw_bytes): ...
   ```

   or an optional raw argument on `validate_load_item`. It must:

   * require `item["evidence_id"] == sha256_bytes(raw_bytes)`;
   * parse the persisted raw format
     `heartbeat_samples_seconds`, `rpc_samples_seconds`, `missed`, `errors`,
     `target_samples`, `interval_ms`, `warmup_samples`;
   * replay the measured arrays through `nearest_rank_percentile_ms` and reject
     a mismatched `count`, `p50_ms`, `p95_ms`, `max_ms`, or `missed`;
   * reject the mismatch before `validate_isolation_run` can return `passed`.

   The offline test `raw_log_aggregate_crosscheck` fails until this exists.

2. **Phase transcript monotonic clamp.** `PhaseLog.record` computes
   `max(0, round((clock - start) * 1000))` without comparing to the previous
   event. If the injected clock moves backwards, a later event can have a
   smaller `elapsed_ms`, violating the EVD-02 monotonic transcript invariant.
   Clamp to the previous event:

   ```python
   elapsed = max(previous_elapsed, 0, round((self._clock() - self._start) * 1000))
   ```

   The offline test `phase_log_monotonic_clamp` fails until this is fixed.
   `native_run_and_evidence_archive` separately verifies blocked-startup and
   passed native-run evidence preservation.

## Fixture safety

`tests/fixtures/isolation-offline/fake_child.py` is a deterministic Python
child. It writes PID/PGID/ready/term markers, optionally starts descendants in
the same process group, and can ignore SIGTERM or exit naturally. It has no
REAPER dependency. The suite starts fake children only through the harness
launcher (or a private decoy session for the foreign-process check), and cleans
up the group it created.
