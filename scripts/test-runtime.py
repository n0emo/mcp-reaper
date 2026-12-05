#!/usr/bin/env python3
"""Exercise v0.1.3 targeting, tagged values, resources and jobs in isolated REAPER hosts."""

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
common_spec = importlib.util.spec_from_file_location("reaper_test_common", ROOT / "scripts/test-reaper.py")
common = importlib.util.module_from_spec(common_spec)
common_spec.loader.exec_module(common)


def until(check, timeout=common.WAIT_SECONDS):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        value = check()
        if value:
            return value
        time.sleep(0.04)
    raise AssertionError(f"Condition did not pass within {timeout}s: {check}")


@contextmanager
def start_host(reaper, scratch, spool, user_plugins=(), *, reuse_profile=False):
    scratch.mkdir(mode=0o700, exist_ok=reuse_profile)
    profile = common.prepare_profile(scratch)
    if user_plugins and not reuse_profile:
        plugins = scratch / "UserPlugins"
        plugins.mkdir(mode=0o700)
        for plugin in user_plugins:
            shutil.copy2(plugin, plugins / plugin.name)
    project = scratch / f"{scratch.name}.rpp"
    project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    startup = scratch / "start-bridge.lua"
    startup_error = scratch / "startup-error"
    readiness = scratch / "ready"
    readiness.unlink(missing_ok=True)
    startup_error.unlink(missing_ok=True)
    paths = ", ".join(json.dumps(str(path), ensure_ascii=False) for path in (
        ROOT / "bridge/mcp_reaper_bridge.lua", ROOT / "tests/fixtures/reaper_probe.lua"))
    startup.write_text(f"""
        for _, script in ipairs({{{paths}}}) do
            local ok, problem = xpcall(dofile, debug.traceback, script)
            if not ok then
                local report = assert(io.open({json.dumps(str(startup_error), ensure_ascii=False)}, "w"))
                report:write(problem)
                report:close()
                return
            end
        end
    """, encoding="utf-8")
    env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(spool), "MCP_REAPER_PROBE_DIR": str(scratch)}
    startup_log = scratch / "startup.log"
    startup_log.unlink(missing_ok=True)
    args = [reaper, "-newinst", "-nosplash", "-ignoreerrors", "-splashlog", startup_log, "-cfgfile", profile, project, startup]
    log = scratch / "reaper.log"
    try:
        with log.open("wb") as output, common.run_process(args, cwd=scratch, env=env,
                                                           stdout=output, stderr=subprocess.STDOUT) as process:
            guid = common.wait_for_file(readiness, process)
            yield process, guid
    except Exception:
        if startup_error.exists():
            print(startup_error.read_text(encoding="utf-8", errors="replace"))
        if startup_log.exists():
            print("\n".join(startup_log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]))
        if log.exists():
            print(log.read_text(encoding="utf-8", errors="replace"))
        raise


@contextmanager
def client(binary, spool, arguments=()):
    with common.run_process([binary, "--bridge-dir", spool, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            encoding="utf-8") as process:
        mcp = common.Mcp(process)
        mcp.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "runtime-test", "version": "1"}})
        mcp.send({"method": "notifications/initialized"})
        yield mcp


def instances(mcp):
    return {entry["instance_id"]: entry for entry in mcp.tool("list_instances", {})["instances"] if entry["available"]}


def only_instance(mcp, excluded=()):
    surviving = {key: value for key, value in instances(mcp).items() if key not in excluded}
    return next(iter(surviving.values())) if len(surviving) == 1 else None


def value(kind, payload):
    return {"type": kind, "value": payload}


def execute(mcp, target, source, args=None, **options):
    if args is not None:
        options["args"] = args
    result = mcp.tool("execute_lua_typed", {"source": source, "target": target, **options})
    assert result["status"] == "ok", result
    return result


def projects(mcp, target):
    return mcp.tool("list_projects", {"target": target})["projects"]


def exercise_identity(mcp, first, track_guid):
    instance_id = first["instance_id"]
    target = {"instance_id": instance_id}
    initial, = projects(mcp, target)
    project = {**target, "project_id": initial["project_id"]}
    execute(mcp, target, "reaper.Main_OnCommand(40859, 0); reaper.Main_OnCommand(40859, 0)")
    tabs = projects(mcp, target)
    assert len(tabs) == 3 and len({tab['project_id'] for tab in tabs}) == 3, tabs
    assert tabs[1]["path"] == tabs[2]["path"] == "", tabs
    assert tabs[2]["active"], tabs
    tracks = mcp.tool("inspect_tracks", {"target": project})["tracks"]
    assert [row["track_guid"] for row in tracks] == [track_guid], tracks
    assert projects(mcp, target)[2]["active"]
    result = mcp.tool("select_project", {"target": target, "project_id": tabs[1]["project_id"]})
    assert result["project"]["active"] and result["session_id"] == first["session_id"], result
    assert projects(mcp, target)[1]["active"]
    mcp.tool("execute_lua_typed", {"source": "return 1", "target": project,
                                  "expected_revision": "stale"}, error=True)
    return project


