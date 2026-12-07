# Multi-output render management

`start_render` accepts the native REAPER render pattern, including wildcards.
A pattern that predicts more than one output (for example `$region` with all
project regions) renders every predicted file. A pattern that predicts one
output keeps the existing single-artifact result.

## Example: all regions

```json
{"settings": {
  "directory": "/home/albert/Desktop/sfx",
  "pattern": "$region",
  "bounds_flag": 3
}}
```

Use the returned `revision` with `start_render`. `bounds_flag: 3` selects all
project regions in REAPER. Region names, spaces, apostrophes and UTF-8 names
are preserved in the predicted target paths and in the produced artifacts.
The output directory and every target path may contain spaces and non-ASCII
characters.

Other native wildcard forms such as `$track`, `$project` and wildcard
subdirectories are handled the same way. The bridge asks REAPER for its
predicted `RENDER_TARGETS` list instead of interpreting the wildcard syntax
itself.

## Result shape

A single predicted output keeps the existing shape:

```json
{"artifact": {"artifact_id": "...", "path": "...", "bytes": 1234, "...": "..."}}
```

Multiple predicted outputs return all verified files:

```json
{
  "count": 107,
  "artifacts": [
    {"artifact_id": "...", "path": "/output/weapon-pistol-fire-01.wav", "bytes": 1234,
     "sha256": "...", "format": "...", "sample_rate": 48000, "channels": 2,
     "frame_count": 1024, "length_seconds": 0.2, "...": "..."}
  ]
}
```

Each item has the same fields as a legacy single artifact and can be read with
`read_render_artifact`. The in-memory render-artifact cache retains up to 4096
entries for one hour.

## Staging and publication

- The project snapshot is saved beside the saved project. Its `RENDER_FILE` is
  redirected into a private hidden staging directory inside the configured
  output directory, named `.mcp-render-<token>`. The wildcard pattern is left
  unchanged, so REAPER creates the same relative names beneath that directory.
- All predicted targets are checked before the worker starts. The job fails if
  any target already exists, if two targets collide, if a target would escape
  the configured render directory, or if more than 1024 outputs or 512 KiB of
  target paths are predicted.
- The worker verifies every staged file is nonempty and computes one SHA-256
  digest per output before the bridge starts publication.
- POSIX publication hard-links each staged file to its target without
  overwriting. If a later link fails, links already created by this job are
  removed after checking that they still name the staged inode.
- Windows multi-output publication copies each staged file with an
  overwrite-refusing operation. Rollback removes a copied target only when its
  digest still matches the staged file.
- Cancellation before publication removes the staging directory. Cancellation
  during publication stops at the next file, rolls back files created by this
  job when possible, and reports a cancelled job.
- The existing single-output path keeps its original hard-link/`Move`
  publication behavior.

Multi-file publication is not atomic as a set. Preflight and no-overwrite
publication prevent an existing user file from being replaced, but a process
crash in the middle of publication can leave some of this job's outputs
published and others unpublished. A crash can also leave a hidden
`.mcp-render-<token>` staging directory in the output directory. Its name makes
it unambiguous; the bridge does not scan arbitrary output directories after a
crash, so remove it manually if a failed process never finalized.

## Limits and compatibility

`get_render_settings` and `set_render_settings` report up to 1024 predicted
target paths and up to 512 KiB of target path text. `target_count` is the total
native target count and `targets_truncated` is true only when those response
bounds omit paths. The 107-region example is reported in full. `start_render`
requires the complete list to fit the same limits and fails before rendering
otherwise.

The Windows worker requires PowerShell. POSIX publication requires a target
filesystem that supports hard links. Windows multi-output publication copies
instead of moving so rollback can compare staged and published bytes.
