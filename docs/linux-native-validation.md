# Linux native validation

Date: 2026-12-07 (Europe/Moscow). This records actual native REAPER runs on the
development Linux host, not offline fixtures or cross-build substitution.

## Host and executable

| Item | Observed |
| --- | --- |
| OS | CachyOS Linux, kernel 7.3.7-2-cachyos, `x86_64` |
| REAPER | `/usr/bin/reaper` → `/usr/lib/REAPER/reaper`, package `reaper 7.86-1` |
| Lua | Lua 5.4.9 (`/usr/bin/lua5.4`) |
| Rust | rustc 1.100.1, cargo 1.100.1 |
| Python | 3.14.10 |
| Display | Xwayland `:1` (`Xvfb`/`xvfb-run` are not installed) |

Base commit at capture: `aa44fa94f18f620115b0fb9cf942b3b1a57ae7b7`. The working
tree was dirty from concurrent fixes while these runs were made. A release
binary from this moving tree is not final provenance. The final native suites
and the 107-region render used a rebuild containing the render and runtime
fixes below. Its exact SHA-256 and source identity are recorded in the generated
evidence JSON, not in this document, so a later docs-only edit does not make
this page appear to be a build-provenance record. Rebuild and compare the
identity before publishing a release artefact.

## Isolation boundary

Every native suite used:

- a private `HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME` and
  `TMPDIR` under `/mnt/hdd/mcp-reaper-cache/native/`;
- a private `-cfgfile` REAPER resource directory per launch;
- a private bridge spool under the same run tree;
- disposable project copies, never the user's projects;
- `REAPER_RESOURCE_DIR=/home/albert/.config/REAPER` only as a read-only source
  for license and plug-in cache files.

The normal REAPER profile was compared before and after the runs with
`stat -c '%n %Y %s' ~/.config/REAPER/*`: no top-level file changed. Evidence is
preserved under `/mnt/hdd/mcp-reaper-cache/native/evidence/`, with logs under
`/mnt/hdd/mcp-reaper-cache/native/logs/`.

Representative command shape:

```sh
env HOME=... XDG_CONFIG_HOME=... TMPDIR=... \
  REAPER_RESOURCE_DIR="$HOME/.config/REAPER" REAPER_EXE=/usr/bin/reaper \
  MCP_REAPER_EVIDENCE_DIR=... MCP_REAPER_ARTIFACT_DIR=... \
  python3 scripts/test-<suite>.py \
    --binary target/release/mcp-reaper --reaper /usr/bin/reaper
```

## Native suite results

All rows are actual REAPER launches unless labelled offline.

| Suite | Result | Evidence |
| --- | --- | --- |
| `test-reaper.py` (legacy tracks/MIDI) | PASS | `logs/test-reaper.log` |
| `test-midi.py` | PASS | `logs/test-midi.log` |
| `test-tracks.py` | PASS | `logs/test-tracks.log` |
| `test-timeline.py` | PASS | `logs/test-timeline.log` |
| `test-discovery.py` | PASS | `logs/test-discovery.log` |
| `test-runtime.py` | PASS | `logs/test-runtime.log` |
| `test-v015.py` | PASS | `logs/test-v015.log` |
| `test-preference-surface.py` | PASS | `logs/test-preference-surface.log` |
| `test-native-scripts.py` | PASS (standalone cancel is blocked, see below) | `logs/test-native-scripts.log`; `evidence/composition/` |
| `test-workflows.py` | PASS; final rebuild also renders and decodes the single-output fixture | `logs/test-workflows.log` |
| `test-runtime-isolation.py` native | FAILED only heartbeat/RPC scheduling budgets. Worker threshold, cancel, source-change and fallback variants all passed; the 720k-frame bulk export completed without `source_changed`. Cleanup was confirmed. | `logs/test-runtime-isolation-final12.log`; `isolation-evidence-final12/run-*/native-run.json` |
| `test-runtime-isolation.py --self-test` | Harness checks pass; the production provisioning check correctly requires a binary built from the same source identity | `logs/test-runtime-isolation-self.log` |
| `test-analysis-offline.py` | PASS after the worker supervisor path fix | `logs/analysis-offline.log` |
| `test-native-provisioning.py` | BLOCKED only because the selected binary predates the last source/doc edits; rerun after the final build | `logs/native-provisioning.log` |
| `test-job-retention.py` | PASS, 20/20 offline scenarios | `logs/job-retention.log` |
| `test-runtime-journal.py` | PASS, offline | `logs/runtime-journal.log` |
| `test-runtime-async.py` | PASS, offline | `logs/runtime-async.log` |
| `test-workflow-composition-offline.py` | PASS, offline | `logs/workflow-composition-offline.log` |

