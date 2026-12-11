# Native qualification and distribution

Proposed implementation packets. The [handoff](implementation-handoff.md) lists dependencies, paths and acceptance commands. The [native evidence schemas](../../schemas/planned/evidence) and [distribution schemas](../../schemas/planned/distribution) describe files that future producers will write. The [positive and negative examples](../../tests/fixtures/planned) use synthetic identities.

## EVD-01 · Record what ran

Add `scripts/qualification.py` to read the existing immutable v1 inventory and a fixture bundle. Emit a profile alongside each stock, extension and custom-action variant. Capture the OS version, actual host build, host-reported Lua version, bridge version, target, Git commit, UTC observation time and inventory revision. Hash the original file bytes with SHA-256. Use a canonical, immutable ID for each qualification profile. For example, hash an ordered JSON array of target, OS version, host build, Lua version, bridge version, commit, inventory SHA-256 and fixture-bundle SHA-256, encoded as compact UTF-8. Provider records include the measured version when available and a fingerprint of the installed binary or declaration. A missing version stays null. Bundle-relative evidence paths resolve within the bundle root. Reject path escapes, symlinks outside that root, length mismatches and digest mismatches before aggregation.

Build the capability denominator by enumerating every inventory API, section-local action (including named/custom actions), and provider. Preserve exact catalog map keys, including case. Add each public tool, registered preference/mode, required workflow and paired composition scenario from the release's contract/test inventory. Maintain a checked-in list of required contexts per entry or family (e.g. channel, editor, provider, installed-but-unavailable, focus or lifecycle). Give entries without a specialist context a `default` row. Opaque module surfaces get an explicit gap with their known inventory boundary. Key rows by `(profile_id, inventory_revision, kind, entry_key, context)`. Reject a duplicate key, missing expected context, unknown inventory key or inherited observation from another profile. An inventoried absent export still gets a row. Route discovery and a successful call increment separate measures.

Each row carries a reason and dependency fingerprint. Compute it over the captured declaration/action identity, provider build, required context configuration, fixture/procedure digest and implementation version. For a changed dependency reopen the corresponding contexts, attach the previous row digest and preserve the old immutable record. An added entry starts untested. For removed entries preserve the old profile and emit the diff in the new bundle log. Never carry a pass across host/profile changes without fresh matching evidence.

| Status | Required observation |
| --- | --- |
| `passed` | Route, present prerequisites, independent observed value, expected value, dated procedure and log. A manual run includes its performed steps and UTC date. |
| `failed` | Attempt, expected/actual mismatch or failure and original transcript. |
| `blocked` | Concrete missing or unknown prerequisite such as a device, installed provider, licensed plug-in UI or operator. |
| `unsupported` | Recorded scope decision or demonstrated host boundary and reason. Preserve it in the denominator. |
| `untested` | In scope and awaiting execution. |
| `reopened` | An earlier result became stale. Preserve its record digest and the changed dependency. |

Link adapter/ownership tests, action probes, workflow observations, preference cases and cancellation transcripts to the matching rows. Existing v1 inventory files and tool-call JSONL remain valid inputs. A tool-call log contains no independent readback. Ingest historical reports only to the precision they contain. An unidentified Windows host and a successful cross-build carry no named native profile.

## EVD-02 · Record each native launch

Produce one `native-run.schema.json` record per attempt in a disposable profile. RT-04 owns the process isolation, deadlines and load thresholds. EVD-02 attaches its exact budget file and measurement output by path/size/digest. Bound the transcript, retain up to 64 monotonic phase transitions (start at zero elapsed milliseconds), enforce budget/observation consistency and copy the last reached phase into the report. Track profile creation, OS process spawn, script probe, bridge registration, negotiated MCP readiness, workload and cleanup. When launching REAPER, gather PID, exit/timeout, isolated profile path relative to scratch, observed probe marker, registry heartbeat and bounded stderr or operator notes. Redact operator paths and credentials from the published copies. A runner that never reached a script records its last observable stage. A timeout records cleanup confirmation separately. Run a second clean startup to distinguish first-use scanning, bridge reload and full process restart.

| Target | Execution the implementer must obtain |
| --- | --- |
| `x86_64-unknown-linux-gnu` | Native Linux x86_64 process with matching archive. Retain both existing Xvfb stock and extension suites and their cross-build inventory. |
| `aarch64-unknown-linux-gnu` | Native Linux ARM64 process with matching archive. Record unavailable provider binaries per feature. |
| `x86_64-pc-windows-msvc` | Windows x64 OS and native x64 host/binary. Use an interactive desktop for editor/UI probes and a private process tree. |
| `aarch64-pc-windows-msvc` | Windows ARM64 OS and measured host/binary machine types. Record an emulated host separately. |
| `aarch64-apple-darwin` | macOS ARM64 native host and binary. Diagnose stalls before script startup using the phase log. Require a full restart to verify autostart. |

