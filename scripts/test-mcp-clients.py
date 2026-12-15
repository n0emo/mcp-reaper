#!/usr/bin/env python3
"""Run two independent SDK clients against an isolated mcp-reaper stdio server.

MCP-01 requires clients from different maintained implementations. This
harness pins the official Python and TypeScript MCP SDKs, starts the real
server, and captures independent observations. It never substitutes the
repository's JSON-RPC control wrapper for either client.

A synthetic bridge mode exercises protocol behavior without REAPER. Records
from that mode use `profile_kind:"synthetic"` and `qualification:false`; they
are not native qualification. Non-synthetic runs require both stock and
extension profiles plus the actual expected extension list. Missing required
checks are recorded as blocked and exit 2; observed failures exit 1. Cancellation
and unsupported-version observations are projected from the real runner result,
never hardcoded.
"""

import argparse
import datetime
from hashlib import sha256
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/mcp-clients"
TS_FIXTURE = FIXTURES / "typescript"
PY_FIXTURE = FIXTURES / "python"
PYTHON_PIN = "1.30.0"
TYPESCRIPT_PIN = "1.32.2"
WAIT_SECONDS = 10

CHECK_OUTCOMES = ("passed", "failed", "blocked", "unsupported", "untested")
REQUIRED_CLIENTS = ("python-mcp-sdk", "typescript-mcp-sdk")
CORE_CHECKS = (
    "initialize",
    "structured_result",
    "tool_error",
    "unknown_tool",
    "unsupported_version",
    "in_flight_cancellation",
    "unknown_cancellation",
    "cooperative_job_cancellation",
    "disconnect_recovery",
)
REQUIRED_CHECKS = tuple(dict.fromkeys((*CORE_CHECKS, "extension_presence", "extension_absence")))
PROFILE_CHECKS = {
    "stock": frozenset((*CORE_CHECKS, "extension_absence")),
    "extensions": frozenset((*CORE_CHECKS, "extension_presence")),
}
# A synthetic protocol run cannot exercise jobs or a real extension profile.
SYNTHETIC_REQUIRED_CHECKS = frozenset(
    name for name in CORE_CHECKS if name != "cooperative_job_cancellation"
)


def fail(message):
    print(message, file=sys.stderr)


def prerequisite(message):
    fail("BLOCKED: " + message)


def load_common():
    spec = importlib.util.spec_from_file_location(
        "reaper_test_common", ROOT / "scripts/test-reaper.py"
    )
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    return common


def load_runtime():
    spec = importlib.util.spec_from_file_location(
        "mcp_reaper_runtime_test", ROOT / "scripts/test-runtime.py"
    )
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    return runtime


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def host_target():
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Linux":
        return "aarch64-unknown-linux-gnu" if machine in {"aarch64", "arm64"} else "x86_64-unknown-linux-gnu"
    if system == "Windows":
        return "aarch64-pc-windows-msvc" if machine in {"arm64", "aarch64"} else "x86_64-pc-windows-msvc"
    if system == "Darwin" and machine in {"arm64", "aarch64"}:
        return "aarch64-apple-darwin"
    return None


def digest(path, base):
    path = Path(path)
    content = path.read_bytes()
    try:
        published = str(path.resolve().relative_to(Path(base).resolve()))
    except ValueError:
        published = path.name
    return {"path": published, "bytes": len(content), "sha256": sha256(content).hexdigest()}


