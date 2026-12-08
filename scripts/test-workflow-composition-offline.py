#!/usr/bin/env python3
"""Drive the real render/card writer and RT-05 composer/importer with offline inputs."""

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import struct
import tempfile
from unittest.mock import patch
import wave

import qualification
import workflow_render_cases as render


ROOT = Path(__file__).resolve().parents[1]
workflow = runpy.run_path(str(ROOT / "scripts/test-workflows.py"))
rt05 = runpy.run_path(str(ROOT / "scripts/test-native-scripts.py"))
PROFILE = {"profile_id": "offline-render-composition-regression", "inventory_revision": "offline-fixture-revision"}
SEED_INI = b"[reaper]\n"


def wire(value):
    if isinstance(value, dict):
        return {"type": "table", "entries": [{"key": wire(key), "value": wire(item)} for key, item in value.items()]}
    if isinstance(value, float):
        return {"type": "float", "value": struct.pack(">d", value).hex()}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, bytes):
        return {"type": "bytes", "value": value.hex()}
    return {"type": "string", "value": value}


def wav(path, frequency, rate=44100, channels=1, seconds=1):
    samples = [round(8192 * math.sin(2 * math.pi * frequency * sample / rate))
               for sample in range(int(rate * seconds)) for _ in range(channels)]
    with wave.open(str(path), "wb") as writer:
        writer.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class FixtureCalls:
    def __init__(self):
        self.settings = {}
        self.notes = ""
        self.jobs = {}
        self.regions = {}
        self.artifacts = {}
        self.region_serial = 0

    def poll(self):
        return None

    def call(self, method, params):
        assert method == "tools/call" and params["name"] == "start_render"
        return {"isError": True}

    def job(self, **job):
        job_id = str(len(self.jobs))
        self.jobs[job_id] = job
        return {"job": {"job_id": job_id}}

    def tool(self, name, args, error=False):
        if error:
            assert name in {"read_audio_samples", "start_audio_analysis", "set_render_settings",
                            "read_render_artifact", "start_render"}
            return None
        if name == "get_audio_bounds":
            return {"kind": "track" if "track_guid" in args else "take", "start_seconds": 0, "end_seconds": 1}
        if name == "read_audio_samples":
            return {"frames": 256, "has_audio": True,
                    "samples": [0.25 * math.sin(2 * math.pi * 440 * (0.25 + i / 44100)) for i in range(256)]}
        if name == "start_audio_analysis":
            channels, bins = args["channels"], args.get("bins")
            if bins is None:
                return self.job(state="running", progress=0.1)
            metrics = {"peak": 0.25, "rms": 0.25 / math.sqrt(2), "dc_offset": 0.0, "clipped_samples": 0}
            result = {"frames": 22050 if channels == 1 else 5512, "channels": channels, "signal_stage": "pre_fx",
                      "metrics": dict.fromkeys(range(1, channels + 1), metrics), "bins": bins,
                      "waveform_f32le": dict.fromkeys(range(1, channels + 1), struct.pack("<ff", -0.25, 0.25) * bins)}
            return self.job(state="completed", values=[wire(result)])
        if name == "get_job":
            return {"job": self.jobs[args["job_id"]]}
        if name == "cancel_job":
            self.jobs[args["job_id"]]["state"] = "cancelled"
            return {}
        if name == "get_project_details":
            return {"revision": self.notes}
        if name == "set_project_notes":
            self.notes = args["notes"]
            if "Changed" in self.notes:
                self.jobs[str(len(self.jobs) - 1)].update(state="failed", error="revision changed")
            return {}
        if name == "create_project_marker":
            self.region_serial += 1
            marker = {"marker_guid": f"{{region-{self.region_serial}}}", "kind": args["kind"],
                      "number": self.region_serial, "name": args.get("name", ""),
                      "start_seconds": args["start_seconds"], "end_seconds": args.get("end_seconds", 0),
                      "color_native": args.get("color_native", 0)}
            self.regions[marker["marker_guid"]] = marker
            return {"marker": marker}
        if name == "delete_project_marker":
            self.regions.pop(args["marker_guid"])
            return {}
        if name == "set_render_settings":
            self.settings.update(args["settings"])
            return self.tool("get_render_settings", {})
        if name == "get_render_settings":
            targets = self.targets()
            return {"settings": self.settings.copy(), "targets": targets, "target_count": len(targets),
                    "targets_truncated": False, "revision": "render-revision"}
        if name == "execute_lua":
            return {"status": "ok", "values": [self.settings["directory"]]}
        if name == "start_render":
            if self.settings["pattern"] == "cancelled":
                return self.job(state="running", message="dummy child")
            targets = self.targets()
            if any(Path(target).exists() for target in targets):
                return self.job(state="failed", error="Render target already exists.")
            if self.settings["pattern"] == "$region" and len(targets) > 1:
                artifacts = {}
                for index, target in enumerate(targets, 1):
                    path = Path(target)
                    wav(path, 438, seconds=0.5)
                    data = path.read_bytes()
                    artifact_id = f"offline-multi-{index}"
                    self.artifacts[artifact_id] = path
                    artifacts[index] = {
                        "bytes": len(data), "path": str(path), "channels": 1, "sample_rate": 44100,
                        "length_seconds": 0.5, "sha256": hashlib.sha256(data).hexdigest(),
                        "artifact_id": artifact_id}
                return self.job(state="completed", values=[wire({"artifacts": artifacts, "count": len(artifacts)})])
            path = self.path()
            wav(path, 438)
            data = path.read_bytes()
            artifact = {"bytes": len(data), "path": str(path), "channels": 1, "sample_rate": 44100,
                        "length_seconds": 1, "sha256": hashlib.sha256(data).hexdigest(),
                        "artifact_id": "offline-fixture"}
            self.artifacts["offline-fixture"] = path
            return self.job(state="completed", values=[wire({"artifact": artifact})])
        if name == "read_render_artifact":
            path = self.artifacts.get(args["artifact_id"], self.path())
            data = path.read_bytes()
            offset = args.get("offset_bytes", 0)
            chunk = data[offset:offset + args["limit_bytes"]]
            return {"data_hex": chunk.hex(), "eof": offset + len(chunk) == len(data)}
        raise AssertionError((name, args))

    def targets(self):
        if self.settings.get("pattern") == "$region":
            return [str(Path(self.settings["directory"]) / (region["name"] + ".wav"))
                    for region in sorted(self.regions.values(), key=lambda row: row["start_seconds"])]
        return [str(self.path())] if self.settings else []

    def path(self):
        return Path(self.settings["directory"]) / (self.settings["pattern"] + ".wav")


