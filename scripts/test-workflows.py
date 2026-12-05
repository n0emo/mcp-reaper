#!/usr/bin/env python3
"""Exercise the item, audio, take FX, render, transport and UI tools in isolated native REAPER."""

import argparse
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import tempfile
import wave

from workflow_render_cases import exercise_render_analysis
from workflow_take_fx_cases import exercise_take_fx

legacy = runpy.run_path(str(Path(__file__).with_name("test-reaper.py")))
ROOT = legacy["ROOT"]
Mcp = legacy["Mcp"]
run_process = legacy["run_process"]
wait_for_file = legacy["wait_for_file"]


def native(scratch, reaper, action="snapshot"):
    (scratch / f"{action}.request").touch()
    path = scratch / action
    result = json.loads(wait_for_file(path, reaper))
    path.unlink()
    return result


def sine(path, frequency, volume):
    frames = [round(32767 * volume * math.sin(2 * math.pi * frequency * index / 44100)) for index in range(44100)]
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        file.writeframes(struct.pack(f"<{len(frames)}h", *frames))


def exercise(mcp, reaper, scratch, ready):
    mcp.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "workflow-integration", "version": "1"}})
    mcp.send({"method": "notifications/initialized"})
    track, other_track = ready["track_guid"], ready["other_track_guid"]
    source_path, alternate_path = scratch / "Fixture 440 Δ.wav", scratch / "Alternate 220.wav"
    sine(source_path, 440, 0.25)
    sine(alternate_path, 220, 0.1)

    def read(tool_name, **args):
        return mcp.tool(tool_name, args)

    def revision():
        return read("list_items", limit=1)["revision"]

    def edit(tool_name, **args):
        return read(tool_name, **{"expected_revision": revision(), **args})

    def item_snapshot(item_guid):
        return next(row for row in native(scratch, reaper)["items"] if row["item_guid"] == item_guid)

    assert read("list_items")["items"] == []
    mapped = edit("import_audio_item", track_guid=other_track, position_seconds=5,
                  length_seconds=0.375, path=str(source_path))
    mapped_take = mapped["take"]["take_guid"]
    edit("set_take", take_guid=mapped_take,
         properties={"source_offset_seconds": 0.2, "play_rate": 1.5, "preserve_pitch": False})
    for selector, origin in (({"take_guid": mapped_take}, 0), ({"track_guid": other_track}, 5)):
        bounds = read("get_audio_bounds", **selector)
        assert bounds["start_seconds"] == origin and bounds["end_seconds"] == origin + 0.375, bounds
        samples = read("read_audio_samples", **selector, start_seconds=origin + 0.125,
                       frames=256, sample_rate=44100, channels=1)["samples"]
        for index, actual in enumerate(samples):
            source_time = 0.2 + 1.5 * (0.125 + index / 44100)
            expected = 0.25 * math.sin(2 * math.pi * 440 * source_time)
            assert abs(actual - expected) < 0.01, (index, actual, expected)
    edit("delete_item", item_guid=mapped["item"]["item_guid"])

    previous_revision = revision()
    item = edit("create_empty_item", track_guid=other_track, position_seconds=3, length_seconds=2)["item"]
    item_guid = item["item_guid"]
    assert item["take_count"] == 0 and item_snapshot(item_guid)["start_seconds"] == 3
    assert read("get_item", item_guid=item_guid)["item"] == item
    assert read("list_takes", item_guid=item_guid)["takes"] == []
    mcp.tool("set_item", {"item_guid": item_guid, "expected_revision": previous_revision,
                         "properties": {"muted": True}}, error=True)

    unchanged = native(scratch, reaper)
    mcp.tool("import_audio_item", {"track_guid": track, "position_seconds": 0, "path": str(scratch / "missing.wav"),
                                   "expected_revision": revision()}, error=True)
    assert native(scratch, reaper) == unchanged
    added = edit("import_audio_item", track_guid=track, position_seconds=0, path=str(source_path), name="Mono Δ 440 Hz")
    signal_item, signal_take = added["item"]["item_guid"], added["take"]["take_guid"]
    assert added["item"]["properties"]["length_seconds"] == 1
    assert added["take"]["source"]["path"] == str(source_path)
    assert added["take"]["source"]["sample_rate"] == 44100 and added["take"]["source"]["channels"] == 1
    assert item_snapshot(signal_item)["takes"][0]["path"] == str(source_path)

    take = edit("add_audio_take", item_guid=item_guid, path=str(alternate_path), name="First take")["take"]
    alternate = edit("add_audio_take", item_guid=item_guid, path=str(source_path), name="Second take")["take"]
    assert read("list_takes", item_guid=item_guid)["total"] == 2 and alternate["active"] is False
    take_guid = take["take_guid"]
    updated = edit("set_take", take_guid=alternate["take_guid"], make_active=True,
                   properties={"play_rate": 1.25, "source_offset_seconds": 0.125, "pitch_semitones": 2, "name": "Played Δ"})["take"]
    assert updated["active"] is True and updated["properties"]["play_rate"] == 1.25
    assert item_snapshot(item_guid)["takes"][1]["source_offset_seconds"] == 0.125
    changed = edit("set_take_source", take_guid=take_guid, path=str(source_path))["take"]
    assert changed["source"]["path"] == str(source_path) and changed["properties"]["name"] == "First take"
    assert read("get_take", take_guid=take_guid)["take"] == changed

    marker = edit("set_stretch_marker", take_guid=take_guid, take_seconds=0.25, source_seconds=0.25, slope=0.1)["marker"]
    markers = read("list_stretch_markers", take_guid=take_guid)
    assert markers["total"] == 1 and math.isclose(marker["slope"], 0.1, abs_tol=1e-8), marker
    assert item_snapshot(item_guid)["takes"][0]["markers"] == 1
    shifted = edit("set_stretch_marker", take_guid=take_guid, index=marker["index"], take_seconds=0.375,
                   source_seconds=0.25)["marker"]
    assert shifted["take_seconds"] == 0.375
    assert edit("delete_stretch_markers", take_guid=take_guid, index=shifted["index"])["deleted"] == 1
    assert item_snapshot(item_guid)["takes"][0]["markers"] == 0

    moved = edit("set_item", item_guid=item_guid, track_guid=track, locked=True,
                 properties={"position_seconds": 4.5, "length_seconds": 1.25, "fade_in_seconds": 0.05,
                             "volume": 0.6, "selected": True, "notes": "Native Δ", "loop_source": False})["item"]
    assert moved["track_guid"] == track and moved["properties"]["locked"] and moved["properties"]["notes"] == "Native Δ"
    assert item_snapshot(item_guid)["start_seconds"] == 4.5 and item_snapshot(item_guid)["length_seconds"] == 1.25
    assert read("list_items", selected_only=True)["items"][0]["item_guid"] == item_guid
    page = read("list_items", track_guid=track, limit=1)
    assert page["total"] == 2 and page["next_offset"] == 1
    second = read("list_items", track_guid=track, offset=page["next_offset"], expected_revision=page["revision"])
    assert second["items"][0]["item_guid"] == item_guid

    edit("set_item", item_guid=item_guid, locked=False)
    mcp.tool("split_item", {"item_guid": item_guid, "position_seconds": 4.5,
                            "expected_revision": revision()}, error=True)
    split = edit("split_item", item_guid=item_guid, position_seconds=5)
    right_guid = split["right"]["item_guid"]
    assert split["left"]["item_guid"] == item_guid and right_guid != item_guid
    assert item_snapshot(right_guid)["start_seconds"] == 5
    assert item_snapshot(item_guid)["length_seconds"] == 0.5
    assert native(scratch, reaper, "undo")["ok"]
    assert item_snapshot(item_guid)["length_seconds"] == 1.25
    assert native(scratch, reaper, "redo")["ok"]
    edit("delete_item", item_guid=right_guid)
    edit("delete_item", item_guid=item_guid)
    mcp.tool("get_item", {"item_guid": right_guid}, error=True)
    assert len(native(scratch, reaper)["items"]) == 1

    exercise_take_fx(mcp, reaper, scratch, track, signal_take)
    exercise_render_analysis(mcp, reaper, scratch, track, signal_take)

    state = edit("set_transport", position_seconds=0.125, repeat_enabled=True)["transport"]
    assert state["edit_cursor_seconds"] == 0.125 and state["repeat_enabled"]
    assert native(scratch, reaper)["cursor"] == 0.125
    assert edit("set_transport", action="play")["transport"]["playing"]
    assert edit("set_transport", action="pause")["transport"]["paused"]
    assert not edit("set_transport", action="stop", repeat_enabled=False)["transport"]["playing"]
    assert not read("get_transport")["transport"]["repeat_enabled"]
    mcp.tool("set_transport", {"action": "record", "expected_revision": revision()}, error=True)
    assert native(scratch, reaper)["transport_state"] == 0
    print("Verified native seek, repeat, play, pause and stop.")

    ui = read("get_ui_state")
    assert ui["main_window_available"] and ui["selected_item_count"] == 0
    view = edit("set_arrange_view", start_seconds=0, end_seconds=4)["arrange"]
    assert math.isclose(view["start_seconds"], 0, abs_tol=0.1)
    assert math.isclose(view["end_seconds"], 4, abs_tol=0.1)
    before = read("get_action_state", section="main", command=40078)["action"]
    assert before["available_context"] and before["toggle_state"] in (0, 1)
    assert edit("run_action", section="main", command=40078)["dispatched"]
    assert read("get_action_state", section="main", command=40078)["action"]["toggle_state"] != before["toggle_state"]

    midi_item = read("create_midi_item", track_guid=other_track, start_seconds=2, length_seconds=1)["item_guid"]
    midi_take = read("list_takes", item_guid=midi_item)["takes"][0]
    assert midi_take["source"]["is_midi"] and midi_take["source"]["path"] == ""
    editor = edit("open_midi_editor", take_guid=midi_take["take_guid"])["midi_editor"]
    assert editor["take_guid"] == midi_take["take_guid"] == native(scratch, reaper)["editor_take_guid"]
    editor_section = "midi_editor" if editor["mode"] == 0 else "midi_event_list"
    assert read("get_action_state", section=editor_section, command=2)["action"]["available_context"]
    assert edit("run_action", section=editor_section, command=2)["dispatched"]
    assert "midi_editor" not in read("get_ui_state")

    edit("run_action", section="main", command=40859)
    listing = read("list_projects")
    active = next(project for project in listing["projects"] if project["active"])
    assert active["path"] == ""
    closed = edit("run_action", section="main", command=40860)
    assert closed["dispatched"] and not closed["project_open"] and "revision" not in closed
    assert len(read("list_projects")["projects"]) == 1
    print("Verified native arrange range, action toggles, MIDI editor context and closing a clean project tab.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    reaper_executable = shutil.which(args.reaper)
    if not reaper_executable:
        parser.error("REAPER is required")
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-workflows-") as directory:
        scratch = Path(directory)
        spool = scratch / "bridge"
        spool.mkdir(mode=0o700)
        profile = legacy["prepare_profile"](scratch)
        project = scratch / "MCP workflow test.rpp"
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(spool),
               "MCP_REAPER_PROBE_DIR": str(scratch), "MCP_REAPER_SOURCE_DIR": str(ROOT)}
        fixture = scratch / "load.lua"
        fixture.write_text(
            "local ok, failure = xpcall(function() dofile("
            + json.dumps(str(ROOT / "bridge/mcp_reaper_bridge.lua"))
            + "); dofile(" + json.dumps(str(ROOT / "tests/fixtures/workflow_probe.lua"))
            + ") end, debug.traceback)\n"
            + 'if not ok then io.stderr:write(tostring(failure), "\\n"); io.stderr:flush() end\n',
            encoding="utf-8",
        )
        log = scratch / "reaper.log"
        try:
            with log.open("wb") as output:
                command = [reaper_executable, "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", profile, project, fixture]
                with run_process(command, cwd=scratch, env=env, stdout=output, stderr=subprocess.STDOUT) as reaper:
                    ready = json.loads(wait_for_file(scratch / "ready", reaper))
                    with run_process([args.binary.resolve(), "--bridge-dir", spool, "--timeout-ms", "5000"],
                                     cwd=scratch, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=output, encoding="utf-8") as process:
                        exercise(Mcp(process), reaper, scratch, ready)
        except Exception:
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace"))
            raise
    print("Workflow integration passed against native REAPER.")


if __name__ == "__main__":
    main()