def check_python_client(executable):
    code = (
        "import importlib.metadata, json, sys\n"
        "print(json.dumps({'version': importlib.metadata.version('mcp'),"
        " 'python': list(sys.version_info[:3])}))\n"
    )
    try:
        output = subprocess.run(
            [executable, "-c", code],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout
        identity = json.loads(output)
        version = identity["version"]
    except Exception as error:
        return None, (
            f"pinned Python MCP client mcp=={PYTHON_PIN} is not importable by "
            f"{executable}: {error}\n"
            f"  python3 -m venv .venv-mcp-clients\n"
            f"  .venv-mcp-clients/bin/pip install -r {PY_FIXTURE / 'requirements.lock'}"
        )
    if tuple(identity["python"][:2]) < (3, 10):
        return None, (
            f"Python runtime {identity['python']} is below the MCP-01 floor 3.10 "
            f"recorded in {FIXTURES / 'runtime.lock'}."
        )
    if version != PYTHON_PIN:
        return None, (
            f"Python MCP client version is {version}; MCP-01 pins {PYTHON_PIN} "
            f"in {PY_FIXTURE / 'requirements.lock'}."
        )
    return version, None


def check_typescript_client(node, package_dir):
    package = package_dir / "node_modules/@modelcontextprotocol/sdk/package.json"
    if not node:
        return None, "Node.js is not on PATH or was not supplied with --node."
    if not package.is_file():
        return None, (
            f"pinned TypeScript MCP client @modelcontextprotocol/sdk@{TYPESCRIPT_PIN} "
            f"is not installed under {package_dir}.\n"
            f"  npm ci --prefix {TS_FIXTURE}"
        )
    version = json.loads(package.read_text(encoding="utf-8"))["version"]
    if version != TYPESCRIPT_PIN:
        return None, (
            f"TypeScript MCP client version is {version}; MCP-01 pins "
            f"{TYPESCRIPT_PIN} in {TS_FIXTURE / 'package.json'}."
        )
    try:
        runtime = subprocess.run(
            [node, "--version"], check=True, capture_output=True, text=True, timeout=20
        ).stdout.strip()
    except Exception as error:
        return None, f"Node.js could not be executed: {error}"
    major = runtime.lstrip("v").split(".", 1)[0]
    if not major.isdigit() or int(major) < 18:
        return None, (
            f"Node.js runtime {runtime} is below the MCP-01 floor 18 "
            f"recorded in {FIXTURES / 'runtime.lock'}."
        )
    return version, None


class SyntheticBridge:
    """Small file-spool responder for protocol-only MCP-01 runs."""

    def __init__(self, spool, execute_delay_seconds):
        self.spool = spool
        self.execute_delay_seconds = execute_delay_seconds
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        if os.name == "nt":
            # Python's 0700 directory also grants Administrators access.
            installer = load_runtime()._module(ROOT / "scripts/install-bridge.py", "sdk_installer")
            installer._windows_filesystem().mkdir_private(self.spool)
        else:
            self.spool.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)

    def run(self):
        while not self.stop.is_set():
            try:
                entries = list(self.spool.iterdir())
            except OSError:
                time.sleep(0.01)
                continue
            handled = False
            for entry in entries:
                if entry.suffix not in {".req", ".run"}:
                    continue
                try:
                    self.reply(entry)
                    handled = True
                except OSError:
                    pass
            if not handled:
                time.sleep(0.01)

    def reply(self, request_path):
        body = request_path.read_text(encoding="utf-8")
        if body.startswith("execution_json\n"):
            if self.execute_delay_seconds:
                time.sleep(self.execute_delay_seconds)
            response = json.dumps(
                {
                    "status": "ok",
                    "started": True,
                    "values": [],
                    "log": "",
                    "log_truncated": False,
                    "revision": "synthetic-revision",
                }
            )
        elif body.rstrip("\n") == "get_project_name":
            response = "synthetic.rpp\n"
        elif body.startswith("inspect_tracks\n"):
            response = json.dumps(
                {"tracks": [], "total": 0, "revision": "synthetic-revision"}
            )
        else:
            response = json.dumps({"status": "ok", "synthetic": True})
        claimed = request_path.with_suffix(".run")
        if request_path.suffix == ".req":
            try:
                request_path.rename(claimed)
            except OSError:
                return
        reply = claimed.with_suffix(".reply")
        # The production bridge reads an exact LF-framed status line.  Text mode
        # would expand that line to CRLF on Windows and make the synthetic
        # server disagree with the real Lua wire contract.
        reply.write_bytes(b"ok\n" + response.encode("utf-8"))
        reply.replace(claimed.with_suffix(".res"))


def runner_commands(args, spool, cancel_tool, cancel_arguments, job_cancellation, extension_search, output, label):
    python = [
        args.python,
        str(PY_FIXTURE / "runner.py"),
        "--server-binary", str(args.binary),
        "--bridge-dir", str(spool),
        "--cancel-tool", cancel_tool,
        "--cancel-arguments", json.dumps(cancel_arguments),
        "--cancel-after-ms", str(args.cancel_after_ms),
        "--ping-timeout-ms", str(args.ping_timeout_ms),
        "--output", str(output / f"{label}-python.json"),
    ]
    typescript = [
        args.node,
        str(args.ts_client_dir / "runner.mjs"),
        "--server-binary", str(args.binary),
        "--bridge-dir", str(spool),
        "--cancel-tool", cancel_tool,
        "--cancel-arguments", json.dumps(cancel_arguments),
        "--cancel-after-ms", str(args.cancel_after_ms),
        "--ping-timeout-ms", str(args.ping_timeout_ms),
        "--output", str(output / f"{label}-typescript.json"),
    ]
    if job_cancellation:
        python.append("--job-cancellation")
        typescript.append("--job-cancellation")
    if extension_search:
        python.append("--extension-search")
        typescript.append("--extension-search")
    return [("python", python), ("typescript", typescript)]


