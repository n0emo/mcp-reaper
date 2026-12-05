#!/usr/bin/env python3
"""Exercise the MCP executable against an isolated, real REAPER project."""

import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import time


ROOT = Path(__file__).resolve().parents[1]
PROJECT_NAME = "MCP test.rpp"
TRACK_NAME = "Synth Δ 漢字"
WAIT_SECONDS = 10


def prepare_profile(scratch):
    """Use a private profile and reuse read-only plug-in scan caches when available."""
    if os.environ.get("REAPER_RESOURCE_DIR"):
        resources = Path(os.environ["REAPER_RESOURCE_DIR"])
    elif sys.platform == "darwin":
        resources = Path.home() / "Library/Application Support/REAPER"
    elif os.name == "nt":
        resources = Path(os.environ.get("APPDATA", Path.home())) / "REAPER"
    else:
        resources = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "REAPER"
    for pattern in ("reaper-vstplugins*.ini", "reaper-clap*.ini"):
        for cache in resources.glob(pattern):
            if cache.is_file():
                shutil.copyfile(cache, scratch / cache.name)
    ini = scratch / "reaper.ini"
    settings = "[reaper]\naudiomode=5\nnewprojdo=0\nvstpathlinux=\n"
    if sys.platform == "darwin":
        settings += "audiocfgopen=0\ncoreaudioindevnew=<default>\ncoreaudiooutdevnew=<default>\n"
    elif sys.platform.startswith("linux"):
        # Linux has its own driver selection key; audiomode is ignored there.
        settings += ("linux_audio_mode=2\nlinux_audio_srate=44100\nlinux_audio_bsize=256\n"
                     "linux_audio_nch_in=2\nlinux_audio_nch_out=2\n")
    ini.write_text(settings, encoding="utf-8")
    return ini


@contextmanager
def run_process(command, **options):
    if sys.platform == "darwin" and Path(command[0]).name.lower() == "reaper" and "-ApplePersistence" not in command:
        command = [*command, "-ApplePersistence", "NO"]
    if os.name == "posix":
        options.setdefault("start_new_session", True)
    with subprocess.Popen(command, **options) as process:
        try:
            yield process
        finally:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            elif process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                process.wait()


