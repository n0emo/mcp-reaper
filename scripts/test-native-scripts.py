#!/usr/bin/env python3
"""Exercise independently hosted ReaScripts and their action lifecycle in real REAPER."""

import argparse
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from unittest.mock import Mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runtime_test", ROOT / "scripts/test-runtime.py")
runtime_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime_test)



def client(binary, spool, **options):
    # Standalone ReaScript states use synchronous PowerShell journal I/O on Windows.
    arguments = ("--timeout-ms", "8000") if os.name == "nt" else ()
    return runtime_test.client(binary, spool, arguments, **options)


start_host = runtime_test.start_host
until = runtime_test.until
execute = runtime_test.execute
projects = runtime_test.projects
only_instance = runtime_test.only_instance
value = runtime_test.value
common = runtime_test.common
COMPOSITION = ROOT / "tests/fixtures/runtime-composition.lua"
COMPOSITION_MODULE = COMPOSITION.with_name("runtime-composition-module.lua")
ROUTES = {"standalone": "standalone_script", "managed_native": "native_script",
          "cooperative_job": "managed_job"}
SCENARIOS = {"normal": "returns_binary", "cancel": "cancel_cleanup",
             "disconnect": "client_disconnect", "reload": "restart_loss", "loss": "restart_loss",
             "window": "module_window_defer", "provider": "provider_callback"}
SEEDED_PROJECT = b'<REAPER_PROJECT 0.1 "7.0" 0\n>\n'
EXPECTED_DATA = {
    "binary": value("bytes", "00ff"),
    "tuple": [value("integer", "1"), {"type": "nil"}, value("integer", "3")],
    "above_2_53": value("integer", "9007199254740993"),
    "alias": {"type": "table", "id": "graph", "entries": [
        {"key": value("string", "self"), "value": {"type": "ref", "id": "graph"}},
        {"key": value("string", "bytes"), "value": value("bytes", "7800ff")},
        {"key": value("string", "note"), "value": value("string", "composition")},
    ]},
}


def start(mcp, source, target, **options):
    return mcp.tool("start_native_script", {"target": target, "source": source, **options})["script"]


def get(mcp, script, target):
    return mcp.tool("get_native_script", {"target": target, "script_id": script["script_id"]})["script"]


def status(mcp, script, target, *states):
    record = get(mcp, script, target)
    if record["state"] in states:
        return record


def command_absent(mcp, target, script):
    result = execute(mcp, target, "return reaper.kbd_getTextFromCmd(reaper.NamedCommandLookup(args[1]), 0)",
                     [value("string", script["named_command"])])
    return result["values"] == [value("string", "")]


def live_source():
    return r"""
        local _, filename, section_id, command_id = reaper.get_action_context()
        assert(section_id == 0 and command_id > 0 and filename:match('%.lua$'))
        assert(coroutine.running() and select(2, coroutine.running()))
        assert(reaper.EnumProjects(-1) == mcp.project)
        local marker, integer, missing, graph, alias = ...
        assert(mcp.args[1] == marker and _G.mcp == mcp)
        assert(math.type(integer) == 'integer' and integer == math.maxinteger)
        assert(missing == nil and graph == alias and graph.self == graph)
        assert(graph.bytes == 'x\000\255' and mcp.args.n == 5)
        local output = assert(io.open(marker, 'w'))
        output:write(command_id, '\n', filename, '\n')
        output:close()
        gfx.init('MCP REAPER native lifecycle test', 64, 64)
        local ticks = 0
        local function append(line)
            local file = assert(io.open(marker, 'a'))
            file:write(line, '\n')
            file:close()
        end
        reaper.atexit(function()
            local wrapper = assert(io.open(filename, 'r'))
            wrapper:close()
            assert(reaper.kbd_getTextFromCmd(command_id, 0) ~= '')
            append('exit first')
            gfx.quit()
        end)
        reaper.atexit(function() append('exit second') end)
        if reaper.set_action_options then reaper.set_action_options(6) end
        local function loop()
            assert(select(2, coroutine.running()))
            assert(select(4, reaper.get_action_context()) == command_id)
            gfx.set(1, 0, 0, 1)
            gfx.rect(0, 0, 16, 16)
            gfx.update()
            ticks = ticks + 1
            if ticks == 2 then append('deferred') end
            if reaper.APIExists('JS_Window_GetFocus') and ticks == 2 then
                reaper.JS_Window_GetFocus()
            end
            reaper.runloop(loop)
        end
        reaper.defer(loop)
    """