Use `scripts/test-reaper.py`'s existing private profile and process setup as the integration point. Run the target's packaged executable, bundled modules and host Lua. Keep fixture projects, OS/build/architecture and provider evidence together. On unavailable machines emit a target-level blocked reason. Persistent fixtures live under the runner's chosen evidence directory. Preserve existing Linux release gates while other target records are partial.

## EVD-03 · Assemble the build coverage bundle

Add `scripts/build-coverage.py` to join expected entries to capability rows, load trusted inventories and compute counts. Canonical bundle layout is `coverage.json`, `profiles/<id>/profile.json`, `profiles/<id>/entries-00001.jsonl` and content-addressed logs, inventories, procedures and observations in sibling directories. Paths in all file references are relative to the bundle root. Stream UTF-8 JSONL shards of 1–4,096 rows. Enforce at most 8,192 shards per profile and a 1 MiB serialized row ceiling. Each manifest target contains all named profiles or an explicit untested/blocked reason. Sort rows by the full key and targets/profiles deterministically. Recompute each indexed file's SHA-256, byte/row counts, dates, and every status total. Reject a sum mismatch and fail closed on missing evidence. Publish the manifest and attachments together via the existing build workflow, including partial manifests on nonrelease builds. Verify them again after artifact download.

Set `verified` only when the inventory sources and documented gaps have been checked, all expected keys/contexts have reachable routes and all have a matching `passed` observation. Treat the reported ratio as passed rows divided by all expected rows in the named profile. An empty denominator yields no percentage. Report distinct inventory entry counts as well as context totals in the generated summary, and identify unenumerable surfaces. Composition is a finite, explicitly listed set. The build manifest's per-profile label never generalizes to another installation.

In the offline fixture, use two actions with the same command in different sections, one missing device, one stale provider fingerprint and one untested context. Assert raw counts, missing/substituted/duplicate row rejection, digest rechecks, distinct section keys, preservation of failed attempts and reopening of exactly the affected contexts. Validate success with a second inventory containing one independently verified entry. Run the membership checker against a generated 125,432-action inventory crossing shard boundaries.

## EVD-04 · Verify native edits and recovery

Extend `scripts/test-native.sh` and the Python suites listed in the handoff to write readbacks for all editing workflows in WF-01. Compare MCP results with probes in a separate ReaScript state, rendered-file/sample measurements, or dated manual/device observations. Reproducible setup creates a private project and captures a baseline; each case records before/after/undo effects and cleans the fixture. The coverage builder must keep a gap for each missing readback. Add fixtures for a request removed before dispatch, client disconnect after dispatch, project closure during a multi-step operation, bridge reload, two running instances, truncated/corrupt messages and both sides of the 1 MiB MCP request bound. Assert target and session isolation, released or expired handles, private spool cleanup, stdio recovery at the next line, retained edit outcome and absence of a duplicate edit on matching retry. Distinguish rejected, rolled back, completed and outcome unknown. A killed main-thread native call can leave an unknown outcome. Preserve its original journal.

## MCP-01 · Independent clients and cancellation

Use two maintained, independent stdio clients from different implementations (for example the Python and TypeScript SDK clients). Pin their package versions, runtime versions and lockfiles when implementing the harness. The repo's Python JSON-RPC wrapper remains a control. Start each client against the same isolated fixture, first stock and then with an extension. For every transcript capture requested/negotiated protocol, implementation identity, profile, separate structured/text results, tool errors, extension detection and UTC date. Record a stock absence check and an extension presence check against their respective profile IDs; checks that require the other profile can be explicitly blocked. Cover supported versions and an unsupported-version negotiation retry.

In `src/mcp.rs`, `serve` currently handles a whole request before reading the next line. A second line carrying `notifications/cancelled` cannot interrupt that in-flight handler. Send a real cancellation notification with the original request ID while work remains outstanding. Measure whether a subsequent ping and independent work progress. Test an unknown/completed ID, duplicate cancellation, and no response to the notification itself. Test the explicit cooperative job cancel route independently. Verify terminal job state, finalizer and readback. Client deadline, dropped transport, request cancellation, cooperative job cancellation and OS interruption are distinct outcomes. Keep a late completed result or unknown native effects when cancellation loses the race. Emit blocked/unsupported/protocol failure when observed. If transport changes are needed, preserve line framing/size, negotiated protocol, ordering within each request and single-thread host execution. Correlate concurrent responses by ID.

## MCP-02 · Conditional transport decisions

Record separate decisions using `transport-decision.schema.json`. Evaluate the official Rust SDK against measured stdio interoperability, cancellation, extra dependency cost, supported protocol versions, equivalent error bodies, package targets and adoption effort. An SDK prototype needs a named requirement, paired transcripts, explicit compatibility tests and rollback path. Streamable HTTP additionally needs a named client that requires HTTP and an approved access model that defines binding, authentication, origin checks, authority over local trusted Lua, session ownership, cancellation and disconnect. A passing gate authorizes a bounded prototype. Adopting an SDK or shipping a listening transport requires its own subsequent decision. Preserve stdio and existing CLI defaults throughout this plan.

