#!/usr/bin/env python3
"""Offline job-retention/forget/prune checks against the shipped Lua runtime.

The Lua driver loads the actual bridge runtime and runtime store with a minimal
fake REAPER boundary. This Python wrapper supplies isolated temporary spools,
asserts production outcomes, and reports a clean CLI exit code:

0 = every scenario passed
1 = assertion or driver failure
2 = missing Lua/driver prerequisite or an unprovable filesystem permission case
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "tests/fixtures/job-retention/driver.lua"
INSTANCE = "1" * 32
PROJECT = "3" * 32
SCENARIOS = [
    "unknown_only",
    "malformed_record",
    "foreign_owner",
    "ready_with_unknown",
    "ready_clean",
    "retired_clean",
    "completed_staging",
    "failed_staging",
    "absent_sidecar",
    "unknown_long",
    "unreadable",
    "prune_pending",
    "writer_job",
    "edit_replay",
    "edit_retention",
    "edit_count_admission",
    "edit_byte_admission",
    "edit_pinned_malformed",
    "edit_unresolved_live",
    "edit_foreign_terminal",
]


class Failure(AssertionError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise Failure(message)


def lua_binary(explicit: str | None) -> str | None:
    candidates = [explicit] if explicit else []
    if not explicit:
        candidates.extend([os.environ.get("LUA"), "lua5.5", "lua5.4", "lua5.3", "lua"])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            result = subprocess.run([candidate, "-v"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return candidate
    return None


def run_scenario(lua: str, scenario: str, root: Path, instance: str, project: str) -> dict:
    result_path = root / f"result-{scenario}.json"
    command = [
        lua,
        str(DRIVER),
        "--root", str(root),
        "--scenario", scenario,
        "--result", str(result_path),
        "--instance", instance,
        "--project", project,
    ]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
    if not result_path.is_file():
        raise Failure(
            f"{scenario}: driver produced no result (exit {completed.returncode})\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    try:
        value = json.loads(result_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise Failure(f"{scenario}: invalid driver JSON: {error}") from error
    require(isinstance(value, dict), f"{scenario}: driver result must be an object")
    if completed.returncode != 0 or value.get("error"):
        raise Failure(f"{scenario}: driver failed: {value.get('error') or completed.stderr}")
    return value


def status(value: dict) -> str:
    rows = value.get("evidence", {}).get("artifacts", [])
    require(isinstance(rows, list) and len(rows) == 1, f"unexpected evidence rows: {rows!r}")
    return str(rows[0].get("status"))


def assert_retained(value: dict) -> None:
    require(value.get("pending") is True, f"job was not pending: {value}")
    require(value.get("forget_ok") is False, f"forget unexpectedly succeeded: {value}")
    require(value.get("job_exists") is True, f"job journal was removed: {value}")
    require(value.get("sidecar_exists") is True, f"sidecar was removed: {value}")


def verify(scenario: str, value: dict) -> None:
    if scenario == "unknown_only":
        require(status(value) == "pending_unknown", f"status: {value}")
        assert_retained(value)
        require(value.get("unknown_exists") is True, f"unknown bytes removed: {value}")
    elif scenario == "malformed_record":
        require(status(value) == "pending_malformed", f"status: {value}")
        assert_retained(value)
    elif scenario == "foreign_owner":
        require(status(value) == "pending_owner", f"status: {value}")
        assert_retained(value)
    elif scenario == "ready_with_unknown":
        require(status(value) == "pending_unknown", f"status: {value}")
        assert_retained(value)
        require(value.get("unknown_exists") is True, f"unknown bytes removed: {value}")
    elif scenario in {"ready_clean", "retired_clean"}:
        expected = "ready" if scenario == "ready_clean" else "retired"
        require(status(value) == expected, f"status: {value}")
        require(value.get("pending") is False, f"clean {expected} job pinned: {value}")
        require(value.get("forget_ok") is True, f"clean {expected} job was not forgettable: {value}")
        require(value.get("sidecar_exists") is False, f"sidecar survived forget: {value}")
        require(value.get("record_exists") is True, f"{expected} artifact record removed: {value}")
    elif scenario in {"completed_staging", "failed_staging"}:
        require(status(value) == "ack_pending_cleanup", f"status: {value}")
        assert_retained(value)
        require(value.get("after_cleanup_pending") is False, f"cleanup did not settle: {value}")
        require(value.get("after_cleanup_forget") is True, f"cleanup did not authorize forget: {value}")
        require(value.get("sidecar_after_cleanup") is False, f"sidecar survived settlement: {value}")
    elif scenario == "absent_sidecar":
        require(value.get("pending") is False, f"absent directory was pinned: {value}")
        require(value.get("forget_ok") is True, f"absent directory job was not forgettable: {value}")
        require(value.get("sidecar_exists") is False, f"sidecar survived forget: {value}")
        require(value.get("record_exists") is False, f"phantom artifact record exists: {value}")
    elif scenario == "unknown_long":
        require(status(value) == "pending_unknown", f"long unknown name status: {value}")
        assert_retained(value)
    elif scenario == "unreadable":
        require(value.get("unreadable_proven") is True,
                "filesystem did not enforce unreadable-directory proof")
        require(status(value) == "pending_unreadable", f"status: {value}")
        assert_retained(value)
    elif scenario == "prune_pending":
        require(value.get("start_ok") is True, f"prune admission failed: {value}")
        require(value.get("before") == 65, f"prune fixture setup: {value}")
        require(value.get("pending_retained") is True, f"prune removed a pending artifact job: {value}")
        require(int(value.get("removed_ordinary", 0)) >= 1, f"prune removed no ordinary job: {value}")
    elif scenario == "writer_job":
        require(value.get("writer_state") == "completed", f"writer job state: {value}")
        require(value.get("pending_before") is True, f"writer staging was not pending: {value}")
        require(value.get("forget_before") is False, f"writer job forgotten before cleanup: {value}")
        require(value.get("pending_after") is False, f"writer evidence did not settle: {value}")
        require(value.get("forget_after") is True, f"writer job not forgettable after cleanup: {value}")
    elif scenario == "edit_replay":
        require(value.get("first_ok") is True and value.get("replay_ok") is True,
                f"edit replay failed: {value}")
        require(value.get("first_calls") == 1 and value.get("replay_calls") == 0,
                f"same ID dispatched twice: {value}")
        require(value.get("same") is True, f"same-ID replay changed the outcome: {value}")
    elif scenario == "edit_retention":
        require(value.get("journal_fields") is True,
                f"actual handler did not journal terminal retention metadata: {value}")
        require(value.get("early_ok") is True and value.get("late_ok") is True,
                f"retention maintenance admission failed: {value}")
        require(value.get("early_started") is True and value.get("early_outcome") is True,
                f"terminal pair pruned before the documented window: {value}")
        require(value.get("late_started") is False and value.get("late_outcome") is False,
                f"expired terminal pair was not pruned before admission: {value}")
        require(value.get("startup_changed_generation") is True,
                f"startup pruning did not load a fresh generation: {value}")
        require(value.get("startup_started") is False and value.get("startup_outcome") is False,
                f"startup did not prune an expired terminal pair: {value}")
    elif scenario == "edit_count_admission":
        require(value.get("accepted", 0) > 0, f"no edit was admitted: {value}")
        require(value.get("refused") is True, f"journal admission never refused: {value}")
        require(value.get("refused_calls") == 0,
                f"refused edit dispatched before admission: {value}")
    elif scenario == "edit_byte_admission":
        require(value.get("refused") is True, f"byte reservation never refused: {value}")
        require(value.get("refused_calls") == 0,
                f"byte reservation was checked after dispatch: {value}")
    elif scenario == "edit_pinned_malformed":
        require(value.get("refused") is True, f"malformed pinned journal did not refuse admission: {value}")
        require(value.get("dispatch_calls") == 0,
                f"malformed pinned edit was dispatched before admission: {value}")
    elif scenario == "edit_unresolved_live":
        require(value.get("ok") is True, f"edit admission failed with pinned records: {value}")
        require(value.get("unresolved_started") is True, f"unresolved started record was pruned: {value}")
        require(value.get("live_started") is True and value.get("live_outcome") is True,
                f"live journal pair was pruned: {value}")
    elif scenario == "edit_foreign_terminal":
        require(value.get("foreign_started") is True and value.get("foreign_outcome") is True,
                f"foreign journal pair was pruned without ownership proof: {value}")
    else:
        raise Failure(f"unknown scenario {scenario}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lua", help="Lua interpreter (default: LUA or PATH)")
    parser.add_argument("--driver", type=Path, default=DRIVER)
    parser.add_argument("--instance", default=INSTANCE)
    parser.add_argument("--project", default=PROJECT)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS,
                        help="run only the named scenario(s); default: all")
    parser.add_argument("--keep", action="store_true", help="keep per-scenario temp roots")
    args = parser.parse_args(argv)

    lua = lua_binary(args.lua)
    if lua is None:
        print("SKIP: no working Lua interpreter found (set LUA or --lua)", file=sys.stderr)
        return 2
    if not args.driver.is_file():
        print(f"SKIP: Lua driver not found: {args.driver}", file=sys.stderr)
        return 2

    scenarios = args.scenario or SCENARIOS
    failures = 0
    for scenario in scenarios:
        root = Path(tempfile.mkdtemp(prefix=f"mcp-reaper-retention-{scenario}-"))
        root.chmod(0o700)
        try:
            value = run_scenario(lua, scenario, root, args.instance.lower(), args.project.lower())
            if scenario == "unreadable" and value.get("unreadable_proven") is not True:
                print("SKIP unreadable: this filesystem cannot prove an unreadable directory",
                      file=sys.stderr)
                return 2
            verify(scenario, value)
            print(f"PASS {scenario}")
        except (Failure, OSError, subprocess.TimeoutExpired) as error:
            failures += 1
            print(f"FAIL {scenario}: {error}", file=sys.stderr)
        finally:
            if not args.keep:
                shutil.rmtree(root, ignore_errors=True)
            else:
                print(f"KEEP {scenario}: {root}", file=sys.stderr)
    if failures:
        print(f"{failures} job-retention scenario(s) failed", file=sys.stderr)
        return 1
    print(f"job-retention: {len(scenarios)}/{len(scenarios)} scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
