#!/usr/bin/env python3
"""Exercise independently hosted ReaScripts and their action lifecycle in real REAPER."""

import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import tempfile


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runtime_test", ROOT / "scripts/test-runtime.py")
runtime_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime_test)

start_host = runtime_test.start_host
client = runtime_test.client
until = runtime_test.until
execute = runtime_test.execute
projects = runtime_test.projects
only_instance = runtime_test.only_instance
value = runtime_test.value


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


def exercise_reload(mcp, first, instance, project, script, scratch):
    loader = scratch / "reload-bridge.lua"
    loader.write_text("dofile(" + repr(str(ROOT / "bridge/mcp_reaper_bridge.lua")) + ")\n", encoding="utf-8")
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
    stopped = until(lambda: status(mcp, script, instance, "stopped"))
    assert stopped["session_id"] == script["session_id"] and "bridge session ended" in stopped["error"], stopped
    assert until(lambda: command_absent(mcp, instance, script))
    return {**instance, "project_id": projects(mcp, instance)[0]["project_id"]}


def exercise(binary, reaper, spool, process, scratch):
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
        project = exercise_reload(mcp, first, instance, project, other, scratch)

        overdue = persistent(mcp, project)
        with start_host(reaper, scratch / "second", spool):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    reaper = shutil.which(args.reaper)
    binary = args.binary.resolve()
    if reaper is None or not binary.is_file():
        parser.exit(2, "Build mcp-reaper and supply the REAPER executable before running this test.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-native-scripts-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        with start_host(reaper, scratch / "first", spool) as (process, _):
            exercise(binary, reaper, spool, process, scratch)
    print("REAPER native script integration passed for identity, callbacks, stop, and journal recovery.")


if __name__ == "__main__":
    main()
