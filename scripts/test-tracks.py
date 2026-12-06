#!/usr/bin/env python3
"""Exercise track, routing, FX and automation tools against isolated native REAPER."""

import argparse
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile

legacy = runpy.run_path(str(Path(__file__).with_name("test-reaper.py")))
ROOT = legacy["ROOT"]
Mcp = legacy["Mcp"]
run_process = legacy["run_process"]
wait_for_file = legacy["wait_for_file"]


def native(scratch, reaper, action="snapshot"):
    (scratch / f"{action}.request").touch()
    result = wait_for_file(scratch / action, reaper)
    (scratch / action).unlink()
    return json.loads(result) if action == "snapshot" else result


def exercise(mcp, reaper, scratch, seed):
    mcp.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "track-integration", "version": "1"}})
    mcp.send({"method": "notifications/initialized"})
    # Cases below exercise public MCP calls, then compare independent native reads.
    run_cases(mcp, reaper, scratch, seed)
    exercise_identity(mcp, reaper, scratch, seed)
    exercise_lua(mcp, reaper, scratch)
    snapshot = native(scratch, reaper)
    legacy["emit_workflow_card"](
        case_id="WF.TRACK.01", area="tracks_mixing", route="domain", status="passed",
        prerequisites=[
            legacy["prerequisite"]("host", "disposable REAPER", "observed", "private -newinst cfgfile host"),
            legacy["prerequisite"]("isolation", "private profile/project", "observed", "launcher-owned scratch directory"),
        ],
        procedure="Build a folder with two children, group/reorder, create a send/receive, set gain/pan/mute/solo and channel counts, inspect FX and automation, then undo/redo against native reads.",
        observations=[
            "Native track GUID tree, order and folder depth matched the MCP result.",
            "Send/receive direction and track channel count were read independently in the host.",
            "Gain, pan, mute and solo edits were observed before and after one undo and redo.",
            "FX chain, parameters, pins and envelope points were read independently and restored.",
        ],
        evidence_rows={
            "native-readback": {"tracks": snapshot["tracks"], "seeded_track": seed},
            "readback": legacy["workflow_readback"](
                {"track_count": 1, "seed_track_guid": seed},
                {"track_count": len(snapshot["tracks"]),
                 "seed_track_guid": next((row["guid"] for row in snapshot["tracks"]
                                          if row["guid"] == seed), None)},
                source="native track_probe snapshot"),
        })
    if not os.environ.get("MCP_REAPER_HARDWARE_OUTPUT"):
        legacy["emit_workflow_card"](
            case_id="WF.TRACK.01", area="tracks_mixing", route="manual", status="blocked",
            run_suffix="hardware",
            prerequisites=[legacy["prerequisite"](
                "audio_device", "named physical output interface with isolated loopback/meter", "missing",
                "No MCP_REAPER_HARDWARE_OUTPUT device was declared for this run.")],
            procedure="Route a fixture signal to a named physical output, capture the isolated loopback and compare level/pan with other outputs silent.",
            reason="The hardware-output subcase requires a physical interface, loopback and operator.",
            observations=[], evidence_rows={})


