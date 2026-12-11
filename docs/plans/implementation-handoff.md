# Implementation handoff for the REAPER roadmap

The next release has a focused [v0.2.1 ReaperPkg plan](v0.2.1-reaperpkg.md): one
universal native installer with automatic executable/worker installation and
bridge startup, plus an action to copy the active profile's executable path and
MCP configuration. It replaces the ReaPack approach for v0.2.1 and extends
DIST-01/DIST-02 below; the manual installer's startup opt-in remains unchanged.

> **Implemented surfaces:** The current offline-validated artifact and preference interfaces are documented in the
> [artifact tool guide](../artifact-tools.md) and [preference tool guide](../preference-tools.md). The packets below
> remain review and native-qualification gates; this note does not mark a packet, provider, platform or workflow accepted.

Start with one ID in the [work packets](../../schemas/planned/work-packets.json). Each packet has a source anchor, dependencies, minimum capability, exact implementation paths, contracts, failure cases and acceptance commands. Find all entries with an empty `depends_on` list to see the initial queue. Use the packet's domain plan for the sequence of operations, units, limits, readback and cleanup rules.

| Domain | Initial packets | Follow-on work |
| --- | --- | --- |
| Native API, actions and jobs | RT-01 provider ownership, RT-03 action context, RT-04 process isolation | RT-02 callback lifetime and RT-05 paired composition. [Runtime preparation](runtime-preferences.md) |
| Application preferences | MCP-00 result serialization, then PREF-01 reads and registry | PREF-02 guarded writes, PREF-03 qualification per key and write mode. [Preference preparation](runtime-preferences.md) |
| Large artifacts and real workflows | MCP-00, then ART-01 private spool and lease operations | ART-02 export, ART-03 worker, WF-01 workflow observations and WF-02 native-only investigation. [Artifacts and workflows](artifacts-workflows.md) |
| Native evidence and distribution | EVD-01 profile and per-context evidence, DIST-01 package metadata | EVD-02 startup, EVD-03 coverage, EVD-04 interruption, MCP-01 client runs, MCP-02 transport decisions, DIST-02 installer and DIST-03 signing. [Qualification and distribution](evidence-distribution.md) |

## Taking a packet

1. Read the referenced roadmap item, domain plan, schemas and examples. Check its predecessor acceptance results. `source_paths` names the files to edit or add during implementation. Select a single capability, provider, context or package where the packet describes a repeatable qualification unit.
2. Run the offline contract suite. It compiles the schemas with only local references, validates fixtures, checks packet dependencies and confirms each open roadmap bullet, musical workflow row and preference proposal has an owner.
3. Implement the packet through its normal routing and storage paths, then execute its acceptance and interruption cases. Promote descriptor records into the existing registration path only after their handlers, result validation and tests are present. Resolve nested schema references into standalone descriptors when promoting a public tool. Current published descriptors compile independently and clients may have no access to this repository's schema registry.
4. Preserve historical inventory versions, published tool names, default protocol behavior, package naming and on-disk v1 records. Version new file formats and support existing manual installations. New session resources and preference observations carry explicit ownership and expire across incompatible bridge generations.
5. Record the named profile, independent readback, actual command and remaining gaps when qualifying a claim. A schema-valid synthetic fixture verifies the contract. A native pass requires its own run; an operator check requires the dated observation. Leave missing evidence explicitly blocked, untested or unsupported.

A code implementer can write file/stdio logic and deterministic tests. A native-probe implementer needs the named host/profile to qualify a route. Operator work names its hardware, plug-in or UI dependency. Maintainer decisions and credentialed signing each require their own prerequisites. An implementation worker can complete offline portions while reporting outstanding qualification. The manifest deliberately separates conditional SDK/HTTP evaluation and the native-only investigation from shipping those features. File-only/offline preference editing remains a future design requiring a closed profile and recovery evidence.

## MCP-00 · Shared tool outcome mapping

The current `src/mcp.rs` translates `Result<Value, String>` into either a successful `structuredContent` object with a text mirror or `isError: true` with a text message. Before registering preference and artifact tools, introduce an explicit internal result variant in `src/tools.rs`, carry it through `src/tools/schema.rs`, and serialize it in `src/mcp.rs`. Keep the existing successful and generic-error branches for current callers. Match the new variant at the named handler boundary. User-provided Lua/plug-in data can contain arbitrary fields named `error` or `status`.

| Condition | JSON-RPC response |
| --- | --- |
| Malformed/oversized JSON line, invalid protocol request, unknown method or invalid method parameters (including unknown tool) | Existing top-level `error` object with appropriate parse/request/method/params code and request ID where known. Notifications with no ID retain notification semantics. |
| A known tool receives schema-invalid arguments, missing bridge or invalid response | Existing tool `result` with `isError: true` and one text item. Preserve any existing edit-outcome uncertainty diagnostic after dispatch. |
| An artifact operation returns a domain rejection, or a preference tool returns `status: rejected` | Tool `result` with `isError: true`, original typed result as `structuredContent`, and its error message as the text item. Preserve the full artifact `operation,error` shape or preference `status,error` shape and its `dispatched` field where applicable. |
| A started preference write has an ambiguous or partly observed outcome | Normal tool `result` with the complete typed `status: uncertain` payload and its serialized text mirror. Preserve `possibly_changed`, last observation and host result. Recovery starts with a fresh read. |
| Accepted asynchronous work or terminal execution failure observed by a job read | The start returns its job identity. The successful status read returns the original job state and domain failure data when applicable. A status read can succeed while the observed job failed. |
| Other domain success or existing edit group rollback/unknown outcome | Preserve the domain payload as successful `structuredContent` plus its serialized text mirror. |

Use synthetic bridge replies through the stdio integration test. Assert the response ID, exclusive `error`/`result`, MCP `isError`, exact `structuredContent`, and text content. Exercise malformed protocol, invalid arguments before dispatch, typed rejection with zero side effects, successful and uncertain preference writes, failed job reads (including a successful read of a failed job), and a legacy payload whose application data contains an `error` key. Implement bounded text handling on the planned diagnostic route and retain the complete typed uncertain result. [Planned failure and uncertainty schema](../../schemas/planned/tool-response.schema.json)

## Verify the preparation

```sh
cargo test --locked --test planned_contracts
cargo test --locked
```

Examples are synthetic request, result and evidence objects. Cross-record checks such as digest recomputation, inventory membership, monotonic time, equality of revisions, total/uniqueness counts, measured callback quiescence and startup file preservation require the packet's semantic tests. Until these packets are implemented, the published root-level schemas and the shipped tool registry describe the 0.1.5 behavior. The nested planned contracts become implementation inputs for later work.
