# RT-04 heartbeat and RPC timing

[Linux #1](https://github.com/n0emo/mcp-reaper/issues/1) reports heartbeat
and RPC misses. [macOS ARM64 #3](https://github.com/n0emo/mcp-reaper/issues/3)
reports heartbeat misses even when every RPC passed. See the [follow-up
runs](#follow-up-runs-on-2026-12-12) for the development results. Repeat
qualification with a matching release binary and bridge.

## Reproduce

Use a private, disk-backed temporary directory and avoid competing native
suites or builds during measurement. The harness provisions a disposable
profile and project, then restarts its owned host for a second idle window.

```sh
cargo build --locked --release
python3 scripts/test-runtime-isolation.py --binary target/release/mcp-reaper \
  --reaper /path/to/reaper --evidence-dir native-evidence/rt04
```

Each idle, eight-job, bulk-worker and restart-idle window excludes 20 warmup
heartbeats. It retains at least 200 consecutive heartbeat gaps and all 200
single-flight reads of `get_project_details` scheduled 50 ms apart. Faster
hosts contribute extra heartbeats through the RPC window.

Before bulk-worker warmup, the observer waits for two positive capture frame
counts with the second greater than the first. Repeated counts do not advance
readiness. The first observation keeps its original lower bound at export
submission, including any wait for the job ID. A terminal job or observer
error ends the wait immediately.

**Every miss still fails.** A raw heartbeat gap or RPC duration over 75 ms
counts as a miss. An RPC also misses if it starts over 25 ms late or fails.
Each slot counts once. Every series must have zero errors, p95 at most
250 ms and maximum at most 1,000 ms. Only the displayed durations round up
to milliseconds. Successful worker verification and cleanup cannot override
a timing failure.

## Interpret a miss

Inspect `isolation/<run-id>/<scenario>.raw.json` and
`isolation/<run-id>-restart/idle.raw.json`. The digest in each measured
record covers the raw samples and `timing_diagnostics`.

* **Heartbeat** — `bridge_observations[i]` covers the gap from
  `heartbeat_observations[i]` to `[i + 1]` on REAPER's monotonic clock.
  `poll_seconds` includes the bridge callback's maintenance (`tick_seconds`)
  and new claim attempt (`dispatch_seconds`). These times overlap the total.
  Dispatch includes synchronous response publication for ordinary POSIX
  reads. Async resumes and separately deferred edit replies fall outside
  the dispatch measurement. The probe flushes warmup rows before taking
  the first measured timestamp on the next callback. It then signals the
  harness to start RPCs. It buffers consecutive rows in memory through
  the first callback that observes the end request and completes at least
  200 gaps. It writes and flushes the batch before acknowledging completion.
  A 4,096-row limit bounds buffering, and graceful exit flushes pending rows.
  `probe_seconds` measures probe work between the two timestamps,
  including marker checks and any write and flush. The full gap always
  counts toward the gate.
* **Outside the poll** — `outside_poll_and_probe` summarizes the gap less
  those two callbacks. `outside_over_threshold` counts residuals over 75 ms.
  This includes host scheduling and other callbacks, including deferred
  replies. A long residual alone cannot establish a bare-host floor. A
  long poll may include filesystem stalls or preemption. Missing poll
  measurements are counted separately as `untraced_gaps` and
  `untraced_misses`. The gate always evaluates the full gap.
* **RPC** — `rpc_observations` uses the external monotonic clock.
  `start_delay` measures scheduled-to-start time. `reason_counts` separates
  late starts, slow round trips and errors. The counts can overlap, while
  `missed_slots` counts distinct failed probes. Round trips include transport,
  host scheduling and client validation. The two clocks have independent
  epochs and the two arrays cannot be matched by index.

## Bridge work per turn

POSIX checks every defer turn. Windows retains its 50 ms polling interval.
The bridge visits at most 64 file indices and attempts one claim per eligible
turn. It resumes long listings across turns and refreshes the directory at
the end of a listing. The Windows async scheduler can also resume up to four
pending requests. A revision-changing synchronous handler still defers its
reply one turn. These limits bound work counts. A single native call,
directory refresh, file operation or handler can still block a turn.

On POSIX, the bridge reserves 32 private staging files at a time for
heartbeats and a separate batch for running job progress. The existing Perl
helper dependency provides exclusive creation with mode 0600. The bridge
checks each reservation before writing, closes it, runs any configured sync
callback and atomically renames it. Graceful shutdown removes unused matching
reservations. A crash can leave small private staging directories behind.
If reservation fails, the ordinary private writer remains available.

Audio capture checks the two-block queue, cancellation and deadlines every
turn. It polls worker progress at most ten times per second and reports
intermediate capture progress at most four times per second. The final
acknowledgement still reports completion of capture. On POSIX, the worker
atomically replaces its live `progress.json` without waiting for a filesystem
journal commit. The heartbeat is only useful while the worker is running.
The worker still flushes the captured audio and durable control records.

For offline regression checks run `python3 scripts/test-isolation-offline.py`
and `python3 scripts/test-runtime-isolation.py --self-test` with Lua 5.4 on
`PATH` or `MCP_REAPER_LUA` set. These checks use synthetic time and cannot
qualify a host.

## Baseline before batching on 2026-12-12

REAPER 7.86 ran with disposable profiles and projects. Each entry below gives
heartbeat misses followed by RPC misses. The 75 ms threshold and 25 ms RPC
start tolerance were unchanged.

| Host | Idle | Eight jobs | Bulk worker | Restart idle |
| --- | ---: | ---: | ---: | ---: |
| Ubuntu x86_64 in WSL | 2 / 32 | 1 / 0 | 5 / 18 | 0 / 0 |
| macOS 15.7.7 ARM64 | 1 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |

Both runs failed the zero-miss requirement. The Mac recorded a longest idle
gap of 88.77 ms and a maximum runtime tick of 58 ms. On the shared WSL host
the longest idle gap was 497.64 ms. A separate WSL attempt had no misses
in its three initial windows but timed out polling for completion after
the bulk window. The worker completed, and restart and cleanup succeeded.
These observations cover development builds under variable host load.
Repeat the full suite on each release candidate before qualification.

## Follow-up runs on 2026-12-12

On the Apple M2 running macOS 15.7.7 and REAPER 7.86, four consecutive
development runs passed after heartbeat batching. The last run also included
batched progress writes, bounded capture polling and the worker heartbeat
change. All 1,327 heartbeat intervals and 800 RPCs passed. Both cleanup
checks succeeded.

| Mac scenario | Heartbeat intervals | Longest gap (ms) | RPCs | Slowest RPC (ms) |
| --- | ---: | ---: | ---: | ---: |
| Idle | 332 | 53.46 | 200 | 59.13 |
| Eight jobs | 332 | 32.50 | 200 | 37.45 |
| Bulk worker | 331 | 45.76 | 200 | 40.21 |
| Restart idle | 332 | 40.00 | 200 | 35.71 |

On Ubuntu x86_64 in WSL, sampling the worker's Linux wait channel during
capture showed a journal commit wait in 485 of 500 samples. After the
progress change, a second 500-sample observation showed no journal commit
waits. These are separate short observations under variable host load.

The WSL run before the storage move finished bulk capture and confirmed cleanup but
failed the timing gate. An idle request took 251 ms inside dispatch. During
bulk capture a runtime tick took 1,286 ms. Each delay also made following
probes late.

| WSL scenario | Heartbeat misses | RPC misses |
| --- | ---: | ---: |
| Idle | 1 | 11 |
| Eight jobs | 0 | 0 |
| Bulk worker | 1 | 72 |
| Restart idle | 3 | 21 |

The host had concurrent builds and sustained I/O stalls. The WSL filesystem
subsequently entered emergency read-only mode.

### WSL after the storage move

After moving Ubuntu 26.04 to a different physical disk and confirming
read/write access, the same Linux executable passed all four windows
on the first run. The run used REAPER 7.86 on Xvfb with a disk-backed temporary directory.
All 1,255 heartbeat intervals and 800 RPCs met the original thresholds.
The harness confirmed cleanup of both the initial host and the restart.

| WSL scenario | Heartbeat intervals | Longest gap (ms) | RPCs | Slowest RPC (ms) |
| --- | ---: | ---: | ---: | ---: |
| Idle | 318 | 41.57 | 200 | 37.88 |
| Eight jobs | 313 | 44.53 | 200 | 46.13 |
| Bulk worker | 308 | 35.72 | 200 | 41.59 |
| Restart idle | 316 | 41.81 | 200 | 38.16 |

The executable SHA-256 was
`0bd53c70ef890268226f32d602ed500eaccc3700ac00690e05aaf63f2edc1bdd`
before and after the move. Storage health and concurrent workloads varied
between measurements, so these runs cannot isolate the effect of the disk
change alone.

A repeat on the same binary and disk passed idle and eight jobs but failed
the zero-miss gate during bulk capture and restart. Both hosts shut down
cleanly and worker activity validation passed. Other builds were active.

| Repeat window | Heartbeat misses | RPC misses | Longest gap (ms) |
| --- | ---: | ---: | ---: |
| Idle | 0 / 315 | 0 / 200 | 41.71 |
| Eight jobs | 0 / 317 | 0 / 200 | 41.74 |
| Bulk worker | 1 / 302 | 9 / 200 | 716.73 |
| Restart idle | 2 / 294 | 33 / 200 | 708.39 |

The bulk gap included a 685.51 ms runtime tick. Linux wait-channel
samples showed REAPER waiting on a filesystem page (`folio_wait_bit_common`).
The restart gap included 696.62 ms writing the heartbeat probe itself,
with samples in `do_get_write_access`. The other restart miss lasted
93 ms and included directory enumeration. No heartbeat residual outside
the poll and probe exceeded 75 ms. The wait samples identify where the
thread blocked but cannot identify which file caused a page wait.
These results do not establish repeatable Linux qualification under load.

### WSL with builds paused

Two further runs used the same executable on the disk-backed Ubuntu
filesystem. We observed no active Rust builds during these checks. Both
runs failed the timing gate. The initial and restart hosts shut down cleanly
in both runs. Each window contained 200 RPCs.

| Scenario | First run heartbeat misses | First run RPC misses | Second run heartbeat misses | Second run RPC misses |
| --- | ---: | ---: | ---: | ---: |
| Idle | 0 / 303 | 0 | 0 / 301 | 0 |
| Eight jobs | 3 / 269 | 61 | 1 / 306 | 10 |
| Bulk worker | 2 / 301 | 18 | 5 / 268 | 67 |
| Restart idle | 0 / 308 | 0 | 1 / 285 | 30 |

Across both runs, 11 RPCs exceeded 75 ms and 175 others started more than
25 ms late. No RPC returned an error. The longest heartbeat gap was
682.86 ms during the first eight-job window.

An external observer sampled the owned REAPER main thread's Linux
`/proc/<pid>/wchan` and scheduler counters approximately every 20 ms,
holding the samples in memory until both runs ended. Each of the 12 missed
heartbeat intervals overlapped a filesystem wait. Six included page waits
during bulk work, two included directory enumeration, two included buffer
waits and two included filesystem journal write access. In the second
restart, the probe's own write accounted for about 600 ms of a 612 ms gap.
These observations narrow down the causes but do not identify a specific
file for every stall. Pausing builds alone did not make timing reliable.

### Ninth WSL run before asynchronous heartbeat and progress writes

The ninth run failed the timing gate with batched probe writes. Both
sessions used active `/dev/shm` RPC queues, and bulk capture used `memfd`
for PCM. All 16 missed heartbeat intervals included stalls in `runtime.tick()`.
The longest ticks were 5,245 ms with eight jobs and 2,006 ms during bulk
capture. The timings do not identify a specific file as the cause.

| Scenario | Heartbeat misses | RPC misses |
| --- | ---: | ---: |
| Idle | 2 | 51 / 200 |
| Eight jobs | 4 | 105 / 200 |
| Bulk worker | 8 | 181 / 200 |
| Restart idle | 2 | 76 / 200 |

The watchdog poisoned the MCP client during a 10-second tool call.
The harness confirmed restart cleanup but could not confirm primary host
cleanup. A later external check verified that all host and worker PIDs
were gone. The operator removed the remaining empty private queues.

The bulk failure evidence retains the samples in `raw_window`. The local
archive `native-evidence/wsl-rt04-20261212/linux-ninth.tgz` is Git-ignored.

### WSL runs 10–13 under load

An unattended upgrade and disk pressure limit comparisons across these runs.

| Run | Heartbeat misses | RPC misses | Outcome |
| --- | ---: | ---: | --- |
| 10 | 3 | 38 | Post-window polling timed out. |
| 11 | 1 in idle | 0 / 600 | Bulk admission timed out. |
| 12 | 0 | 4 in restart idle | Restart missed the timing gate. |
| 13 | 0 | 0 | A delayed job ID widened the first capture observation to 2.4 s, so activity validation failed. |

### WSL runs 14–15 after the Unix fast path for existing directories

Both runs passed all four windows, activity validation, restart and cleanup
on disk-backed WSL Ubuntu 26.04 with REAPER 7.86. The binary SHA-256 was
`63650d3d4795fd960678e2eef8514d200d4fac144c86afbdae87ee146643c61d`.

| Run | Heartbeat intervals | Longest gap (ms) | RPCs | Slowest RPC (ms) |
| --- | ---: | ---: | ---: | ---: |
| 14 | 1,204 | 42.69 | 800 | 45.57 |
| 15 | 1,213 | 42.60 | 800 | 45.58 |

Both runs used memory-backed RPC queues and `memfd` for PCM. The durable
spool and `TMPDIR` remained on disk. Both runs started warmup after the
first positive capture count. The harness began requiring a second,
higher count only after run 15.

### Final pre-release checks with two capture observations

The Linux WSL run with the updated readiness check passed all 1,191
heartbeat gaps and 800 RPCs. The longest gap was 42.42 ms and the slowest
RPC was 45.80 ms. On macOS 15.7.7 ARM64 with REAPER 7.86, all 1,336 gaps
and 800 RPCs passed, with maxima of 43.57 ms and 44.83 ms. Both runs
confirmed cleanup of the initial and restarted hosts. These development
builds predate the version bump to v0.2.2.
