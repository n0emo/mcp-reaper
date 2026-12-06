#!/usr/bin/env python3
"""Verify the v0.1.1 tools against native MIDI in an isolated REAPER process."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import wave


# Reuse the legacy integration suite's stdio client and subprocess ownership.
legacy = runpy.run_path(str(Path(__file__).with_name("test-reaper.py")))
Mcp = legacy["Mcp"]
ROOT = legacy["ROOT"]
run_process = legacy["run_process"]
wait_for_file = legacy["wait_for_file"]
read_snapshot = legacy["snapshot"]

PROJECT_NAME = "MCP MIDI test.rpp"
MISSING_GUID = "{00000000-0000-0000-0000-000000000001}"
EVENT_FIELDS = {
    "note": "index start_ppq end_ppq channel pitch velocity selected muted",
    "channel": "index ppq status channel data1 data2 shape tension selected muted",
    "text_sysex": "index ppq type data_hex selected muted",
}
POSITION_UNITS = ("ppq", "project_qn", "project_seconds", "item_qn")
PACKED_HEADER = struct.Struct("<iBI")


@dataclass(frozen=True)
class PackedEvent:
    ppq: int
    flags: int
    message_offset: int
    message: bytes


def unpack_events(raw):
    events = []
    offset = 0
    ppq = 0
    while offset < len(raw):
        delta, flags, length = PACKED_HEADER.unpack_from(raw, offset)
        ppq += delta
        start = offset + PACKED_HEADER.size
        offset = start + length
        assert offset <= len(raw), "REAPER returned an incomplete packed event"
        events.append(PackedEvent(ppq, flags, start, raw[start:offset]))
    return events


@dataclass
class NativeSnapshot:
    raw: bytes
    counts: tuple
    ui: tuple
    events: dict
    timing: list


class Fixture:
    def __init__(self, mcp, reaper, scratch, ready):
        self.mcp = mcp
        self.reaper = reaper
        self.scratch = scratch
        (self.track, self.item, self.take, self.alternate, self.audio,
         self.other_track, self.other_item, self.other_take) = ready.split("\t")

    def snapshot(self):
        rows = [row.split("\t") for row in read_snapshot(self.scratch, self.reaper)]
        native = NativeSnapshot(
            raw=bytes.fromhex(rows[0][1]),
            counts=tuple(map(int, rows[1][1:])),
            ui=tuple(rows[2][1:]),
            events={kind: [] for kind in EVENT_FIELDS},
            timing=[],
        )
        for kind, *values in rows[3:]:
            if kind == "timing":
                native.timing.append(dict(zip(POSITION_UNITS, map(float, values), strict=True)))
            else:
                native.events[kind].append({
                    key: value if key == "data_hex" else json.loads(value)
                    for key, value in zip(EVENT_FIELDS[kind].split(), values, strict=True)
                })
        return native

    def request_probe(self, action, result):
        (self.scratch / f"{action}.request").touch()
        reply = self.scratch / result
        value = wait_for_file(reply, self.reaper)
        reply.unlink()
        return value

    def tool(self, tool, *, error=False, **arguments):
        return self.mcp.tool(tool, {"take_guid": self.take, **arguments}, error=error)


def indexed(rows):
    return [{"index": index, **row} for index, row in enumerate(rows)]


def verify_events(fixture, kind, expected, revision=None):
    expected = indexed(expected)
    result = fixture.tool("list_midi_events", kind=kind)
    assert result["take_guid"] == fixture.take and result["kind"] == kind, result
    assert result["total"] == len(expected) and result["events"] == expected, result
    if revision is not None:
        assert result["revision"] == revision, result
    actual = fixture.snapshot().events[kind]
    assert actual == expected, f"Native {kind} events differ: {actual!r} != {expected!r}"
    return result["revision"]


def verify_edit(result, before, *, inserted=0, updated=0, deleted=0):
    assert result["inserted_count"] == inserted, result
    assert result["updated_count"] == updated, result
    assert result["deleted_count"] == deleted, result
    assert result["revision"] and result["revision"] != before, result
    return result["revision"]


def discover_and_convert(fixture, original):
    mcp = fixture.mcp
    all_takes = mcp.tool("list_midi_takes", {})
    assert all_takes["total"] == 3, all_takes
    assert [row["take_guid"] for row in all_takes["takes"]] == [
        fixture.take, fixture.alternate, fixture.other_take,
    ], all_takes
    assert [row["active"] for row in all_takes["takes"]] == [True, False, True], all_takes
    assert [row["name"] for row in all_takes["takes"]] == ["Melodía Δ 漢字", "Alternativa 日本語", "Empty"]

    primary, alternate, other = all_takes["takes"]
    assert (primary["track_guid"], primary["item_guid"]) == (fixture.track, fixture.item), primary
    assert (alternate["track_guid"], alternate["item_guid"]) == (fixture.track, fixture.item), alternate
    assert (other["track_guid"], other["item_guid"]) == (fixture.other_track, fixture.other_item), other
    page = mcp.tool("list_midi_takes", {"track_guid": fixture.track.lower(), "offset": 1, "limit": 1})
    assert page == {"total": 2, "takes": [alternate]}, page
    assert mcp.tool("list_midi_takes", {"item_guid": fixture.item}) == {"total": 2, "takes": [primary, alternate]}
    assert mcp.tool("list_midi_takes", {"item_guid": fixture.item, "track_guid": fixture.other_track}) == {
        "total": 0, "takes": [],
    }
    assert mcp.tool("list_midi_takes", {"offset": 3}) == {"total": 3, "takes": []}

    take = fixture.tool("get_midi_take", take_guid=fixture.take.lower())
    assert all(take[key] == value for key, value in primary.items()), take
    assert (take["start_seconds"], take["length_seconds"], take["loop_source"]) == (2, 6, True), take
    assert (take["source_start_offset_seconds"], take["playrate"]) == (0.375, 1.25), take
    assert (take["note_count"], take["channel_count"], take["text_sysex_count"]) == original.counts == (4, 0, 0), take
    assert take["source_end_ppq"] == unpack_events(original.raw)[-1].ppq, take
    assert isinstance(take["revision"], str) and take["revision"], take
    assert fixture.tool("get_midi_take")["revision"] == take["revision"]
    assert fixture.tool("get_midi_take", take_guid=fixture.alternate)["active"] is False
    for bad_take in (MISSING_GUID, fixture.audio):
        fixture.tool("get_midi_take", take_guid=bad_take, error=True)
        fixture.tool("edit_midi_events", take_guid=bad_take, kind="note", expected_revision=take["revision"],
                     delete=[0], error=True)

    seconds = [row["project_seconds"] for row in original.timing]
    assert min(seconds) < 3 < max(seconds), "Native timing samples should span the tempo change"
    assert any(abs(row["project_seconds"] - 0.5 * row["project_qn"]) > 0.01 for row in original.timing), (
        "Native timing samples should include the slower tempo"
    )
    for unit in POSITION_UNITS:
        converted = fixture.tool("convert_midi_positions", unit=unit, positions=[row[unit] for row in original.timing])
        assert converted["take_guid"] == fixture.take, converted
        for actual, expected in zip(converted["positions"], original.timing, strict=True):
            assert actual.keys() == expected.keys(), actual
            for key, value in expected.items():
                assert math.isclose(actual[key], value, rel_tol=0.0, abs_tol=1e-8), (unit, actual, expected)
    assert fixture.snapshot() == original, "Take discovery and conversion changed native MIDI or editor state"
    return take


def note(start, end, channel, pitch, velocity, selected=False, muted=False):
    return {
        "start_ppq": start, "end_ppq": end, "channel": channel, "pitch": pitch,
        "velocity": velocity, "selected": selected, "muted": muted,
    }


def exercise_notes(fixture, original, take):
    revision = take["revision"]
    first = fixture.tool("list_midi_events", kind="note", limit=1, expected_revision=revision)
    assert first["total"] == 4 and first["events"] == [original.events["note"][0]], first
    second = fixture.tool("list_midi_events", kind="note", offset=1, limit=2, expected_revision=first["revision"])
    assert second["total"] == 4 and second["events"] == original.events["note"][1:3], second
    assert not fixture.tool("list_midi_events", kind="note", offset=4)["events"]

    inserted_first = note(120, 166, 1, 0, 127, selected=True)
    inserted_last = note(660, 744, 16, 127, 1, selected=True, muted=True)
    updated = note(180, 236, 16, 64, 77, muted=True)
    expected = [inserted_first, updated, note(480, 540, 2, 61, 91), inserted_last]
    result = fixture.tool("edit_midi_events", kind="note", expected_revision=revision,
                          insert=[inserted_last, inserted_first], update=[{"index": 2, **updated}], delete=[3, 0])
    edited_revision = verify_edit(result, revision, inserted=2, updated=1, deleted=2)
    verify_events(fixture, "note", expected, edited_revision)
    changed = fixture.snapshot()
    assert changed.raw != original.raw and changed.ui == original.ui, changed

    assert fixture.request_probe("undo", "undone") == "1", "REAPER failed to undo the mixed batch"
    assert fixture.snapshot() == original, "One undo did not restore the original MIDI"
    assert fixture.request_probe("redo", "redone") == "1", "REAPER failed to redo the mixed batch"
    assert fixture.snapshot() == changed, "One redo did not restore the edited MIDI"

    revision = fixture.tool("get_midi_take")["revision"]
    fixture.tool("list_midi_events", kind="note", expected_revision=take["revision"], error=True)
    fixture.tool("edit_midi_events", kind="note", expected_revision=take["revision"], delete=[0], error=True)
    invalid_batches = [
        {"insert": [inserted_first, note(100, 100, 1, 55, 55)]},
        {"insert": [note(100, take["source_end_ppq"] + 1, 1, 55, 55)]},
        {"update": [{"index": 0, **inserted_first}], "delete": [0]},
        {"delete": [0, 0]},
        {"delete": [0, 4]},
    ]
    for batch in invalid_batches:
        fixture.tool("edit_midi_events", kind="note", expected_revision=revision, error=True, **batch)
        assert fixture.snapshot() == changed, f"Rejected note batch changed native state: {batch!r}"

    assert fixture.request_probe("rename", "renamed") == "ok"
    fixture.tool("edit_midi_events", kind="note", expected_revision=revision, delete=[0], error=True)
    assert fixture.snapshot() == changed, "The stale edit after a project change modified the MIDI"
    project_revision = fixture.tool("get_midi_take")["revision"]
    assert project_revision != revision

    expected[0] = {**inserted_first, "selected": False, "muted": True}
    result = fixture.tool("edit_midi_events", kind="note", expected_revision=project_revision,
                          update=[{"index": 0, **expected[0]}])
    revision = verify_edit(result, project_revision, updated=1)
    verify_events(fixture, "note", expected, revision)

    # Native sorting can pair these overlapping note-ons with the opposite note-offs.
    # A host that retains the intended notes may accept the batch.
    before_overlap = fixture.snapshot()
    overlap = [note(1500, 1600, 1, 72, 81), note(1530, 1580, 1, 72, 83)]
    reply = fixture.mcp.call("tools/call", {"name": "edit_midi_events", "arguments": {
        "take_guid": fixture.take, "kind": "note", "expected_revision": revision, "insert": overlap,
    }})
    if not reply.get("isError", False):
        revision = verify_edit(reply["structuredContent"], revision, inserted=2)
        verify_events(fixture, "note", expected + overlap, revision)
        assert fixture.request_probe("undo", "undone") == "1"
    assert fixture.snapshot() == before_overlap, "The overlapping edit did not leave the original native MIDI intact"


def channel_event(ppq, status, channel, data1, data2=0, *, shape=0, tension=0, selected=False, muted=False):
    return {
        "ppq": ppq, "status": status, "channel": channel, "data1": data1, "data2": data2,
        "shape": shape, "tension": tension, "selected": selected, "muted": muted,
    }


def exercise_channels(fixture):
    revision = fixture.tool("get_midi_take")["revision"]
    poly_pressure = channel_event(100, 0xA0, 1, 60, 127)
    bezier = channel_event(200, 0xB0, 16, 11, 72, shape=5, tension=-0.375, selected=True, muted=True)
    program = channel_event(250, 0xC0, 16, 127)
    pressure = channel_event(300, 0xD0, 2, 55)
    bend = channel_event(350, 0xE0, 16, 127, 63)
    control = channel_event(400, 0xB0, 16, 11, 21)
    channel_events = [poly_pressure, bezier, program, pressure, bend, control]
    result = fixture.tool("edit_midi_events", kind="channel", expected_revision=revision,
                          insert=channel_events[::-1])
    revision = verify_edit(result, revision, inserted=len(channel_events))
    verify_events(fixture, "channel", channel_events, revision)

    before_invalid = fixture.snapshot()
    for bad_event in ({**program, "data2": 1}, {**pressure, "data2": 1}, {**control, "tension": 0.25}):
        fixture.tool("edit_midi_events", kind="channel", expected_revision=revision,
                     insert=[control, bad_event], error=True)
        assert fixture.snapshot() == before_invalid, f"Rejected channel batch changed native state: {bad_event!r}"

    moved_control = {**control, "ppq": 370, "data2": 42}
    new_program = {**program, "ppq": 150, "data1": 0}
    result = fixture.tool("edit_midi_events", kind="channel", expected_revision=revision,
                          insert=[new_program], update=[{"index": 5, **moved_control}], delete=[0, 2])
    revision = verify_edit(result, revision, inserted=1, updated=1, deleted=2)
    verify_events(fixture, "channel", [new_program, bezier, pressure, bend, moved_control], revision)
    assert fixture.snapshot().events["note"] == before_invalid.events["note"], "Channel edits modified the notes"


def message(ppq, kind, payload, *, selected=False, muted=False):
    return {"ppq": ppq, "type": kind, "data_hex": payload.hex(), "selected": selected, "muted": muted}


def exercise_messages(fixture):
    revision = fixture.tool("get_midi_take")["revision"]
    text = message(150, 1, "Mélo Δ — 漢字".encode(), selected=True)
    binary = message(225, 6, b"\x00\x80\xff\x0a", muted=True)
    sysex = message(275, -1, b"\x7d\x00\x15\x7f", selected=True, muted=True)
    result = fixture.tool("edit_midi_events", kind="text_sysex", expected_revision=revision,
                          insert=[sysex, {**text, "data_hex": text["data_hex"].upper()}, binary])
    revision = verify_edit(result, revision, inserted=3)
    verify_events(fixture, "text_sysex", [text, binary, sysex], revision)

    before = fixture.snapshot()
    fixture.tool("edit_midi_events", kind="text_sysex", expected_revision=revision,
                 insert=[text, {**sysex, "data_hex": "7dz1"}], error=True)
    assert fixture.snapshot() == before, "Rejected text/SysEx batch changed native MIDI"

    lyrics = message(125, 5, "唱う".encode())
    moved_sysex = {**sysex, "ppq": 180, "muted": False}
    result = fixture.tool("edit_midi_events", kind="text_sysex", expected_revision=revision,
                          insert=[lyrics], update=[{"index": 2, **moved_sysex}], delete=[1])
    revision = verify_edit(result, revision, inserted=1, updated=1, deleted=1)
    verify_events(fixture, "text_sysex", [lyrics, text, moved_sysex], revision)
    after = fixture.snapshot()
    assert after.events["note"] == before.events["note"], "Text/SysEx edit modified the notes"
    assert after.events["channel"] == before.events["channel"], "Text/SysEx edit modified channel events"


def exercise_raw(fixture, original_take):
    before = fixture.snapshot()
    result = fixture.tool("get_midi_raw")
    raw = bytes.fromhex(result["data_hex"])
    assert raw == before.raw and result["byte_count"] == len(raw), result
    assert result["take_guid"] == fixture.take
    events = unpack_events(raw)
    source_end = original_take["source_end_ppq"]
    assert events[-1].ppq == source_end
    one_data_byte = [event.message for event in events if event.message and event.message[0] & 0xF0 in (0xC0, 0xD0)]
    assert one_data_byte == [b"\xcf\x00", b"\xd1\x37"], one_data_byte
    assert any(event.message == b"\xf0\x7d\x00\x15\x7f\xf7" for event in events), "SysEx framing missing"
    assert any(event.message.startswith(b"\xff\x0fCCBZ ") for event in events), "Bézier companion record missing"

    unchanged = fixture.tool("replace_midi_raw", expected_revision=result["revision"], data_hex=raw.hex().upper())
    assert unchanged["take_guid"] == fixture.take and unchanged["byte_count"] == len(raw), unchanged
    assert fixture.snapshot() == before, "Packed MIDI round-trip changed the native buffer"
    revision = unchanged["revision"]
    assert fixture.tool("get_midi_raw")["revision"] == revision

    early = bytearray(raw)
    struct.pack_into("<i", early, 0, -1)
    late = bytearray(raw)
    struct.pack_into("<i", late, 0, source_end + 1)
    huge_message = bytearray(raw)
    struct.pack_into("<I", huge_message, 5, 0xFFFFFFFF)
    changed_terminal = bytearray(raw)
    changed_terminal[events[-1].message_offset - 5] ^= 1  # Flags precede the four-byte message length.
    invalid = {
        "odd hex": "0",
        "non-hex": "gg",
        "short header": raw[:8].hex(),
        "short message": raw[:-1].hex(),
        "negative absolute tick": early.hex(),
        "tick beyond the source end": late.hex(),
        "invalid record length": huge_message.hex(),
        "modified terminal record": changed_terminal.hex(),
    }
    for reason, data in invalid.items():
        fixture.tool("replace_midi_raw", expected_revision=revision, data_hex=data, error=True)
        assert fixture.snapshot() == before, f"Rejected packed MIDI changed native state: {reason}"

    # Set a release velocity directly, preserving every other byte and the terminal record.
    note_off = next(event for event in events if event.ppq == 166 and event.message[:2] in (b"\x80\0", b"\x90\0"))
    edited = bytearray(raw)
    edited[note_off.message_offset:note_off.message_offset + 3] = b"\x80\x00\x45"
    result = fixture.tool("replace_midi_raw", expected_revision=revision, data_hex=edited.hex())
    assert result["revision"] != revision and result["byte_count"] == len(raw), result
    after = fixture.snapshot()
    assert after.raw == edited and after.events == before.events and after.ui == before.ui
    assert unpack_events(after.raw)[-1] == events[-1]
    take = fixture.tool("get_midi_take")
    assert take["source_end_ppq"] == source_end and take["revision"] == result["revision"], take
    assert (take["note_count"], take["channel_count"], take["text_sysex_count"]) == after.counts == (4, 5, 3), take
    fixture.tool("replace_midi_raw", expected_revision=revision, data_hex=raw.hex(), error=True)
    assert fixture.snapshot() == after, "Stale packed MIDI replacement changed the native buffer"


def exercise(fixture):
    initialized = fixture.mcp.call("initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "reaper-midi-integration-test", "version": "1"},
    })
    assert initialized["serverInfo"]["name"] == "mcp-reaper", initialized
    fixture.mcp.send({"method": "notifications/initialized"})
    assert fixture.mcp.tool("get_project_name", {}) == {"name": PROJECT_NAME}

    original = fixture.snapshot()
    take = discover_and_convert(fixture, original)
    exercise_notes(fixture, original, take)
    exercise_channels(fixture)
    exercise_messages(fixture)
    exercise_raw(fixture, take)
    final = fixture.snapshot()
    raw = fixture.tool("get_midi_raw")
    packed = bytes.fromhex(raw["data_hex"])
    legacy["emit_workflow_card"](
        case_id="WF.MIDI.01", area="midi", route="domain", status="passed",
        prerequisites=[
            legacy["prerequisite"]("host", "disposable REAPER", "observed", "private -newinst cfgfile host"),
            legacy["prerequisite"]("isolation", "private profile/project", "observed", "launcher-owned scratch directory"),
        ],
        procedure="Insert notes, CC, pitch bend, text and SysEx with embedded NUL and same-tick events, change tempo and item offset, read packed MIDI, sort and replace raw bytes, then compare native snapshots before/after and undo.",
        observations=[
            "Python independently decoded packed records, absolute ticks, flags and payload bytes.",
            "Same-tick order and fractional conversions matched take-aware native APIs on both sides of a tempo change.",
            "A mixed edit was restored by one undo and reapplied by one redo; terminal event and length were retained.",
            "Rejected malformed or stale packed buffers left the native MIDI byte-identical.",
        ],
        evidence_rows={
            "native-readback": {
                "raw_sha256": hashlib.sha256(packed).hexdigest(),
                "raw_bytes": len(packed),
                "terminal_ppq": unpack_events(packed)[-1].ppq,
                "counts": list(final.counts),
                "events": {kind: len(rows) for kind, rows in final.events.items()},
                "ui_unchanged": final.ui == original.ui,
            },
            "readback": legacy["workflow_readback"](
                {"event_counts": {"note": 4, "channel": 5, "text_sysex": 3},
                 "terminal_ppq": take["source_end_ppq"]},
                {"event_counts": {"note": len(final.events["note"]),
                                  "channel": len(final.events["channel"]),
                                  "text_sysex": len(final.events["text_sysex"])},
                 "terminal_ppq": unpack_events(packed)[-1].ppq},
                source="independent native MIDI snapshot after edits"),
        })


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

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-midi-test-") as temporary:
        scratch = Path(temporary)
        bridge = scratch / "bridge"
        bridge.mkdir(mode=0o700)
        ini = legacy["prepare_profile"](scratch)
        project = scratch / PROJECT_NAME
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        with wave.open(str(scratch / "silence.wav"), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(44100)
            audio.writeframes(bytes(8820))

        env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(bridge), "MCP_REAPER_PROBE_DIR": str(scratch)}
        fixture = scratch / "load-midi-fixture.lua"
        fixture.write_text(
            "local ok, failure = xpcall(function() dofile("
            + json.dumps(str(ROOT / "bridge/mcp_reaper_bridge.lua"))
            + "); dofile("
            + json.dumps(str(ROOT / "tests/fixtures/midi_probe.lua"))
            + ") end, debug.traceback)\n"
            + 'if not ok then io.stderr:write(tostring(failure), "\\n"); io.stderr:flush() end\n',
            encoding="utf-8",
        )
        command = [Path(reaper_executable).absolute(), "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", ini, project,
                   fixture]
        reaper_log = scratch / "reaper.log"
        mcp_log = scratch / "mcp.log"
        try:
            with reaper_log.open("wb") as daw_output, mcp_log.open("wb") as mcp_errors:
                with run_process(command, cwd=scratch, env=env, stdout=daw_output,
                                 stderr=subprocess.STDOUT) as reaper:
                    ready = wait_for_file(scratch / "ready", reaper)
                    with run_process([args.binary.resolve(), "--bridge-dir", bridge], cwd=scratch,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=mcp_errors, encoding="utf-8") as mcp_process:
                        exercise(Fixture(Mcp(mcp_process), reaper, scratch, ready))
        except Exception:
            for log in (reaper_log, mcp_log):
                if log.is_file() and log.stat().st_size:
                    print(f"\n{log.name}\n{log.read_text(encoding='utf-8', errors='replace')}", file=sys.stderr)
            raise

    print("REAPER MIDI integration passed. Discovery, conversion, typed edits, undo, and packed MIDI verified.")


if __name__ == "__main__":
    main()
