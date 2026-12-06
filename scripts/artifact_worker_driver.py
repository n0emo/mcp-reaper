#!/usr/bin/env python3
"""Drive the ART-03 analysis worker directly with synthetic interleaved samples.

RT-04 can import :func:`drive_worker` to measure worker-only CPU/IO and the
bounded two-block producer queue without starting REAPER.  The driver owns the
child process handle, so a timeout terminates only the process it started.

The same private protocol is used by ``bridge/mcp_reaper_analysis_worker.lua``:
request.json -> ready.json -> block-<n>.part/block-<n>.pcm -> sealed.json ->
progress.json/finished.json or error.json.  No caller-supplied destination path
is passed to the worker.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from functools import lru_cache
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterable, Optional
import uuid

PROTOCOL = 1
TAKE_GUID = "{a0000000-0000-0000-0000-000000000000}"
CONTROL_LIMIT = 16 * 1024


class DriverError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@lru_cache(maxsize=1)
def _windows_installer():
    path = Path(__file__).with_name("install-bridge.py")
    spec = importlib.util.spec_from_file_location("worker_driver_install_bridge", path)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    return installer


def _private(path: Path, resources: ExitStack, *, fresh: bool = False) -> None:
    if os.name == "nt":
        installer = _windows_installer()
        filesystem = installer._windows_filesystem()
        try:
            with installer._directory_handle(path.parent, ()):
                try:
                    filesystem.mkdir_private(path)
                except FileExistsError:
                    if fresh:
                        raise
                resources.enter_context(filesystem.open(path, directory=True, private=True))
        except (OSError, installer.Conflict) as error:
            raise DriverError("worker_unavailable", f"cannot use private worker directory {path}: {error}") from error
    else:
        path.mkdir(mode=0o700, exist_ok=not fresh)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise DriverError("worker_unavailable", f"not an owned private worker directory: {path}")


def _write(path: Path, value: object) -> None:
    temporary = path.with_name(path.name + ".driver.tmp")
    data = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > CONTROL_LIMIT:
        raise DriverError("invalid_request", "control message exceeds 16 KiB")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


def _read(path: Path) -> Optional[dict]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    if len(data) > CONTROL_LIMIT:
        raise DriverError("corrupt", f"{path.name} exceeds 16 KiB")
    try:
        value = json.loads(data)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _write_session_manifest(path: Path, owner: dict) -> None:
    instance_id = owner["instance_id"]
    _write(path, {
        "instance_id": instance_id,
        "session_id": owner["session_id"],
        "spool_directory": str(path.parent / instance_id),
        "heartbeat_unix_ms": int(time.time() * 1000),
        "reaper_version": "artifact-worker-driver",
        "bridge_version": "offline-driver",
        "artifact_worker_protocol": PROTOCOL,
        "process_id": str(os.getpid()),
        "process_start": "driver",
    })


def _session_manifest(path: Path, owner: dict, stop: threading.Event) -> None:
    while not stop.wait(1.0):
        try:
            _write_session_manifest(path, owner)
        except OSError:
            stop.set()
            return


def _samples(frames: int, rate: int, channels: int, amplitude: float = 0.25) -> Iterable[float]:
    """Return a deterministic 440 Hz tone in interleaved frame order."""
    for frame in range(frames):
        value = amplitude * math.sin(2 * math.pi * 440 * frame / rate)
        for channel in range(channels):
            # Preserve a distinct DC/phase component so channel order is testable.
            yield value * (1.0 + 0.01 * channel) + (0.001 * channel)


def block_frames_for(mode: str, channels: int) -> int:
    if mode == "legacy_inline":
        return min(4096, 8192 // channels)
    return min(1024, 4096 // channels)


def _wait_for(path: Path, process: subprocess.Popen, timeout: float) -> Optional[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = _read(path)
        if value is not None:
            return value
        if process.poll() is not None:
            return None
        time.sleep(0.05)
    return None


def _wait_exit(process: subprocess.Popen, timeout: float) -> bool:
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2.0)
        return False


def drive_worker(
    binary: str | os.PathLike[str],
    bridge_dir: Optional[str | os.PathLike[str]] = None,
    *,
    frames: int = 48_000,
    rate: int = 48_000,
    channels: int = 1,
    bins: int = 128,
    mode: str = "artifact",
    samples: Optional[Iterable[float]] = None,
    cancel_after: Optional[int] = None,
    timeout: float = 600.0,
    keep: bool = False,
) -> dict:
    """Run one direct worker capture and return its observed outcome and timings."""
    if mode not in ("artifact", "legacy_inline"):
        raise ValueError("mode must be 'artifact' or 'legacy_inline'")
    if frames < 1 or channels < 1 or bins < 1:
        raise ValueError("frames, channels and bins must be positive")
    if mode == "legacy_inline":
        if frames * channels > 8_000_000:
            raise ValueError("legacy_inline supports at most 8,000,000 interleaved samples")
        effective_bins = min(bins, frames)
    else:
        if bins > frames:
            raise ValueError("artifact bins cannot exceed frames")
        effective_bins = bins

    if bridge_dir is not None:
        # The worker rejects a relative private root; resolve before validating
        # or creating any child so CLI and import callers behave identically.
        root = Path(bridge_dir).expanduser().resolve()
        root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    else:
        root = Path(tempfile.gettempdir()).resolve() / f"mcp-reaper-worker-{uuid.uuid4().hex}"
    instance_id = uuid.uuid4().hex
    owner = {
        "instance_id": instance_id,
        "session_id": uuid.uuid4().hex,
        "project_id": uuid.uuid4().hex,
        "job_id": f"{instance_id}-{uuid.uuid4().hex}",
    }

    # Share only the checked container. Each invocation exclusively creates
    # its own instance, worker job and heartbeat, including concurrent runs.
    with ExitStack() as cleanup, ExitStack() as resources:
        _private(root, resources, fresh=bridge_dir is None)
        if bridge_dir is None and not keep:
            cleanup.callback(shutil.rmtree, root)
        instances = root / "instances"
        _private(instances, resources)
        instance_dir = instances / instance_id
        workers = instance_dir / "artifact-workers-v1"
        job_dir = workers / owner["job_id"]
        for directory in (instance_dir, workers, job_dir):
            _private(directory, resources, fresh=True)
        return _drive_job(
            binary, root, job_dir, instances / f"{instance_id}.json", owner,
            frames, rate, channels, bins, effective_bins, mode, samples, cancel_after, timeout,
        )


def _drive_job(binary, root, job_dir, manifest, owner, frames, rate, channels, bins, effective_bins,
               mode, samples, cancel_after, timeout):
    _write_session_manifest(manifest, owner)
    stop = threading.Event()
    heartbeat = threading.Thread(target=_session_manifest, args=(manifest, owner, stop), daemon=True)
    heartbeat.start()

    started = time.monotonic()
    process: Optional[subprocess.Popen] = None
    log_path = job_dir / "driver-worker.log"
    try:
        _write(job_dir / "request.json", {
            "protocol": PROTOCOL,
            "event": "capture",
            "owner": owner,
            "mode": mode,
            "encoding": "interleaved_f64le",
            "frames": frames,
            "sample_rate_hz": rate,
            "channels": channels,
            "bins": bins,
            "source": {"take_guid": TAKE_GUID, "origin": "take_accessor_seconds"},
            "start_seconds": 0.0,
            "revision": "driver-r1",
        })
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                [str(binary), "artifact-worker", "--bridge-dir", str(root), "--job-id", owner["job_id"]],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        ready = _wait_for(job_dir / "ready.json", process, 10.0)
        if ready is None:
            tail = ""
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-4096:].strip()
            except OSError:
                pass
            exit_code = process.poll()
            detail = f"worker did not publish ready.json (exit={exit_code})"
            if tail:
                detail += ": " + tail
            raise DriverError("worker_unavailable", detail)
        if ready.get("owner") != owner:
            raise DriverError("corrupt", "ready.json owner mismatch")

        block_frames = block_frames_for(mode, channels)
        frame_bytes = channels * 8
        stream = iter(samples if samples is not None else _samples(frames, rate, channels))
        pending: list[int] = []
        sequence = 0
        captured = 0
        while captured < frames:
            if time.monotonic() - started >= timeout:
                raise DriverError("deadline", "worker capture exceeded its driver deadline")
            if process.poll() is not None:
                raise DriverError("worker_lost", "worker exited during capture")
            pending = [item for item in pending if (job_dir / f"block-{item}.pcm").exists()]
            if len(pending) >= 2:
                time.sleep(0.01)
                continue
            count = min(block_frames, frames - captured)
            payload = bytearray()
            for _ in range(count * channels):
                value = next(stream)
                if not math.isfinite(value) or abs(value) > 3.4028234663852886e38:
                    raise DriverError("invalid_request", "driver produced a non-finite sample")
                payload += struct.pack("<d", value)
            part = job_dir / f"block-{sequence}.part"
            descriptor = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as block_file:
                block_file.write(payload)
            os.replace(part, job_dir / f"block-{sequence}.pcm")
            pending.append(sequence)
            sequence += 1
            captured += count
            if cancel_after is not None and sequence >= cancel_after:
                _write(job_dir / "cancel.json", {
                    "protocol": PROTOCOL, "event": "cancel", "owner": owner,
                })
                exited = _wait_exit(process, 8.0)
                error = _read(job_dir / "error.json")
                return {
                    "status": "cancelled" if exited else "worker_lost",
                    "code": (error or {}).get("code", "cancelled"),
                    "message": (error or {}).get("message", "cancelled by driver"),
                    "frames_captured": captured,
                    "worker_exit_confirmed": exited,
                    "elapsed_seconds": time.monotonic() - started,
                }

        # Wait for the worker to acknowledge the final queued blocks.
        ack_deadline = time.monotonic() + 30.0
        while pending and time.monotonic() < ack_deadline:
            pending = [item for item in pending if (job_dir / f"block-{item}.pcm").exists()]
            if pending:
                time.sleep(0.01)
        if pending:
            raise DriverError("corrupt", "worker did not acknowledge every block")
        _write(job_dir / "sealed.json", {
            "protocol": PROTOCOL,
            "event": "sealed",
            "owner": owner,
            "byte_count": frames * frame_bytes,
            "frame_count": frames,
        })
        capture_elapsed = time.monotonic() - started

        last_sequence = None
        changed = time.monotonic()
        while time.monotonic() - started < timeout:
            finished = _read(job_dir / "finished.json")
            if finished is not None:
                if finished.get("owner") != owner:
                    raise DriverError("corrupt", "finished.json owner mismatch")
                waveform = (job_dir / "waveform.part").read_bytes()
                expected = effective_bins * channels * 8
                if len(waveform) != expected:
                    raise DriverError("corrupt", "waveform.part has the wrong length")
                if hashlib.sha256(waveform).hexdigest() != finished.get("sha256"):
                    raise DriverError("corrupt", "waveform digest mismatch")
                _wait_exit(process, 4.0)
                return {
                    "status": "completed",
                    "frames": frames,
                    "channels": channels,
                    "bins": effective_bins,
                    "mode": mode,
                    "metrics": finished["metrics"],
                    "sha256": finished["sha256"],
                    "byte_count": len(waveform),
                    "waveform_bytes": waveform,
                    "block_frames": block_frames,
                    "capture_seconds": capture_elapsed,
                    "worker_seconds": time.monotonic() - started - capture_elapsed,
                    "elapsed_seconds": time.monotonic() - started,
                    "job_dir": str(job_dir),
                }
            error = _read(job_dir / "error.json")
            if error is not None:
                _wait_exit(process, 4.0)
                raise DriverError(error.get("code", "worker_lost"), error.get("message", "worker failed"))
            progress = _read(job_dir / "progress.json")
            if progress and progress.get("sequence") != last_sequence:
                last_sequence, changed = progress.get("sequence"), time.monotonic()
            elif time.monotonic() - changed > 10.0:
                if process.poll() is None:
                    _write(job_dir / "cancel.json", {
                        "protocol": PROTOCOL, "event": "cancel", "owner": owner,
                    })
                _wait_exit(process, 8.0)
                raise DriverError("worker_lost", "worker heartbeat stopped for ten seconds")
            if process.poll() is not None:
                raise DriverError("worker_lost", "worker exited without publishing a result")
            time.sleep(0.05)
        raise DriverError("deadline", "worker did not finish within its driver deadline")
    finally:
        stop.set()
        if process is not None and process.poll() is None:
            _wait_exit(process, 4.0)
        heartbeat.join(timeout=2.0)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="mcp-reaper executable with artifact-worker")
    parser.add_argument("--bridge-dir", type=Path, help="keep evidence under this private bridge root")
    parser.add_argument("--frames", type=int, default=48_000)
    parser.add_argument("--rate", type=int, default=48_000)
    parser.add_argument("--channels", type=int, default=1)
    parser.add_argument("--bins", type=int, default=128)
    parser.add_argument("--mode", choices=("artifact", "legacy_inline"), default="artifact")
    parser.add_argument("--cancel-after", type=int)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    try:
        result = drive_worker(
            args.binary, args.bridge_dir, frames=args.frames, rate=args.rate,
            channels=args.channels, bins=args.bins, mode=args.mode,
            cancel_after=args.cancel_after, timeout=args.timeout, keep=args.keep,
        )
    except DriverError as error:
        result = {"status": "failed", "code": error.code, "message": error.message}
    report = dict(result)
    report.pop("waveform_bytes", None)
    encoded = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        args.report.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0 if report.get("status") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
