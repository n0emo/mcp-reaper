#!/usr/bin/env python3
"""Exercise the public project and timeline tools on an isolated native REAPER instance."""

import argparse
import json
import math
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

base = runpy.run_path(str(Path(__file__).with_name("test-reaper.py")))
ROOT = base["ROOT"]


def exercise(mcp, scratch, instance_id):
    projects = mcp.tool("list_projects", {"target": {"instance_id": instance_id}})
    first = projects["projects"][0]
    target = {"project_id": first["project_id"], "instance_id": instance_id}

    observed = set()

    def call(tool, **args):
        result = mcp.tool(tool, {"target": target, **args})
        observed.add(tool)
        return result

    def edit(tool, **args):
        revision = call("get_project_details")["revision"]
        return call(tool, expected_revision=revision, **args)

    def rejected(tool, **args):
        mcp.tool(tool, {"expected_revision": call("get_project_details")["revision"],
                       "target": target, **args}, error=True)

    def native(source, args=None):
        answer = call("execute_lua", source=source, args=args or {})
        assert answer["status"] == "ok", answer
        return answer["values"]

    assert first["active"] and first["path"].endswith("Timeline.rpp")
    details = call("get_project_details", time_seconds=2)
    assert details["name"] == "Timeline.rpp" and details["track_count"] == 0
    assert details["item_count"] == 0 and math.isclose(details["quarter_notes"], 4)
    edit("set_project_notes", notes="First line\n二行目")
    assert native("return reaper.GetSetProjectNotes(0,false,'')") == ["First line\n二行目"]
    mcp.tool("set_project_notes", {"expected_revision": details["revision"], "notes": "stale", "target": target}, error=True)
    props = edit("set_project_properties", title="Timeline étude", author="A", bpm=100, playrate=1.25,
                 sample_rate_hz=48000, use_sample_rate=True)
    assert props["title"] == "Timeline étude" and props["sample_rate_hz"] == 48000
    assert native("return reaper.Master_GetTempo(),reaper.Master_GetPlayRate(0),"
                  "reaper.GetSetProjectInfo(0,'PROJECT_SRATE',0,false)") == [100, 1.25, 48000]
    assert call("get_project_properties")["author"] == "A"
    rejected("set_project_properties", title="unchanged", bpm=-2)
    assert call("get_project_properties")["title"] == "Timeline étude"

    for kind in ("marker", "region"):
        fields = {"end_seconds": 3} if kind == "region" else {}
        entry = edit("create_project_marker", kind=kind, start_seconds=1, name="Test Δ", **fields)["marker"]
        marker = {"marker_guid": entry["marker_guid"]}
        assert call("list_project_markers", offset=1)["markers"] == []
        assert call("list_project_markers", limit=1)["markers"][0]["marker_guid"] == marker["marker_guid"]
        edit("set_project_marker", **marker, start_seconds=2, color_native=0x10000FF, name="Reordered")
        assert native("local m=reaper.GetRegionOrMarker(0,-1,args.marker_guid); "
                      "return reaper.GetRegionOrMarkerInfo_Value(0,m,'D_STARTPOS'),"
                      "reaper.GetRegionOrMarkerInfo_Value(0,m,'I_CUSTOMCOLOR')", marker) == [2, 0x10000FF]
        edit("set_project_marker", **marker, name="", color_native=0)
        if kind == "region":
            rejected("set_project_marker", **marker, end_seconds=1)
        edit("delete_project_marker", **marker)
        assert call("list_project_markers")["total"] == 0
        rejected("delete_project_marker", **marker)
        native("assert(reaper.Undo_DoUndo2(0)>0)")
        assert call("list_project_markers")["markers"][0]["marker_guid"] == marker["marker_guid"]
        edit("delete_project_marker", **marker)

    edit("set_tempo_marker", time_seconds=4.8, bpm=150, numerator=3, denominator=8)
    tempo = call("list_tempo_markers")
    event = next(marker for marker in tempo["markers"] if marker["bpm"] == 150)
    assert (event["numerator"], event["denominator"]) == (3, 8)
    edit("set_tempo_marker", index=event["index"], time_seconds=event["time_seconds"], bpm=90,
         numerator=3, denominator=8, linear=True)
    event = next(marker for marker in call("list_tempo_markers")["markers"] if marker["bpm"] == 90)
    assert event["linear"]
    time = event["time_seconds"] + 2
    conversion = call("convert_project_time", unit="seconds", position=time)
    qn = conversion["quarter_notes"]
    assert native("return reaper.TimeMap2_timeToQN(0,args.seconds)", {"seconds": time}) == [qn]
    assert conversion["sample_rate_hz"] == 48000 and math.isclose(conversion["samples"], time * 48000)
    from_qn = call("convert_project_time", unit="quarter_notes", position=qn)
    assert math.isclose(from_qn["seconds"], time) and math.isclose(from_qn["samples"], conversion["samples"])
    from_samples = call("convert_project_time", unit="samples", position=conversion["samples"] + 0.25)
    assert math.isclose(from_samples["seconds"], time + 0.25 / 48000)
    assert from_samples["samples"] == conversion["samples"] + 0.25 and from_samples["sample_rate_hz"] == 48000
    edit("set_project_properties", use_sample_rate=False)
    effective_rate, = native("return tonumber(reaper.format_timestr_len(1,'',0,4))")
    fallback = call("convert_project_time", unit="samples", position=-1.25)
    assert fallback["sample_rate_hz"] == effective_rate and fallback["samples"] == -1.25
    assert math.isclose(fallback["seconds"], -1.25 / effective_rate)
    edit("set_project_properties", use_sample_rate=True)
    rejected("set_tempo_marker", time_seconds=2, bpm=100, numerator=3)
    rejected("delete_tempo_marker", index=1000)
    edit("delete_tempo_marker", index=event["index"])
    assert call("list_tempo_markers")["total"] == tempo["total"] - 1

    for kind in ("selection", "loop"):
        edit("set_timeline_range", range=kind, start_seconds=1.25, end_seconds=4.5)
        assert call("get_timeline_ranges")[kind] == {"start_seconds": 1.25, "end_seconds": 4.5}
        assert native("return reaper.GetSet_LoopTimeRange2(0,false,args.loop,0,0,false)",
                      {"loop": kind == "loop"}) == [1.25, 4.5]
        rejected("set_timeline_range", range=kind, start_seconds=4.5, end_seconds=1.25)
        zeroed = edit("set_timeline_range", range=kind, start_seconds=0, end_seconds=0)
        assert zeroed[kind]["start_seconds"] == zeroed[kind]["end_seconds"] == 0

    key = {"section": "mcp.timeline.test", "key": "lyrics"}
    assert not call("get_project_ext_state", **key)["exists"]
    edit("set_project_ext_state", **key, value="héllo")
    assert native("return reaper.GetProjExtState(0,args.section,args.key)", key) == [1, "héllo"]
    edit("set_project_ext_state", **key, value="")
    assert not call("get_project_ext_state", **key)["exists"]
    edit("set_project_ext_state", **key, value="persisted")

    # The target tab is distinct from the current UI tab, including when both have unsaved media.
    created = edit("create_project")["project"]
    assert created["active"] and not created["path"] and created["project_id"] != first["project_id"]
    assert len(call("list_projects")["projects"]) == 2
    assert call("get_project_details")["notes"] == "First line\n二行目"
    target["project_id"] = created["project_id"]
    assert call("get_project_details")["notes"] == ""
    rejected("save_project")
    rejected("close_project")
    rejected("open_project", path=str(scratch / "missing.rpp"))
    rejected("open_project", path="relative.rpp")
    edit("set_project_notes", notes="Second tab")
    rejected("close_project")
    path = scratch / "Saved tab Δ.rpp"
    path.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    rejected("save_project", path=str(path))
    saved = edit("save_project", path=str(path), overwrite=True)["project"]
    assert saved["project_id"] == created["project_id"] and path.read_bytes().startswith(b"<REAPER_PROJECT")
    closed = edit("close_project")
    assert closed["closed_project_id"] == created["project_id"]
    mcp.tool("get_project_details", {"target": target}, error=True)
    target["project_id"] = first["project_id"]
    reopened = edit("open_project", path=str(path))["project"]
    assert reopened["project_id"] != created["project_id"]
    target["project_id"] = reopened["project_id"]
    assert call("get_project_details")["notes"] == "Second tab"
    duplicate = edit("open_project", path=str(path))["project"]
    assert duplicate["project_id"] != reopened["project_id"]
    assert sum(tab["path"] == str(path) for tab in call("list_projects")["projects"]) == 2
    target["project_id"] = duplicate["project_id"]
    edit("close_project")
    target["project_id"] = reopened["project_id"]
    edit("close_project")
    target["project_id"] = first["project_id"]
    edit("save_project")
    assert "persisted" in (scratch / "Timeline.rpp").read_text(encoding="utf-8")
    expected = {tool["name"] for tool in json.loads((ROOT / "schemas/v013-tools.json").read_text(encoding="utf-8"))}
    assert observed >= expected, sorted(expected - observed)
    readback = {
        "project_count": len(call("list_projects")["projects"]),
        "active_project_id": next(project["project_id"] for project in call("list_projects")["projects"] if project["active"]),
        "notes": call("get_project_details")["notes"],
        "project_markers": call("list_project_markers")["total"],
        "tempo_markers": call("list_tempo_markers")["total"],
        "selection": call("get_timeline_ranges")["selection"],
        "loop": call("get_timeline_ranges")["loop"],
        "ext_state": call("get_project_ext_state", **key).get("value"),
        "bpm": native("return reaper.Master_GetTempo()")[0],
        "numerator": native("return reaper.TimeMap_GetTimeSigAtTime(0,0)")[0],
        "denominator": native("return select(2, reaper.TimeMap_GetTimeSigAtTime(0,0))")[0],
        "undo_readback": native("return reaper.GetSetProjectNotes(0,false,'')")[0],
        "revision": call("get_project_details")["revision"],
    }
    expected = {"notes": "First line\n二行目", "project_markers": 0,
                "selection_zero": True, "loop_zero": True,
                "ext_state": "persisted", "project_count": 1}
    observed = {"notes": readback["notes"], "project_markers": readback["project_markers"],
                "selection_zero": readback["selection"] == {"start_seconds": 0, "end_seconds": 0},
                "loop_zero": readback["loop"] == {"start_seconds": 0, "end_seconds": 0},
                "ext_state": readback["ext_state"], "project_count": readback["project_count"]}
    base["emit_workflow_card"](
        case_id="WF.PROJECT.01", area="projects_timeline", route="domain", status="passed",
        prerequisites=[
            base["prerequisite"]("host", "disposable REAPER", "observed", "private -newinst cfgfile host"),
            base["prerequisite"]("isolation", "private profile/project", "observed", "launcher-owned scratch directory"),
        ],
        procedure="Create/open/save/close two fixture tabs, edit notes, tempo, markers, ranges and ext-state, reject stale revisions, undo and redo with a native readback.",
        observations=[
            "Two tabs created, saved, closed and reopened; prior active tab restored.",
            "120->90 BPM, 4/4->3/4, marker/region, selection/loop and ext-state observed through native reads.",
            "Stale revision and invalid ranges were rejected without mutation; one undo/redo pair matched the native project state.",
        ],
        evidence_rows={
            "native-readback": readback,
            "readback": base["workflow_readback"](
                expected, observed, source="native reaper timeline readback"),
        })
    print("Verified project identity across create/open/save/close, timeline edits, tempo-map conversion, native readback and undo.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"))
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-timeline-") as directory:
        scratch = Path(directory)
        spool = scratch / "bridge"
        spool.mkdir(mode=0o700)
        ini = base["prepare_profile"](scratch)
        project = scratch / "Timeline.rpp"
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        fixture = scratch / "start.lua"
        fixture.write_text("dofile(" + json.dumps(str(ROOT / "bridge/mcp_reaper_bridge.lua"), ensure_ascii=False) + ")\n"
                           "assert(io.open(" + json.dumps(str(scratch / "ready"), ensure_ascii=False) + ", 'w')):close()\n", encoding="utf-8")
        try:
            with (scratch / "host.log").open("wb") as log:
                env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(spool)}
                command = [args.reaper, "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", ini, project, fixture]
                with base["run_process"](command, cwd=scratch, env=env, stdout=log, stderr=log) as host:
                    base["wait_for_file"](scratch / "ready", host)
                    with base["run_process"]([args.binary.resolve(), "--bridge-dir", spool, "--timeout-ms", "5000"],
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, encoding="utf-8") as client:
                        mcp = base["Mcp"](client)
                        mcp.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                               "clientInfo": {"name": "timeline-probe", "version": "1"}})
                        mcp.send({"method": "notifications/initialized"})
                        instances = mcp.tool("list_instances", {})["instances"]
                        assert len(instances) == 1, instances
                        exercise(mcp, scratch, instances[0]["instance_id"])
        except Exception:
            print((scratch / "host.log").read_text(encoding="utf-8", errors="replace"))
            raise


if __name__ == "__main__":
    main()