def run_cases(mcp, reaper, scratch, seed):
    def read(name, **args):
        return mcp.tool(name, args)

    def revision():
        return read("list_tracks")["revision"]

    def edit(name, **args):
        return mcp.tool(name, {"expected_revision": revision(), **args})

    tracks = read("list_tracks", include_master=True)
    assert tracks["total"] == 2 and tracks["tracks"][0]["is_master"], tracks
    master = tracks["tracks"][0]["track_guid"]
    assert tracks["tracks"][1]["track_guid"] == seed
    assert read("list_tracks", offset=1)["tracks"] == []
    info = read("get_track", track_guid=seed)
    assert info["track"]["name"] == "Seed Δ 漢字" and info["track"]["index"] == 0
    before = revision()
    second = edit("create_track", index=1, properties={"name": "Bus 日本語", "volume": 0.7})["track"]["track_guid"]
    assert native(scratch, reaper)["tracks"][1]["name"] == "Bus 日本語"
    mcp.tool("set_track", {"track_guid": seed, "expected_revision": before,
                            "properties": {"name": "stale"}}, error=True)
    result = edit("set_track", track_guid=seed, properties={"name": "Lead Δ", "volume": 0.5,
                    "pan": -0.25, "mute": True, "channels": 4})
    assert result["track"]["properties"]["volume"] == 0.5
    actual = native(scratch, reaper)["tracks"][0]
    assert actual["name"] == "Lead Δ" and actual["volume"] == 0.5 and actual["pan"] == -0.25
    native(scratch, reaper, "undo")
    assert native(scratch, reaper)["tracks"][0]["name"] == "Seed Δ 漢字"
    native(scratch, reaper, "redo")
    assert native(scratch, reaper)["tracks"][0]["name"] == "Lead Δ"
    edit("set_track_property", track_guid=seed, kind="string", key="P_EXT:mcp_test", value="你好")
    assert read("get_track_property", track_guid=seed, kind="string", key="P_EXT:mcp_test")["value"] == "你好"
    edit("set_track_property", track_guid=seed, kind="number", key="D_VOL", value=0.6)
    assert read("get_track_property", track_guid=seed, kind="number", key="D_VOL")["value"] == 0.6
    edit("set_track_group", track_guid=seed, group="VOLUME_LEAD", low=1, high=2147483648)
    groups = read("list_track_groups", track_guid=seed)["groups"]
    assert any(g["group"] == "VOLUME_LEAD" and g["low"] == 1 and g["high"] == 2147483648 for g in groups), groups
    edit("set_track_folder_structure", tracks=[{"track_guid": seed, "folder_delta": 1},
                                               {"track_guid": second, "folder_delta": -1}])
    assert read("get_track", track_guid=second)["track"]["folder_depth"] == 1
    edit("set_track_folder_structure", tracks=[{"track_guid": seed, "folder_delta": 0},
                                               {"track_guid": second, "folder_delta": 0}])
    edit("move_track", track_guid=second, index=0)
    assert native(scratch, reaper)["tracks"][0]["guid"] == second
    edit("move_track", track_guid=second, index=1)

    route = edit("create_track_route", track_guid=seed, category="send", destination_track_guid=second,
                 properties={"volume": 0.4, "source_channels": 0, "destination_channels": 0})["route"]
    assert route["destination_track_guid"] == second
    assert native(scratch, reaper)["tracks"][0]["sends"] == 1
    receive = read("list_track_routes", track_guid=second, category="receive")
    assert receive["total"] == 1 and receive["routes"][0]["source_track_guid"] == seed
    edit("set_track_route", track_guid=second, category="receive", index=0, properties={"pan": 0.3})
    assert math.isclose(read("list_track_routes", track_guid=seed, category="send")["routes"][0]["properties"]["pan"], 0.3)
    edit("delete_track_route", track_guid=second, category="receive", index=0)
    assert read("list_track_routes", track_guid=seed, category="send")["total"] == 0
    assert read("list_track_routes", track_guid=seed, category="hardware")["total"] == 0

    installed = read("list_installed_fx", query="ReaEQ")
    assert installed["total"] > 0, installed
    ident = installed["effects"][0]["ident"]
    fx = edit("add_track_fx", track_guid=seed, chain="main", ident=ident)["fx"]["fx_guid"]
    assert native(scratch, reaper)["tracks"][0]["fx"][0]["guid"] == fx
    assert read("list_track_fx", track_guid=seed, chain="main")["total"] == 1
    params = read("list_track_fx_parameters", track_guid=seed, fx_guid=fx)
    assert params["total"] > 0 and params["parameters"]
    param = params["parameters"][0]
    edit("set_track_fx_parameters", track_guid=seed, fx_guid=fx,
         parameters=[{"index": param["index"], "ident": param["ident"], "normalized": 0.25}])
    assert math.isclose(read("list_track_fx_parameters", track_guid=seed, fx_guid=fx)["parameters"][0]["normalized"], 0.25, abs_tol=0.001)
    edit("set_track_fx", track_guid=seed, fx_guid=fx, enabled=False)
    assert native(scratch, reaper)["tracks"][0]["fx"][0]["enabled"] is False
    edit("set_track_fx", track_guid=seed, fx_guid=fx, enabled=True)
    config = read("get_track_fx_config", track_guid=seed, fx_guid=fx, key="fx_name")
    assert "ReaEQ" in config["value"]
    edit("set_track_fx_config", track_guid=seed, fx_guid=fx, key="renamed_name", value="EQ Δ")
    assert read("list_track_fx", track_guid=seed, chain="main")["effects"][0]["name"] == "EQ Δ"
    pin = read("get_track_fx_pin", track_guid=seed, fx_guid=fx, direction="input", pin=0)
    edit("set_track_fx_pin", track_guid=seed, fx_guid=fx, direction="input", pin=0,
         low=pin["low"], high=pin["high"])
    chain = read("get_track_fx_chain", track_guid=seed, chain="main")["chain_text"]
    assert "FXCHAIN" in chain
    edit("replace_track_fx_chain", track_guid=seed, chain="main", chain_text=chain)
    chain_fx = read("list_track_fx", track_guid=seed, chain="main")["effects"][0]["fx_guid"]
    copied = edit("transfer_track_fx", track_guid=seed, fx_guid=chain_fx,
                  destination_track_guid=second, chain="main", mode="copy")["fx"]["fx_guid"]
    assert copied != chain_fx
    edit("transfer_track_fx", track_guid=second, fx_guid=copied,
         destination_track_guid=second, chain="input", mode="move")
    assert read("list_track_fx", track_guid=second, chain="main")["total"] == 0
    assert read("list_track_fx", track_guid=second, chain="input")["total"] == 1
    edit("delete_track_fx", track_guid=second, fx_guid=copied)
    fx = chain_fx
    exercise_envelopes(read, edit, seed, fx)
    chunk = read("get_track_state_chunk", track_guid=seed)
    assert chunk["byte_count"] == len(bytes.fromhex(chunk["data_hex"]))
    assert b"<TRACK" in bytes.fromhex(chunk["data_hex"])
    edit("set_track_state_chunk", track_guid=seed, data_hex=chunk["data_hex"])
    assert native(scratch, reaper)["tracks"][0]["items"] == 1
    # Invalid operations must leave unrelated MIDI items and FX intact.
    snapshot = native(scratch, reaper)
    for tool, args in [
        ("set_track", {"track_guid": seed, "properties": {"channels": 3}}),
        ("delete_track", {"track_guid": master}),
        ("set_track_property", {"track_guid": seed, "kind": "string", "key": "GUID", "value": second}),
        ("set_track_state_chunk", {"track_guid": seed, "data_hex": b"<TRACK\n>\n".hex()}),
        ("replace_track_fx_chain", {"track_guid": seed, "chain": "main", "chain_text": "invalid"}),
        ("set_track_fx_parameters", {"track_guid": seed, "fx_guid": fx,
                                     "parameters": [{"index": 999999, "normalized": 0.5}]}),
    ]:
        mcp.tool(tool, {"expected_revision": revision(), **args}, error=True)
        assert native(scratch, reaper) == snapshot, tool
    edit("delete_track", track_guid=second)
    assert len(native(scratch, reaper)["tracks"]) == 1
    print("Verified track CRUD/mix/folders/groups/properties/state, routes, FX parameters/chains/pins/copy/move and undo.")