def blocked(detail):
    return {"outcome": "blocked", "detail": str(detail)[:1024] or "Observation was blocked."}


def map_check(raw, transcript_path, base, default_outcome="failed"):
    """Project one runner observation without inventing a passing result.

    A runner must return ``ok`` or an explicit ``outcome``. Passed/failed checks
    require the transcript that the record schema mandates. A missing or
    malformed observation becomes ``blocked`` so a non-synthetic run cannot
    silently qualify.
    """
    if not isinstance(raw, dict):
        return blocked("No observation was recorded.")
    outcome = raw.get("outcome")
    if outcome not in CHECK_OUTCOMES:
        ok = raw.get("ok")
        if ok is True:
            outcome = "passed"
        elif ok is False:
            outcome = default_outcome
        else:
            outcome = "blocked"
    detail = str(raw.get("detail") or "").strip()[:1024] or "No detail supplied."
    if outcome in {"passed", "failed"}:
        if not transcript_path or not Path(transcript_path).is_file():
            return blocked(f"{detail} (required transcript is missing)")
        return {
            "outcome": outcome,
            "detail": detail,
            "transcript": digest(transcript_path, base),
        }
    return {"outcome": outcome, "detail": detail}


def cancellation_check(raw, transcript_path, base):
    """Map the measured in-flight cancellation result.

    The current server is unsupported, but that is a runner observation, not a
    constant. If a client genuinely observes success (``ok: true``) the record
    is passed; an unexplained false value is failed, not hidden as unsupported.
    """
    if not isinstance(raw, dict):
        return blocked("No in-flight cancellation observation was recorded.")
    detail = str(raw.get("detail") or "").strip()[:1024] or "No detail supplied."
    outcome = raw.get("outcome")
    if outcome not in CHECK_OUTCOMES:
        if raw.get("ok") is True:
            outcome = "passed"
        elif raw.get("ok") is False:
            lowered = detail.lower()
            if raw.get("supported") is False or "unsupported" in lowered or "not supported" in lowered:
                outcome = "unsupported"
            else:
                outcome = "failed"
        else:
            outcome = "blocked"
    projected = map_check({**raw, "outcome": outcome, "detail": detail}, transcript_path, base)
    return projected


OBSERVER_NAMES = {"python-sdk-read-stream", "typescript-sdk-transport"}


def valid_inbound_observation(value):
    if not isinstance(value, dict):
        return False
    required = (
        "observer",
        "reply_observed",
        "observed_responses",
        "unmatched_responses",
        "probe_windows",
        "responses_complete",
        "reply_ids",
        "unmatched_ids",
        "quiescence",
    )
    if any(key not in value for key in required):
        return False
    if value["observer"] not in OBSERVER_NAMES:
        return False
    if not isinstance(value["reply_observed"], bool):
        return False
    if not isinstance(value["responses_complete"], bool):
        return False
    for key in ("observed_responses", "unmatched_responses", "probe_windows"):
        if (
            not isinstance(value[key], int)
            or isinstance(value[key], bool)
            or value[key] < 0
        ):
            return False
    if value["probe_windows"] < 0:
        return False
    for key in ("reply_ids", "unmatched_ids"):
        if not isinstance(value[key], list):
            return False
        if any(
            not isinstance(item, (int, str)) or isinstance(item, bool)
            for item in value[key]
        ):
            return False
    if value["reply_observed"] != bool(value["reply_ids"]):
        return False
    expected_complete = (
        value["probe_windows"] >= 1
        and value["observed_responses"] >= value["probe_windows"]
    )
    if value["responses_complete"] != expected_complete:
        return False
    if value["unmatched_responses"] != len(value["unmatched_ids"]):
        return False
    quiescence = value.get("quiescence")
    if not isinstance(quiescence, dict):
        return False
    quiescence_fields = (
        "barrier_id",
        "prior_ids",
        "pending_prior_ids",
        "late_prior_ids",
        "barrier_elapsed_ms",
        "barrier_pending",
        "error",
        "complete",
    )
    if any(key not in quiescence for key in quiescence_fields):
        return False
    if not isinstance(quiescence["barrier_id"], (int, str)) or isinstance(
        quiescence["barrier_id"], bool
    ):
        return False
    for key in ("prior_ids", "pending_prior_ids", "late_prior_ids"):
        if not isinstance(quiescence[key], list):
            return False
        if any(
            not isinstance(item, (int, str)) or isinstance(item, bool)
            for item in quiescence[key]
        ):
            return False
    if (
        not isinstance(quiescence["barrier_elapsed_ms"], int)
        or isinstance(quiescence["barrier_elapsed_ms"], bool)
        or quiescence["barrier_elapsed_ms"] < 0
    ):
        return False
    if not isinstance(quiescence["barrier_pending"], bool):
        return False
    if not isinstance(quiescence["complete"], bool):
        return False
    error = quiescence["error"]
    if error is not None and (not isinstance(error, str) or not error):
        return False
    if quiescence["complete"]:
        if (
            quiescence["pending_prior_ids"]
            or quiescence["late_prior_ids"]
            or quiescence["barrier_pending"]
            or error is not None
        ):
            return False
    return True


