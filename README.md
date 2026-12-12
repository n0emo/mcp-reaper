# mcp-reaper

Control REAPER from an MCP client: edit tracks, FX, MIDI and media; render and
analyze audio; discover installed APIs; run Lua and background jobs.

A local Rust server connects to REAPER through a Lua bridge. No ReaPack, Python
or extra plug-ins are required.

## Install

Requires **REAPER 7.86+**.

1. Download `mcp-reaper-v0.2.2.ReaperPkg` from [Releases](https://github.com/n0emo/mcp-reaper/releases/latest).
2. Drag `mcp-reaper-v0.2.2.ReaperPkg` onto REAPER (or open it with REAPER), confirm the import, and restart REAPER.
3. On restart, REAPER automatically prepares the executable and starts the bridge.
4. Open **Actions → Show action list**, run **MCP REAPER: Show executable path**, and paste the displayed configuration into your MCP client:

```json
{
  "mcpServers": {
    "reaper": {
      "command": "/absolute/path/to/mcp-reaper"
    }
  }
}
```

Use **MCP REAPER: Toggle bridge autostart** in the Action List to disable or
re-enable automatic bridge startup, or **MCP REAPER: Start bridge** to start it
manually.

If you prefer manual installation instead of `.ReaperPkg`, download your
OS/CPU `.tar.gz` or `.zip` archive from Releases, extract it keeping the
executable and `bridge/` folder together, load `bridge/mcp_reaper_bridge.lua`
from REAPER's Action List, and point your MCP client at the extracted executable.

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
