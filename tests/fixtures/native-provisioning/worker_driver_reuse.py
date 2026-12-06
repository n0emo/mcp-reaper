#!/usr/bin/env python3
"""Verify that the real direct worker driver can share an evidence root."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import artifact_worker_driver as driver


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--bridge-dir", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    options = parser.parse_args()
    root = options.bridge_dir.resolve()
    binary = options.binary.resolve(strict=True)
    report_path = options.report.resolve()
    with ExitStack() as resources:
        driver._private(root, resources, fresh=True)
        instances = root / "instances"
        driver._private(instances, resources, fresh=True)
    legacy_job = instances / ("1" * 32) / "artifact-workers-v1" / ("1" * 32 + "-" + "4" * 32)
    legacy_job.mkdir(parents=True)
    unrelated = legacy_job / "unrelated.txt"
    unrelated.write_bytes(b"unrelated preexisting state")
    os.chdir(root.parent)

    def run():
        return driver.drive_worker(binary, root.name, frames=4096, bins=64, timeout=30)

    initial = run()
    finished = Path(initial["job_dir"]) / "finished.json"
    evidence = finished.read_bytes()
    start = threading.Barrier(2)

    def run_concurrently():
        start.wait(timeout=10)
        return run()

    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(run_concurrently)
        second = threads.submit(run_concurrently)
        results = [initial, first.result(), second.result()]

    assert all(result["status"] == "completed" for result in results), results
    assert len({result["job_dir"] for result in results}) == 3, results
    assert len({result["sha256"] for result in results}) == 1, results
    assert finished.read_bytes() == evidence, "earlier worker evidence was modified"
    assert unrelated.read_bytes() == b"unrelated preexisting state", "unrelated evidence was modified"

    if os.name == "nt":
        def acl(*arguments):
            return subprocess.run(
                ["icacls.exe", str(root), *arguments], capture_output=True, check=True).stdout

        acl("/grant", "*S-1-1-0:(W)")
        try:
            original_acl = acl()
            try:
                run()
            except driver.DriverError as error:
                assert "untrusted principal" in error.message, error
            else:
                raise AssertionError("driver accepted a root writable by an untrusted principal")
            assert acl() == original_acl, "existing root ACL was modified"
        finally:
            acl("/remove:g", "*S-1-1-0")

    report = {key: value for key, value in initial.items() if key != "waveform_bytes"}
    report["completed_jobs"] = [result["job_dir"] for result in results]
    rendered = json.dumps(report, indent=2, sort_keys=True)
    report_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
