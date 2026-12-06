# Adversarial coverage fixtures

`scripts/test-coverage-adversarial.py` drives the real EVD-01 producer
(`scripts/qualification.py`) and EVD-03 verifier (`scripts/build-coverage.py`)
as black boxes. The checked-in files only supply inventories, contexts, release
expectations and fixture bundles; the suite generates evidence, observations,
mutations and the 125,432-entry inventory at run time.

A schema-valid fixture is never reported as a passed native row. Every pass
needs generated procedure/log evidence for that cell, and the verifier must
reject a pass with no independent observation.

## Producer (EVD-01)

```sh
python3 scripts/qualification.py \
  --inventory inventories/partial.json \
  --fixture-bundle fixtures/stock.json \
  --target x86_64-unknown-linux-gnu \
  --os-version "Fixture OS 1.0" --reaper-build 7.86/fixture \
  --lua-version "Lua 5.4" --bridge-version 0.1.5 \
  --commit bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --profile-kind stock --captured-utc 2026-01-01T12:00:00Z \
  --contexts tests/fixtures/coverage-adversarial/contexts-adversarial.json \
  --provider reaper=7.86/fixture \
  --output out
```

The module also exposes `make_profile`, `compute_profile_id`,
`build_denominator`, `build_capability_rows`, `validate_profile` and
`validate_capability_row`. The suite uses the CLI for producer coverage and the
documented API only where the CLI cannot express a value (for example a null
provider version through `build-coverage` providers).

Requirements exercised by the suite:

* `profile_id` is the lowercase SHA-256 of the compact UTF-8 JSON array
  `[target, os_version, reaper_build, lua_version, bridge_version, commit,
  inventory_sha256, fixture_bundle_sha256]`.
* `inventory_revision` comes from `inventory.revision`; a non-v1 artifact or a
  blank revision is rejected.
* File records carry the real byte count and SHA-256. A measured provider
  version is preserved; an unknown version stays `null`.
* Two actions with the same command in different native sections keep their
  distinct section-prefixed catalog keys.

## Verifier (EVD-03)

```sh
python3 scripts/build-coverage.py --input SOURCE --output OUT \
  --contexts tests/fixtures/coverage-adversarial/contexts-adversarial.json
python3 scripts/build-coverage.py --check --output OUT
```

`SOURCE` follows `load_source` in `build-coverage.py`:

```
source.json                 # schema_version, target, commit, build_version,
                            # generated_utc, os_version, variants[]
variants/*.json             # optional extra variant objects
inventories/<name>.json
fixtures/<name>.json
observations/<name>.jsonl   # capability rows for a variant
previous/                   # optional prior published coverage bundle
```

A variant names `profile_kind`, `target`, `inventory`, `fixture_bundle`,
`providers`, optional `observations`, `workflow_observations`, `native_runs`,
`captured_utc` and `previous_profile_id`. Provider records accept a measured
`fingerprint` or a `binary`/`declaration` source. `version: null` is valid.

The complete denominator is every inventory catalog key (APIs, actions and
provider declarations) plus the finite release inventory from the contexts
file. Required contexts come from `default_contexts`, matching `rules` and
exact `overrides`. Exact catalog keys are preserved, including action section
prefixes and case.

Published layout and verification:

```
coverage.json
summary.json
contexts.json
release.json
profiles/<profile_id>/profile.json
profiles/<profile_id>/entries-00001.jsonl
inventories/<sha256>.json
fixtures/<sha256>
logs/<sha256>
procedures/<sha256>
```

Every reference is bundle-relative. Verification recomputes SHA-256 and byte
counts, resolves real paths below the root, and rejects traversal, absolute
paths and escaping symlinks. Rows are keyed by
`(profile_id, inventory_revision, kind, entry_key, context)`; duplicate,
missing, unknown and inherited rows fail closed. Shards contain 1..4096 rows,
there are at most 8192 shards, and no serialized row exceeds 1 MiB.

`summary.json` carries per-profile `expected_contexts`, `counts`,
`passed_ratio`, `coverage`, `discovery`, `reachability`, `composition` and
`manual_dates_utc`. `passed_ratio` is `passed / expected` as a fraction or
`null` when the denominator is empty. **An empty denominator must assemble,
report `passed_ratio: null`, and never substitute 0 or 100.**

A `passed` row needs a non-`none` route, all prerequisites `present`, at least
one readback, matching expected/observed values, and an independent observation.
A tool-call/`client_transcript` log is not an independent native readback. A
`blocked` row needs a missing/unknown prerequisite. A `reopened` row needs the
digest of the exact previous row line (canonical compact JSON without the
newline), and only cells whose dependency fingerprint changed may reopen.

## Fixtures

* `inventory-partial.json` — two APIs, two actions with the same command in
  sections 0 and 1, SWS installed-but-unavailable and the measured reaper
  provider.
* `inventory-verified.json` — one independently verifiable API.
* `inventory-empty.json` — empty catalogs for the empty-denominator case.
* `contexts-adversarial.json` — bounded release inventory plus the section-1
  alternate-main rule.
* `contexts-verified.json`, `contexts-empty.json` — bounded release inventories.
* `fixtures/{stock,extensions,custom}.json` — distinct fixture-bundle bytes.

The suite additionally generates an inventory with 125,432 actions, assembles
it across 4096-row shard boundaries, and checks membership, boundary
duplicates, sorting, counts and deterministic output.
