# Multi-output render management

`start_render` accepts the native REAPER render pattern, including wildcards.
A pattern that predicts more than one output (for example `$region` with all
project regions) renders every predicted file. A pattern that predicts one
output keeps the existing single-artifact result.

## Example: all regions

```json
{"settings": {
  "directory": "/path/to/renders/sfx",
  "pattern": "$region",
  "bounds_flag": 3
}}
```

Use the returned `revision` with `start_render`. `bounds_flag: 3` selects all
project regions in REAPER. Region names, spaces, apostrophes and UTF-8 names
are preserved in the predicted target paths and in the produced artifacts.
The output directory and every target path may contain spaces and non-ASCII
characters.

Other native forms such as `$track`, `$project` and relative subdirectories
use REAPER's predicted `RENDER_TARGETS` list. The temporary snapshot preserves
the original basename for `$project` in the render pattern.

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

- The project snapshot is saved beside the original to preserve relative media
  references. Audio is rendered into an owned staging tree in the private spool.
- Before launching REAPER, the publisher opens the absolute output directory
  and its ancestors and opens or creates target parents without following
  symlinks. Use a real directory path. The publisher holds these directory
  identities and refuses existing names, including links and special files.
- The bridge independently decodes the staged audio and prepares the complete
  wire result and artifact IDs before any output can be published. In a separate
  process, the publisher copies and rehashes staged audio, creates no-overwrite
  hard links in the verified destination directories, and installs the durable
  completed job journal. A reconnecting MCP client can query the same job ID.
- A cancellation, timeout, late collision, or failure to commit the journal
  rolls back entries actually linked by the current publisher. Rollback checks
  file identity and preserves another writer's destination, even if the bytes
  match. It retains staging when it cannot prove rollback.

Multi-file publication is not atomic as a set. Preflight and no-overwrite
publication prevent an existing user file from being replaced, but a process
crash in the middle of publication can leave some of this job's outputs
published and others unpublished. Unsettled transactions can retain
`mcp-render-<token>.transaction` in the private bridge spool and
`.mcp-render-<token>` copy directories next to outputs. The job journal and
transaction status provide evidence for reconciliation; compare the output
files before retrying a crashed or unreachable job.

## Limits and compatibility

`get_render_settings` and `set_render_settings` report up to 1024 predicted
target paths and up to 512 KiB of target path text. `target_count` is the total
native target count and `targets_truncated` is true only when those response
bounds omit paths. The preview fields are absent on older bridge versions; in
their absence the returned path list makes no completeness guarantee.
`start_render` requires at most **128 outputs and 64 KiB of absolute target
path text** so that every artifact fits in the job result. It refuses larger
plans before starting REAPER. The 107-region example is reported in full.

On Linux and macOS, the bundled Rust publisher requires an output filesystem
that supports hard links and directory synchronization. No Python installation
is required.

The Windows publisher requires Windows PowerShell 5.1+ (.NET) and an NTFS
output volume that supports hard links. Native Windows managed rendering
remains unqualified. The publisher pins directory and file handles using native NT
handle-relative operations (`FILE_OPEN_REPARSE_POINT`, `NtCreateFile`,
`FileLinkInformation`, and `FileRenameInformation`). Settings and the artifact
read contract are identical on both platforms.

Upgrade the server and bridge together when moving from releases with closed
schemas that predate the new preview fields. The current server also accepts
render previews from older bridges that omit them.