## DIST-01 · Package the bridge and companion server

For v0.2.1, follow the [universal ReaperPkg plan](v0.2.1-reaperpkg.md). Ship one
`mcp-reaper-v0.2.1.ReaperPkg` with shared Lua sources, OS/architecture-prefixed
executables, worker manifests and an automatic native bootstrap. It replaces
the earlier ReaPack-first approach; ReaPack is not a v0.2.1 dependency.

Extend the experimental native adapter only after a disposable-host import
proves complete support-module installation and the intended action list.
`SCRIPT_NO_REG` must not be assumed to install a library without registration.
Require byte-identical modules, matching executable/build/protocol identity,
automatic launch, worker execution, upgrade and removal evidence per supported
platform. Preserve legacy analysis results across the 65,536-scalar boundary
and exercise waveform artifact export. Reject unsafe paths, collisions,
missing payloads and mismatched versions. The release plan owns the platform
layout, publication allowlist and exact acceptance gates.
[Native package format](https://www.reaper.fm/sdk/reaper-package-info.txt)

## DIST-02 · Install, upgrade and remove optional startup

The v0.2.1 native package uses the automatic bootstrap and ownership rules in
the [release plan](v0.2.1-reaperpkg.md). The explicit startup opt-in below remains
the contract for the separate manual installer.

Add a local helper for explicit startup integration against a selected resource directory. Test a fresh installation and adoption of an existing manual 0.1.5 installation. Default to no startup change. Identify the managed installation by canonical resource identity, install ID and the receipt. Before changing anything, enumerate intended writes and compare the current files with that receipt. Refuse to replace unrelated or locally modified files without a resolved conflict. Preserve everything outside the uniquely delimited, versioned managed block in `Scripts/__startup.lua`, including byte order mark, newlines, comments, permission bits and unrelated startup code. Preserve unsupported encodings and report a conflict. For Lua code with an early top-level return, place the block at a parser-valid location before existing code and verify startup order. The block loads the checked installed entry point once per instance. If zero or multiple markers are found where one is expected, leave the file intact and report a conflict.

Stage updates on the destination volume, serialize concurrent changes by resource identity, record a recoverable transaction, rename individual staged files, then commit the receipt last. On interrupted retry, resume only if recorded preimage/target digests still match. Preserve conflicting user edits and surface a recovery outcome. Never delete files that cannot be attributed to this receipt. Uninstall removes the exact owned block and unchanged owned files, including retired modules on upgrade. Remove an originally absent startup file only when it contains exactly the generated bytes. A package manager can own payload files independently; its uninstall path and helper must agree about which component removes each file. Avoid touching user projects, extension data or the MCP server used by another profile.

Acceptance includes fresh opt-in/out, repeated install/upgrade/uninstall, mixed newline or unsupported encoding, CRLF/BOM, custom startup, unrelated changes before/after the block, script containing top-level return, duplicate/edited marker, symlink outside the profile, partially updated files, competing installers and changed/deleted owned files. Check exact byte comparisons and startup after two cold launches. Require the uninstalled profile to run its original startup action with the managed bridge absent.

## DIST-03 · Archive signatures and macOS qualification

An archive signature binds the final archive bytes. Preserve existing SHA-256 files. Implement an explicit signing backend in CI and a public verification command with a pinned identity/trust root. A local offline fixture can use an ephemeral detached-signature key and a tampered archive to exercise verification success and failure. Keep archives unsigned when no authorized signing service or key is configured, and carry the explicit blocked/untested state. A checksum alone supplies no signature result.

On a credentialed native macOS runner, verify Developer ID Application identity and keychain access, sign the executable, verify its signature, package it in a notary-supported upload container, submit that container to Apple's notary service, and retain the accepted request identifier/log. Perform the end-user Gatekeeper assessment on the actual distributed artifact on a fresh machine. If stapling is required, choose a staplable distribution format and verify its ticket there. Record binary signing, notarization, Gatekeeper and detached archive verification independently. Compute final distribution digests and archive signatures after all byte-changing operations. Missing Apple developer/notary credentials, network access or a macOS test machine yields a blocked reason for that check. Store only public signer identifiers, verification times, hashes and scrubbed transcripts in records. CI log/artifact fixtures must contain no key material. Future publication uses the existing tag-only gate. [Apple notarization workflow](https://developer.apple.com/documentation/security/customizing-the-notarization-workflow)

## Running acceptance

Run `cargo test --locked --test planned_contracts` now to validate the proposals offline. The [implementation manifest](../../schemas/planned/work-packets.json) names the future commands and source files owned by each packet. Commands that name new scripts become runnable when their corresponding packet is implemented. Native and manual assertions require the named machine, provider or operator. Packaging tests use scratch directories and fixture keys.
