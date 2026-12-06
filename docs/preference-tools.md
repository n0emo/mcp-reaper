# Preference tools

These tools expose a versioned, fail-closed application-preference registry for one REAPER instance. The handlers, read codecs, guarded writer and empty production registry are implemented and offline-tested. No real preference is currently qualified or writable.

- [Public tool schemas](../schemas/preference-tools.json)
- [Contract schemas](../schemas/planned/preferences/preference-contract.schema.json)
- [Registry schema](../schemas/planned/preferences/registry.schema.json)
- [Qualification schema](../schemas/planned/preferences/qualification.schema.json)
- [Implementation and qualification plan](preferences-plan.md)

## Status: empty production registry

The shipped registry in `bridge/mcp_reaper_preference_registry.lua` has:

```json
{
  "schema_version": 1,
  "profile_id": "unqualified",
  "inventory_revision": "unqualified",
  "registry_revision": "v1-empty",
  "entries": []
}
```

Therefore:

- `list_preferences` succeeds with an empty page and `total:0`.
- `get_preference` and `set_preference` reject any requested key with `unknown_key`.
- The read-only contract is implemented, but no key has independent native read evidence.
- No writable key is enabled. The gated read/runtime/persist pipeline is implemented and host-free tested, but the reviewed candidate list is empty and no actual native qualification pass exists. Do not interpret the tool presence or offline conformance as a native preference qualification.

## Target and identity

Preference tools are **instance-scoped**. The target is:

```json
{
  "target": {
    "instance_id": "INSTANCE-ID-FROM-LIST-INSTANCES"
  }
}
```

`target.project_id` is rejected at both the Rust and Lua boundaries. These tools do not select, switch or mutate a project tab. There is no caller-supplied native variable name, provider, fallback or project pointer.

Runtime instance IDs are 32 lowercase hexadecimal characters. Result scopes include:

| Field | Meaning |
| --- | --- |
| `instance_id` | The live bridge instance. |
| `session_id` | The bridge session that owns the observation revisions. |
| `profile_id` | The qualification profile identity. |
| `registry_revision` | Opaque revision of the selected registry, profile and session. |

Observation revisions are bound to the instance, bridge session, profile, inventory revision, registry revision, canonical/raw INI identity, stable key, backend and exact native value (including unrelated bits). A new session, registry, provider family, profile or INI identity invalidates old revisions.

## Tools

### `list_preferences`

Inputs:

| Field | Rules |
| --- | --- |
| `target` | `{instance_id}` only. |
| `query` | Optional string, at most 128 bytes. ASCII `A-Z` is folded for matching; other UTF-8 is exact. |
| `offset` | Integer 0 through 256; default 0. |
| `limit` | Integer 1 through 64; default 32. |
| `expected_registry_revision` | Required when `offset` is greater than 0; must match the current revision. |

The result is `status:"ok"` with `scope`, `inventory_revision`, `offset`, `total`, `next_offset` and `entries`, or `status:"rejected"` with `error`. Entries are sorted by stable key. `total` is after filtering. An offset past the end returns an empty page and `next_offset:null`. Subsequent pages must keep the target and query stable and supply the first page's `registry_revision`; otherwise the call is rejected as `registry_changed`.

### `get_preference`

Inputs are `target` and a stable registry `key`. The key is never a native INI name. A successful result contains:

```json
{
  "status": "ok",
  "scope": { "instance_id": "...", "session_id": "...", "profile_id": "...", "registry_revision": "..." },
  "observation": {
    "key": "stable.key",
    "revision": "opaque-observation-token",
    "value": { "type": "integer", "value": "42" },
    "provider": "core",
    "read_source": "memory",
    "raw_text": "42",
    "raw_integer": null,
    "supported_modes": ["runtime", "persist"]
  }
}
```

- `raw_text` preserves the exact core getter text (or `null` for typed-only SWS reads).
- `raw_integer` is the full unsigned width-specific word for `bit_flag`; otherwise `null`.
- `supported_modes` is empty for a read-only entry.
- `false` from the core getter is `read_failed` even when the text is empty.
- Empty text is accepted only when the registered codec permits it.

### `set_preference`

Inputs are `target`, `key`, `mode`, typed `value` and `expected_revision` from the latest observation.

| Mode | Behavior |
| --- | --- |
| `runtime` | Requests an in-memory update with core mode 0. Persistence is `not_requested`. |
| `persist` | Requests a durable global update with core mode 1. It returns `persistence:"acknowledged"` only for a qualifying core acknowledgment; otherwise `unknown`. |

The handler re-reads immediately before dispatch and rejects a missing, stale or cross-key revision before any setter call. A runtime same-value write returns `unchanged` without dispatch; a persist same-value write still dispatches because durable storage was explicitly requested.