def exercise_values(mcp, project):
    source = """
        local table_value = {[true] = 'bool key', [5] = 'integer key'}
        table_value.self = table_value
        table_value[table_value] = 'table key'
        return math.maxinteger, nil, math.mininteger, 'A\\0\\255Z', -0.0, math.huge,
            -math.huge, 0/0, table_value, table_value, function(x) return x + 3 end,
            coroutine.create(function() coroutine.yield(8) end), reaper.new_array(5)
    """
    result = execute(mcp, project, source)
    values = result["values"]
    assert result["wire_version"] == 1
    assert [item["type"] for item in values] == [
        "integer", "nil", "integer", "bytes", "float", "float", "float", "float", "table", "ref",
        "handle", "handle", "handle",
    ], values
    assert values[0:4] == [value("integer", "9223372036854775807"), {"type": "nil"},
                           value("integer", "-9223372036854775808"), value("bytes", "4100ff5a")]
    assert [row["value"] for row in values[4:7]] == ["8000000000000000", "7ff0000000000000", "fff0000000000000"]
    checked = execute(mcp, project, """
        local a, b, c, s, zero, pos, neg, nan, graph, alias, fn, thread, array = ...
        assert(a == math.maxinteger and b == nil and c == math.mininteger and s == 'A\\0\\255Z')
        assert(1/zero == -math.huge and pos == math.huge and neg == -math.huge and nan ~= nan)
        assert(alias == graph and graph.self == graph and graph[graph] == 'table key')
        assert(graph[true] == 'bool key' and graph[5] == 'integer key')
        local ok, yielded = coroutine.resume(thread)
        assert(ok and yielded == 8 and array.get_alloc() == 5)
        return fn(4)
    """, values)["values"]
    assert checked == [value("integer", "7")], checked
    blob, = execute(mcp, project, "return string.rep('\\255', 80000)")["values"]
    assert execute(mcp, project, "return #args[1]", [blob])["values"] == [value("integer", "80000")]
    for tag in values[-3:]:
        assert mcp.tool("release_resource", {"target": project, "handle": tag["value"]}) == {"released": True}