def unknown_cancellation_check(raw, transcript_path, base):
    """Project unknown-cancellation outcomes with measured inbound proof."""
    if not isinstance(raw, dict):
        return blocked("No unknown-cancellation observation was recorded.")
    proof = raw.get("observation")
    if not valid_inbound_observation(proof):
        return blocked(
            "Unknown-cancellation inbound observation proof is missing or malformed."
        )
    quiescence = proof["quiescence"]
    if not quiescence["complete"]:
        detail = (
            "Quiescence barrier was incomplete before the unknown-cancellation window: "
            f"pending={quiescence['pending_prior_ids']} "
            f"late={quiescence['late_prior_ids']} "
            f"barrier_pending={quiescence['barrier_pending']} "
            f"error={quiescence['error']}"
        )[:1024]
        projected = blocked(detail)
        projected["observation"] = proof
        return projected
    outcome = raw.get("outcome")
    if outcome not in CHECK_OUTCOMES:
        if raw.get("ok") is True:
            outcome = "passed"
        elif raw.get("ok") is False:
            outcome = "failed"
        else:
            outcome = "blocked"
    detail = str(raw.get("detail") or "").strip()[:1024] or "No detail supplied."
    if proof["reply_observed"]:
        outcome = "failed"
        detail = (
            detail
            + f" inbound reply observed for test ID(s) {proof['reply_ids']}"
        )[:1024]
    elif proof["unmatched_responses"] > 0:
        outcome = "failed"
        detail = (
            detail
            + f" unmatched inbound response ID(s) {proof['unmatched_ids']}"
        )[:1024]
    elif outcome == "passed" and (
        not proof["responses_complete"]
        or proof["observed_responses"] < proof["probe_windows"]
    ):
        outcome = "blocked"
        detail = (
            detail
            + f" observer saw {proof['observed_responses']} responses for "
            f"{proof['probe_windows']} probe window(s)"
        )[:1024]
    projected = map_check(
        {**raw, "outcome": outcome, "detail": detail}, transcript_path, base
    )
    projected["observation"] = proof
    return projected


def cooperative_job_check(raw, transcript_path, base):
    if not isinstance(raw, dict):
        return blocked("No cooperative job cancellation observation was recorded.")
    if raw.get("ok") is False and raw.get("outcome") not in CHECK_OUTCOMES:
        detail = str(raw.get("detail") or "")
        if any(word in detail for word in ("not requested", "not registered", "No live", "No project")):
            return blocked(detail or "Cooperative job cancellation was not available.")
    return map_check(raw, transcript_path, base, default_outcome="failed")


def extension_names(result):
    """Return observed extension names, or None for incomplete inventory evidence."""
    if not isinstance(result, dict):
        return None
    entries = result.get("entries")
    total = result.get("total")
    if not isinstance(entries, list) or type(total) is not int or total != len(entries):
        return None
    found = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        names = (entry.get("id"), entry.get("name"))
        installed, available = entry.get("installed"), entry.get("available")
        if (not all(isinstance(name, str) and name.strip() for name in names)
                or type(installed) is not bool or type(available) is not bool):
            return None
        if installed or available:
            found.update(name.strip().lower() for name in names)
    return found