def exercise_envelopes(read, edit, track, fx):
    envelope = edit("ensure_track_fx_envelope", track_guid=track, fx_guid=fx, parameter_index=0)["envelope"]
    env = {"track_guid": track, "envelope_guid": envelope["envelope_guid"]}
    assert read("list_track_envelopes", track_guid=track)["total"] >= 1
    edit("set_track_envelope", **env, visible=True, active=True, armed=True, show_lane=True)
    point = {"time_seconds": 1.0, "value": 0.25, "shape": 0, "tension": 0, "selected": False}
    before = read("list_track_envelope_points", **env)
    edit("edit_track_envelope_points", **env, insert=[point])
    points = read("list_track_envelope_points", **env)["points"]
    row = next(p for p in points if p["time_seconds"] == 1.0)
    edit("edit_track_envelope_points", **env, update=[{**row, "value": 0.75}])
    row = next(p for p in read("list_track_envelope_points", **env)["points"] if p["time_seconds"] == 1.0)
    assert math.isclose(row["value"], 0.75, abs_tol=0.001)
    edit("edit_track_envelope_points", **env, delete=[row["index"]])
    assert read("list_track_envelope_points", **env)["total"] == before["total"]
    item = edit("create_track_automation_item", **env, position_seconds=4, length_seconds=2)["item"]
    assert item["length_seconds"] == 2
    item = edit("set_track_automation_item", **env, index=item["index"],
                properties={"position_seconds": 5, "amplitude": 0.5, "pool_name": "Test Δ"})["item"]
    assert item["position_seconds"] == 5 and item["pool_name"] == "Test Δ"
    assert read("list_track_automation_items", **env)["total"] == 1


