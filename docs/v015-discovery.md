# Inventory history and qualification

An inventory describes one running REAPER installation. Use `target.instance_id` to select that installation. The discovery revision identifies a catalog, and the project revision identifies one project state. Use `expected_revision` with successive search pages or an API call so they refer to the catalog you inspected. [Discovery and invocation](v014-tools.md)

## Find APIs and actions

`search_apis` combines exact `namespace`, `provider`, `object`, `operation`, `context` and `available` filters with an optional text query. For example, `{"object":"track","operation":"read","context":"bridge","available":true}` finds observed track reads that the bridge can invoke. Built-in tags come from known API naming conventions. A nullable object or operation means the bridge lacks a classification. A context tag helps find related APIs. Use the symbol description, call limitations and provider documentation to determine its prerequisites.

`search_actions` supports exact `section_id` and `context` filters. Contexts include `main`, `main-alt-recording`, `midi-editor`, `midi-event-list`, `midi-inline-editor`, `media-explorer` and `crossfade-editor`. Main alternate sections share the `main` context and retain their own section IDs. Additional sections use `section-<id>`. Compare or resolve named commands by section. Numeric command IDs for custom actions and registered scripts can change between installations.

`search_extensions` supports `available: true` for providers with recognized runtime exports and `available: false` for the remaining records. The extension's `installed` flag and `evidence` distinguish files observed on disk from recognized runtime exports.

## Supply a module manifest

Pass absolute paths in `refresh_api_inventory.manifest_paths` to add declarative metadata from up to eight local, versioned JSON files. The array replaces the profile's configured paths. An empty array clears them. Each manifest is limited to 128 KiB. The API IDs in the supplied manifests must be unique across files. An explicit refresh with an invalid manifest leaves the current catalog in place. Later scans reread the configured files and report unreadable or invalid files in the profile's `manifest_errors`. [Manifest schema](../schemas/module-manifest.json)

```json
{
  "schema_version": 1,
  "module": {"id": "track_utils", "name": "Track utilities", "version": "1.2.3"},
  "apis": [
    {
      "namespace": "track_utils",
      "name": "track_count",
      "signature": "integer track_utils.track_count(ReaProject project)",
      "object": "track",
      "operation": "read",
      "contexts": ["native-script"],
      "examples": [{"title": "Count tracks", "source": "return track_utils.track_count(0)"}]
    }
  ]
}
```

A manifest can supply symbol signatures, object and operation tags, context tags, deprecation notes and examples. Examples are returned as text. Module versions are caller declarations exposed in `manifests`. Importing a manifest does not execute or load a module. Symbols in a custom module namespace are discoverable and can be described, with their available and callable flags unset. In `reaper`, `gfx` and `reaper.array`, direct call availability comes from a matching live export and the bridge's applicable invocation route. A `manifest_export:` evidence string shows that an observed export matched a caller-attributed symbol. It leaves the provider's independently measured availability unchanged.

When installed help and a manifest both declare a symbol, installed help supplies the primary descriptor. A conflicting manifest signature or multiple declarations in the generated help appear in `signature_discrepancies`. Multiple installed declarations leave the primary signature unknown. Installed-help deprecation annotations and explicit manifest deprecation details appear in `deprecated`. `call_api` uses the installed-help parameter checks, where available. [API catalog schemas](../schemas/discovery-tools.json)

## Retain and compare evidence

`list_api_inventory_history` pages the snapshots retained in the bridge spool. The first catalog request captures an inventory, and a refresh publishes a new snapshot when its rows, configured sources or execution profile change. A bridge using the same private spool and REAPER profile can find the previous inventory after a restart. Each entry gives the capture time, REAPER build, OS string, architecture, Lua and bridge versions, catalog counts and a local `artifact_path`. A reported architecture of `unknown` means the native version strings did not identify it.

`compare_api_inventories` accepts `from_revision`, `to_revision` and one `category` (`apis`, `actions` or `extensions`). The MCP executable compares retained files outside REAPER's event loop. It pages added, removed and changed records with their before and after values. API comparisons also flag changes in signature evidence and deprecation details. Source paths, build labels and digests remain in each snapshot. A changed or missing signature records a difference in available metadata, which may come from a different help source. The selected provider, platform and prerequisites still matter when testing an invocation.

Each revision has an immutable JSON artifact up to 64 MiB and a small index file in the private spool's `inventory` directory. Copy both files for each revision into a comparison spool to compare captures from different builds or hosts. Historical artifacts include local help and manifest paths, installed file evidence, action names and manifest examples. The native integration suite can retain artifacts with `--artifact-dir` or `MCP_REAPER_ARTIFACT_DIR`. Its `test-run.json` identifies actual baseline captures separately from revisions exercised with synthetic help or module fixtures. Supply a second native build with `--comparison-reaper` or `MCP_REAPER_COMPARISON_EXE` to exercise differences between builds. [Artifact schema](../schemas/api-inventory-artifact.json) · [Native test suite](../scripts/test-discovery.py)

The bridge also writes a compact recovery file to speed up its first inventory check after a restart. The JSON artifact remains the portable source for comparisons. If the recovery file is missing or fails validation, the bridge reads the JSON artifact to compute the same changes and revision. On a large inventory this fallback can take longer than the default request timeout.

The native suite reconnects a new MCP client to the same bridge and checks persisted data after a restart. On Linux it starts a new REAPER process with the same isolated profile. On macOS it reloads the bridge in the running REAPER process and checks that a new bridge session reads the saved inventory. [Native test suite](../scripts/test-discovery.py)

## Read profile evidence

`get_api_qualification_profile` identifies the installation and reports catalog counts, recorded manifests, provider availability, any observed native version, and observed runtime-export and callable-route counts. Where a native version probe returned a value, the provider has `qualification: "version_probe_passed"`. Other providers have `qualification: "unverified"`. Callable-route counts describe how many observed symbols the bridge can route. They do not claim a passing invocation for every symbol or its required UI, project, resource or device context. The profile distinguishes `runtime_export`, `installed_only`, `manifest_only` and `absent` provider evidence. [Coverage acceptance criteria](../TODO.md)