def expected_extensions(args):
    values = getattr(args, "expected_extension", ()) or ()
    return {value.strip().lower() for value in values if isinstance(value, str) and value.strip()}


def extension_checks(extension, expected, stock, transcript_path, base, *, synthetic=False):
    """Project stock absence and extension presence without vacuous passes."""
    checks = {}
    if synthetic:
        checks["extension_absence"] = blocked("Synthetic mode does not observe an extension profile.")
        checks["extension_presence"] = blocked("Synthetic mode does not observe an extension profile.")
        return checks
    if not expected:
        detail = "No expected extension list was supplied; absence/presence cannot pass."
        checks["extension_absence"] = blocked(detail)
        checks["extension_presence"] = blocked(detail)
        return checks
    present = extension_names(extension)
    unavailable = ("Extension inventory was not sampled for this profile." if extension is None
                   else "Extension inventory was incomplete or malformed.")
    if stock:
        if present is None:
            checks["extension_absence"] = blocked(unavailable)
        else:
            missed = expected & present
            checks["extension_absence"] = map_check(
                {
                    "outcome": "failed" if missed else "passed",
                    "detail": (
                        "stock profile unexpectedly exposed: " + ", ".join(sorted(missed))
                        if missed
                        else "stock profile did not expose the supplied extension"
                    ),
                },
                transcript_path,
                base,
            )
        checks["extension_presence"] = blocked("Presence requires the extension profile, not this stock profile.")
    else:
        if present is None:
            checks["extension_presence"] = blocked(unavailable)
        else:
            missing = expected - present
            checks["extension_presence"] = map_check(
                {
                    "outcome": "failed" if missing else "passed",
                    "detail": (
                        "extension profile did not expose: " + ", ".join(sorted(missing))
                        if missing
                        else "extension profile exposed every supplied extension"
                    ),
                },
                transcript_path,
                base,
            )
        checks["extension_absence"] = blocked(
            "Absence requires the stock profile, not this extension profile."
        )
    return checks


def write_record(record, output_directory, label):
    documents = output_directory / "clients"
    documents.mkdir(parents=True, exist_ok=True)
    path = documents / f"{label}.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def record_for(
    result,
    args,
    profile_id,
    transcript_path,
    stock,
    base,
    *,
    synthetic=False,
    profile_kind=None,
    expected=None,
):
    """Project one real runner result into the client-run record contract.

    No check is dropped. Missing observations become ``blocked``. Synthetic
    records are always marked ``profile_kind:"synthetic"`` and never qualify.
    """
    result = result if isinstance(result, dict) else {}
    raw_checks = result.get("checks") if isinstance(result.get("checks"), dict) else {}
    expected = expected_extensions(args) if expected is None else {
        value.strip().lower() for value in expected if isinstance(value, str) and value.strip()
    }
    checks = extension_checks(
        raw_checks.get("extension_search"),
        expected,
        stock,
        transcript_path,
        base,
        synthetic=synthetic,
    )
    checks["initialize"] = map_check(raw_checks.get("initialize"), transcript_path, base)
    checks["structured_result"] = map_check(raw_checks.get("structured_result"), transcript_path, base)
    checks["tool_error"] = map_check(raw_checks.get("tool_error"), transcript_path, base)
    checks["unknown_tool"] = map_check(raw_checks.get("unknown_tool"), transcript_path, base)
    checks["unsupported_version"] = map_check(
        raw_checks.get("unsupported_version"), transcript_path, base
    )
    checks["in_flight_cancellation"] = cancellation_check(
        raw_checks.get("in_flight_cancellation"), transcript_path, base
    )
    checks["unknown_cancellation"] = unknown_cancellation_check(
        raw_checks.get("unknown_cancellation"), transcript_path, base
    )
    checks["cooperative_job_cancellation"] = cooperative_job_check(
        raw_checks.get("cooperative_job_cancellation"), transcript_path, base
    )
    checks["disconnect_recovery"] = map_check(
        raw_checks.get("disconnect_recovery"), transcript_path, base
    )

    negotiated_after = raw_checks.get("negotiated_after_unsupported")
    if negotiated_after is None:
        negotiated_after = result.get("negotiated_after_unsupported")
    if not isinstance(negotiated_after, str) or not negotiated_after:
        negotiated_after = None
    if checks["unsupported_version"]["outcome"] == "passed" and negotiated_after is None:
        checks["unsupported_version"] = blocked(
            "Unsupported-version negotiation passed without reporting the accepted protocol."
        )
    negotiated = result.get("negotiated_protocol")
    if not isinstance(negotiated, str) or not negotiated:
        negotiated = None
    if checks["initialize"]["outcome"] == "passed" and negotiated is None:
        checks["initialize"] = blocked(
            "Initialization passed without reporting the negotiated protocol."
        )

    kind = "synthetic" if synthetic else (
        profile_kind or ("stock" if stock else "extensions")
    )
    return {
        "schema_version": 1,
        "client": str(result.get("client") or "unknown"),
        "client_version": str(result.get("client_version") or "unknown"),
        "implementation": str(result.get("implementation") or "unknown"),
        "target": host_target() or "x86_64-unknown-linux-gnu",
        "profile_id": profile_id,
        "profile_kind": kind,
        "qualification": False,
        "observed_utc": utc_now(),
        "requested_protocol": str(result.get("requested_protocol") or "unknown"),
        "negotiated_protocol": negotiated,
        "negotiated_after_unsupported": negotiated_after,
        "transport": "stdio",
        "checks": checks,
    }


