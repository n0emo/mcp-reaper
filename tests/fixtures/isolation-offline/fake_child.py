#!/usr/bin/env python3
"""Deterministic fake child used only by the RT-04 offline process tests.

The child has no REAPER dependency. It writes its PID/process group and a
ready marker, optionally starts descendants in the same process group, and can:

* ignore SIGTERM so the owned-group SIGKILL path is exercised;
* exit cleanly on SIGTERM inside the shutdown grace window;
* exit naturally after a short delay before the watchdog.

Tests always start the initial child in a new session/process group and clean
up only the PID/group they created.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(str(text), encoding="utf-8")
    os.replace(temporary, path)


def wait_for(path, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise RuntimeError(f"fake child did not create {path}")


def spawn_children(directory, count, *, escaped):
    pids = []
    for index in range(count):
        child_dir = directory / ("escaped" if escaped else "descendant") / str(index)
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "hold",
            "--dir",
            str(child_dir),
            "--ignore-term",
        ]
        options = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if escaped and os.name == "posix":
            options["start_new_session"] = True
        process = subprocess.Popen(command, **options)
        wait_for(child_dir / "ready")
        pids.append(process.pid)
    return pids


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["hold"])
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--ignore-term", action="store_true")
    parser.add_argument("--exit-after", type=float, default=None)
    parser.add_argument("--descendants", type=int, default=0)
    parser.add_argument("--escaped-descendants", type=int, default=0)
    args = parser.parse_args()

    directory = args.dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    write(directory / "pid", os.getpid())
    process_group = os.getpgid(os.getpid()) if os.name == "posix" else os.getpid()
    write(directory / "pgid", process_group)
    write(directory / "started", time.monotonic())

    state = {"term": False}

    def terminate(_number, _frame):
        state["term"] = True
        write(directory / "term", time.monotonic())

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)

    descendant_pids = spawn_children(directory, max(0, args.descendants), escaped=False)
    escaped_pids = spawn_children(directory, max(0, args.escaped_descendants), escaped=True)
    if descendant_pids:
        write(directory / "descendants", " ".join(str(pid) for pid in descendant_pids))
    if escaped_pids:
        write(directory / "escaped", " ".join(str(pid) for pid in escaped_pids))
    write(directory / "ready", "ready")

    started = time.monotonic()
    while True:
        if args.exit_after is not None and time.monotonic() - started >= args.exit_after:
            write(directory / "exited", "natural")
            return 0
        if state["term"]:
            if args.ignore_term:
                state["term"] = False
            else:
                write(directory / "exited", "term")
                return 0
        time.sleep(0.01)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
