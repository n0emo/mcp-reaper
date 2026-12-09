"""Public MCP render and audio-accessor cases for the disposable 440 Hz workflow fixture."""

import hashlib
import math
import os
from pathlib import Path
import struct
import time


RENDER_CROSSINGS = 220
# Counting positive-going transitions over a half-second slice can miss one at an endpoint.
RENDER_CROSSINGS_TOLERANCE = 1


def decode(node):
    """Decode the subset of wire v1 used by analysis metrics and artifact metadata."""
    kind = node["type"]
    if kind == "table":
        return {decode(entry["key"]): decode(entry["value"]) for entry in node["entries"]}
    if kind == "float":
        return struct.unpack(">d", bytes.fromhex(node["value"]))[0]
    if kind == "integer":
        return int(node["value"])
    if kind == "bytes":
        return bytes.fromhex(node["value"])
    if kind == "string":
        return node["value"]
    raise AssertionError(f"Unexpected workflow result type {kind}")


def wait_job(mcp, host, job_id, predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert host.poll() is None, "REAPER exited during a managed job"
        job = mcp.tool("get_job", {"job_id": job_id})["job"]
        if predicate(job):
            return job
        assert job["state"] in {"queued", "running", "cancelling"}, job
        time.sleep(0.03)
    raise AssertionError(f"Timed out waiting for job {job_id}: {job}")


def completed(mcp, host, job_id):
    job = wait_job(mcp, host, job_id, lambda record: record["state"] == "completed")
    assert not job.get("cleanup_error") and len(job["values"]) == 1, job
    return decode(job["values"][0])


def wave_samples(data):
    """Decode RIFF/WAVE PCM or float samples and the actual container geometry."""
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE", data[:16]
    chunks = {}
    offset = 12
    while offset + 8 <= len(data):
        size, = struct.unpack_from("<I", data, offset + 4)
        chunks[data[offset:offset+4]] = data[offset+8:offset+8+size]
        offset += 8 + size + size % 2
    fmt = chunks[b"fmt "]
    format_id, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", fmt)
    assert rate > 0 and channels > 0, (rate, channels)
    if format_id == 0xFFFE:
        format_id, = struct.unpack_from("<H", fmt, 24)
    wave = chunks[b"data"]
    if format_id == 3:
        samples = [v for v, in struct.iter_unpack({32: "<f", 64: "<d"}[bits], wave)]
    else:
        assert format_id == 1 and bits in (16, 24, 32), fmt
        width = bits // 8
        assert len(wave) % width == 0, "Incomplete PCM sample"
        samples = [int.from_bytes(wave[i:i+width], byteorder="little", signed=True) / (1 << (bits - 1))
                   for i in range(0, len(wave), width)]
    assert len(samples) % channels == 0, "Incomplete WAV frame"
    return samples, rate, channels


def exercise_render_analysis(mcp, reaper, scratch, track_guid, take_guid, new_client=None):
    scratch = Path(scratch)
    take = {"take_guid": take_guid}
    audio = {**take, "sample_rate": 44100, "channels": 1}
    full = mcp.tool("get_audio_bounds", take)
    assert full["kind"] == "take" and full["end_seconds"] - full["start_seconds"] >= 0.9999, full
    track = mcp.tool("get_audio_bounds", {"track_guid": track_guid})
    assert track["kind"] == "track" and track["end_seconds"] >= 0.9999, track
    block = mcp.tool("read_audio_samples", {**audio, "start_seconds": 0.25, "frames": 256})
    assert block["frames"] == len(block["samples"]) == 256 and block["has_audio"]
    for index, actual in enumerate(block["samples"]):
        expected = 0.25 * math.sin(2 * math.pi * 440 * (0.25 + index / 44100))
        assert abs(actual - expected) < 0.00015, (index, actual, expected)
    mcp.tool("read_audio_samples", {**audio, "start_seconds": full["end_seconds"], "frames": 256}, error=True)
    job = mcp.tool("start_audio_analysis", {**audio, "start_seconds": 0.25, "end_seconds": 0.75, "bins": 8})
    analysis = completed(mcp, reaper, job["job"]["job_id"])
    metric = analysis["metrics"][1]
    assert analysis["frames"] == 22050 and analysis["channels"] == 1 and analysis["signal_stage"] == "pre_fx", analysis
    assert abs(metric["peak"] - 0.25) < 0.0002 and abs(metric["rms"] - 0.25 / math.sqrt(2)) < 0.0002, metric
    assert abs(metric["dc_offset"]) < 0.0001 and metric["clipped_samples"] == 0
    packed = analysis["waveform_f32le"][1]
    if isinstance(packed, str):
        packed = packed.encode("utf-8")
    spans = list(struct.iter_unpack("<ff", packed))
    assert len(spans) == 8 and all(abs(low + 0.25) < 0.0002 and abs(high - 0.25) < 0.0002 for low, high in spans)

    wide = mcp.tool("start_audio_analysis", {**audio, "channels": 8, "start_seconds": 0.25,
                                              "end_seconds": 0.375, "bins": 256})["job"]
    multichannel = completed(mcp, reaper, wide["job_id"])
    assert multichannel["channels"] == len(multichannel["metrics"]) == 8
    assert multichannel["frames"] > 4096 and multichannel["bins"] == 256
    assert math.isclose(multichannel["metrics"][1]["peak"], 0.25, abs_tol=0.0002)
    for channel, waveform in multichannel["waveform_f32le"].items():
        assert channel in range(1, 9)
        if isinstance(waveform, str):
            waveform = waveform.encode("utf-8")
        assert len(waveform) == 256 * 8

    stale = mcp.tool("get_project_details", {})["revision"]
    mcp.tool("set_project_notes", {"expected_revision": stale, "notes": "Render acceptance"})
    mcp.tool("start_audio_analysis", {**audio, "expected_revision": stale}, error=True)
    long_analysis = {**audio, "sample_rate": 192000, "channels": 4}
    analysis_id = mcp.tool("start_audio_analysis", long_analysis)["job"]["job_id"]
    wait_job(mcp, reaper, analysis_id, lambda record: (record.get("progress") or 0) > 0)
    mcp.tool("cancel_job", {"job_id": analysis_id})
    assert not wait_job(mcp, reaper, analysis_id, lambda record: record["state"] == "cancelled").get("cleanup_error")

    interrupted_id = mcp.tool("start_audio_analysis", long_analysis)["job"]["job_id"]
    wait_job(mcp, reaper, interrupted_id, lambda record: (record.get("progress") or 0) > 0)
    current = mcp.tool("get_project_details", {})["revision"]
    mcp.tool("set_project_notes", {"expected_revision": current, "notes": "Changed during analysis"})
    interrupted = wait_job(mcp, reaper, interrupted_id, lambda record: record["state"] == "failed")
    assert "revision" in interrupted["error"] and not interrupted.get("cleanup_error"), interrupted

    render = exercise_render(mcp, reaper, scratch, new_client)
    return {
        "analysis": {"frames": analysis["frames"], "channels": analysis["channels"],
                     "bins": len(spans), "signal_stage": analysis["signal_stage"],
                     "metric": {key: metric[key] for key in ("peak", "rms", "dc_offset", "clipped_samples")}},
        "multichannel": {"frames": multichannel["frames"], "channels": multichannel["channels"],
                         "bins": multichannel["bins"]},
        "render": render,
    }


def live_render_worker(scratch):
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = entry.read_bytes().split(b"\0")
            if b"-renderproject" not in args:
                continue
            snapshot = args[args.index(b"-renderproject") + 1]
            if os.fsencode(scratch) in snapshot and b"mcp-render-" in snapshot:
                return int(entry.parent.name)
        except (IndexError, ProcessLookupError, FileNotFoundError, PermissionError):
            continue
    return None


def exercise_render(mcp, reaper, scratch, new_client):
    output = scratch / "render results"
    output.mkdir(exist_ok=True)
    settings = mcp.tool("get_render_settings", {})
    properties = {"directory": str(output), "pattern": "verified tone", "channels": 1, "sample_rate": 44100,
                  "format": "evaw", "secondary_format": "", "settings_mask": 0, "bounds_flag": 0,
                  "start_seconds": 0, "end_seconds": 1, "tail_flags": 0, "dither_flags": 0, "normalize_flags": 0}
    settings = mcp.tool("set_render_settings", {"settings": properties, "expected_revision": settings["revision"]})
    path = output / "verified tone.wav"
    assert settings["targets"] == [str(path)] and settings["settings"]["sample_rate"] == 44100, settings
    assert settings["target_count"] == 1 and settings["targets_truncated"] is False, settings

    # The native empty directory selects REAPER's default and must round-trip through MCP.
    reset = mcp.tool("set_render_settings", {
        "settings": {"directory": ""}, "expected_revision": settings["revision"]})
    assert reset["settings"]["directory"] == "", reset
    native = mcp.tool("execute_lua", {"source":
        "local _, directory = reaper.GetSetProjectInfo_String(0, 'RENDER_FILE', '', false); return directory"})
    assert native["status"] == "ok" and native["values"] == [""], native
    settings = mcp.tool("get_render_settings", {})
    assert settings["settings"]["directory"] == "", settings
    mcp.tool("set_render_settings", {
        "settings": {"directory": "relative/output"}, "expected_revision": settings["revision"]}, error=True)
    settings = mcp.tool("get_render_settings", {})
    assert settings["settings"]["directory"] == "", settings
    settings = mcp.tool("set_render_settings", {
        "settings": {"directory": str(output)}, "expected_revision": settings["revision"]})
    assert settings["settings"]["directory"] == str(output) and settings["targets"] == [str(path)], settings
    assert settings["target_count"] == 1 and settings["targets_truncated"] is False, settings

    def start():
        revision = mcp.tool("get_render_settings", {})["revision"]
        return mcp.tool("start_render", {"expected_revision": revision})["job"]["job_id"]

    render_id = start()
    # Contending jobs must never replace a file published by the successful renderer.
    competing = mcp.call("tools/call", {"name": "start_render", "arguments": {
        "expected_revision": mcp.tool("get_render_settings", {})["revision"]}})
    if competing.get("isError"):
        artifact = completed(mcp, reaper, render_id)["artifact"]
    else:
        contender = competing["structuredContent"]["job"]["job_id"]
        jobs = [wait_job(mcp, reaper, identifier, lambda record: record["state"] in {"completed", "failed"})
                for identifier in (render_id, contender)]
        assert sorted(job["state"] for job in jobs) == ["completed", "failed"], jobs
        artifact = decode(next(job["values"][0] for job in jobs if job["state"] == "completed"))["artifact"]
    data = path.read_bytes()
    assert artifact["bytes"] == len(data) and artifact["path"] == str(path), artifact
    assert artifact["channels"] == 1 and artifact["sample_rate"] == 44100 and abs(artifact["length_seconds"] - 1) < 0.0001
    assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    samples, rate, channels = wave_samples(data)
    frames = len(samples) // channels
    assert (frames, rate, channels) == (44100, 44100, 1), (frames, rate, channels)
    middle = samples[11025:33075]
    peak = max(map(abs, middle))
    crossings = sum(a <= 0 < b for a, b in zip(middle, middle[1:]))
    assert 0.04 < peak < 0.8 and abs(crossings - RENDER_CROSSINGS) <= RENDER_CROSSINGS_TOLERANCE, (peak, crossings)
    capture = bytearray()
    while len(capture) < len(data):
        row = mcp.tool("read_render_artifact", {"artifact_id": artifact["artifact_id"],
                                                "offset_bytes": len(capture), "limit_bytes": 10003})
        capture.extend(bytes.fromhex(row["data_hex"]))
        assert row["eof"] == (len(capture) == len(data))
    assert capture == data
    mcp.tool("read_render_artifact", {"artifact_id": artifact["artifact_id"], "offset_bytes": len(data)+1}, error=True)
    rejected = wait_job(mcp, reaper, start(), lambda record: record["state"] == "failed")
    assert "already exists" in rejected["error"], rejected
    assert path.read_bytes() == data

    multi_output = scratch / "render multi Δ's"
    multi_output.mkdir(exist_ok=True)
    regions = []
    for name, region_start, region_end in (("Multi A Δ", 0, 0.5), ("Multi B's 漢", 0.5, 1)):
        revision = mcp.tool("get_project_details", {})["revision"]
        regions.append(mcp.tool("create_project_marker", {
            "kind": "region", "start_seconds": region_start, "end_seconds": region_end, "name": name,
            "expected_revision": revision})["marker"])
    settings = mcp.tool("set_render_settings", {
        "expected_revision": mcp.tool("get_render_settings", {})["revision"],
        "settings": {"directory": str(multi_output), "pattern": "$region", "bounds_flag": 3}})
    multi_targets = settings["targets"]
    assert len(multi_targets) == 2, multi_targets
    assert settings["target_count"] == 2 and settings["targets_truncated"] is False, settings
    assert all(Path(target).parent == multi_output for target in multi_targets), multi_targets
    multi_id = start()
    multi = completed(mcp, reaper, multi_id)
    encoded = multi["artifacts"]
    multi_artifacts = [encoded[key] for key in sorted(encoded)] if isinstance(encoded, dict) else encoded
    assert multi["count"] == len(multi_artifacts) == 2, multi
    by_path = {row["path"]: row for row in multi_artifacts}
    assert sorted(by_path) == sorted(multi_targets), (by_path, multi_targets)
    for target in multi_targets:
        rendered = Path(target).read_bytes()
        row = by_path[target]
        assert row["bytes"] == len(rendered) > 0 and row["sha256"] == hashlib.sha256(rendered).hexdigest(), row
        multi_samples, multi_rate, multi_channels = wave_samples(rendered)
        multi_frames = len(multi_samples) // multi_channels
        assert (multi_rate, multi_channels) == (44100, 1) and abs(multi_frames - 22050) <= 2, (
            multi_frames, multi_rate, multi_channels)
    first_multi = multi_artifacts[0]
    first_target = Path(first_multi["path"])
    capture = bytes.fromhex(mcp.tool("read_render_artifact", {
        "artifact_id": first_multi["artifact_id"], "limit_bytes": 10003})["data_hex"])
    assert capture == first_target.read_bytes()[:10003]
    native_edges = exercise_native_render_edges(mcp, reaper, scratch, new_client, start) if new_client else {}

    for region in regions:
        mcp.tool("delete_project_marker", {
            "marker_guid": region["marker_guid"],
            "expected_revision": mcp.tool("get_project_details", {})["revision"]})
    mcp.tool("set_render_settings", {
        "expected_revision": mcp.tool("get_render_settings", {})["revision"],
        "settings": {"directory": str(output), "pattern": "verified tone", "bounds_flag": 0}})

    revision = mcp.tool("get_render_settings", {})["revision"]
    mcp.tool("set_render_settings", {"expected_revision": revision, "settings": {"pattern": "cancelled", "end_seconds": 60}})
    cancel_id = start()
    wait_job(mcp, reaper, cancel_id, lambda record: record["state"] == "running" and bool(record.get("message")))
    worker_group = None
    if Path("/proc/self/stat").is_file():
        deadline = time.monotonic() + 10
        worker = None
        while not worker and time.monotonic() < deadline:
            worker = live_render_worker(scratch)
            if not worker:
                time.sleep(0.01)
        assert worker, f"The native render child did not start: {mcp.tool('get_job', {'job_id': cancel_id})}"
        if os.getpgid(worker) == worker:
            worker_group = worker
    mcp.tool("cancel_job", {"job_id": cancel_id})
    cancelled = wait_job(mcp, reaper, cancel_id, lambda record: record["state"] == "cancelled")
    assert not cancelled.get("cleanup_error"), cancelled
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        leftovers = [path for path in scratch.rglob("*") if "mcp-render-" in path.name]
        if not leftovers:
            break
        time.sleep(0.05)
    assert not leftovers, leftovers
    if worker_group:
        try:
            os.killpg(worker_group, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError(f"Native render process group {worker_group} survived confirmed cancellation")
    assert not (output / "cancelled.wav").exists(), "Cancelled render published a partial output"
    print("Verified pre-FX samples, peak/RMS/waveform bins, render SHA-256, independent WAV decoding, chunk reads and cancellation.")
    return {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "bytes": len(data),
             "frames": frames, "sample_rate_hz": rate, "channels": channels,
             "peak": peak, "zero_crossings": crossings,
             "reassembled_bytes": len(capture), "cancelled_output_absent": True, **native_edges}


def exercise_native_render_edges(mcp, reaper, scratch, new_client, start):
    wildcard_cases = {}
    project_name = "MCP workflow test"
    for label, pattern, relative in (
        ("child", "child/$region", lambda name: Path("child") / f"{name}.wav"),
        ("nested", "child/nested/$region", lambda name: Path("child/nested") / f"{name}.wav"),
        ("project", "$project-$region", lambda name: Path(f"{project_name}-{name}.wav")),
    ):
        base = scratch / f"render {label}"
        settings = mcp.tool("set_render_settings", {
            "expected_revision": mcp.tool("get_render_settings", {})["revision"],
            "settings": {"directory": str(base), "pattern": pattern}})
        names = ["Multi A Δ", "Multi B's 漢"]
        expected = {base / relative(name) for name in names}
        assert set(map(Path, settings["targets"])) == expected, settings
        rows = list(completed(mcp, reaper, start())["artifacts"].values())
        assert {Path(row["path"]) for row in rows} == expected
        for row in rows:
            data_at_path = Path(row["path"]).read_bytes()
            assert row["bytes"] == len(data_at_path) and row["sha256"] == hashlib.sha256(data_at_path).hexdigest()
            assert wave_samples(data_at_path)[1:] == (44100, 1)
        assert {entry for entry in base.rglob("*") if entry.is_file()} == expected
        wildcard_cases[label] = rows

    if os.name in ("posix", "nt"):
        outside = scratch / "render sentinel"
        outside.mkdir()
        sentinel = outside / "Multi A Δ.wav"
        sentinel.write_bytes(b"untouched external content")
        unsafe = scratch / "render symlink"
        unsafe.mkdir()
        if os.name == "posix":
            (unsafe / "child").symlink_to(outside, target_is_directory=True)
        else:
            import subprocess
            result = subprocess.run(
                ["cmd.exe", "/D", "/C", "mklink", "/J", str(unsafe / "child"), str(outside)],
                capture_output=True, text=True, check=False,
            )
            assert result.returncode == 0, (result.stdout, result.stderr)
        mcp.tool("set_render_settings", {
            "expected_revision": mcp.tool("get_render_settings", {})["revision"],
            "settings": {"directory": str(unsafe), "pattern": "child/$region"}})
        job = wait_job(mcp, reaper, start(), lambda record: record["state"] == "failed")
        assert "preflight failed" in job["error"] and list(outside.iterdir()) == [sentinel], job
        assert sentinel.read_bytes() == b"untouched external content"

    limit_directory = scratch / "render supported maximum"
    mcp.tool("set_render_settings", {
        "expected_revision": mcp.tool("get_render_settings", {})["revision"],
        "settings": {"directory": str(limit_directory), "pattern": "outputs/$region"}})
    # Native REAPER produces a real target preview and WAV for each region.
    mcp.tool("execute_lua", {"source": """
        for id=1001,1127 do
            assert(reaper.AddProjectMarker2(0, true, 0, 0.02, 'Limit ' .. id, id, 0) == id)
        end
    """})
    settings = mcp.tool("get_render_settings", {})
    assert settings["target_count"] == 129, settings
    too_many = mcp.tool_result("start_render", {"expected_revision": settings["revision"]})
    assert too_many["isError"] and "128" in str(too_many) and not limit_directory.exists(), too_many
    mcp.tool("execute_lua", {"source": "assert(reaper.DeleteProjectMarker(0, 1127, true))"})
    settings = mcp.tool("get_render_settings", {})
    assert settings["target_count"] == 128 and not settings["targets_truncated"], settings
    with new_client() as started_by:
        limit_job = started_by.tool("start_render", {"expected_revision": settings["revision"]})["job"]["job_id"]
    maximum = completed(mcp, reaper, limit_job)
    limit_rows = list(maximum["artifacts"].values())
    assert maximum["count"] == len(limit_rows) == len({row["artifact_id"] for row in limit_rows}) == 128
    assert {row["path"] for row in limit_rows} == set(settings["targets"])
    for row in limit_rows:
        local = Path(row["path"]).read_bytes()
        assert len(local) == row["bytes"] and hashlib.sha256(local).hexdigest() == row["sha256"]
        expected_frames = 22050 if Path(row["path"]).name.startswith("Multi ") else 882
        samples, wav_rate, wav_channels = wave_samples(local)
        assert (len(samples), wav_rate, wav_channels) == (expected_frames, 44100, 1)
    last = min(limit_rows, key=lambda row: row["bytes"])
    persisted = mcp.tool("read_render_artifact", {"artifact_id": last["artifact_id"]})
    assert persisted["eof"] and bytes.fromhex(persisted["data_hex"]) == Path(last["path"]).read_bytes()
    mcp.tool("execute_lua", {"source": """
        for id=1001,1126 do assert(reaper.DeleteProjectMarker(0, id, true)) end
    """})
    return {"wildcards": wildcard_cases, "maximum_render_job": limit_job, "maximum_outputs": len(limit_rows)}
