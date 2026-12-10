#!/usr/bin/env python3
"""Exercise journaled edits, grouped undo, section-specific actions and provider adapters."""

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import wave


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runtime_test", ROOT / "scripts/test-runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


@contextmanager
def diagnostic_host(reaper, scratch, spool, plugins):
    try:
        with runtime.start_host(reaper, scratch, spool, plugins) as host:
            yield host
    except Exception:
        for pattern in ("**/*.log", "**/callback-observations/*.json", "**/native-scripts/*.json"):
            for path in sorted(scratch.parent.glob(pattern)):
                print(f"Diagnostic {path.relative_to(scratch.parent)}:\n"
                      + path.read_text(encoding="utf-8", errors="replace")[-16384:], flush=True)
        raise


def value(kind, payload):
    return runtime.value(kind, payload)


def execute(mcp, target, source, args=None):
    return runtime.execute(mcp, target, source, args)["values"]


def revision(mcp, target):
    listing = runtime.projects(mcp, {"instance_id": target["instance_id"]})
    return next(tab["revision"] for tab in listing if tab["project_id"] == target["project_id"])


def step(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


def request(target, identifier, *steps, **options):
    return {"target": target, "request_id": identifier, "steps": list(steps), **options}


def read_request(mcp, target, identifier, **options):
    return mcp.tool("get_edit_request", {"target": target, "request_id": identifier, **options})


def exercise_edits(mcp, target, track):
    assert read_request(mcp, target, "absent")["state"] == "missing"
    original = revision(mcp, target)
    fields = {"track_guid": track, "properties": {"name": "Grouped Δ", "volume": 1.0}}
    grouped = request(target, "grouped", step("set_track", **fields),
                      step("create_midi_item", track_guid=track, start_seconds=1.0, length_seconds=1.0),
                      expected_revision=original, undo_label="MCP two edits")
    completed = mcp.tool("apply_edit_request", grouped)
    assert completed["state"] == "completed" and completed["undo_label"] == "MCP two edits", completed
    assert [row["status"] for row in completed["steps"]] == ["completed", "completed"], completed
    assert completed["external_effects"] == [], completed
    assert mcp.tool("apply_edit_request", grouped) == completed
    assert read_request(mcp, target, "grouped") == completed
    assert execute(mcp, target, """
        local track = reaper.GetTrack(mcp.project, 0)
        return select(2, reaper.GetTrackName(track)), reaper.CountTrackMediaItems(track),
            reaper.Undo_CanUndo2(mcp.project)
    """) == [value("string", "Grouped Δ"), value("integer", "1"), value("string", "MCP two edits")]
    restored = execute(mcp, target, """
        assert(reaper.Undo_DoUndo2(mcp.project) > 0)
        local track = reaper.GetTrack(mcp.project, 0)
        return select(2, reaper.GetTrackName(track)), reaper.CountTrackMediaItems(track)
    """)
    assert restored == [value("string", runtime.common.TRACK_NAME), value("integer", "0")], restored

    changed = request(target, "grouped", step("set_track", track_guid=track, properties={"name": "Duplicate?"}))
    mcp.tool("apply_edit_request", changed, error=True)
    assert mcp.tool("apply_edit_request", grouped) == completed

    stale = request(target, "stale", step("set_track", **fields), expected_revision=original)
    rejected = mcp.tool("apply_edit_request", stale)
    assert rejected["state"] == "failed" and rejected["steps"] == [], rejected
    assert read_request(mcp, target, "stale") == rejected

    missing = "{00000000-0000-0000-0000-000000000001}"
    prior_undo = execute(mcp, target, "return reaper.Undo_CanUndo2(mcp.project)")
    empty = request(target, "empty-failure", step("set_track", track_guid=missing, properties={"name": "Missing"}),
                    step("set_track", **fields))
    failed = mcp.tool("apply_edit_request", empty)
    assert failed["state"] == "failed" and failed["rollback"] == "not_needed", failed
    assert execute(mcp, target, "return reaper.Undo_CanUndo2(mcp.project)") == prior_undo
    broken = request(target, "failed-group", step("set_track", **fields),
                     step("set_track", track_guid=missing, properties={"name": "Missing"}))
    failed = mcp.tool("apply_edit_request", broken)
    assert failed["state"] == "failed" and failed["rollback"] == "restored", failed
    assert [row["status"] for row in failed["steps"]] == ["rolled_back", "failed"], failed
    assert mcp.tool("get_track", {"target": target, "track_guid": track})["track"]["name"] == runtime.common.TRACK_NAME
    assert read_request(mcp, target, "failed-group") == failed

    unsafe = request(target, "unsupported-group", step("set_track", **fields),
                     step("set_transport", position_seconds=2.5))
    mcp.tool("apply_edit_request", unsafe, error=True)
    assert read_request(mcp, target, "unsupported-group")["state"] == "missing"
    transport = mcp.tool("apply_edit_request", request(target, "transport", step("set_transport", position_seconds=1.25)))
    assert transport["state"] == "completed" and transport["external_effects"] == ["transport"], transport
    assert mcp.tool("get_transport", {"target": target})["transport"]["edit_cursor_seconds"] == 1.25

    partial = request(target, "partial", step("execute_lua", source="""
        reaper.SetExtState('mcp-v015-test', 'partial', 'applied', false)
        error('after the external effect')
    """))
    occurred = mcp.tool("apply_edit_request", partial)
    assert occurred["state"] == "partial" and occurred["rollback"] == "unavailable" and occurred["external_effects"], occurred
    assert execute(mcp, target, "return reaper.GetExtState('mcp-v015-test', 'partial')") == [value("string", "applied")]

    instance = {"instance_id": target["instance_id"]}
    execute(mcp, target, "reaper.Main_OnCommand(40859, 0)")
    temporary = next(tab for tab in runtime.projects(mcp, instance) if tab["active"])
    assert temporary["project_id"] != target["project_id"], temporary
    switch = request(target, "select-tab", step("select_project", project_id=target["project_id"]))
    selected = mcp.tool("apply_edit_request", switch)
    assert selected["state"] == "completed" and selected["external_effects"] == ["ui"], selected
    assert next(tab for tab in runtime.projects(mcp, instance) if tab["active"])["project_id"] == target["project_id"]
    execute(mcp, {**instance, "project_id": temporary["project_id"]}, "reaper.Main_OnCommand(40860, 0)")
    return grouped, completed


def exercise_timeout(binary, spool, target):
    payload = request(target, "timed-out", step("execute_lua", source="""
        local time = reaper.time_precise()
        while reaper.time_precise() - time < 0.5 do end
        local previous = tonumber(reaper.GetExtState('mcp-v015-test', 'count')) or 0
        reaper.SetExtState('mcp-v015-test', 'count', tostring(previous + 1), false)
        return previous + 1
    """))
    with runtime.client(binary, spool, ("--timeout-ms", "200")) as short:
        result = short.call("tools/call", {"name": "apply_edit_request", "arguments": payload})
        assert result.get("isError") and "timed out" in result["content"][0]["text"], result
    with runtime.client(binary, spool) as again:
        original = read_request(again, target, "timed-out")
        assert original["state"] == "completed" and original["steps"][0]["result"]["values"] == [1], original
        assert again.tool("apply_edit_request", payload) == original
        assert execute(again, target, "return reaper.GetExtState('mcp-v015-test', 'count')") == [value("string", "1")]


def api(mcp, target, name, *args, error=False):
    wire = [value("string", argument) if isinstance(argument, str)
            else value("integer", str(argument)) if isinstance(argument, int)
            else argument for argument in args]
    result = mcp.tool("call_api", {"target": target, "name": name, "args": wire}, error=error)
    if not error:
        assert result["status"] == "ok", result
        return result["values"]


def exercise_adapters(mcp, target, track, scratch, expected_providers, instance):
    file = scratch / "signal.wav"
    with wave.open(str(file), "wb") as waveform:
        waveform.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        waveform.writeframes(struct.pack("<h", 8192) * 4410)
    audio = mcp.tool("import_audio_item", {"target": target, "track_guid": track, "position_seconds": 0,
                                          "path": str(file), "expected_revision": revision(mcp, target)})
    for kind, guid, constructor in (("track", track, "CreateTrackAudioAccessor"),
                                    ("take", audio["take"]["take_guid"], "CreateTakeAudioAccessor")):
        owner = mcp.tool("resolve_resource", {"target": target, "kind": kind, "guid": guid})["resource"]["handle"]
        accessor, = api(mcp, target, constructor, value("handle", owner))
        assert accessor["value"]["kind"] == "reaper.audio_accessor", accessor
        result = mcp.tool("describe_api", {"target": target, "name": constructor})["api"]
        assert result["adapter"] == {"id": "audio_accessor", "provider": "reaper", "kind": "ownership"}, result
        resources = mcp.tool("list_resources", {"target": target})["resources"]
        assert any(row["handle"] == accessor["value"] and row["ownership"] == "owned" for row in resources), resources
        buffer, = api(mcp, target, "new_array", value("integer", "16"))
        start = value("float", struct.pack(">d", 0.05).hex())
        samples = [accessor, 44100, 1, start, 16, buffer]
        assert api(mcp, target, "GetAudioAccessorSamples", *samples) == [value("integer", "1")]
        readback = execute(mcp, target, "local samples = args[1].table(); return samples[1], samples[16]", [buffer])
        float_values = [struct.unpack(">d", bytes.fromhex(sample["value"]))[0] for sample in readback]
        assert all(abs(sample - 0.25) < 0.001 for sample in float_values), float_values
        samples[4] = value("integer", "17")
        api(mcp, target, "GetAudioAccessorSamples", *samples, error=True)
        if kind == "track":
            assert api(mcp, target, "DestroyAudioAccessor", accessor) == []
        else:
            mcp.tool("delete_item", {"target": target, "item_guid": audio["item"]["item_guid"],
                                     "expected_revision": revision(mcp, target)})
        api(mcp, target, "GetAudioAccessorStartTime", accessor, error=True)
        mcp.tool("release_resource", {"target": target, "handle": buffer["value"]})

    # The take branch above deletes its source item to prove the invalidated
    # accessor fails closed. Re-import the fixture so the track accessor below
    # still has actual audio to read (a track with no media returns status 0).
    mcp.tool("import_audio_item", {"target": target, "track_guid": track, "position_seconds": 0,
                                  "path": str(file), "expected_revision": revision(mcp, target)})

    # A preflight failure must make zero calls to the native data operation, and a
    # successful owned constructor must acquire exactly one destructor call.
    execute(mcp, target, """
        local original = reaper.GetAudioAccessorSamples
        local calls = 0
        reaper.__mcp_original_samples = original
        reaper.GetAudioAccessorSamples = function(...)
            calls = calls + 1
            reaper.SetExtState('mcp-v015-test', 'sample-calls', tostring(calls), false)
            return original(...)
        end
        local destroy, destroyed = reaper.DestroyAudioAccessor, 0
        reaper.__mcp_original_destroy = destroy
        reaper.DestroyAudioAccessor = function(...)
            destroyed = destroyed + 1
            reaper.SetExtState('mcp-v015-test', 'destroy-calls', tostring(destroyed), false)
            return destroy(...)
        end
        reaper.SetExtState('mcp-v015-test', 'sample-calls', '0', false)
        reaper.SetExtState('mcp-v015-test', 'destroy-calls', '0', false)
    """)
    owner = mcp.tool("resolve_resource", {"target": target, "kind": "track", "guid": track})["resource"]["handle"]
    checked, = api(mcp, target, "CreateTrackAudioAccessor", value("handle", owner))
    buffer, = api(mcp, target, "new_array", value("integer", "16"))
    start = value("float", struct.pack(">d", 0.05).hex())
    oversized = [checked, 44100, 1, start, 262144, buffer]
    api(mcp, target, "GetAudioAccessorSamples", *oversized, error=True)
    assert execute(mcp, target, "return reaper.GetExtState('mcp-v015-test', 'sample-calls')") == [
        value("string", "0")]
    accepted = [checked, 44100, 1, start, 16, buffer]
    assert api(mcp, target, "GetAudioAccessorSamples", *accepted) == [value("integer", "1")]
    assert execute(mcp, target, "return reaper.GetExtState('mcp-v015-test', 'sample-calls')") == [
        value("string", "1")]
    mcp.tool("release_resource", {"target": target, "handle": checked["value"]})
    mcp.tool("release_resource", {"target": target, "handle": checked["value"]}, error=True)
    assert execute(mcp, target, "return reaper.GetExtState('mcp-v015-test', 'destroy-calls')") == [
        value("string", "1")]
    execute(mcp, target, """
        reaper.GetAudioAccessorSamples = reaper.__mcp_original_samples
        reaper.DestroyAudioAccessor = reaper.__mcp_original_destroy
        reaper.__mcp_original_samples, reaper.__mcp_original_destroy = nil, nil
    """)
    if execute(mcp, target, "return reaper.APIExists('SNM_CreateFastString')") == [value("boolean", True)]:
        handle, = api(mcp, target, "SNM_CreateFastString", "before")
        assert handle["value"]["kind"] == "sws.fast_string", handle
        assert api(mcp, target, "SNM_SetFastString", handle, "after Δ") == [handle]
        assert api(mcp, target, "SNM_GetFastString", handle) == [value("string", "after Δ")]
        assert api(mcp, target, "SNM_GetFastStringLength", handle) == [value("integer", "8")]
        assert api(mcp, target, "SNM_DeleteFastString", handle) == []
        api(mcp, target, "SNM_GetFastString", handle, error=True)
        print("Verified SWS fast-string allocation, mutation, readback and release.")
    else:
        assert "sws" not in expected_providers, "The supplied SWS library did not export SNM_CreateFastString."
        print("SWS fast-string native qualification skipped. Provider unavailable.")

    callback = mcp.tool("start_reaimgui_size_callback", {"target": target})
    if not callback.get("available", True):
        assert callback["reason"], callback
        assert "reaimgui" not in expected_providers, callback
        print("ReaImGui callback native qualification skipped. Provider unavailable.")
    else:
        identifier = callback["script"]["script_id"]

        def terminal():
            script = mcp.tool("get_native_script", {"target": target, "script_id": identifier})["script"]
            return script if script["state"] in ("completed", "failed", "stopped") else None

        observed = runtime.until(terminal, 30)
        assert observed["state"] == "completed", observed
        journal = Path(instance["spool_directory"]) / "callback-observations" / (identifier + ".json")
        assert journal.is_file(), journal
        events = [row["event"] for row in json.loads(journal.read_text(encoding="utf-8"))["events"]]
        assert events[0] == "constructed" and "registered" in events and "invoked" in events, events
        assert "detached_once" in events and "quiescent_after_detach" in events, events
        assert "completed" in events and events[-1] in ("completed", "exit_guard"), events
        print("Verified native ReaImGui size callback registration, invocation, detach and quiescence.")


def exercise_actions(mcp, target, track, scratch, expected_providers):
    dialog = mcp.tool("get_action_state", {"target": target, "section": "main", "command": 40022})["action"]
    assert dialog["interaction"] == "opens_dialog", dialog
    prompt = mcp.tool("get_action_state", {"target": target, "section": 0, "command": 2000})["action"]
    assert prompt["interaction"] == "prompts_for_input" and not prompt["available_context"], prompt

    def midi_take(position):
        item = mcp.tool("create_midi_item", {"target": target, "track_guid": track,
                                             "start_seconds": position, "length_seconds": 1})["item_guid"]
        return mcp.tool("list_takes", {"target": target, "item_guid": item})["takes"][0]["take_guid"]

    intended, other = midi_take(2), midi_take(4)
    opened = mcp.tool("open_midi_editor", {"target": target, "take_guid": intended,
                                          "expected_revision": revision(mcp, target)})["midi_editor"]
    section = 32060 if opened["mode"] == 0 else 32061
    arguments = {"target": target, "section": section, "command": 2}
    wrong = mcp.tool("get_action_state", {**arguments, "expected_take_guid": other})["action"]
    assert not wrong["available_context"] and wrong["section_id"] == section, wrong
    mcp.tool("run_action", {**arguments, "expected_take_guid": other,
                           "expected_revision": revision(mcp, target)}, error=True)
    assert mcp.tool("get_ui_state", {"target": target})["midi_editor"]["take_guid"] == intended
    state = mcp.tool("get_action_state", {**arguments, "expected_take_guid": intended})["action"]
    assert state["available_context"] and state["dispatch_route"] == "midi_editor"
    assert state["interaction"] == "unknown"
    result = mcp.tool("run_action", {**arguments, "expected_take_guid": intended,
                                    "expected_revision": revision(mcp, target)})
    assert result["dispatched"], result
    assert "midi_editor" not in mcp.tool("get_ui_state", {"target": target})
    inline, = execute(mcp, target, """
        local section = reaper.SectionFromUniqueID(32062)
        return section and (reaper.kbd_enumerateActions(section, 0))
    """)
    if inline["type"] == "integer" and int(inline["value"]) > 0:
        inline = {"target": target, "section": 32062, "command": int(inline["value"])}
        rejected = mcp.tool("get_action_state", inline)["action"]
        assert rejected["dispatch_route"] == "unsupported" and not rejected["available_context"], rejected
        assert rejected["context"]["state"] == "unavailable"
        assert rejected["context"]["reason"] == "unqualified_route"
        assert rejected["context"]["context_revision"] is None
        mcp.tool("run_action", {**inline, "expected_revision": revision(mcp, target)}, error=True)
        unpinned = mcp.tool("get_action_state", {"section": 32062, "command": inline["command"]})["action"]
        assert not unpinned["available_context"] and unpinned["context"]["context_revision"] is None, unpinned
        no_project = mcp.tool("get_action_state", {"target": {"instance_id": target["instance_id"]},
                                                   "section": 32062, "command": inline["command"]})["action"]
        assert not no_project["available_context"] and no_project["context"]["context_revision"] is None, no_project
        mcp.tool("run_action", {"section": 32062, "command": inline["command"],
                               "expected_revision": revision(mcp, target)}, error=True)

    explorer = {"target": target, "section": "media_explorer", "command": 42026}
    before = mcp.tool("get_action_state", explorer)["action"]
    assert before["dispatch_route"] == "media_explorer", before
    if execute(mcp, target, "return reaper.APIExists('JS_Window_OnCommand')") == [value("boolean", True)]:
        opened = execute(mcp, target, """
            local window = assert(reaper.OpenMediaExplorer(args[1], false))
            local dock = reaper.DockIsChildOfDock(window)
            if dock < 0 then reaper.DockWindowAddEx(window, 'Media Explorer', 'explorer', true) end
            reaper.DockWindowActivate(window)
            local main = reaper.GetMainHwnd()
            local title = reaper.LocalizeString('Media Explorer', 'common', 0)
            local found = reaper.JS_Window_FindChild(main, title, true)
            local rows = {'main=' .. tostring(main), 'window=' .. tostring(window),
                'found=' .. tostring(found), 'dock=' .. tostring(reaper.DockIsChildOfDock(window)),
                'visible=' .. tostring(reaper.JS_Window_IsVisible(window)),
                'content=' .. tostring(reaper.JS_Window_FindChildByID(window, 1001))}
            local cursor = window
            for i=1,8 do
                cursor = reaper.JS_Window_GetParent(cursor)
                rows[#rows+1] = 'parent' .. i .. '=' .. tostring(cursor)
                if not cursor or cursor == main then break end
            end
            return table.concat(rows, '; ')
        """, [value("string", str(scratch / "signal.wav"))])
        print('Media Explorer ownership:', opened, flush=True)
        current = mcp.tool("get_action_state", explorer)["action"]
        if current["available_context"]:
            assert current["toggle_state"] in (0, 1), current
            assert mcp.tool("run_action", {**explorer, "expected_revision": revision(mcp, target)})["dispatched"]
            runtime.until(lambda: mcp.tool("get_action_state", explorer)["action"]["toggle_state"]
                          == 1 - current["toggle_state"])
            print("Verified Media Explorer dispatch and toggle-state readback in its docked window.")
        else:
            assert "js_reascriptapi" not in expected_providers, current
            print("Media Explorer dispatch native qualification skipped. No matching docked window.")
    else:
        assert "js_reascriptapi" not in expected_providers, "The supplied js_ReaScriptAPI library did not load."
        assert not before["available_context"], before
        mcp.tool("run_action", {**explorer, "expected_revision": revision(mcp, target)}, error=True)
        print("Media Explorer dispatch native qualification skipped. js_ReaScriptAPI unavailable.")


def exercise_reload(mcp, target, first, scratch, grouped, completed, spool):
    path = spool / "instances" / first["instance_id"] / "edit-requests" / "edit-interrupted.started.json"
    interruption = request(target, "interrupted", step("execute_lua", source="error('must never replay')"))
    path.write_text(json.dumps({
        "request_id": "interrupted", "project_id": target["project_id"], "session_id": first["session_id"],
        "target": target, "arguments": {"steps": interruption["steps"]}, "external_effects": ["unclassified"],
    }), encoding="utf-8")
    loader = scratch / "reload-bridge.lua"
    loader.write_text("dofile(" + repr(str(ROOT / "bridge/mcp_reaper_bridge.lua")) + ")\n", encoding="utf-8")
    execute(mcp, target, """
        local command = reaper.AddRemoveReaScript(true, 0, args[1], true)
        assert(command > 0)
        reaper.Main_OnCommand(command, 0)
    """, [value("string", str(loader))])
    instance = {"instance_id": target["instance_id"]}
    runtime.until(lambda: (current := runtime.only_instance(mcp)) and current["session_id"] != first["session_id"])
    assert read_request(mcp, instance, "grouped") == completed
    assert read_request(mcp, instance, "grouped", origin_instance_id=first["instance_id"]) == completed
    assert mcp.tool("apply_edit_request", grouped) == completed
    recovered = read_request(mcp, instance, "interrupted")
    assert recovered["state"] == "unknown" and recovered["session_id"] == first["session_id"], recovered
    assert mcp.tool("apply_edit_request", interruption) == recovered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    parser.add_argument("--user-plugin", type=Path, action="append", default=[],
                        help="Copy this optional extension library into the disposable REAPER profile.")
    args = parser.parse_args()
    configured_plugins = os.environ.get("MCP_REAPER_TEST_USER_PLUGINS", "")
    args.user_plugin.extend(Path(path) for path in configured_plugins.split(os.pathsep) if path)
    reaper, binary = shutil.which(args.reaper), args.binary.resolve()
    if reaper is None or not binary.is_file() or any(not plugin.is_file() for plugin in args.user_plugin):
        parser.exit(2, "Build mcp-reaper, supply REAPER and check any selected plug-in paths.\n")
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-v015-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        expected_providers = set()
        for plugin in args.user_plugin:
            if plugin.name.startswith("reaper_sws"):
                expected_providers.add("sws")
            if plugin.name.startswith("reaper_imgui"):
                expected_providers.add("reaimgui")
            if plugin.name.startswith("reaper_js_ReaScriptAPI"):
                expected_providers.add("js_reascriptapi")
        with diagnostic_host(reaper, scratch / "first", spool, args.user_plugin) as (_, track):
            # Provider-backed UI initialization can take longer on cold CI hosts.
            with runtime.client(binary, spool, ("--timeout-ms", "30000")) as mcp:
                first = runtime.until(lambda: runtime.only_instance(mcp))
                instance = {"instance_id": first["instance_id"]}
                project, = runtime.projects(mcp, instance)
                target = {**instance, "project_id": project["project_id"]}
                grouped, completed = exercise_edits(mcp, target, track)
                exercise_timeout(binary, spool, target)
                exercise_adapters(mcp, target, track, scratch, expected_providers, first)
                exercise_actions(mcp, target, track, scratch, expected_providers)
                exercise_reload(mcp, target, first, scratch, grouped, completed, spool)
    print("Verified journaled edit recovery, grouped undo, native sample buffers and section-specific MIDI actions.")


if __name__ == "__main__":
    main()