def exercise_resources(mcp, project, track_guid):
    resource = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    assert resource["guid"] == track_guid and resource["ownership"] == "borrowed", resource
    handle = value("handle", resource["handle"])
    declared = execute(mcp, project, """
        local track = args[1]
        reaper.InsertTrackAtIndex(0, false)
        return math.tointeger(reaper.GetMediaTrackInfo_Value(track, 'IP_TRACKNUMBER')), reaper.GetTrackGUID(track)
    """, [handle])["values"]
    assert declared == [value("integer", "2"), value("string", track_guid)], declared
    mcp.tool("execute_lua_typed", {"target": {"instance_id": project["instance_id"]},
                                  "source": "return args[1]", "args": [handle]}, error=True)

    accessor, = execute(mcp, project, """
        local resource = assert(reaper.CreateTrackAudioAccessor(args[1]))
        return mcp.own(resource, function(a)
            reaper.DestroyAudioAccessor(a)
            local count = tonumber(reaper.GetExtState('runtime-test', 'resource-freed')) or 0
            reaper.SetExtState('runtime-test', 'resource-freed', tostring(count+1), false)
        end)
    """, [handle])["values"]
    owned = next(row for row in mcp.tool("list_resources", {"target": project})["resources"]
                 if row["handle"] == accessor["value"])
    assert owned["ownership"] == "owned", owned
    mcp.tool("release_resource", {"target": project, "handle": accessor["value"]})
    mcp.tool("release_resource", {"target": project, "handle": accessor["value"]}, error=True)
    assert execute(mcp, project, "return reaper.GetExtState('runtime-test', 'resource-freed')")["values"] == [
        value("string", "1")]
    borrowed, = execute(mcp, project, """
        local array = reaper.new_array(1)
        reaper.SetExtState('runtime-test', 'borrow-valid', 'yes', false)
        return mcp.borrow(array, function()
            return reaper.GetExtState('runtime-test', 'borrow-valid') == 'yes'
        end)
    """)["values"]
    execute(mcp, project, "reaper.SetExtState('runtime-test', 'borrow-valid', 'no', false)")
    mcp.tool("execute_lua_typed", {"target": project, "source": "return args[1]", "args": [borrowed]}, error=True)

    fx_guids = execute(mcp, project, """
        local track = args[1]
        local a = reaper.TrackFX_AddByName(track, 'ReaEQ (Cockos)', false, -1)
        local b = reaper.TrackFX_AddByName(track, 'ReaEQ (Cockos)', false, -1)
        assert(a == 0 and b == 1)
        return reaper.TrackFX_GetFXGUID(track, a), reaper.TrackFX_GetFXGUID(track, b)
    """, [handle])["values"]
    fx_handles = []
    for guid in fx_guids:
        row = mcp.tool("resolve_resource", {"target": project, "kind": "track_fx", "guid": guid["value"],
                                            "owner_guid": track_guid})["resource"]
        fx_handles.append(value("handle", row["handle"]))
    execute(mcp, project, "reaper.TrackFX_CopyToTrack(args[1], 0, args[1], 1, true)", [handle])
    fx_check = execute(mcp, project, "return reaper.TrackFX_GetFXGUID(args[1].owner, args[1].address)", [fx_handles[0]])
    assert fx_check["values"] == [fx_guids[0]], fx_check
    mcp.tool("release_resource", {"target": project, "handle": handle["value"]})
    for fx in fx_handles:
        mcp.tool("release_resource", {"target": project, "handle": fx["value"]})

    recreated = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    original = value("handle", recreated["handle"])
    execute(mcp, project, """
        reaper.Undo_OnStateChangeEx2(mcp.project, 'Before test deletion', -1, -1)
        reaper.Undo_BeginBlock2(mcp.project)
        reaper.DeleteTrack(args[1])
        reaper.Undo_EndBlock2(mcp.project, 'Test track deletion', -1)
    """, [original])
    mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid}, error=True)
    execute(mcp, project, "assert(reaper.Undo_DoUndo2(mcp.project) > 0)")
    new = mcp.tool("resolve_resource", {"target": project, "kind": "track", "guid": track_guid})["resource"]
    assert new["handle"] != original["value"], new
    mcp.tool("execute_lua_typed", {"target": project, "source": "return args[1]", "args": [original]}, error=True)


def job_status(mcp, project, identifier, *states):
    record = mcp.tool("get_job", {"target": project, "job_id": identifier})["job"]
    return record if record["state"] in states else None


def launch_job(mcp, project, source, **options):
    reply = mcp.tool("start_lua_job", {"target": project, "source": source, **options})["job"]
    assert reply["state"] == "queued", reply
    return reply["job_id"]