The native suites that use the repository bridge exercised private profiles,
dummy audio, managed Lua jobs, persistent resources, render/audio analysis,
project tabs, MIDI editing, discovery inventory, native ReaScript actions and
v0.1.5 edit requests. They did not exercise a physical audio device, Linux
ARM64, SWS, ReaImGui or js_ReaScriptAPI, because those providers were unavailable
on this host.

## Linux defects fixed during validation

### `mcp.main` ran in the maintenance coroutine

`bridge/mcp_reaper_runtime.lua` called `main_step()` from the maintenance
coroutine. On Linux `coroutine.running()` therefore reported a non-main thread,
and native APIs that require the main ReaScript Lua thread (notably
`GetAudioAccessorSamples`) failed. `test-runtime.py` failed its `mcp.main`
assertion and `test-workflows.py` failed audio analysis with
`REAPER could not read audio accessor samples`.

The fix parks a `mcp.main` callback in `pending_main` and executes it from
`runtime.tick()` after `maintenance:step()` has returned to the top level of
the deferred callback. The job stays suspended until the following turn.
`test-runtime.py` and `test-workflows.py` now pass.

### POSIX shutdown did not publish a retirement proof

`shutdown_body()` returned immediately on non-Windows hosts, so
`retired-generations-v1/<session>.json` was never written. This made offline
retention checks and restart recovery unable to prove that a Linux bridge
generation had stopped. The degraded/Lua-only shutdown path now publishes
`store.retire_generation(reason)` on POSIX as well. `test-runtime-journal.py`
passes again.

### Native-script recovery after a full host restart

A script journal marked `lost` after its owning process died could be read but
not forgotten from a live bridge sharing the spool, because both
`forget_native_script` and `erase_history` required the current instance and
rejected `lost` records. A settled lost record now uses its own instance
directory and callback inventory; the existing cleanup check still requires
the owning manifest/process identity to prove death. Foreign completed/stopped
records remain owner-only, preserving the cross-instance safety assertion in
the offline journal fixture. `test-native-scripts.py` passes.

### POSIX analysis-worker launch

The 25 KB embedded Perl supervisor was passed directly on the REAPER
`ExecProcess` command line and also included a `--` separator intended for
`perl -e`. On this Linux host the worker did not launch. The supervisor program
is now published once as a private `analysis-supervisor.pl` file, a short
`worker.sh` runner is published in the job directory, and the bridge launches
`/bin/sh "worker.sh"`. `perl <file>` receives arguments without the `-e`
separator. The inspect-only path keeps the embedded `-e` program because it
runs through `io.popen`; this also keeps offline fixtures that expose no
writable store directory working. Worker threshold, cancel, source-change and
fallback variants now pass, and `test-analysis-offline.py` passes.

### Request polling, edit replies and revision stability

A 50 ms POSIX poll gate produced about 81 ms RPC latency because the host's
deferred-callback cadence is about 41 ms, so the gate skipped alternate turns.
A 30 ms gate reduced RPC latency to about 41 ms, but a `get_project_details`
revision could be read before REAPER had published the previous edit's native
state-change counter, which broke consecutive timeline edits.

The build measured here kept the 30 ms gate and deferred only a reply whose
handler actually invalidated the revision by one deferred turn. Read-only RPC
probes are not delayed. The deferred turn lets the native state-change counter
settle before the client can read the next revision. The native timeline,
tracks, workflow and v0.1.5 edit suites all pass with this sequencing.

The current POSIX bridge checks for requests every deferred turn. See the
[RT-04 timing guide](runtime-isolation-timing.md) for the current polling
bounds and how to interpret a new run.

### Test-harness fixes (not product weakening)

- `tests/fixtures/job-retention/driver.lua` now implements the fake REAPER
  `SetExtState`/`GetExtState` store instead of returning empty values; the
  production generation guard was correct.
- `scripts/test-v015.py` re-imports the audio fixture after deleting the take
  used by the invalidated-accessor case, and uses the normalized `command`
  field after constructing an action target. Both were harness bugs.
- `scripts/test-preference-surface.py` reads error `structuredContent` instead
  of the `tool()` helper's `None` error return.
- `scripts/test-runtime.py` publishes a real staged/committed binary artifact
  before asserting that the producer marker settles. A marker with no
  committed artifact is correctly projected as unavailable and remains pinned;
  the previous fake ID was an invalid fixture.