def _check_outcomes(record):
    return {
        name: check.get("outcome")
        for name, check in (record.get("checks") or {}).items()
        if isinstance(check, dict)
    }


def record_exit_code(records, *, synthetic=False, runner_failures=False):
    """Map projected records to the MCP-01 exit-code contract.

    failed => 1 (even alongside blocked evidence), missing/blocked required
    evidence => 2 for native runs, and synthetic runs only pass when their
    protocol-core checks were actually observed.
    """
    if runner_failures:
        return 1
    if not records:
        return 2
    for record in records:
        if "failed" in _check_outcomes(record).values():
            return 1
    for record in records:
        cancellation = (record.get("checks") or {}).get("unknown_cancellation")
        if not isinstance(cancellation, dict) or cancellation.get("outcome") != "passed":
            continue
        proof = cancellation.get("observation")
        if not valid_inbound_observation(proof):
            return 2
        quiescence = proof["quiescence"]
        if not quiescence["complete"]:
            return 2
        if proof["reply_observed"] or proof["unmatched_responses"]:
            return 1
        if not proof["responses_complete"] or proof["probe_windows"] < 1:
            return 2
    clients = {}
    for record in records:
        clients.setdefault(record.get("client"), set()).add(record.get("profile_kind"))
    if not set(REQUIRED_CLIENTS).issubset(clients):
        return 2
    if synthetic:
        if any(record.get("profile_kind") != "synthetic" for record in records):
            return 2
        for record in records:
            outcomes = _check_outcomes(record)
            for name in SYNTHETIC_REQUIRED_CHECKS:
                if outcomes.get(name) not in {"passed", "unsupported"}:
                    return 2
        return 0
    for kinds in clients.values():
        if not {"stock", "extensions"}.issubset(kinds):
            return 2
    for record in records:
        required = PROFILE_CHECKS.get(record.get("profile_kind"))
        if required is None:
            return 2
        outcomes = _check_outcomes(record)
        if any(outcomes.get(name) in {"blocked", "untested", None} for name in required):
            return 2
        if any(outcome not in CHECK_OUTCOMES for outcome in outcomes.values()):
            return 2
    return 0


def run_qualified(records, *, synthetic=False):
    """True only for a complete native stock+extension observation.

    ``unsupported`` is a valid recorded limitation but cannot become a full
    qualification claim. Synthetic records are never qualification.
    """
    if synthetic or not records or record_exit_code(records, synthetic=False) != 0:
        return False
    for record in records:
        required = PROFILE_CHECKS.get(record.get("profile_kind"))
        if required is None:
            return False
        outcomes = _check_outcomes(record)
        if any(outcomes.get(name) != "passed" for name in required):
            return False
    return True