def exercise_jobs(binary, spool, project):
    with client(binary, spool) as mcp:
        identifier = launch_job(mcp, project, """
            local resource = mcp.own({}, function()
                print('resource finalizer')
                local n = tonumber(reaper.GetExtState('runtime-test', 'job-resource')) or 0
                reaper.SetExtState('runtime-test', 'job-resource', tostring(n + 1), false)
            end)
            mcp.finally(function()
                print('registered finalizer')
                local n = tonumber(reaper.GetExtState('runtime-test', 'job-finalizer')) or 0
                reaper.SetExtState('runtime-test', 'job-finalizer', tostring(n + 1), false)
            end)
            print('waiting for the next client')
            mcp.sleep(30, 0.25, 'ready to cancel')
            error('This job should have been cancelled')
        """)
        started = until(lambda: job_status(mcp, project, identifier, "running"))
        # Running can be recorded immediately before the first resume.
        if started.get("progress") != 0.25:
            until(lambda: (job_status(mcp, project, identifier, "running") or {}).get("progress") == 0.25)
    with client(binary, spool) as reconnected:
        resumed = job_status(reconnected, project, identifier, "running")
        assert resumed and resumed["progress"] == 0.25 and "next client" in resumed["log"], resumed
        requested = reconnected.tool("cancel_job", {"target": project, "job_id": identifier})["job"]
        assert requested["state"] == "cancelling", requested
        cancelled = until(lambda: job_status(reconnected, project, identifier, "cancelled"))
        assert not cancelled.get("cleanup_error"), cancelled
        assert cancelled["log"].endswith("registered finalizer\nresource finalizer\n"), cancelled
        count = execute(reconnected, project, """
            return reaper.GetExtState('runtime-test', 'job-resource'),
                reaper.GetExtState('runtime-test', 'job-finalizer')
        """)["values"]
        assert count == [value("string", "1"), value("string", "1")], count
        completed_id = launch_job(reconnected, project, """
            mcp.yield(0.5)
            return mcp.main(function(number, empty, text)
                local _, main = coroutine.running()
                assert(main and reaper.EnumProjects(-1) == mcp.project)
                return number, empty, text
            end, 42, nil, 'done')
        """)
        completed = until(lambda: job_status(reconnected, project, completed_id, "completed", "failed"))
        assert completed["state"] == "completed" and completed["values"] == [value("integer", "42"),
                            {"type": "nil"}, value("string", "done")], completed
        expired_id = launch_job(reconnected, project, "mcp.sleep(30)", deadline_seconds=0.25)
        assert until(lambda: job_status(reconnected, project, expired_id, "expired"))
        failed_id = launch_job(reconnected, project, "while true do end", instruction_limit=10000)
        failed = until(lambda: job_status(reconnected, project, failed_id, "failed"))
        assert "instruction limit" in failed["error"], failed
        owned_id = launch_job(reconnected, project, """
            print(string.rep('\\255', 32768))
            return mcp.own({}, function() end)
        """)
        owned_result = until(lambda: job_status(reconnected, project, owned_id, "failed"))
        assert owned_result["log_truncated"] and "job-owned resource" in owned_result["error"], owned_result
        assert "values" not in owned_result, owned_result
        jobs = reconnected.tool("list_jobs", {"target": project})["jobs"]
        assert {job["job_id"] for job in jobs} >= {identifier, completed_id, expired_id, failed_id}, jobs
        reconnected.tool("forget_job", {"target": project, "job_id": completed_id})
        reconnected.tool("get_job", {"target": project, "job_id": completed_id}, error=True)
        instance = {"instance_id": project["instance_id"]}
        execute(reconnected, instance, "reaper.Main_OnCommand(40859, 0)")
        temporary = next(tab for tab in projects(reconnected, instance) if tab["active"])
        short_project = {**instance, "project_id": temporary["project_id"]}
        closed_id = launch_job(reconnected, short_project, "mcp.finally(function() print('closed') end); mcp.sleep(30)")
        assert until(lambda: job_status(reconnected, short_project, closed_id, "running"))
        execute(reconnected, short_project, "reaper.Main_OnCommand(40860, 0)")
        closed = until(lambda: job_status(reconnected, short_project, closed_id, "failed"))
        assert "tab closed" in closed["error"] and closed["log"] == "closed\n", closed
        lost = launch_job(reconnected, project, "mcp.sleep(30, 0.5)")
        assert until(lambda: job_status(reconnected, project, lost, "running"))
        return lost


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    reaper = shutil.which(args.reaper)
    binary = args.binary.resolve()
    if reaper is None or not binary.is_file():
        parser.exit(2, "Build mcp-reaper and supply the REAPER executable before running this test.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-runtime-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        with start_host(reaper, scratch / "first", spool) as (first_process, track_guid):
            with client(binary, spool) as mcp:
                first = until(lambda: only_instance(mcp))
                project = exercise_identity(mcp, first, track_guid)
                exercise_values(mcp, project)
                exercise_resources(mcp, project, track_guid)
                old_handle, = execute(mcp, project, "return function() return 'old session' end")["values"]
            lost = exercise_jobs(binary, spool, project)
            with start_host(reaper, scratch / "second", spool) as (_, second_track_guid):
                with client(binary, spool) as mcp:
                    second = until(lambda: only_instance(mcp, {first['instance_id']}))
                    second_target = {"instance_id": second["instance_id"]}
                    assert second["session_id"] != first["session_id"], (first, second)
                    mcp.tool("inspect_tracks", {}, error=True)
                    second_tracks = mcp.tool("inspect_tracks", {"target": second_target})["tracks"]
                    assert [row["track_guid"] for row in second_tracks] == [second_track_guid], second_tracks
                    assert mcp.tool("get_project_name", {"target": project})["name"] == "first.rpp"
                    first_process.kill()
                    first_process.wait(timeout=5)
                    recovered = mcp.tool("get_job", {"target": second_target, "job_id": lost})["job"]
                    if os.path.isfile("/proc/self/stat"):
                        assert recovered["state"] == "lost", recovered
                    else:
                        recovered = until(lambda: job_status(mcp, second_target, lost, "lost", "unreachable"), 12)
                    assert recovered["session_id"] == first["session_id"], recovered
                    mcp.tool("execute_lua_typed", {"target": second_target, "source": "return args[1]",
                                                  "args": [old_handle]}, error=True)
    print("REAPER runtime integration passed. Instance and project targeting, tagged values, resources, and job recovery verified.")


if __name__ == "__main__":
    main()
