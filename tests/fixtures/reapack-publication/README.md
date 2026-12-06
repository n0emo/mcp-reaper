# ReaPack publication fixtures

These synthetic files exercise the real `scripts/package-bridge.py` publication
helper. They are never published or sent to a network.

- `bridge/` is a tiny declared Lua set with an entry point and two modules.
- `index.xml` lists exactly those three Lua files.
- `fake-indexer.py` stands in for the indexer process in the offline test; it
  renders each test template into a newly generated index. The test substitutes
  private HTTP response bytes for downloads and establishes no public hosting or
  native REAPER qualification.
- `git-config` is a fake staging-repository config that must be excluded.
- `unknown-sentinel.bin` is an undeclared blob that must be excluded.

The test also injects `.mcp-reaper-generated`, a `.git/` directory and a
worker-original symlink into the private generated tree before calling the
production publication helper and archive writer.
