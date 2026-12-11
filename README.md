# mcp-reaper

Control REAPER from an MCP client: edit tracks, FX, MIDI and media; render and
analyze audio; discover installed APIs; run Lua and background jobs.

A local Rust server connects to REAPER through a Lua bridge. No extra REAPER
plug-ins, Python installation or network service is required for basic use.

## Install

Requires **REAPER 7.86+**.

1. Download your OS/CPU package from [Releases](https://github.com/n0emo/mcp-reaper/releases/latest).
2. Extract it, keeping the executable and complete `bridge/` folder together.
3. In REAPER, open **Actions → Show action list → New action → Load ReaScript**,
   select `bridge/mcp_reaper_bridge.lua`, and run it.
4. Add the executable to your MCP client's configuration:

```json
{
  "mcpServers": {
    "reaper": {
      "command": "/absolute/path/to/mcp-reaper"
    }
  }
}
```

On Windows, use `mcp-reaper.exe` and escaped backslashes in JSON paths.
Keep REAPER running with the bridge active. Run the bridge again after a REAPER
restart. When upgrading, replace both the executable and the complete bridge.

The **ReaPack archive** installs the Lua bridge; the server executable is still
required. See [installation and startup options](docs/build.md#managed-bridge-installation-and-startup)
for managed installation and the optional analysis worker.

Lua tools can execute local code. Connect only trusted clients.

## Documentation

- [Tracks and FX](docs/track-tools.md) · [MIDI](docs/midi-tools.md)
- [Projects and background jobs](docs/v013-tools.md) · [Lua execution](docs/lua-execution.md)
- [Media, rendering and audio analysis](docs/workflow-tools.md) · [Artifacts](docs/artifact-tools.md)
- [API discovery and native scripts](docs/v014-tools.md) · [Inventory and edit recovery](docs/v015-tools.md)
- [Build and packaging](docs/build.md) · [Roadmap](TODO.md)

## Build

With stable Rust installed:

```sh
cargo build --locked --release
```

The executable is written to `target/release/`. See the build guide for packaging
and platform-specific validation. macOS release packages are unsigned and not notarized.

## License

[MIT](LICENSE).