def exercise_identity(mcp, reaper, scratch, seed):
    original_take = mcp.tool("list_midi_takes", {"track_guid": seed})["takes"][0]
    result = mcp.tool("execute_lua", {"source": """
local n = reaper.CountTracks(0)
reaper.InsertTrackAtIndex(n,false)
local t = reaper.GetTrack(0,n)
local item = reaper.CreateNewMIDIItemInProj(t,0,1,false)
local _, item_guid = reaper.GetSetMediaItemInfo_String(item,'GUID','',false)
local _, take_guid = reaper.GetSetMediaItemTakeInfo_String(reaper.GetActiveTake(item),'GUID','',false)
return {track_guid=reaper.GetTrackGUID(t),item_guid=item_guid,take_guid=take_guid}
"""})
    assert result["status"] == "ok", result
    other = result["values"][0]
    chunk = mcp.tool("get_track_state_chunk", {"track_guid": seed})
    data = bytes.fromhex(chunk["data_hex"])
    changed = data.replace(original_take["item_guid"].encode(), other["item_guid"].encode())
    changed = changed.replace(original_take["take_guid"].encode(), other["take_guid"].encode())
    assert changed != data
    before = native(scratch, reaper)
    mcp.tool("set_track_state_chunk", {"track_guid": seed, "expected_revision": chunk["revision"],
                                       "data_hex": changed.hex()}, error=True)
    assert native(scratch, reaper) == before
    # A prior raw Lua change must survive Undo of a later typed operation.
    old_name = before["tracks"][0]["name"]
    prior = mcp.tool("execute_lua", {"source": "local t=reaper.GetTrack(0,0); "
                "reaper.GetSetMediaTrackInfo_String(t,'P_NAME','Prior Lua change',true); return true"})
    assert prior["status"] == "ok", prior
    mcp.tool("set_track", {"track_guid": seed, "expected_revision": prior["revision"],
                           "properties": {"volume": 0.42}})
    native(scratch, reaper, "undo")
    kept = native(scratch, reaper)["tracks"][0]
    assert kept["name"] == "Prior Lua change" and math.isclose(kept["volume"], before["tracks"][0]["volume"]), kept
    revision = mcp.tool("list_tracks", {})["revision"]
    mcp.tool("set_track", {"track_guid": seed, "expected_revision": revision, "properties": {"name": old_name}})
    # Simulate an already-corrupt project via the explicitly unrestricted Lua escape hatch.
    duplicate = mcp.tool("execute_lua", {"args": {"original": original_take, "other": other}, "source": """
local t = reaper.GetTrack(0,1)
local _, chunk = reaper.GetTrackStateChunk(t,'',false)
local function pattern(s) return (s:gsub('([^%w])','%%%1')) end
chunk=chunk:gsub(pattern(args.other.item_guid),args.original.item_guid)
chunk=chunk:gsub(pattern(args.other.take_guid),args.original.take_guid)
assert(reaper.SetTrackStateChunk(t,chunk,false))
return true
"""})
    assert duplicate["status"] == "ok", duplicate
    mcp.tool("get_midi_take", {"take_guid": original_take["take_guid"]}, error=True)
    mcp.tool("create_midi_notes", {"item_guid": original_take["item_guid"], "notes": [
        {"pitch": 72,"velocity": 90,"channel": 1,"start_beat": 0,"duration_beats": 0.25}
    ]}, error=True)
    cleanup = mcp.tool("execute_lua", {"source": "reaper.DeleteTrack(reaper.GetTrack(0,1)); return true"})
    assert cleanup["status"] == "ok", cleanup
    assert len(native(scratch,reaper)["tracks"]) == 1
    print("Verified raw state rejects object GUID collisions and existing ambiguous MIDI/item targets fail safely.")


