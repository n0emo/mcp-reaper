set positional-arguments

default:
    @just --list

# Format the Rust source.
fmt:
    cargo fmt --all

# Check formatting and compile all targets for the host.
check:
    cargo fmt --all -- --check
    cargo check --locked --all-targets

# Run the tests on the host.
test:
    cargo test --locked

# Exercise MIDI tools in an isolated REAPER instance.
test-reaper: build
    python3 scripts/test-reaper.py

# Build a native release executable.
build:
    cargo build --locked --release

# Start the MCP server on stdin and stdout.
run *args:
    cargo run --locked -- "$@"

# Build a release executable for a Rust target triple.
cross target:
    bash scripts/build-release.sh "$1"

# Build and archive a release for the target triple, or for the host by default.
package target="":
    bash scripts/package.sh "$1"

# Exercise take discovery and MIDI editing in an isolated REAPER instance.
test-midi: build
    python3 scripts/test-midi.py

# Exercise tracks, routing, FX chains and automation in an isolated REAPER instance.
test-tracks: build
    python3 scripts/test-tracks.py

# Exercise instance selection, typed values, resources and recoverable jobs.
test-runtime: build
    python3 scripts/test-runtime.py

# Exercise projects, markers, tempo maps and timeline editing.
test-timeline: build
    python3 scripts/test-timeline.py

# Exercise media, take FX, transport, render, audio analysis and UI tools.
test-workflows: build
    python3 scripts/test-workflows.py

# Run every isolated real-host integration suite.
test-native: build
    bash scripts/test-native.sh

# Inventory installed APIs, extensions and actions, and invoke generated API descriptors.
test-discovery: build
    python3 scripts/test-discovery.py

# Exercise independent native ReaScript identities, callbacks and cleanup.
test-native-scripts: build
    python3 scripts/test-native-scripts.py

# Exercise durable inventory, edit requests, actions and extension adapters.
test-v015: build
    python3 scripts/test-v015.py