- `scripts/test-native-scripts.py` records standalone ReaScript toggle-stop
  timeout on this host as `blocked`, because Linux REAPER exposes
  `set_action_options` but did not terminate the running action. Managed native
  and cooperative-job cancel cleanup still passed and were compared.

## Supplied project archive

Read-only source: `/home/albert/Downloads/Telegram Desktop/salvation-breakers-reaper-projects.zip`.
The user's extraction was not modified. Disposable copies were made under
`/mnt/hdd/mcp-reaper-cache/native/projects/`; the Effects directory was copied
only into each disposable resource tree.

Static checks found no absolute media `FILE` references, and all relative
`Media/` sources resolve. All 8 projects have absolute macOS `RENDER_FILE`
destinations that must be redirected for Linux renders. `sfx-all.rpp` has 214
region start/end marker entries: 107 unique regions, `RENDER_PATTERN $region`.

Native open/inspect results:

| Project | Tracks | Audio takes | Missing audio | JSFX present |
| --- | ---: | ---: | ---: | --- |
| `sfx-all.rpp` | 71 | 133 (+107 MIDI takes) | 0 | 6 unique Salvation Breakers engines |
| `music-battle-intense.rpp` | 12 | 847 | 0 | 3 unique |
| `music-battle-main.rpp` | 12 | 511 | 0 | 3 unique |
| `music-boss.rpp` | 9 | 236 | 0 | 3 unique |
| `music-defeat.rpp` | 5 | 3 | 0 | 3 unique |
| `music-menu.rpp` | 11 | 132 | 0 | 3 unique |
| `music-preparation.rpp` | 11 | 207 | 0 | 3 unique |
| `music-victory.rpp` | 6 | 9 | 0 | 3 unique |

Evidence: `evidence/sfx-project-inspect.json`,
`evidence/music-projects-inspect.json`. The SFX project enumerated 107 regions;
the first was `weapon-pistol-fire-01` and the last
`ambience-arena-loop`.

### 107-region render

The submitted `sfx-all.rpp` was copied to a disposable tree. Its absolute macOS
`RENDER_FILE` was redirected with `set_render_settings` to
`/mnt/hdd/mcp-reaper-cache/native/renders/sfx-107-final`, with
`pattern=$region` and `bounds_flag=3`. `get_render_settings` returned
`target_count=107`, `targets_truncated=false` and 107 target paths. The
`start_render` job completed with a result containing `count=107` and 107
verified artifact records.

Independent checks over the output directory:

- 107 files, 107 unique names, all nonempty;
- 6,024,416 total bytes;
- every descriptor byte count and SHA-256 matched the file;
- every WAV opened and every decoded duration matched its source region
  duration (no mismatches);
- no missing artifact path and no hidden `.mcp-render-*` staging directory.

Latest job: `e7958ad5e64e65d18d4f3ffcacf53bd3-0f66344f4e145a3684f4950ff9caba17`,
completed in 10.0 s. Evidence: `evidence/render-107.json`,
`evidence/render-settings-107.json`, `logs/render-107-final.log`, and the files
under `renders/sfx-107-final/`.

## Remaining blockers

- `test-runtime-isolation.py` still fails its heartbeat/RPC scheduling budgets
  on this host. The worker path is no longer implicated: threshold, cancel,
  source-change and fallback worker variants all passed, the 720k-frame bulk
  export completed, and cleanup was confirmed. The 50 ms heartbeat budget has a
  measured host floor: a bare REAPER `defer` loop with no MCP bridge produced
  24/299 gaps over 75 ms (p50 41 ms, p95 81 ms, max 82 ms) on `/mnt/hdd`.
  The idle RPC cell in the first isolation run also had a transient 287 ms
  outlier; the identical restart idle cell and the cooperative/bulk RPC cells
  passed. Evidence:
  `evidence/host-floor-heartbeat.json`,
  `isolation-evidence-final12/run-*/native-run.json`, and
  `isolation-evidence-final12/isolation/run-*/isolation-run.json`.
- Linux ARM64, physical audio/MIDI devices, SWS, ReaImGui and js_ReaScriptAPI
  qualification were not possible on this host.
- No claim is made for macOS or Windows native behavior from these Linux runs.

## Reproduction notes

Use `scripts/test-native.sh` for the complete suite once the tree is stable.
For a single suite, pass `--binary target/release/mcp-reaper` and
`--reaper /usr/bin/reaper`, and point `TMPDIR`, `MCP_REAPER_EVIDENCE_DIR` and
`MCP_REAPER_ARTIFACT_DIR` at a private tree. Do not point the harness at a
production profile or a working project.