def run_runners(args, spool, cancel, job_cancellation, extension_search, output, label):
    results = {}
    failures = []
    runs = runner_commands(
        args, spool, cancel["tool"], cancel["arguments"], job_cancellation, extension_search,
        output, label,
    )
    for name, command in runs:
        output_path = output / f"{label}-{name}.json"
        try:
            process = subprocess.run(
                command, check=False, capture_output=True, text=True, timeout=120
            )
        except subprocess.TimeoutExpired:
            failures.append(f"{label}: {name} client timed out")
            continue
        if process.returncode != 0:
            failures.append(
                f"{label}: {name} client exited {process.returncode}: "
                f"{(process.stderr or process.stdout).strip()[:1200]}"
            )
            continue
        results[name] = json.loads(output_path.read_text(encoding="utf-8"))
    return results, failures


def print_result(label, client, result):
    checks = result["checks"]
    passed = sum(1 for check in checks.values() if check["outcome"] == "passed")
    blocked_count = sum(1 for check in checks.values() if check["outcome"] == "blocked")
    unsupported_count = sum(1 for check in checks.values() if check["outcome"] == "unsupported")
    failed = [name for name, check in checks.items() if check["outcome"] == "failed"]
    print(
        f"{label} {client}: {passed} passed, {blocked_count} blocked, "
        f"{unsupported_count} unsupported, {len(failed)} failed"
    )
    for name in failed:
        print(f"  FAILED {name}: {checks[name]['detail']}")


def native_profile(args, scratch, spool, plugins, profile_id, output):
    common = load_common()
    runtime = load_runtime()
    with runtime.start_host(args.reaper, scratch, spool, plugins) as (_, _):
        with runtime.client(args.binary, spool) as control:
            instance = runtime.until(lambda: runtime.only_instance(control))
            projects = runtime.projects(control, {"instance_id": instance["instance_id"]})
            if not projects:
                raise RuntimeError("No project is available in the isolated REAPER profile.")
            print(
                f"{profile_id}: instance {instance['instance_id']}, "
                f"project {projects[0]['project_id']}"
            )
        cancel = {
            "tool": "execute_lua",
            "arguments": {
                "source": "local t = os.clock(); while os.clock() - t < 1 do end return 'finished'",
                "instruction_limit": 50000000,
            },
        }
        return run_runners(
            args,
            spool,
            cancel,
            job_cancellation=True,
            extension_search=True,
            output=output,
            label=profile_id,
        )