Result statuses:

| Status | Meaning |
| --- | --- |
| `applied` | The host acknowledged the update and the independent post-write readback matched the requested typed value. For bit fields, all unrelated bits also match. |
| `unchanged` | Runtime same-value request; no setter was called. |
| `uncertain` | The dispatch started but acknowledgment, readback or unrelated bits do not prove the result. The result remains a normal MCP result and carries `possibly_changed:true`, the last observation, host result and typed error. |
| `rejected` | A pre-dispatch domain rejection. MCP reports `isError:true` and retains the complete typed envelope in `structuredContent`; `dispatched:false`. |

Only core return code 1 acknowledges a core global update. A qualified SWS runtime setter may acknowledge its own runtime write through its success flag; SWS persistent writes are not used. Core code 2 is `scope_mismatch` and quarantines the key for the live session. Code 0, undocumented codes and setter exceptions are uncertain. After any uncertain outcome the previous guard is invalidated; recovery begins with a fresh `get_preference` and a new guarded write, never an automatic retry.

`activation` comes from the per-mode registry qualification. `effective_state` stays `unknown` until an independent effective-value check actually runs. `persistence:"acknowledged"` does not prove restart survival.

## Typed values

| Registry type | Wire value |
| --- | --- |
| boolean | `{ "type": "boolean", "value": true }` |
| integer | `{ "type": "integer", "value": "-42" }` — canonical signed decimal, no `+`, leading zero, `-0` or exponent |
| number | `{ "type": "number", "value": 1.5 }` — finite, locale-independent, negative zero rejected |
| string | `{ "type": "string", "value": "text" }` — NUL-free well-formed UTF-8, bounded in bytes |
| enum | `{ "type": "enum", "value": "public-label" }` — mapped to an exact registered host text |
| bit_flag | `{ "type": "boolean", "value": true }` — boolean public bit, with the full native word preserved |

The registry entry supplies the range, enum choices, boolean texts, string byte bound, bit width and single-bit mask. A caller cannot select a provider, fallback, native name or arbitrary mask.

For the optional SWS typed fallback, the declared failure sentinel must be outside the **full width-and-sign native domain**, not merely outside the public example values. This applies to integer ranges and to `bit_flag` entries at widths 8, 16 and 32. A 64-bit bit flag has no representable SWS sentinel outside the full 64-bit Lua-integer domain, so a width-64 SWS bit flag is rejected rather than admitted with an unverifiable sentinel. At the setter boundary, a signed sub-64 bit word is converted to its signed canonical native integer (for example, `128` at width 8 is sent to the setter as `-128`); the public `raw_integer` remains the unsigned width-specific magnitude.

## Errors

A rejection is `{status:"rejected",error:{code,message}}`; `set_preference` adds `dispatched:false`. Error codes are:

`unknown_key`, `provider_unavailable`, `profile_mismatch`, `registry_changed`, `stale_revision`, `unsupported_mode`, `type_mismatch`, `out_of_range`, `invalid_encoding`, `read_failed`, `unrecognized_value`, `scope_unqualified`, `scope_mismatch`, `native_rejected`, `readback_failed`, `readback_mismatch`, `ambiguous_outcome`, `invalid_mask`, `profile_unavailable`.

Known registry keys are distinguished from unknown keys and from keys registered only for another profile. With the shipped empty registry, every key is `unknown_key` and no setter is reached.

## Qualification boundary

The native `--qualify` mode currently records a blocked result because the reviewed candidate list is empty; no host is started and no setter is called. The gated pipeline itself is implemented and host-free tested: it validates reviewed candidate fields and exact repository-relative evidence (`path`, bytes, SHA-256, procedure and dated observations), matches the live profile/inventory/provider identity and INI digest with measured build/platform data retained, and supports separate read, runtime and persist records. Before any setter, the live read must match the reviewed baseline's exact typed value plus any declared baseline raw text/raw integer; otherwise the write modes fail or block with zero setter calls. A successful write/restore uses the captured pretest live baseline. Runtime uses guarded writes, independent effect and restore; persist additionally uses normal quit, restart of the same preserved profile, persisted readback, effective behavior, restore, second quit/restart and restored verification. Ambiguous writes are never retried or auto-restored. A complete reviewed candidate would execute these phases on the disposable host, but none exists and no actual native pass has been recorded.

A matching INI text, successful setter, `not_applicable` check or schema fixture never grants eligibility by itself. The registry stays empty until a reviewed `(key,native name,type,scope,mode,profile,provider version,inventory revision)` record has the required evidence. No native preference claim is made by this guide or by the shipped tool schemas. See [the preference implementation and qualification plan](preferences-plan.md) for the recorded blocked outcome and evidence rules.