class Mcp:
    def __init__(self, process):
        self.process = process
        self.next_id = 1
        self.lines = Queue()
        Thread(target=self.read_replies, daemon=True).start()

    def read_replies(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def call(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        self.send({"id": request_id, "method": method, "params": params or {}})
        try:
            line = self.lines.get(timeout=WAIT_SECONDS)
        except Empty:
            raise RuntimeError(f"Timed out waiting for MCP method {method}") from None
        if line is None:
            raise RuntimeError(f"MCP exited while handling {method}")
        reply = json.loads(line)
        assert reply.get("jsonrpc") == "2.0" and reply.get("id") == request_id, reply
        assert "result" in reply, reply
        return reply["result"]

    def tool(self, name, arguments, error=False):
        result = self.call("tools/call", {"name": name, "arguments": arguments})
        assert result.get("isError", False) == error, result
        if not error:
            coverage = os.environ.get("MCP_REAPER_COVERAGE_FILE")
            if coverage:
                with open(coverage, "a", encoding="utf-8") as evidence:
                    evidence.write(json.dumps({"tool": name}) + "\n")
            return result["structuredContent"]


def wait_for_file(path, reaper):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        if reaper.poll() is not None:
            raise RuntimeError(f"REAPER exited with status {reaper.returncode}")
        time.sleep(0.02)
    raise RuntimeError(f"REAPER did not write {path.name} within {WAIT_SECONDS} seconds")


def snapshot(scratch, reaper):
    path = scratch / "snapshot"
    (scratch / "snapshot.request").touch()
    rows = wait_for_file(path, reaper).splitlines()
    path.unlink()
    return rows


def exercise(mcp, reaper, scratch, track_guid):
    initialized = mcp.call("initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "reaper-integration-test", "version": "1"},
    })
    assert initialized["serverInfo"]["name"] == "mcp-reaper", initialized
    mcp.send({"method": "notifications/initialized"})

    assert mcp.tool("get_project_name", {}) == {"name": PROJECT_NAME}
    tracks = mcp.tool("inspect_tracks", {})["tracks"]
    assert tracks == [{"track_guid": track_guid, "name": TRACK_NAME, "index": 1}], tracks
    assert snapshot(scratch, reaper) == ["0"]

    item = mcp.tool("create_midi_item", {
        "track_guid": track_guid,
        "start_seconds": 2.25,
        "length_seconds": 2.0,
    })
    item_guid = item["item_guid"]
    assert item == {
        "item_guid": item_guid, "track_guid": track_guid, "start_seconds": 2.25, "length_seconds": 2.0,
    }, item
    empty_item = snapshot(scratch, reaper)
    assert len(empty_item) == 2 and empty_item[0] == "1", empty_item
    assert empty_item[1].split("\t")[-1] == "0", empty_item
    notes = [
        {"pitch": 60, "velocity": 93, "channel": 1, "start_beat": 0.25, "duration_beats": 0.5},
        {"pitch": 127, "velocity": 127, "channel": 16, "start_beat": 1.5, "duration_beats": 0.75},
    ]
    result = mcp.tool("create_midi_notes", {"item_guid": item_guid, "notes": notes})
    assert result == {"item_guid": item_guid, "inserted_count": len(notes)}, result

    rows = snapshot(scratch, reaper)
    assert len(rows) == 4 and rows[0] == "1", rows
    actual_guid, position, length, item_qn, note_count = rows[1].split("\t")
    assert actual_guid == item_guid and int(note_count) == len(notes), rows
    assert math.isclose(float(position), 2.25) and math.isclose(float(length), 2.0), rows
    assert math.isclose(float(item_qn), 4.5), rows
    for row, note in zip(rows[2:], notes, strict=True):
        pitch, velocity, channel, start_qn, end_qn = row.split("\t")
        assert [int(pitch), int(velocity), int(channel)] == [
            note["pitch"], note["velocity"], note["channel"],
        ], row
        start = float(item_qn) + note["start_beat"]
        assert math.isclose(float(start_qn), start, abs_tol=0.001), row
        assert math.isclose(float(end_qn), start + note["duration_beats"], abs_tol=0.001), row

    valid_note = {**notes[0], "pitch": 61}
    for invalid_note in ({**notes[1], "channel": 17}, {**notes[1], "start_beat": 4.0}):
        mcp.tool("create_midi_notes", {"item_guid": item_guid, "notes": [valid_note, invalid_note]}, error=True)
    mcp.tool("create_midi_notes", {
        "item_guid": "{00000000-0000-0000-0000-000000000001}", "notes": notes,
    }, error=True)
    assert snapshot(scratch, reaper) == rows, "The invalid batch changed the project's MIDI"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    if not args.binary.is_file():
        parser.exit(2, f"Build the MCP executable with `just build` first: {args.binary}\n")
    reaper_executable = shutil.which(args.reaper)
    if reaper_executable is None:
        parser.exit(2, "REAPER is required. Put it on PATH or pass --reaper PATH.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-test-") as temporary:
        scratch = Path(temporary)
        bridge = scratch / "bridge"
        bridge.mkdir(mode=0o700)
        ini = prepare_profile(scratch)
        project = scratch / PROJECT_NAME
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(bridge), "MCP_REAPER_PROBE_DIR": str(scratch)}
        command = [Path(reaper_executable).absolute(), "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", ini, project,
                   ROOT / "bridge/mcp_reaper_bridge.lua", ROOT / "tests/fixtures/reaper_probe.lua"]
        reaper_log = scratch / "reaper.log"
        mcp_log = scratch / "mcp.log"
        try:
            with reaper_log.open("wb") as daw_output, mcp_log.open("wb") as mcp_errors:
                with run_process(command, cwd=scratch, env=env, stdout=daw_output,
                                 stderr=subprocess.STDOUT) as reaper:
                    track_guid = wait_for_file(scratch / "ready", reaper)
                    with run_process([args.binary.resolve(), "--bridge-dir", bridge], cwd=scratch,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=mcp_errors, encoding="utf-8") as mcp_process:
                        exercise(Mcp(mcp_process), reaper, scratch, track_guid)
        except Exception:
            for log in (reaper_log, mcp_log):
                if log.is_file() and log.stat().st_size:
                    print(f"\n{log.name}\n{log.read_text(encoding='utf-8', errors='replace')}", file=sys.stderr)
            raise

    print("REAPER integration passed. Track inspection, MIDI item creation, note timing, and rejected batches verified.")


if __name__ == "__main__":
    main()