def start_live(mcp, project, marker):
    graph = {"type": "table", "id": "graph", "entries": [
        {"key": value("string", "self"), "value": {"type": "ref", "id": "graph"}},
        {"key": value("string", "bytes"), "value": value("bytes", "7800ff")},
    ]}
    script = start(mcp, live_source(), project, source_name="@native-lifecycle",
                   args=[value("string", str(marker)), value("integer", "9223372036854775807"),
                         {"type": "nil"}, graph, {"type": "ref", "id": "graph"}])
    assert script["state"] == "running", script
    assert script["section_id"] == 0 and script["named_command"].startswith("_"), script
    lines = until(lambda: marker.exists() and "deferred" in marker.read_text().splitlines()
                  and marker.read_text().splitlines())
    assert int(lines[0]) == script["command_id"], (lines, script)
    assert Path(lines[1]).is_file(), lines
    assert Path(lines[1]).stem == script["script_id"], lines
    return script, Path(lines[1])


def exercise_errors(mcp, project, scratch):
    valid = start(mcp, "local _, _, section, command = reaper.get_action_context(); assert(section == 0 and command > 0)",
                  project)
    assert until(lambda: status(mcp, valid, project, "completed"))
    assert until(lambda: command_absent(mcp, project, valid))

    for source, diagnostic in [("local =", "expected"), ("error('main boom')", "main boom"),
                               ("reaper.defer(function() error('deferred boom') end)", "deferred boom"),
                               ("reaper.atexit(function() error('exit boom') end)", "exit boom")]:
        broken = start(mcp, source, project)
        failed = until(lambda: status(mcp, broken, project, "failed"))
        assert diagnostic in failed["error"], failed

    old_handle, = execute(mcp, project, "return function() return true end")["values"]
    result = mcp.call("tools/call", {"name": "start_native_script", "arguments": {
        "target": project,
        "source": "local marker = assert(io.open(" + repr(str(scratch / 'bad-start')) + ", 'w')); marker:close()",
        "args": [old_handle],
    }})
    assert result.get("isError"), result
    assert not (scratch / "bad-start").exists()


def persistent(mcp, project):
    return start(mcp, """
        local function loop() reaper.defer(loop) end
        reaper.defer(loop)
    """, project)


def reload_bridge(mcp, first, instance, project, scratch, bridge):
    loader = scratch / "reload-bridge.lua"
    loader.write_text("dofile(" + repr(str(bridge / "mcp_reaper_bridge.lua")) + ")\n", encoding="utf-8")
    execute(mcp, project, """
        local command = reaper.AddRemoveReaScript(true, 0, args[1], true)
        assert(command > 0)
        reaper.Main_OnCommand(command, 0)
    """, [value("string", str(loader))])

    def replacement():
        current = only_instance(mcp)
        return current if current and current["session_id"] != first["session_id"] else None

    new = until(replacement)
    assert new["instance_id"] == first["instance_id"], new
    return {**instance, "project_id": projects(mcp, instance)[0]["project_id"]}


def exercise_reload(mcp, first, instance, project, script, scratch, bridge):
    project = reload_bridge(mcp, first, instance, project, scratch, bridge)
    stopped = until(lambda: status(mcp, script, instance, "stopped"))
    assert stopped["session_id"] == script["session_id"] and "bridge session ended" in stopped["error"], stopped
    assert until(lambda: command_absent(mcp, instance, script))
    return project