def test_render(root):
    prerequisites = [workflow["legacy"]["prerequisite"]("host", "offline fixture", "observed", "test fixture only")]
    scratch = root / "render"
    scratch.mkdir()
    mcp = FixtureCalls()
    with patch.object(render, "live_render_worker", return_value=os.getpid()), \
            patch.object(os, "getpgid", return_value=-1, create=True):
        summary = render.exercise_render_analysis(mcp, mcp, scratch, "track", "take")
    assert summary["render"]["zero_crossings"] == 219, summary
    with patch.dict(os.environ, {"MCP_REAPER_EVIDENCE_DIR": ""}):
        assert workflow["emit_render_card"](summary, prerequisites, PROFILE) is None
    with patch.dict(os.environ, {"MCP_REAPER_EVIDENCE_DIR": str(root)}):
        captured = workflow["emit_render_card"](summary, prerequisites, PROFILE)
        assert captured["status"] == "passed"
        broken = copy.deepcopy(summary)
        broken["render"]["zero_crossings"] = 218
        try:
            workflow["emit_render_card"](broken, prerequisites, PROFILE)
        except ValueError:
            pass
        else:
            raise AssertionError("Out-of-tolerance crossing count produced a pass")
    path, = (root / "workflow/WF.AUDIO.01").glob("*.json")
    card, = qualification.load_workflow_observations([path])
    readback = json.loads((root / next(item["path"] for item in card["evidence"]
                                      if Path(item["path"]).stem == "readback")).read_text())
    assert readback["observed"]["zero_crossings"] == 219 and readback["matches"]
    assert readback["tolerance"] == {"zero_crossings": 1}
    qualification._workflow_evidence_readbacks(card, root)
    stereo = scratch / "stereo.wav"
    wav(stereo, 440, rate=48000, channels=2)
    samples, rate, channels = render.wave_samples(stereo.read_bytes())
    assert (len(samples) // channels, rate, channels) == (48000, 48000, 2)


def report(route):
    startup = {"app_version": "offline-version", "project_name": "composition.rpp"}
    return {"mode": route, "state": "completed", "cleanup": "observed", "profile": PROFILE,
            "action_context": "bridge" if route == "cooperative_job" else "own_registration",
            "normalized": {"data": rt05["EXPECTED_DATA"], "startup": startup},
            "evidence": {"baseline": {"fixture": "offline"}, "before": {"track": "Synth Δ 漢字", "tracks": 1, **startup},
                         "during": {"track": "Composition running", "tracks": 1},
                         "after": {"track": "Composition finalized", "tracks": 1}}}


def test_composition(root):
    reports = {route: report(route) for route in rt05["ROUTES"]}
    assert [row["comparison"] for row in rt05["emit_composition"]("normal", reports, root, SEED_INI)] == [
        "equivalent", "equivalent"]
    mismatch = copy.deepcopy(reports)
    mismatch["managed_native"]["evidence"]["after"]["track"] = "different project effect"
    assert rt05["emit_composition"]("normal", mismatch, root, SEED_INI)[0]["comparison"] == "different"
    no_finalizer = copy.deepcopy(reports)
    no_finalizer["managed_native"]["cleanup"] = "failed"
    assert rt05["emit_composition"]("normal", no_finalizer, root, SEED_INI)[0]["comparison"] == "different"
    cancelled = copy.deepcopy(reports)
    for route, row in cancelled.items():
        row["state"] = "cancelled" if route == "cooperative_job" else "stopped"
    assert all(row["comparison"] == "equivalent" for row in rt05["emit_composition"]("cancel", cancelled, root, SEED_INI))
    disconnected = copy.deepcopy(reports)
    for row in disconnected.values():
        row["evidence"]["reconnected"] = row["evidence"]["during"]
    assert all(row["comparison"] == "equivalent" for row in rt05["emit_composition"](
        "disconnect", disconnected, root, SEED_INI))
    reloaded = copy.deepcopy(reports)
    reloaded["managed_native"]["state"] = "stopped"
    reloaded["cooperative_job"]["state"] = "lost"
    for route, row in reloaded.items():
        row["evidence"].update(original_session="old", new_session="new")
        row["evidence"]["after_reload"] = {**row["evidence"]["during"], "registered": route == "standalone"}
    assert all(row["comparison"] == "different" for row in rt05["emit_composition"](
        "reload", reloaded, root, SEED_INI))
    lost = copy.deepcopy(reports)
    for row in lost.values():
        row.update(state="lost", cleanup="unknown")
    assert all(row["comparison"] == "blocked" for row in rt05["emit_composition"]("loss", lost, root, SEED_INI))
    for gap in ("window", "provider"):
        assert all(row["comparison"] == "blocked" for row in rt05["emit_composition"](gap, reports, root, SEED_INI))
    captures = list((root / "composition").glob("*/*.json"))
    assert len(captures) == 18, captures
    for path in captures:
        record, raw_artifacts = qualification.load_composition_run(path, root)
        available = {item["sha256"] for item in raw_artifacts}
        assert all(record[side]["result_digest"] in available for side in ("standalone", "managed"))
    observations = qualification.load_workflow_observations(list((root / "workflow/WF.COMPOSE.01").glob("*.json")))
    expected_cells = {(route, subcase) for route in rt05["ROUTES"].values()
                      for subcase in ("normal", "cancel", "disconnect", "reload", "loss", "window", "provider")}
    assert {(card["route"], card["subcase"]) for card in observations} == expected_cells
    assert {card["status"] for card in observations} == {"passed", "failed", "blocked"}
    assert all(card["status"] == "blocked" for card in observations if card["subcase"] in {"loss", "window", "provider"})
    path = captures[0]
    record, raw_artifacts = qualification.load_composition_run(path, root)
    reference = next(item for item in raw_artifacts if item["sha256"] == record["standalone"]["result_digest"])
    (root / reference["path"]).write_text("changed normalized payload")
    try:
        qualification.load_composition_run(path, root)
    except qualification.QualificationError:
        pass
    else:
        raise AssertionError("The production importer accepted modified normalized bytes")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="workflow-composition-regression-") as directory:
        root = Path(directory)
        test_render(root)
        test_composition(root)
    print("Offline production render producer/card and RT-05 composer/writer/importer regressions passed.")
