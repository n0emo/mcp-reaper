#!/usr/bin/env python3
"""Offline native-outcome regression tests for the isolation runner.

This exercises the real ``native_run`` classifier/publication/report/native/matrix
path while faking only the REAPER launch and measurement boundary.  No REAPER,
external process, network, publication or user-profile access is used.

The suite includes:
  * three measured cells with variants healthy -> passed/exit 0
  * blocked bulk cell -> incomplete/exit 2
  * worker-variant failure -> failed/exit 1, never passed
  * unconfirmed host cleanup -> failed/exit 1, no assertion escape
  * malformed raw bytes -> archived failure + failed native/report/matrix
  * published raw-aggregate mismatch -> failed, no passing publication

Exit codes: 0 all contracts pass, 1 assertion/regression failure,
2 only for a missing local prerequisite (the frozen isolation module/API).
"""

from __future__ import annotations

import argparse
import contextlib
from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import traceback
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
ISOLATION_PATH = ROOT / "scripts/test-runtime-isolation.py"


class DraftFailure(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise DraftFailure(message)


def load_iso():
    spec = importlib.util.spec_from_file_location("native_outcome_isolation", ISOLATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    iso = load_iso()
    common = iso.common
    bulk_spec = importlib.util.spec_from_file_location(
        "bulk_measurement", ROOT / "tests/fixtures/isolation-offline/bulk_measurement.py")
    bulk_fixture = importlib.util.module_from_spec(bulk_spec)
    bulk_spec.loader.exec_module(bulk_fixture)
    ISO_LOAD_ERROR = None
except Exception as error:  # Missing frozen module/API is a prerequisite, not a test failure.
    iso = None
    common = None
    ISO_LOAD_ERROR = f"{type(error).__name__}: {error}"


REQUIRED_ISO_API = ("native_run", "classify_isolation_outcome", "evaluate_isolation_record",
                    "validate_isolation_run", "striped_isolation_record")


def series(label):
    heartbeat = iso.summarize_series([0.05] * 200, 50, 200)
    rpc = iso.summarize_series([0.05] * 200, 50, 200)
    raw = {
        "scenario": label, "interval_ms": 50, "target_samples": 200, "warmup_samples": 20,
        "heartbeat_samples_seconds": [0.05] * 200,
        "rpc_samples_seconds": [0.05] * 200,
        "missed": {"heartbeat": 0, "rpc": 0}, "errors": [],
    }
    return heartbeat, rpc, raw


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).is_file() else None


def collect(evidence, run_id, target):
    root = Path(evidence) / "isolation" / run_id
    native = read_json(Path(evidence) / run_id / "native-run.json")
    restart = read_json(Path(evidence) / f"{run_id}-restart" / "native-run.json")
    report = read_json(root / "load-report.json")
    matrix = read_json(Path(evidence) / "targets.json")
    final = read_json(root / "isolation-run.json")
    failures = sorted(root.glob("*failure*.json")) if root.is_dir() else []
    return {
        "native": native, "restart": restart, "report": report, "matrix": matrix, "final": final,
        "failure_files": failures, "failure_records": [read_json(path) for path in failures],
        "target_status": next((row["status"] for row in (matrix or {}).get("targets", [])
                               if row.get("target") == target), None),
    }


def run_case(mode):
    base = Path(tempfile.mkdtemp(prefix=f"mcp-reaper-native-outcome-{mode}-"))
    evidence = base / "evidence"
    # The isolation restart path looks for the platform-native worker name.
    binary = base / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
    binary.write_bytes(b"offline fixture, never executed")
    run_id = "fixture-run"

    class Args:
        pass

    args = Args()
    args.evidence_dir = evidence
    args.reaper = "/bin/true"
    args.binary = binary

    class Host:
        def __init__(self, scratch, restart):
            self.scratch = scratch
            self.resource_path = scratch
            self.spool = self.scratch / "spool"
            self.startup_deadline = iso.time.monotonic() + 90
            self.identity = {"instance_id": bulk_fixture.INSTANCE, "session_id": bulk_fixture.SESSION,
                             "project_id": bulk_fixture.PROJECT}
            self.restart = restart
            self.process = type("FakeProcess", (), {})()
            self.process.disposition = {
                "cleanup": "failed" if mode == "host_unconfirmed" and not restart else "confirmed",
                "scope": "private_process_group", "elapsed_ms": 1,
            }

    @contextmanager
    def launch(reaper, scratch, spool, *, phase_log, preserve_profile=False, **kwargs):
        phase_log.record("spawn", "fixture owned host")
        phase_log.record("profile_loaded", "fixture private INI")
        phase_log.record("probe_started", "fixture probe")
        phase_log.record("bridge_registered", "fixture bridge")
        yield Host(Path(scratch), preserve_profile)

    @contextmanager
    def client(*args, **kwargs):
        yield object()

    def provision(resource, *args, **kwargs):
        if mode == "setup_exception":
            raise RuntimeError("primary setup exploded")
        module = Path(resource) / "Scripts/mcp-reaper"
        module.mkdir(parents=True)
        (module / "mcp_reaper_bridge.lua").write_text("return {}", encoding="utf-8")
        manifest = module / "artifact-worker.json"
        manifest.write_text("{}", encoding="utf-8")
        worker = module / "bin" / binary.name
        worker.parent.mkdir()
        shutil.copyfile(binary, worker)
        receipt = Path(resource) / ".mcp-reaper" / "artifact-worker-receipt.json"
        receipt.parent.mkdir()
        receipt.write_text("{}\n", encoding="utf-8")
        return {
            "module_dir": module, "manifest": manifest, "worker": worker,
            "version": "fixture", "target": common.host_target(),
            "source_commit": None, "install_id": "fixture-install",
            "resource_identity": "fixture-identity", "receipt": receipt,
            "companion": {"state": "installed"},
        }

    def fake_run_phase(events, label, *args, **kwargs):
        if mode == "measurement_exception" and label == "idle":
            raise ValueError("primary measurement exploded")
        if label == "inventory_capture":
            return args[1]()
        return series(label)

    def fixture_build_record(path, *, target=None, version=None):
        digest = common.sha256_file(path)
        return {"schema_version": 1, "version": version or "fixture",
                "target": target or common.host_target(), "binary_sha256": digest,
                "source": {"kind": "git-worktree-sha256-v2", "sha256": digest,
                           "base_commit": None, "dirty": True}}

    def fixture_embedded_identity(path, **options):
        build = fixture_build_record(path, **options)
        return {"binary_sha256": build.pop("binary_sha256"), "binary_bytes": path.stat().st_size,
                "embedded_build_identity": build, "base_commit": None}

    def capture(mcp, executable, *, target, fixture_paths, evidence_dir, spool, profile_directory):
        if mode == "inventory_exception" and not inventory_calls:
            inventory_calls.append("main")
            raise RuntimeError("primary inventory capture failed")
        build = fixture_build_record(executable)
        new_id = next(profile_ids)
        inventory_calls.append(new_id)
        require(target == {"instance_id": bulk_fixture.INSTANCE}, target)
        require(tuple(path.name for path in fixture_paths) == ("reaper_probe.lua", "isolation_probe.lua"),
                fixture_paths)
        require(evidence_dir == evidence and spool.parent == profile_directory, (evidence_dir, spool))
        return {"profile_id": new_id, "inventory_revision": f"revision-{new_id}",
                "target": build["target"], "bridge_version": build["version"],
                "source_identity": {**build["source"], "binary_sha256": build["binary_sha256"]}}

    def fake_measured(events_or_evidence, run_id_value, scenario, heartbeat, rpc, raw):
        if mode == "malformed_raw" and scenario == "idle":
            raw = b"{not-json"
            path = f"isolation/{run_id_value}/{scenario}.raw.json"
            ref = common.write_evidence(events_or_evidence, path, raw, f"malformed raw {scenario}")
        else:
            path = f"isolation/{run_id_value}/{scenario}.raw.json"
            ref = common.write_evidence(events_or_evidence, path, raw, f"raw {scenario}")
        return {
            "scenario": scenario, "status": "measured", "target_samples": 200,
            "interval_ms": 50, "p95_budget_ms": 250, "max_budget_ms": 1000,
            "heartbeat": iso.public_series(heartbeat), "rpc": iso.public_series(rpc),
            "evidence_id": ref["sha256"], "_heartbeat_passes": True, "_rpc_passes": True,
        }

    def fake_bulk_measured(evidence_value, run_id_value, scenario, heartbeat, rpc, raw):
        return fake_measured(evidence_value, run_id_value, scenario, heartbeat, rpc, raw)

    def fake_bulk(mcp, project, first, host, executable, evidence_value, run_id_value,
                  *args, **kwargs):
        if mode == "blocked_bulk":
            return None, "fixture worker absent", False, {}
        raw = bulk_fixture.recorded_bulk(iso, base / "signal.wav")
        heartbeat = iso.summarize_series(raw["heartbeat_samples_seconds"], 50, 200)
        rpc = iso.summarize_series(raw["rpc_samples_seconds"], 50, 200)
        return fake_bulk_measured(evidence_value, run_id_value, "bulk_worker",
                                  heartbeat, rpc, raw), None, False, {}

    def fake_variants(*args, **kwargs):
        failures = ([{"analysis": "fixture worker variant failed"}]
                    if mode == "variant_failed" else [])
        return {"failures": failures, "variants": {"worker": {"state": "failed" if failures else "ok"}}}

    def fake_interruptions(binary_value, spool, mcp, host, project, evidence_value,
                           run_id_value, first, *args, **kwargs):
        return [iso.interruption(evidence_value, run_id_value, "blocked_call",
                                 client="disconnected", host="lost", work="unknown",
                                 cleanup="unknown", elapsed_ms=0, detail={"reason": "fixture"})]

    original_write_evidence = common.write_evidence

    def write_evidence(root, relative, data, *args, **kwargs):
        reference = original_write_evidence(root, relative, data, *args, **kwargs)
        if mode == "published_mismatch" and str(relative).endswith("isolation-candidate.json"):
            path = Path(root) / reference["path"]
            record = json.loads(path.read_text(encoding="utf-8"))
            for item in record["load"]:
                if item["status"] == "measured":
                    item["heartbeat"]["max_ms"] += 1
                    break
            path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            reference = {**reference, "sha256": common.sha256_file(path)}
        return reference

    patches = [
        mock.patch.object(iso.shutil, "which", return_value="/bin/true"),
        mock.patch.object(iso.runtime, "provision_private_bridge", provision),
        mock.patch.object(iso.runtime, "read_build_identity", fixture_embedded_identity),
        mock.patch.object(common.qualification, "executable_build_record", fixture_build_record),
        mock.patch.object(iso.runtime, "launch_host", launch),
        mock.patch.object(iso.runtime, "client", client),
        mock.patch.object(iso, "verified_startup_target", lambda mcp, host, events: (
            {**host.identity, "reaper_version": "fixture-host"},
            {"instance_id": host.identity["instance_id"], "project_id": host.identity["project_id"]})),
        mock.patch.object(common, "associate_qualification_profile", capture),
        mock.patch.object(iso, "run_phase", fake_run_phase),
        mock.patch.object(iso, "measured_load_item", fake_measured),
        mock.patch.object(iso, "start_cooperative_jobs", lambda *args, **kwargs: []),
        mock.patch.object(iso, "stop_cooperative_jobs", lambda *args, **kwargs: None),
        mock.patch.object(iso, "exercise_bulk_worker", fake_bulk),
        mock.patch.object(iso, "exercise_analysis_worker_variants", fake_variants),
        mock.patch.object(iso, "exercise_interruptions", fake_interruptions),
        mock.patch.object(common, "default_run_id", lambda: run_id),
        mock.patch.object(common, "write_evidence", write_evidence),
    ]
    profile_ids = iter(("captured-main", "captured-restart"))
    inventory_calls = []
    error = None
    exit_code = None
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                exit_code = iso.native_run(args)
        except Exception as caught:
            error = caught
    result = collect(evidence, run_id, common.host_target())
    result.update({"mode": mode, "exit": exit_code, "error": None if error is None else
                   f"{type(error).__name__}: {error}", "base": str(base),
                   "inventory_calls": inventory_calls})
    shutil.rmtree(base, ignore_errors=True)
    return result


def assert_pass_case(result):
    require(result["error"] is None, f"pass case raised: {result['error']}")
    require(result["exit"] == 0, f"pass case exit {result['exit']}")
    require(result["native"] and result["native"]["state"] == "passed", result["native"])
    require(result["report"] and result["report"]["budget_outcome"] == "passed", result["report"])
    require(result["report"].get("isolation_validated") is True, result["report"])
    require(result["target_status"] == "passed", result["target_status"])
    require(result["final"] and result["final"]["budget_outcome"] == "passed", result["final"])
    main, restart = result["native"], result["restart"]
    require(result["inventory_calls"] == ["captured-main", "captured-restart"], result["inventory_calls"])
    require(main["attempt"] == "main" and main["profile_id"] == "captured-main", main)
    require(restart["attempt"] == "restart" and restart["previous_run_id"] == main["run_id"]
            and restart["profile_id"] == "captured-restart", restart)
    require(main["build_identity"] == restart["build_identity"], (main, restart))
    require(result["final"]["profile_id"] == main["profile_id"]
            and result["final"]["inventory_revision"] == "revision-captured-main", result["final"])
    for run in (main, restart):
        require(any(row["path"].endswith("idle.raw.json") for row in run["artifacts"]), run["artifacts"])


def assert_failed_case(result, *, expect_raw_failure=False, expect_cleanup="confirmed",
                       expect_archive=False):
    require(result["error"] is None, f"failure case escaped with {result['error']}")
    require(result["exit"] == 1, f"failure case exit {result['exit']}")
    require(result["native"] and result["native"]["state"] == "failed", result["native"])
    require(result["native"]["cleanup"] == expect_cleanup,
            f"failed native cleanup {result['native']['cleanup']!r} != {expect_cleanup!r}")
    require(result["report"] and result["report"]["budget_outcome"] == "failed", result["report"])
    require(result["target_status"] == "failed", result["target_status"])
    if result["report"].get("isolation_validated") is True:
        require(result["final"] and result["final"].get("budget_outcome") == "failed",
                f"validated failed case has a non-failed final record: {result['final']}")
    else:
        require(not (result["final"] and result["final"].get("budget_outcome") == "passed"),
                f"failed case left a passing isolation record: {result['final']}")
    if expect_archive:
        require(result["failure_files"], "failed case archived no validation-failure evidence")
    if expect_raw_failure:
        require(any("raw" in json.dumps(record).lower() or
                    "record_before_repair" in json.dumps(record)
                    for record in result["failure_records"]),
                f"raw failure was not archived with original evidence: {result['failure_records']}")


def assert_blocked_case(result):
    require(result["error"] is None, f"blocked case escaped with {result['error']}")
    require(result["exit"] == 2, f"blocked case exit {result['exit']}")
    require(result["native"] and result["native"]["state"] == "blocked", result["native"])
    require(result["report"] and result["report"]["budget_outcome"] == "incomplete", result["report"])
    require(result["target_status"] == "blocked", result["target_status"])
    require(result["final"] and result["final"]["budget_outcome"] == "incomplete", result["final"])


def assert_primary_failure(result, *, expect_cleanup):
    require(result["error"] is None, f"primary failure escaped with {result['error']}")
    require(result["exit"] == 1, f"primary failure exit {result['exit']}")
    require(result["native"] and result["native"]["state"] == "failed", result["native"])
    require(result["native"]["cleanup"] in expect_cleanup,
            f"primary cleanup {result['native']['cleanup']!r} did not match {expect_cleanup!r}")
    require(result["report"] and result["report"]["budget_outcome"] == "failed", result["report"])
    require(result["target_status"] == "failed", result["target_status"])
    reason_text = f"{result['report'].get('reason', '')} {result['native'].get('reason', '')}".lower()
    require("unconfirmed" not in reason_text,
            f"primary failure reason incorrectly claims unconfirmed cleanup: {result['report']!r}")
    require(not (result["final"] and result["final"].get("budget_outcome") == "passed"),
            f"primary failure left a passing isolation record: {result['final']}")
    require(result["failure_files"], "primary failure archived no original exception evidence")
    archive_text = json.dumps(result["failure_records"])
    require("primary " in archive_text, f"primary exception message was not archived: {archive_text}")
    require("RuntimeError" in archive_text or "ValueError" in archive_text,
            f"primary exception type was not archived: {archive_text}")
    require("Traceback" in archive_text or "traceback" in archive_text,
            f"primary exception traceback was not archived: {archive_text}")
    require("primary " in str(result["report"].get("reason", "")),
            f"primary exception was replaced by a generic reason: {result['report']!r}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    missing = []
    if not ISOLATION_PATH.is_file():
        missing.append({"kind": "file", "path": str(ISOLATION_PATH),
                        "needed_api": "scripts/test-runtime-isolation.py"})
    elif ISO_LOAD_ERROR is not None:
        missing.append({"kind": "import", "path": str(ISOLATION_PATH),
                        "error": ISO_LOAD_ERROR})
    else:
        for name in REQUIRED_ISO_API:
            if not hasattr(iso, name):
                missing.append({"kind": "api", "name": name,
                                "needed_api": f"scripts/test-runtime-isolation.py:{name}"})
    if missing:
        print(json.dumps({"status": "blocked", "reason": "missing local prerequisite",
                          "missing": missing}, ensure_ascii=False, sort_keys=True))
        return 2
    cases = (
        ("workerVariantFalse_all3pass", assert_pass_case),
        ("blocked_bulk", assert_blocked_case),
        ("variant_failed", lambda result: assert_failed_case(result)),
        ("host_unconfirmed", lambda result: assert_failed_case(result, expect_cleanup="failed")),
        ("malformed_raw", lambda result: assert_failed_case(
            result, expect_raw_failure=True, expect_archive=True)),
        ("published_mismatch", lambda result: assert_failed_case(
            result, expect_archive=True)),
        ("setup_exception", lambda result: assert_primary_failure(
            result, expect_cleanup=("no_process_created", "confirmed"))),
        ("measurement_exception", lambda result: assert_primary_failure(
            result, expect_cleanup=("confirmed",))),
        ("inventory_exception", lambda result: assert_primary_failure(
            result, expect_cleanup=("confirmed",))),
    )
    results, failures = {}, []
    for name, assertion in cases:
        try:
            result = run_case(name)
            results[name] = result
            assertion(result)
        except Exception as error:
            results[name] = locals().get("result", {})
            failures.append({"case": name, "error": f"{type(error).__name__}: {error}"})
            if args.verbose:
                traceback.print_exc()
    print(json.dumps({
        "status": "passed" if not failures else "failed",
        "cases": {name: {
            "exit": result.get("exit"), "error": result.get("error"),
            "native_state": (result.get("native") or {}).get("state"),
            "native_cleanup": (result.get("native") or {}).get("cleanup"),
            "report_outcome": (result.get("report") or {}).get("budget_outcome"),
            "target_status": result.get("target_status"),
            "failure_files": [path.name for path in result.get("failure_files", [])],
        } for name, result in results.items()},
        "failures": failures,
    }, ensure_ascii=False, sort_keys=True))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
