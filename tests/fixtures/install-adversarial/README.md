# Installer adversarial fixtures

`scripts/test-install-adversarial.py` uses these inputs. Every fixture is
synthetic; none is copied from a real REAPER profile.

## Public helper interface exercised

The test discovers options from `scripts/install-bridge.py --help` before it
uses them. The current helper exposes:

```sh
python3 scripts/install-bridge.py install   --resource-dir DIR --payload PAYLOAD_DIR [--manifest PACKAGE.json] [--startup|--no-startup]
python3 scripts/install-bridge.py install   ...              # repeat to upgrade
python3 scripts/install-bridge.py uninstall --resource-dir DIR
python3 scripts/install-bridge.py status    --resource-dir DIR
python3 scripts/install-bridge.py recover   --resource-dir DIR
```

The suite also accepts a `--package`-style helper with a separate `upgrade`
subcommand. A refusal exits non-zero, emits no success status, preserves user
bytes, and reports a conflict. `--adopt-existing` is required when identical
files already exist without a receipt.

Interruption is tested without a private hook where the host supports immutable
files: one package destination is made un-renameable so the transaction stops
after earlier renames. A retry must resume from the journal only while recorded
digests still match. Elsewhere the suite uses `--fail-after`, `--failpoint` or
`MCP_REAPER_INSTALL_FAILPOINT` when advertised.

## Package layout

`package.json` matches `schemas/planned/distribution/package.schema.json` and
lists flat `bridge_files[].source` paths. The `payload/` directory holds those
Lua modules beside `mcp_reaper_bridge.lua`. Destinations are
`Scripts/mcp-reaper/*.lua` under the resource root. Startup integration targets
`Scripts/__startup.lua`.

## Startup byte fixtures

| Fixture | Purpose |
| --- | --- |
| `startup/bom-crlf.lua` | UTF-8 BOM, CRLF, executable permission round trip |
| `startup/mixed-newlines.lua` | Mixed LF and CRLF outside the managed block |
| `startup/early-return.lua` | Top-level return before any managed logic |
| `startup/custom-code.lua` | User code with no trailing newline |
| `startup/utf16le.lua` | Unsupported encoding refused without a rewrite |
| `startup/empty.lua` | Empty file boundary |