def exercise(binary, reaper, spool, process, scratch, bridge):
    with client(binary, spool) as mcp:
        first = until(lambda: only_instance(mcp))
        instance = {"instance_id": first["instance_id"]}
        project = {**instance, "project_id": projects(mcp, instance)[0]["project_id"]}
        execute(mcp, instance, "reaper.Main_OnCommand(40859, 0)")
        temporary = next(tab for tab in projects(mcp, instance) if tab["active"])
        temporary_target = {**instance, "project_id": temporary["project_id"]}
        closed = persistent(mcp, temporary_target)
        marker = scratch / "live.txt"
        script, wrapper = start_live(mcp, project, marker)
        assert next(tab for tab in projects(mcp, instance) if tab["active"]) == temporary
        execute(mcp, temporary_target, "reaper.Main_OnCommand(40860, 0)")
        stopped = until(lambda: status(mcp, closed, temporary_target, "stopped"))
        assert "project tab closed" in stopped["error"], stopped
        other = persistent(mcp, project)
        assert other["command_id"] != script["command_id"]
        assert other["named_command"] != script["named_command"]
        assert other["script_id"] != script["script_id"]
        mcp.tool("forget_native_script", {"target": project, "script_id": script["script_id"]}, error=True)

    with client(binary, spool) as mcp:
        reconnected = get(mcp, script, project)
        assert reconnected == script, (reconnected, script)
        listed = mcp.tool("list_native_scripts", {"target": project})["scripts"]
        assert {row["script_id"] for row in listed} == {script["script_id"], other["script_id"]}, listed
        stopped = mcp.tool("stop_native_script", {"target": project, "script_id": script["script_id"]})["script"]
        direct_stop = execute(mcp, project, "return type(reaper.set_action_options) == 'function'")
        if direct_stop["values"] == [value("boolean", True)]:
            assert stopped["state"] == "stopped", stopped
        else:
            assert stopped["state"] in ("stopping", "stopped"), stopped
        terminal = until(lambda: status(mcp, script, project, "stopped"))
        assert mcp.tool("stop_native_script", {"target": project,
                                              "script_id": script["script_id"]})["script"] == terminal
        assert marker.read_text().splitlines()[3:] == ["exit first", "exit second"]
        assert until(lambda: command_absent(mcp, project, script) and not wrapper.exists())
        assert get(mcp, other, project)["state"] == "running"
        assert mcp.tool("forget_native_script", {"target": project, "script_id": script["script_id"]}) == {
            "forgotten": True}
        mcp.tool("get_native_script", {"target": project, "script_id": script["script_id"]}, error=True)
        exercise_errors(mcp, project, scratch)
        project = exercise_reload(mcp, first, instance, project, other, scratch, bridge)

        overdue = persistent(mcp, project)
        with start_host(reaper, scratch / "second", spool,
                        **runtime_test.windows_worker_options(scratch / "second", binary)):
            second = until(lambda: only_instance(mcp, {instance["instance_id"]}))
            second_target = {"instance_id": second["instance_id"]}
            process.kill()
            process.wait(timeout=5)
            if Path("/proc/self/stat").is_file():
                recovered = until(lambda: status(mcp, overdue, second_target, "lost"))
            else:
                recovered = until(lambda: status(mcp, overdue, second_target, "lost", "unreachable"), 12)
            assert recovered["command_id"] == overdue["command_id"], recovered
        if Path("/proc/self/stat").is_file():
            exercise_host_restart(mcp, reaper, spool, first, second, overdue, scratch / "first")


def exercise_host_restart(mcp, reaper, spool, first, second, script, profile):
    wrapper = Path(first["spool_directory"]) / "native-scripts" / (script["script_id"] + ".lua")
    assert wrapper.is_file(), wrapper
    env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(spool)}
    command = [reaper, "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", profile / "reaper.ini",
               profile / "first.rpp", ROOT / "bridge/mcp_reaper_bridge.lua"]
    with runtime_test.common.run_process(command, cwd=profile, env=env):
        restarted = until(lambda: only_instance(mcp, {first["instance_id"], second["instance_id"]}))
        target = {"instance_id": restarted["instance_id"]}
        assert until(lambda: command_absent(mcp, target, script) and not wrapper.exists())
        assert get(mcp, script, target)["state"] == "lost"
        assert mcp.tool("forget_native_script", {"target": target, "script_id": script["script_id"]}) == {
            "forgotten": True}


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def stable_digest(data):
    return hashlib.sha256(data).hexdigest()