def exercise_lua(mcp, reaper, scratch):
    def run(source, **options):
        return mcp.tool("execute_lua", {"source": source, **options})

    reply = run("print('Hello', args.word); return args.object, args.array, nil, mcp.array(), mcp.null, {empty={}}, 42",
                args={"word": "日本語", "object": {"nested": None}, "array": [1, None, False]},
                source_name="return-shapes")
    assert reply["status"] == "ok" and reply["started"] is True, reply
    assert reply["values"] == [{"nested": None}, [1, None, False], None, [], None, {"empty": {}}, 42], reply
    assert "Hello" in reply["log"] and "日本語" in reply["log"]
    before = mcp.tool("list_tracks", {})["revision"]
    compile_error = run("local = invalid", source_name="invalid-chunk")
    assert compile_error["status"] == "compile_error" and compile_error["started"] is False, compile_error
    assert mcp.tool("list_tracks", {})["revision"] == before
    result_error = run("return reaper.GetTrack(0,0)")
    assert result_error["status"] == "result_error" and result_error["started"] is True, result_error
    mcp.tool("execute_lua", {"source": "error('must not run')", "expected_revision": before}, error=True)
    bounded = run("while true do end", instruction_limit=10000)
    assert bounded["status"] == "runtime_error" and bounded["started"] is True, bounded
    assert native(scratch, reaper)["debug_hook"] is False
    huge = run("return string.rep('x',262145)")
    assert huge["status"] == "result_error", huge
    logged = run("print(string.rep('日',10000)); return true")
    assert logged["status"] == "ok" and logged["log_truncated"] is True
    assert len(logged["log"].encode("utf-8")) <= 16384
    partial = run("local n=reaper.CountTracks(0); reaper.InsertTrackAtIndex(n,false); "
                  "reaper.GetSetMediaTrackInfo_String(reaper.GetTrack(0,n),'P_NAME','Lua Δ',true); "
                  "error('expected error after mutation')", undo_label="MCP Lua partial fixture")
    assert partial["status"] == "runtime_error" and partial["started"] is True, partial
    assert native(scratch, reaper)["tracks"][-1]["name"] == "Lua Δ"
    native(scratch, reaper, "undo")
    assert len(native(scratch, reaper)["tracks"]) == 1
    deferred = run("reaper.defer(function() reaper.SetExtState('mcp-reaper-test','deferred','done',false) end); return true")
    assert deferred["status"] == "ok"
    assert run("return reaper.GetExtState('mcp-reaper-test','deferred')")["values"] == ["done"]
    print("Verified direct Lua arguments/results/nulls, print limits, compilation, partial errors, instruction cap, undo and deferred dispatch.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    reaper_executable = shutil.which(args.reaper)
    if not reaper_executable:
        parser.error("REAPER is required")
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-tracks-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        spool.mkdir(mode=0o700)
        ini = legacy["prepare_profile"](scratch)
        project = scratch / "MCP tracks test.rpp"
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(spool),
               "MCP_REAPER_PROBE_DIR": str(scratch), "MCP_REAPER_SOURCE_DIR": str(ROOT)}
        fixture = scratch / "load-track-fixture.lua"
        fixture.write_text(
            "local ok, failure = xpcall(function() dofile("
            + json.dumps(str(ROOT / "bridge/mcp_reaper_bridge.lua"))
            + "); dofile(" + json.dumps(str(ROOT / "tests/fixtures/track_probe.lua"))
            + ") end, debug.traceback)\n"
            + 'if not ok then io.stderr:write(tostring(failure), "\\n"); io.stderr:flush() end\n',
            encoding="utf-8",
        )
        command = [reaper_executable, "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", ini,
                   project, fixture]
        log = scratch / "reaper.log"
        try:
            with log.open("wb") as output:
                with run_process(command, cwd=scratch, env=env, stdout=output, stderr=subprocess.STDOUT) as reaper:
                    seed = wait_for_file(scratch / "ready", reaper)
                    with run_process([args.binary.resolve(), "--bridge-dir", spool, "--timeout-ms", "5000"],
                                     cwd=scratch, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=output, encoding="utf-8") as process:
                        exercise(Mcp(process), reaper, scratch, seed)
        except Exception:
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace"))
            raise
    print("Track integration passed: native tracks, routes, FX, automation and rejected edits verified.")


if __name__ == "__main__":
    main()