def synthetic_profile(args, scratch, output):
    spool = scratch / "spool"
    bridge = SyntheticBridge(spool, args.cancel_after_ms / 1000 + 0.5)
    bridge.start()
    try:
        cancel = {
            "tool": "execute_lua",
            "arguments": {"source": "return 'synthetic'"},
        }
        return run_runners(
            args,
            spool,
            cancel,
            job_cancellation=False,
            extension_search=False,
            output=output,
            label="synthetic",
        )
    finally:
        bridge.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    parser.add_argument("--python", default=os.environ.get("MCP_REAPER_PYTHON_CLIENT", sys.executable))
    parser.add_argument("--node", default=os.environ.get("MCP_REAPER_NODE_CLIENT", shutil.which("node")))
    parser.add_argument("--ts-client-dir", type=Path, default=TS_FIXTURE)
    parser.add_argument("--extension-plugin", type=Path, action="append", default=[])
    parser.add_argument("--expected-extension", action="append", default=[])
    parser.add_argument("--synthetic", action="store_true",
                        help="Protocol-only run; never native qualification.")
    parser.add_argument("--evidence-dir", type=Path,
                        default=Path(os.environ.get("MCP_REAPER_EVIDENCE_DIR", ROOT / "dist/mcp-clients")))
    parser.add_argument("--cancel-after-ms", type=int, default=150)
    parser.add_argument("--ping-timeout-ms", type=int, default=400)
    args = parser.parse_args()

    if not args.binary.is_file():
        prerequisite(
            f"release server {args.binary} is missing. Run cargo build --locked --release."
        )
        return 2
    python_version, python_error = check_python_client(args.python)
    typescript_version, typescript_error = check_typescript_client(args.node, args.ts_client_dir)
    missing = [message for message in (python_error, typescript_error) if message]
    if missing:
        for message in missing:
            prerequisite(message)
        return 2
    print(f"Python client mcp {python_version}; TypeScript client {typescript_version}")

    expected = expected_extensions(args)
    if not args.synthetic:
        if not args.extension_plugin:
            prerequisite(
                "Non-synthetic MCP-01 requires an extension profile: supply at least one "
                "--extension-plugin."
            )
            return 2
        if not expected:
            prerequisite(
                "Non-synthetic MCP-01 requires the actual extension identity list: supply "
                "at least one non-empty --expected-extension."
            )
            return 2
        if not all(path.is_file() for path in args.extension_plugin):
            prerequisite("Every --extension-plugin path must name an installed library.")
            return 2
        reaper = shutil.which(args.reaper)
        if reaper is None:
            prerequisite(
                f"REAPER executable {args.reaper!r} was not found. Supply --reaper or "
                "set REAPER_EXE, or use --synthetic for protocol-only observations."
            )
            return 2
        args.reaper = reaper

    output = args.evidence_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    failures = []
    records_to_write = []
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-mcp01-") as temporary:
        scratch = Path(temporary)
        if args.synthetic:
            print("SYNTHETIC MODE: protocol observations only; qualification is false.")
            try:
                results, problems = synthetic_profile(args, scratch, output)
            except Exception as error:
                prerequisite(f"synthetic profile failed: {error}")
                return 2
            failures.extend(problems)
            for name, result in results.items():
                transcript = output / f"synthetic-{name}.transcript.json"
                transcript.write_text(
                    json.dumps(result["transcript"], indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                record = record_for(
                    result,
                    args,
                    "synthetic-offline",
                    transcript,
                    stock=True,
                    base=output,
                    synthetic=True,
                    profile_kind="synthetic",
                    expected=[],
                )
                records_to_write.append((record, f"synthetic-{name}"))
        else:
            profiles = [("stock", [], True), ("extensions", args.extension_plugin, False)]
            base_profile_id = os.environ.get("MCP_REAPER_PROFILE_ID")
            for name, plugins, stock in profiles:
                profile_id = (
                    f"{base_profile_id}-{name}" if base_profile_id else f"unnamed-native-{name}"
                )
                try:
                    results, problems = native_profile(
                        args,
                        scratch / name,
                        scratch / f"{name}-spool",
                        plugins,
                        profile_id,
                        output,
                    )
                except Exception as error:
                    prerequisite(f"{name} native profile failed: {error}")
                    return 2
                failures.extend(problems)
                for client, result in results.items():
                    transcript = output / f"{profile_id}-{client}.transcript.json"
                    transcript.write_text(
                        json.dumps(result["transcript"], indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    record = record_for(
                        result,
                        args,
                        profile_id,
                        transcript,
                        stock=stock,
                        base=output,
                        synthetic=False,
                        profile_kind=name,
                        expected=expected,
                    )
                    records_to_write.append((record, f"{profile_id}-{client}"))

    records = [record for record, _label in records_to_write]
    code = record_exit_code(
        records, synthetic=args.synthetic, runner_failures=bool(failures)
    )
    qualified = run_qualified(records, synthetic=args.synthetic)
    for record, label in records_to_write:
        record["qualification"] = qualified
        write_record(record, output, label)
        print_result(record["profile_id"], record["client"], record)

    for failure in failures:
        fail("FAILED: " + failure)
    for record in records:
        for name, check in record["checks"].items():
            if check["outcome"] == "failed":
                fail(f"FAILED: {record['profile_id']} {record['client']} {name}: {check['detail']}")
    if code == 2:
        for record in records:
            required = (
                SYNTHETIC_REQUIRED_CHECKS
                if args.synthetic
                else PROFILE_CHECKS.get(record.get("profile_kind"), ())
            )
            for name in sorted(required):
                outcome = record["checks"].get(name, {}).get("outcome")
                if outcome in {"blocked", "untested", None}:
                    fail(f"BLOCKED: {record['profile_id']} {record['client']} {name}")
            if args.synthetic is False:
                required_profiles = {"stock", "extensions"}
                present = {
                    item.get("profile_kind")
                    for item in records
                    if item.get("client") == record.get("client")
                }
                missing = required_profiles - present
                if missing:
                    fail(
                        f"BLOCKED: {record.get('client')} missing profile(s): "
                        + ", ".join(sorted(missing))
                    )
    if args.synthetic:
        print("SYNTHETIC PARTIAL REPORT: qualification=false; protocol observations only.")
    elif qualified:
        print("Native qualification: true.")
    else:
        print("Native qualification: false (partial, blocked, or unsupported evidence).")
    if code == 0:
        print(f"Wrote {len(records)} independent client records to {output}.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