def read_composition_file(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def independent_snapshot(mcp, project, command=0):
    rows = execute(mcp, project, """
        local track = assert(reaper.GetTrack(mcp.project, 0))
        local _, name = reaper.GetSetMediaTrackInfo_String(track, 'P_NAME', '', false)
        local window = nil
        if reaper.APIExists('JS_Window_Find') then
            window = reaper.JS_Window_Find('MCP composition fixture', true) ~= nil
        end
        local _, bridge_filename, bridge_section, bridge_command = reaper.get_action_context()
        return name, reaper.CountTracks(mcp.project),
            reaper.kbd_getTextFromCmd(args[1], 0) ~= '', window,
            reaper.GetAppVersion(), reaper.GetProjectName(mcp.project),
            bridge_filename, bridge_section, bridge_command
    """, [value("integer", str(command))])["values"]
    track, tracks, registered, window, app_version, project_name, filename, section, cmd = (
        row.get("value") for row in rows)
    return {"track": track, "tracks": int(tracks), "registered": registered, "window": window,
            "app_version": app_version, "project_name": project_name,
            "bridge_action": [filename or "", int(section) if section is not None else -1, int(cmd) if cmd else 0]}


def launch_composition(mcp, project, route, output, wrapper, scenario):
    args = [value("string", item) for item in (str(output), route, scenario)]
    source = "dofile(" + json.dumps(str(COMPOSITION), ensure_ascii=False) + ")"
    if route == "cooperative_job":
        source = """
            local env = setmetatable({mcp = mcp}, {__index = _G})
            env._G = env
            assert(loadfile(args[4], 't', env))()
        """
        return mcp.tool("start_lua_job", {"target": project, "source": source, "deadline_seconds": 30,
                                         "args": [*args, value("string", str(COMPOSITION))]})["job"]
    if route == "managed_native":
        return start(mcp, source, project, source_name="@runtime-composition", args=args)
    wrapper.write_text(source + "\n", encoding="utf-8")
    command, = execute(mcp, project, """
        reaper.SetExtState('mcp-composition', 'output', args[1], false)
        reaper.SetExtState('mcp-composition', 'mode', args[2], false)
        reaper.SetExtState('mcp-composition', 'lifecycle', args[3], false)
        local command = reaper.AddRemoveReaScript(true, 0, args[4], true)
        assert(command > 0)
        reaper.Main_OnCommand(command, 0)
        return command
    """, [*args, value("string", str(wrapper))])["values"]
    return {"command_id": int(command["value"])}


def stop_composition(mcp, project, route, action):
    if route == "cooperative_job":
        mcp.tool("cancel_job", {"target": project, "job_id": action["job_id"]})
    elif route == "managed_native":
        mcp.tool("stop_native_script", {"target": project, "script_id": action["script_id"]})
    else:
        execute(mcp, project, "reaper.Main_OnCommand(args[1], 0)", [value("integer", str(action["command_id"]))])


def standalone_stop_result(observe_live, control_kept_running, release_and_verify):
    """Classify only a live, cleanly releasable action with a matching control."""
    observe_live()
    assert control_kept_running(), "Standalone toggle stopped the control but the tested action did not finalize."
    observe_live()
    release_and_verify()
    return "blocked"


def standalone_tick(mcp, project, key):
    response = execute(mcp, project, "return reaper.GetExtState('mcp-composition', args[1])",
                       [value("string", key)])
    return response["values"][0]["value"]


def standalone_control(mcp, project, control_path, evidence):
    """Try the same toggle with only defer/atexit, independent of the payload."""
    control_path.write_text("""
        local section = 'mcp-composition'
        if reaper.GetExtState(section, 'control-ticks') ~= '' then return end
        if reaper.set_action_options then reaper.set_action_options(6) end
        reaper.atexit(function() reaper.SetExtState(section, 'control-exit', 'observed', false) end)
        local ticks = 0
        local function loop()
            ticks = ticks + 1
            reaper.SetExtState(section, 'control-ticks', tostring(ticks), false)
            if reaper.GetExtState(section, 'control-release') == '' then reaper.defer(loop) end
        end
        reaper.defer(loop)
    """, encoding="utf-8")
    command, = execute(mcp, project, """
        local command = reaper.AddRemoveReaScript(true, 0, args[1], true)
        assert(command > 0)
        reaper.Main_OnCommand(command, 0)
        return command
    """, [value("string", str(control_path))])["values"]
    before = int(until(lambda: standalone_tick(mcp, project, "control-ticks"), timeout=5))
    stop_composition(mcp, project, "standalone", {"command_id": int(command["value"])})
    def toggled():
        if standalone_tick(mcp, project, "control-exit"):
            return "stopped", int(standalone_tick(mcp, project, "control-ticks"))
        ticks = int(standalone_tick(mcp, project, "control-ticks"))
        if ticks >= before + 10:
            return "running", ticks
    state, after = until(toggled, timeout=5)
    evidence["standalone_toggle_control"] = {"before_ticks": before, "after_ticks": after, "after_toggle": state}
    execute(mcp, project, "reaper.SetExtState('mcp-composition', 'control-release', 'yes', false)")
    assert until(lambda: standalone_tick(mcp, project, "control-exit"), timeout=5) == "observed"
    execute(mcp, project, "reaper.AddRemoveReaScript(false, 0, args[1], true)",
            [value("string", str(control_path))])
    return state == "running"


def cleanup_observed(host, marker, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert host.process.poll() is None, "REAPER exited while the standalone action was settling."
        if marker.is_file():
            assert marker.read_bytes() == b"observed\n", "Invalid standalone cleanup marker."
            return True
        time.sleep(0.04)
    return False


def capture_route(binary, reaper, scratch, scenario, route, seed_ini):
    if os.name == "nt":
        # Leave space for the session, script id and temporary journal suffix.
        scratch = scratch.parents[1] / uuid.uuid4().hex[:8]
    profile = scratch / "composition"
    profile.mkdir(mode=0o700, parents=True)
    options = runtime_test.windows_worker_options(profile, binary)
    resource = options.get("resource_path", profile)
    if os.name == "nt":
        common.prepare_profile(resource, skip_resource_install=True)
    (resource / "reaper.ini").write_bytes(seed_ini)
    common.seed_private_au_bridge_caches(resource)
    (profile / "composition.rpp").write_bytes(SEEDED_PROJECT)
    spool, output, wrapper = (scratch / name for name in ("bridge", "result.json", "composition.lua"))

    def sidecar(suffix):
        return output.with_name(output.name + suffix)

    evidence = {"baseline": {"ini_sha256": stable_digest(seed_ini), "project_sha256": stable_digest(SEEDED_PROJECT)}}
    result = {"mode": route, "state": "failed", "action_context": "unavailable", "cleanup": "not_started",
              "normalized": None, "profile": None, "evidence": evidence}
    try:
        with (runtime_test.launch_host(reaper, profile, spool, reuse_profile=True, startup_timeout=90, **options) as host,
              ExitStack() as connection):
            mcp = connection.enter_context(client(binary, spool, startup_deadline=host.startup_deadline))
            first, project = runtime_test.verified_mcp_target(mcp, host)
            instance = {"instance_id": first["instance_id"]}
            evidence["original_session"] = first["session_id"]
            result["profile"] = common.associate_qualification_profile(
                mcp, binary, target=instance, fixture_paths=(COMPOSITION, COMPOSITION_MODULE),
                spool=spool, profile_directory=resource)
            evidence["before"] = independent_snapshot(mcp, project)
            if scenario == "cancel" and route == "standalone" and execute(
                    mcp, project, "return type(reaper.set_action_options) == 'function'")["values"] != [
                        value("boolean", True)]:
                return {**result, "state": "blocked", "reason": "REAPER action toggle stop is unavailable."}
            action = launch_composition(mcp, project, route, output, wrapper, scenario)
            command = action.get("command_id", 0)
            evidence["initial_record"] = action
            result["cleanup"] = "unknown"
            running = until(lambda: read_composition_file(sidecar(".running.observation.json")), timeout=10)
            evidence["checkpoint"] = read_composition_file(sidecar(".running"))
            evidence["callback"] = running
            evidence["during"] = independent_snapshot(mcp, project, command)
            action_context = [running["action_filename"], running["action_section"], running["action_command"]]
            if route == "cooperative_job":
                if action_context == evidence["during"]["bridge_action"]:
                    result["action_context"] = "bridge"
            else:
                action_file = (Path(first["spool_directory"]) / "native-scripts" / (action["script_id"] + ".lua")
                               if route == "managed_native" else wrapper)
                if (evidence["during"]["registered"] and action_context[1:] == [0, command]
                        and Path(action_context[0]).resolve() == action_file.resolve()):
                    result["action_context"] = "own_registration"

            if scenario == "disconnect":
                # Close the first client while the shared payload is held at its gate.
                connection.close()
                mcp = connection.enter_context(client(binary, spool))
                assert only_instance(mcp)["session_id"] == first["session_id"]
                evidence["reconnected"] = independent_snapshot(mcp, project, command)
            if scenario == "loss":
                evidence["before_loss"] = independent_snapshot(mcp, project, command)
                assert host.process.verify_owned(), "Abrupt exit needs a proven owned process"
                host.process._signal("kill")
                evidence["owned_process_exit_code"] = host.process.wait(timeout=2)
                result["state"] = "lost"
                if route == "managed_native":
                    evidence["surviving_journal"] = read_composition_file(
                        Path(first["spool_directory"]) / "native-scripts" / (action["script_id"] + ".json"))
                if route == "cooperative_job":
                    evidence["surviving_journal"] = read_composition_file(
                        Path(first["spool_directory"]) / "jobs" / (action["job_id"] + ".json"))
            else:
                if scenario == "reload":
                    project = reload_bridge(mcp, first, instance, project, scratch,
                                            options.get("bridge_source", ROOT / "bridge"))
                    evidence["new_session"] = only_instance(mcp)["session_id"]
                    evidence["after_reload"] = independent_snapshot(mcp, project, command)
                if scenario == "cancel":
                    stop_composition(mcp, project, route, action)
                if scenario != "cancel" and (scenario != "reload" or route == "standalone"):
                    sidecar(".release").touch()
                if route == "standalone":
                    blocked = not cleanup_observed(host, sidecar(".cleanup"), 10)
                    if blocked:
                        assert scenario == "cancel", "Standalone cleanup did not run after release."
                        def observe_live():
                            assert independent_snapshot(mcp, project, command)["registered"], "Standalone action lost registration."
                            before = int(standalone_tick(mcp, project, "standalone-ticks"))
                            after = until(lambda: (tick if (tick := int(standalone_tick(
                                mcp, project, "standalone-ticks"))) > before else None), timeout=3)
                            evidence.setdefault("standalone_post_toggle_ticks", []).append([before, after])
                        def release_and_verify():
                            sidecar(".release").touch()
                            assert cleanup_observed(host, sidecar(".cleanup"), 5), "Standalone action failed to finalize on release."
                            assert independent_snapshot(mcp, project, command)["track"] == "Composition finalized"
                        state = standalone_stop_result(
                            observe_live,
                            lambda: standalone_control(mcp, project, scratch / "toggle-control.lua", evidence),
                            release_and_verify)
                        result.update(
                            state=state, cleanup="unknown",
                            reason="Both live standalone actions kept deferring after toggle; release ran both finalizers.")
                    execute(mcp, project, "reaper.AddRemoveReaScript(false, 0, args[1], true)",
                            [value("string", str(wrapper))])
                    if not blocked:
                        result["state"] = "stopped" if scenario == "cancel" else "completed"
                elif route == "managed_native":
                    terminal = until(lambda: status(mcp, action, instance, "completed", "failed", "stopped",
                                                     "lost"), timeout=10)
                    evidence["terminal_record"] = terminal
                    result["state"] = terminal["state"]
                    native_wrapper = Path(first["spool_directory"]) / "native-scripts" / (action["script_id"] + ".lua")
                    evidence["wrapper_removed"] = bool(until(
                        lambda: command_absent(mcp, project, action) and not native_wrapper.exists(), timeout=10))
                else:
                    terminal = until(lambda: runtime_test.job_status(mcp, instance, action["job_id"], "completed",
                                                                      "failed", "cancelled", "lost",
                                                                      "invalidated"), timeout=10)
                    evidence["terminal_record"] = terminal
                    result["state"] = {"invalidated": "failed"}.get(terminal["state"], terminal["state"])
                evidence["after"] = independent_snapshot(mcp, project, command)
                clean_marker = sidecar(".cleanup").is_file() and sidecar(".cleanup").read_bytes() == b"observed\n"
                cleaned = evidence["after"]["track"] == "Composition finalized" and not evidence["after"]["registered"]
                if route != "cooperative_job" and evidence["after"]["window"] is True:
                    cleaned = False
                if result["state"] != "blocked" or not (clean_marker and cleaned):
                    result["cleanup"] = "observed" if clean_marker and cleaned else "failed"
    except Exception as error:
        result.update(state="failed", reason=str(error)[:512] or type(error).__name__)
    try:
        evidence["final_output"] = read_composition_file(output)
        evidence["final_observation"] = read_composition_file(sidecar(".observation.json"))
        if sidecar(".cleanup").is_file():
            evidence["cleanup_marker"] = sidecar(".cleanup").read_text(encoding="utf-8")
        payload = evidence["final_output"] or evidence.get("checkpoint")
        if payload is not None:
            result["normalized"] = {key: payload[key] for key in ("data", "startup")}
    except (OSError, ValueError, KeyError) as error:
        result.update(state="failed", reason=str(error)[:512] or type(error).__name__)
    return result


def expected_route(scenario, route):
    state = "completed"
    if scenario == "cancel":
        state = "cancelled" if route == "cooperative_job" else "stopped"
    elif scenario == "reload" and route != "standalone":
        state = "lost" if route == "cooperative_job" else "stopped"
    return {"state": state, "cleanup": "observed", "before": "Synth Δ 漢字",
            "during": "Composition running", "after": "Composition finalized",
            "action_context": "bridge" if route == "cooperative_job" else "own_registration",
            "baseline_tracks": 1, "final_tracks": 1, "retained_during_disconnect": scenario == "disconnect",
            "reload_observed": scenario == "reload", "tagged_data_match": True, "startup_match": True}


def witnessed_route(report, scenario):
    evidence = report["evidence"]
    before, during, after = (evidence.get(key, {}) for key in ("before", "during", "after"))
    normalized = report["normalized"] or {}
    after_reload = evidence.get("after_reload", {})
    standalone_survived_reload = (after_reload.get("track") == during.get("track")
                                  and after_reload.get("registered") is True)
    return {"state": report["state"], "cleanup": report["cleanup"], "before": before.get("track"),
            "during": during.get("track"), "after": after.get("track"), "action_context": report["action_context"],
            "baseline_tracks": before.get("tracks"), "final_tracks": after.get("tracks"),
            "retained_during_disconnect": (scenario == "disconnect" and evidence.get("reconnected") == during),
            "reload_observed": (scenario == "reload" and bool(evidence.get("new_session"))
                                and evidence["new_session"] != evidence.get("original_session")
                                and (report["mode"] != "standalone" or standalone_survived_reload)),
            "tagged_data_match": normalized.get("data") == EXPECTED_DATA,
            "startup_match": normalized.get("startup") == {key: before.get(key) for key in ("app_version", "project_name")}}


def compose_pair(profile_id, revision, scenario, source_digest, fixture_digest, standalone, managed, evidence_ids):
    def route_record(report, references):
        normalized = report["normalized"]
        return {key: report[key] for key in ("mode", "state", "action_context", "cleanup")} | {
            "result_digest": stable_digest(canonical(normalized)) if normalized is not None else None,
            "evidence_ids": references,
        }

    pair = (standalone, managed)
    started = all(report["normalized"] is not None for report in pair)
    def environment(report):
        profile = report["profile"] or {}
        return {key: profile.get(key) for key in ("target", "reaper_build", "lua_version", "bridge_version",
                                                 "source_identity", "providers")}

    if any(report["state"] == "failed" or report["cleanup"] == "failed" for report in pair):
        comparison, detail = "different", "At least one route failed or its finalizer effects were missing."
    elif scenario in ("window", "provider", "loss") or any(report["state"] == "blocked" for report in pair):
        comparison, detail = "blocked", {
            "window": "An independent window/focus operator is missing; a cooperative job has no native window.",
            "provider": "No owner-bound provider callback, detachment and quiescence were observed in this run.",
            "loss": "Abrupt owned-process exit was observed; finalizer cleanup could not be established.",
        }.get(scenario, "A route prerequisite was unavailable.")
    elif (not started or any(witnessed_route(report, scenario) != expected_route(scenario, report["mode"])
                             for report in pair)
          or standalone["evidence"].get("baseline") != managed["evidence"].get("baseline")
          or environment(standalone) != environment(managed)
          or standalone["normalized"] != managed["normalized"]):
        comparison, detail = "different", "Baseline, normalized payload, independent project/action effects, or cleanup differed."
    elif scenario == "reload":
        comparison, detail = "different", "The standalone action survived bridge reload; the managed route ended."
    else:
        comparison, detail = "equivalent", "Normalized data, route-specific terminal state, and independent effects matched."
    return {"schema_version": 1, "profile_id": profile_id, "inventory_revision": revision,
            "scenario": SCENARIOS[scenario], "source_sha256": source_digest, "fixture_sha256": fixture_digest,
            "standalone": route_record(standalone, evidence_ids[0]), "managed": route_record(managed, evidence_ids[1]),
            "comparison": comparison, "detail": detail}


def emit_composition(scenario, reports, evidence_dir, seed_ini):
    root = Path(evidence_dir) if evidence_dir else None
    run_id = common.default_run_id()
    prefix = f"composition-artifacts/{run_id}/{scenario}-{uuid.uuid4().hex}"
    source = COMPOSITION.read_bytes()
    module = COMPOSITION_MODULE.read_bytes()
    fixture = canonical({"module_sha256": stable_digest(module), "ini_sha256": stable_digest(seed_ini),
                         "project_sha256": stable_digest(SEEDED_PROJECT)})
    source_digest, fixture_digest = stable_digest(source), stable_digest(fixture)
    shared = []
    route_artifacts = {}
    if root is not None:
        for name, data in {"source.lua": source, "module.lua": module, "fixture.json": fixture,
                           "seed-reaper.ini": seed_ini, "seed-composition.rpp": SEEDED_PROJECT}.items():
            shared.append(common.write_evidence(root, f"{prefix}/{name}", data))
        for route, report in reports.items():
            references = [common.write_evidence(root, f"{prefix}/{route}/observation.json", report)]
            if report["normalized"] is not None:
                references.append(common.write_evidence(
                    root, f"{prefix}/{route}/normalized.json", canonical(report["normalized"])))
            route_artifacts[route] = references

    pairs = []
    for managed in ("managed_native", "cooperative_job"):
        standalone_report, managed_report = reports["standalone"], reports[managed]
        profile = managed_report["profile"] or standalone_report["profile"]
        refs = route_artifacts.get("standalone", []), route_artifacts.get(managed, [])
        pair = compose_pair(profile["profile_id"] if profile else None,
                            profile["inventory_revision"] if profile else None, scenario,
                            source_digest, fixture_digest, standalone_report, managed_report,
                            tuple([row["sha256"] for row in side] for side in refs))
        if root is not None and profile is not None:
            common.write_composition_run(root, pair, run_id=run_id, artifacts=[*shared, *refs[0], *refs[1]])
        pairs.append(pair)

    if root is not None:
        for route, report in reports.items():
            profile = report["profile"]
            if profile is not None:
                emit_composition_card(root, profile, scenario, route, report)
    return pairs


def emit_composition_card(root, profile, scenario, route, report):
    observed, expected = witnessed_route(report, scenario), expected_route(scenario, route)
    prerequisites = [common.prerequisite("host", "owned private REAPER profile and project", "observed",
                                         "The route selected its verified private instance and seeded project.")]
    status = "passed" if observed == expected else "failed"
    reason = report.get("reason", "Independent project, action, callback, or cleanup observations differed.")
    if report["state"] == "blocked":
        status = "blocked"
        prerequisites.append(common.prerequisite("host", "route prerequisite", "missing", reason))
    elif scenario in ("window", "provider", "loss") and report["state"] != "failed":
        status = "blocked"
        kind, reason = {
            "window": ("human", "No operator observed native window focus and input; cooperative jobs do not own a window."),
            "provider": ("extension", "No exact provider callback, independent effect, detachment and quiescence were observed."),
            "loss": ("isolation", "The owned host stopped abruptly; finalizer and unregistration remain unconfirmed."),
        }[scenario]
        prerequisites.append(common.prerequisite(kind, f"{scenario} completion evidence", "missing", reason))
    return common.emit_workflow_card(
        case_id="WF.COMPOSE.01", area="ui_scripts_extensions", route=ROUTES[route], subcase=scenario,
        profile=profile, evidence_dir=root, status=status, prerequisites=prerequisites, reason=reason,
        cleanup=("verified" if report["cleanup"] == "observed" else "failed" if report["cleanup"] == "failed"
                 else "unconfirmed" if report["cleanup"] == "unknown" else "unrun"),
        procedure="Run the same module and payload from an identically seeded private profile and project.",
        observations=[f"{route}: {report['state']}; cleanup {report['cleanup']}."],
        evidence_rows={"route": report, "readback": common.workflow_readback(
            expected, observed, source="Independent ReaScript observer of track state and action registry, "
                                       "plus the Python tagged-payload oracle.")})


def exercise_composition(binary, reaper, scratch):
    failures = []
    root = os.environ.get("MCP_REAPER_EVIDENCE_DIR")
    scratch.mkdir(mode=0o700)
    seed_ini = runtime_test.seed_private_profile(scratch).read_bytes()
    for scenario in ("normal", "cancel", "disconnect", "reload", "loss", "window", "provider"):
        if scenario == "normal":
            normal = reports = {route: capture_route(binary, reaper, scratch / scenario / route, scenario, route, seed_ini)
                                for route in ROUTES}
        elif scenario == "window":
            reports = normal  # Retain independent window lookup and cleanup from the normal deferred loop.
        elif scenario == "provider":
            reports = {route: {**report, "state": "blocked", "cleanup": "not_started", "normalized": None,
                               "action_context": "unavailable", "reason": "No provider/operator run was available.",
                               "evidence": {"baseline": report["evidence"]["baseline"]}}
                       for route, report in normal.items()}
        else:
            reports = {route: capture_route(binary, reaper, scratch / scenario / route, scenario, route, seed_ini)
                       for route in ROUTES}
        pairs = emit_composition(scenario, reports, root, seed_ini)
        if scenario in ("normal", "cancel", "disconnect"):
            failures.extend(f"{scenario}/{pair['managed']['mode']}: {pair['detail']}"
                            for pair in pairs if pair["comparison"] == "different")
        for route, report in reports.items():
            if report["state"] == "failed" or report["cleanup"] == "failed":
                failures.append(f"{scenario}/{route}: {report.get('reason') or 'cleanup failed'}")
            elif scenario == "reload" and witnessed_route(report, scenario) != expected_route(scenario, route):
                failures.append(f"{scenario}/{route}: unexpected independent reload or finalizer state")
    assert not failures, "\n".join(failures)
    print("Recorded RT-05 data, project effects and action/cleanup observations; operator/provider gaps remain blocked.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    parser.add_argument("--self-test", action="store_true", help="Check standalone stop classifications without REAPER.")
    args = parser.parse_args()
    if args.self_test:
        observe, control, release = Mock(), Mock(return_value=True), Mock()
        assert standalone_stop_result(observe, control, release) == "blocked"
        assert observe.call_count == 2
        release.assert_called_once()
        for observe, control, release, expected in (
            (Mock(side_effect=RuntimeError("host exited")), Mock(), Mock(), "host exited"),
            (Mock(side_effect=AssertionError("action not live")), Mock(), Mock(), "action not live"),
            (Mock(), Mock(return_value=False), Mock(), "stopped the control"),
            (Mock(), Mock(return_value=True), Mock(side_effect=OSError("cleanup failed")), "cleanup failed"),
        ):
            try:
                standalone_stop_result(observe, control, release)
            except (RuntimeError, AssertionError, OSError) as error:
                assert expected in str(error), error
            else:
                raise AssertionError(f"Standalone regression was not reported: {expected}")
        print("Standalone toggle control classifications passed.")
        return
    reaper = shutil.which(args.reaper)
    binary = args.binary.resolve()
    if reaper is None or not binary.is_file():
        parser.exit(2, "Build mcp-reaper and supply the REAPER executable before running this test.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-ns-") as temporary:
        scratch = Path(temporary)
        exercise_composition(binary, reaper, scratch / "paired")
        spool = scratch / "bridge"
        options = runtime_test.windows_worker_options(scratch / "first", binary)
        with start_host(reaper, scratch / "first", spool, **options) as (process, _):
            exercise(binary, reaper, spool, process, scratch, options.get("bridge_source", ROOT / "bridge"))
    print("REAPER native script integration passed for identity, callbacks, stop, and journal recovery.")


if __name__ == "__main__":
    main()
