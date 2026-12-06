#!/usr/bin/env python3
"""Independent low-level cancellation-observation regression.

This test owns no production runner. It imports the actual Python SDK
``observer.py`` from tests/fixtures/mcp-clients/python and injects real
``mcp.types`` JSON-RPC response/error messages through the actual
``ObservedReadStream`` inbound hook. It never launches REAPER, the MCP server,
a native setter or a network client.

The current TypeScript runner has no observer module yet. When the owner
publishes the concrete observer function schema, this CLI is the place to wire
the equivalent low-level TS observations. Until then the run is blocked with an
explicit interface gap rather than passing on a hardcoded boolean.

Exit codes: 0 all instrumentation regressions passed, 1 an observation
mismatch/failure was measured, 2 missing pinned interpreter/runner/
instrumentation interface (native qualification never claimed).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "mcp-cancellation-observation"
CASES_PATH = FIXTURE / "cases.json"
PY_OBSERVER = ROOT / "tests" / "fixtures" / "mcp-clients" / "python" / "observer.py"
PY_RUNNER = ROOT / "tests" / "fixtures" / "mcp-clients" / "python" / "runner.py"
TS_RUNNER = ROOT / "tests" / "fixtures" / "mcp-clients" / "typescript" / "runner.mjs"
TS_FIXTURE = ROOT / "tests" / "fixtures" / "mcp-clients" / "typescript"
TS_OBSERVER = TS_FIXTURE / "observer.mjs"
TS_PROBE = FIXTURE / "ts_observer_probe.mjs"
TS_BARRIER_PROBE = FIXTURE / "ts_barrier_probe.mjs"
BARRIER_CASES = FIXTURE / "barrier_cases.json"
FAKE_SERVER = FIXTURE / "fake_mcp_stdio.py"
PY_PIN = "1.30.0"
TS_PIN = "1.32.2"


def mcp_version():
    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def check_python_version(candidate):
    code = "import importlib.metadata; print(importlib.metadata.version('mcp'))"
    try:
        completed = subprocess.run(
            [str(candidate), "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def ensure_pinned_interpreter():
    if mcp_version() == PY_PIN:
        return None
    candidates = []
    configured = os.environ.get("MCP_CLIENTS_PYTHON")
    if configured:
        candidates.append(Path(configured))
    candidates.extend([
        ROOT / ".venv-mcp-clients" / "bin" / "python",
        Path(tempfile.gettempdir()) / "opencode" / "mcp-clients-venv" / "bin" / "python",
    ])
    for candidate in candidates:
        if candidate.is_file() and check_python_version(candidate) == PY_PIN:
            if Path(sys.executable).absolute() == candidate.absolute():
                break
            os.execv(str(candidate), [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]])
    return (
        f"pinned Python MCP client mcp=={PY_PIN} is not importable by "
        f"{sys.executable}; set MCP_CLIENTS_PYTHON or install the task venv. "
        "No global install or network fallback is attempted."
    )


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_observer():
    return load_module(PY_OBSERVER, "mcp_clients_python_observer")


def load_python_runner():
    python_dir = str(PY_RUNNER.parent)
    added = python_dir not in sys.path
    if added:
        sys.path.insert(0, python_dir)
    try:
        return load_module(PY_RUNNER, "mcp_clients_python_runner")
    finally:
        if added:
            sys.path.remove(python_dir)


def load_sdk_types():
    from mcp import types
    from mcp.shared.message import SessionMessage
    return types, SessionMessage


def response(types, request_id):
    return types.JSONRPCResponse(jsonrpc="2.0", id=request_id, result={})


def error_response(types, request_id):
    return types.JSONRPCError(
        jsonrpc="2.0",
        id=request_id,
        error=types.ErrorData(code=-32600, message="unsolicited cancellation response"),
    )


class FakeReadStream:
    def __init__(self, items):
        self.items = list(items)

    async def receive(self):
        if not self.items:
            raise EOFError("fixture stream exhausted")
        return self.items.pop(0)


def build_message(SessionMessage, payload):
    return SessionMessage(message=payload)


async def observe_case(observer_module, SessionMessage, types, case):
    observer = observer_module.InboundObserver(name=f"test-{case['name']}")
    observer.begin(case["test_ids"])
    for request_id in case["expected_ids"]:
        observer.expect(request_id, window=True)
    messages = []
    for event in case["events"]:
        if event["kind"] == "error":
            payload = error_response(types, event["id"])
        else:
            payload = response(types, event["id"])
        messages.append(build_message(SessionMessage, payload))
    stream = observer_module.ObservedReadStream(FakeReadStream(messages), observer)
    for expected_message in messages:
        received = await stream.receive()
        if received is not expected_message:
            return None, "ObservedReadStream changed the inbound message identity"
    proof = observer.finish()
    return proof, None


def projected_result(proof):
    observed = bool(proof.get("reply_observed"))
    unmatched = int(proof.get("unmatched_responses") or 0)
    if observed or unmatched:
        detail = (
            "an unsolicited response for a cancellation probe ID was observed"
            if observed else
            "an unmatched response was observed after the barrier"
        )
        return {
            "check_outcome": "failed",
            "qualification": False,
            "exit_code": 1,
            "detail": detail,
        }
    return {
        "check_outcome": "passed",
        "qualification": False,
        "exit_code": 0,
        "detail": "only the correlated ping response was observed in the no-reply window",
    }


def python_runner_gaps():
    gaps = []
    if not PY_RUNNER.is_file():
        return ["Python runner is missing"]
    source = PY_RUNNER.read_text(encoding="utf-8")
    if not PY_OBSERVER.is_file():
        gaps.append("Python observer.py is missing")
    if re.search(r'["\']reply_observed["\']\s*:\s*False\b', source):
        gaps.append("Python runner still hardcodes reply_observed: False")
    if source.count("InboundObserver") < 2:
        gaps.append("Python runner does not use InboundObserver")
    if source.count("ObservedReadStream") < 2:
        gaps.append("Python runner does not use ObservedReadStream")
    if not re.search(r"\.\s*(finish|proof|observe)\s*\(", source):
        gaps.append("Python runner exposes no observer finalization/proof call")
    if not re.search(r"proof\s*\[\s*['\"]reply_observed['\"]\s*\]", source):
        gaps.append("Python runner does not consume the measured reply_observed proof")
    return gaps


def ts_runner_gaps():
    gaps = []
    if not TS_RUNNER.is_file():
        return ["TypeScript runner is missing"]
    source = TS_RUNNER.read_text(encoding="utf-8")
    if not TS_OBSERVER.is_file():
        gaps.append("TypeScript observer.mjs is missing")
    if not TS_PROBE.is_file():
        gaps.append("independent TypeScript observer probe is missing")
    if re.search(r"\breply_observed\s*:\s*false\b", source):
        gaps.append("TypeScript runner still hardcodes reply_observed: false")
    if "observer" not in source.lower():
        gaps.append("TypeScript runner has no observer instrumentation reference")
    if not re.search(r"proof\.reply_observed\b", source):
        gaps.append("TypeScript runner does not consume the measured reply_observed proof")
    return gaps


def barrier_interface_gaps():
    gaps = []
    if not BARRIER_CASES.is_file():
        gaps.append("barrier fixture cases are missing")
    if not PY_OBSERVER.is_file():
        gaps.append("Python observer is missing for the barrier API")
    else:
        source = PY_OBSERVER.read_text(encoding="utf-8")
        for name in ("request_started", "request_locally_abandoned",
                     "begin_barrier", "finish_barrier"):
            if name not in source:
                gaps.append(f"Python observer lacks {name}")
        if "ObservedWriteStream" not in source:
            gaps.append("Python observer lacks ObservedWriteStream request tracking")
    if not PY_RUNNER.is_file():
        gaps.append("Python runner is missing for barrier integration")
    else:
        source = PY_RUNNER.read_text(encoding="utf-8")
        if "def quiesce_before_unknown_cancellation" not in source:
            gaps.append("Python runner has no awaited barrier/quiescence function")
        if "ObservedWriteStream" not in source:
            gaps.append("Python runner does not wrap its write stream")
        if "quiescence = await quiesce_before_unknown_cancellation" not in source:
            gaps.append("Python runner does not await the barrier before the unknown window")
        if "exercise_unknown_cancellations(\n                session, transcript, observer, quiescence" not in source \
                and "exercise_unknown_cancellations(session, transcript, observer, quiescence)" not in source:
            gaps.append("Python runner does not pass barrier proof into the unknown window")
        if 'if not quiescence.get("complete")' not in source:
            gaps.append("Python runner does not block on incomplete barrier proof")
        if re.search(r"\brequest_id\s*=\s*[56]\b", source):
            gaps.append("Python runner hardcodes retained IDs 5/6")
    if not TS_OBSERVER.is_file():
        gaps.append("TypeScript observer is missing for the barrier API")
    else:
        source = TS_OBSERVER.read_text(encoding="utf-8")
        for names in (("request_started", "requestStarted"),
                      ("request_locally_abandoned", "requestLocallyAbandoned"),
                      ("begin_barrier", "beginBarrier"),
                      ("finish_barrier", "finishBarrier")):
            if not any(name in source for name in names):
                gaps.append(f"TypeScript observer lacks {'/'.join(names)}")
        if "send" not in source or not any(name in source for name in ("requestStarted", "request_started")):
            gaps.append("TypeScript observer does not track outbound send requests")
    if not TS_BARRIER_PROBE.is_file():
        gaps.append("independent TypeScript barrier probe is missing")
    if not TS_RUNNER.is_file():
        gaps.append("TypeScript runner is missing for barrier integration")
    else:
        source = TS_RUNNER.read_text(encoding="utf-8")
        if "async function quiesceBeforeUnknownCancellation" not in source:
            gaps.append("TypeScript runner has no awaited barrier/quiescence function")
        if "const quiescence = await quiesceBeforeUnknownCancellation" not in source:
            gaps.append("TypeScript runner does not await the barrier before the unknown window")
        if "exerciseUnknownCancellations(\n    client,\n    transcript,\n    observer,\n    quiescence" not in source \
                and "exerciseUnknownCancellations(client, transcript, observer, quiescence)" not in source:
            gaps.append("TypeScript runner does not pass barrier proof into the unknown window")
        if "if (!quiescence.complete)" not in source:
            gaps.append("TypeScript runner does not block on incomplete barrier proof")
        if re.search(r"\brequestId\s*=\s*[56]\b", source):
            gaps.append("TypeScript runner hardcodes retained IDs 5/6")
    return gaps


def node_identity():
    node = shutil.which("node")
    if not node:
        return None, "Node.js is not on PATH; no global install/network fallback is attempted."
    package = TS_FIXTURE / "node_modules/@modelcontextprotocol/sdk/package.json"
    try:
        version = json.loads(package.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError) as error:
        return None, f"cannot read pinned TypeScript SDK package: {error}"
    if version != TS_PIN:
        return None, f"TypeScript SDK is {version!r}, expected {TS_PIN!r}"
    try:
        actual = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"cannot execute Node.js: {error}"
    return {"node": node, "version": actual, "sdk": version}, None


async def run_observer_cases(observer_module, SessionMessage, types, cases):
    results = []
    failures = []
    for case in cases:
        proof, problem = await observe_case(observer_module, SessionMessage, types, case)
        if problem:
            failures.append(f"{case['name']}: {problem}")
            results.append({"name": case["name"], "error": problem})
            continue
        expected = bool(case["reply_observed"])
        observed = bool(proof.get("reply_observed"))
        matched = observed == expected
        result = {
            "name": case["name"],
            "expected_reply_observed": expected,
            "proof": proof,
            "projected": projected_result(proof),
            "matched": matched,
        }
        results.append(result)
        if not matched:
            failures.append(
                f"{case['name']}: reply_observed expected {expected}, got {observed}"
            )
        if case.get("required_ping_correlated"):
            if proof.get("unmatched_responses") != 0:
                failures.append(f"{case['name']}: correlated ping became unmatched")
            if proof.get("probe_windows", 0) < 1:
                failures.append(f"{case['name']}: no required ping window was recorded")
            if proof.get("observed_responses", 0) < proof.get("probe_windows", 0):
                failures.append(f"{case['name']}: measured responses did not cover the ping window")
            if not case["expected_ids"]:
                failures.append(f"{case['name']}: case declares no correlated ping ID")
    return results, failures


async def run_multiclient_identity(observer_module, SessionMessage, types):
    first = observer_module.InboundObserver(name="client-a")
    second = observer_module.InboundObserver(name="client-b")
    first.begin({1})
    second.begin({2})
    first.expect(100, window=True)
    second.expect(100, window=True)
    message = build_message(SessionMessage, response(types, 100))
    unrelated = build_message(SessionMessage, response(types, 1))
    stream_a = observer_module.ObservedReadStream(FakeReadStream([message, unrelated]), first)
    stream_b = observer_module.ObservedReadStream(FakeReadStream([message, unrelated]), second)
    await stream_a.receive()
    await stream_a.receive()
    await stream_b.receive()
    await stream_b.receive()
    proof_a = first.finish()
    proof_b = second.finish()
    failures = []
    if proof_a.get("reply_observed") is not True:
        failures.append("multiclient_identity: matching client did not observe its reply ID")
    if proof_b.get("reply_observed") is not False:
        failures.append("multiclient_identity: other client claimed a foreign reply ID")
    if proof_b.get("unmatched_responses") != 1:
        failures.append("multiclient_identity: foreign reply was not isolated as unmatched")
    return {
        "client_a": proof_a,
        "client_b": proof_b,
    }, failures


def run_typescript_barrier(node, cases):
    if not node or not TS_OBSERVER.is_file() or not TS_BARRIER_PROBE.is_file():
        return [], ["TypeScript barrier probe is not available"]
    try:
        completed = subprocess.run(
            [node, str(TS_BARRIER_PROBE), str(BARRIER_CASES), str(TS_OBSERVER)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return [], [f"TypeScript barrier probe could not run: {error}"]
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "no output").strip()[-1024:]
        return [], [f"TypeScript barrier probe failed: {detail}"]
    try:
        report = json.loads(completed.stdout)
    except ValueError as error:
        return [], [f"TypeScript barrier probe returned invalid JSON: {error}"]
    results = []
    failures = []
    expected_by_name = {case["name"]: case for case in cases}
    outbound = report.get("outbound") or {}
    if outbound.get("result") != "sent":
        failures.append("typescript_write_tracking: instrumentTransport changed the send result")
    if outbound.get("sent") != 1 or outbound.get("same_message") is not True:
        failures.append("typescript_write_tracking: outbound message identity changed")
    pending = outbound.get("pending_request_ids") or []
    if len(pending) != 1:
        failures.append("typescript_write_tracking: outbound request ID was not tracked")
    for row in report.get("cases", []):
        name = str(row.get("name", ""))
        original = name.removeprefix("typescript:")
        case = expected_by_name.get(original, {})
        proof = row.get("quiescence") or {}
        result = {
            "name": name,
            "quiescence": proof,
            "expected_complete": bool(case.get("expected_complete")),
            "unknown_window": row.get("unknown_window"),
            "projected": row.get("projected"),
        }
        results.append(result)
        if bool(proof.get("complete")) != bool(case.get("expected_complete")):
            failures.append(
                f"{name}: barrier complete expected {case.get('expected_complete')}, "
                f"got {proof.get('complete')}"
            )
        expected_outcome = case.get("expected_outcome")
        if expected_outcome and (row.get("projected") or {}).get("check_outcome") != expected_outcome:
            failures.append(
                f"{name}: projected {(row.get('projected') or {}).get('check_outcome')!r}, "
                f"expected {expected_outcome!r}"
            )
    return results, failures


def run_actual_sdk_runners(node):
    if not FAKE_SERVER.is_file() or not PY_RUNNER.is_file() or not TS_RUNNER.is_file() or not node:
        return None, ["actual SDK runner prerequisites are unavailable"]
    failures = []
    evidence = {}
    with tempfile.TemporaryDirectory(prefix="mcp-cancel-runner-") as directory:
        root = Path(directory)
        bridge = root / "bridge"
        bridge.mkdir()
        server = root / "fake_mcp_stdio.py"
        shutil.copy2(FAKE_SERVER, server)
        server.chmod(0o700)
        commands = {
            "python": [sys.executable, str(PY_RUNNER)],
            "typescript": [node, str(TS_RUNNER)],
        }
        for label, command in commands.items():
            output = root / f"{label}.json"
            invocation = command + [
                "--server-binary", str(server),
                "--bridge-dir", str(bridge),
                "--cancel-tool", "execute_lua_typed",
                "--cancel-arguments", "{}",
                "--cancel-after-ms", "150",
                "--ping-timeout-ms", "400",
                "--output", str(output),
            ]
            try:
                completed = subprocess.run(
                    invocation, capture_output=True, text=True, timeout=60
                )
            except (OSError, subprocess.SubprocessError) as error:
                failures.append(f"{label} runner could not run: {error}")
                continue
            if completed.returncode != 0 or not output.is_file():
                detail = (completed.stderr or completed.stdout or "no output").strip()[-1024:]
                failures.append(f"{label} runner failed ({completed.returncode}): {detail}")
                continue
            try:
                result = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                failures.append(f"{label} runner output is invalid: {error}")
                continue
            check = (result.get("checks") or {}).get("unknown_cancellation") or {}
            observation = check.get("observation") or {}
            quiescence = observation.get("quiescence") or {}
            drain = next((row for row in result.get("transcript", [])
                          if row.get("kind") == "cancellation_drain"), None)
            evidence[label] = {
                "check_ok": check.get("ok"),
                "observation": observation,
                "drain": drain,
            }
            if check.get("ok") is not True:
                failures.append(f"{label} runner unknown_cancellation did not pass")
            if quiescence.get("complete") is not True:
                failures.append(f"{label} runner barrier did not complete")
            if observation.get("reply_observed") is not False:
                failures.append(f"{label} runner observed a test-ID reply")
            if observation.get("unmatched_responses") != 0:
                failures.append(f"{label} runner measured unmatched responses")
            if not quiescence.get("prior_ids"):
                failures.append(f"{label} runner barrier had no prior request IDs")
            if quiescence.get("pending_prior_ids") or quiescence.get("late_prior_ids"):
                failures.append(f"{label} runner barrier retained unsettled prior IDs")
            if not drain or drain.get("complete") is not True:
                failures.append(f"{label} runner omitted a complete cancellation_drain event")
            if int(quiescence.get("barrier_elapsed_ms") or 0) < 300:
                failures.append(f"{label} runner barrier did not wait for the delayed prior response")
    return evidence, failures


async def run_python_write_tracking(observer_module, SessionMessage, types):
    observer = observer_module.InboundObserver(name="write-tracking")
    sent = []

    class FakeWriteStream:
        async def send(self, item):
            sent.append(item)
            return "sent"

    stream = observer_module.ObservedWriteStream(FakeWriteStream(), observer)
    request_id = 1100
    message = SessionMessage(message=types.JSONRPCRequest(
        jsonrpc="2.0", id=request_id, method="tools/call", params={}
    ))
    result = await stream.send(message)
    failures = []
    if result != "sent":
        failures.append("python_write_tracking: ObservedWriteStream changed the send result")
    if len(sent) != 1 or sent[0] is not message:
        failures.append("python_write_tracking: outbound message identity changed")
    if observer.pending_request_ids() != [request_id]:
        failures.append("python_write_tracking: outbound request ID was not tracked")
    return {
        "pending_request_ids": observer.pending_request_ids(),
        "sent": len(sent),
    }, failures


def run_typescript_observer(node, cases):
    if not node or not TS_OBSERVER.is_file() or not TS_PROBE.is_file():
        return None, [], ["TypeScript observer probe is not available"]
    try:
        completed = subprocess.run(
            [node, str(TS_PROBE), str(CASES_PATH), str(TS_OBSERVER)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, [], [f"TypeScript observer probe could not run: {error}"]
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "no output").strip()[-1024:]
        return None, [], [f"TypeScript observer probe failed: {detail}"]
    try:
        report = json.loads(completed.stdout)
    except ValueError as error:
        return None, [], [f"TypeScript observer probe returned invalid JSON: {error}"]
    results = []
    failures = []
    for case in report.get("cases", []):
        expected = bool(case.get("expected_reply_observed"))
        proof = case.get("proof") or {}
        observed = bool(proof.get("reply_observed"))
        matched = observed == expected
        result = {
            "name": "typescript:" + str(case.get("name")),
            "expected_reply_observed": expected,
            "proof": proof,
            "projected": projected_result(proof),
            "matched": matched,
        }
        results.append(result)
        if not matched:
            failures.append(
                f"typescript:{case.get('name')}: reply_observed expected {expected}, got {observed}"
            )
        if proof.get("probe_windows", 0) >= 1:
            if proof.get("unmatched_responses") != 0:
                failures.append(f"typescript:{case.get('name')}: correlated ping became unmatched")
            if proof.get("observed_responses", 0) < proof.get("probe_windows", 0):
                failures.append(
                    f"typescript:{case.get('name')}: measured responses did not cover the ping window"
                )
    multi = report.get("multiclient") or {}
    first = multi.get("first") or {}
    second = multi.get("second") or {}
    if first.get("reply_observed") is not True:
        failures.append("typescript_multiclient: matching client did not observe its reply ID")
    if second.get("reply_observed") is not False:
        failures.append("typescript_multiclient: other client claimed a foreign reply ID")
    if second.get("unmatched_responses") != 1:
        failures.append("typescript_multiclient: foreign reply was not isolated as unmatched")
    return report, results, failures


class _IdAllocator:
    def __init__(self, start=1000):
        self.next = start

    def take(self):
        value = self.next
        self.next += 1
        return value


async def run_python_barrier_cases(runner, types, SessionMessage, cases):
    observer_cls = runner.InboundObserver
    results = []
    failures = []
    allocator = _IdAllocator()

    def response_message(request_id):
        return types.JSONRPCResponse(jsonrpc="2.0", id=request_id, result={})

    def request_message(request_id, method):
        return types.JSONRPCRequest(
            jsonrpc="2.0", id=request_id, method=method, params={}
        )

    async def one_case(case):
        observer = observer_cls(name=f"barrier-{case['name']}")
        prior_ids = [allocator.take() for _ in range(case.get("prior_requests", 0))]
        for index, request_id in enumerate(prior_ids):
            observer.request_started(request_message(request_id, "tools/call" if index == 0 else "ping"))
            if case.get("locally_abandoned_prior"):
                observer.request_locally_abandoned(request_id, "local timeout or cancellation")
        barrier_id = allocator.take()

        class FakeSession:
            _request_id = barrier_id

            async def send_ping(self):
                observer.request_started(request_message(barrier_id, "ping"))
                response_kind = case.get("barrier_response")
                if response_kind == "timeout":
                    raise asyncio.TimeoutError("barrier ping timed out")
                if response_kind == "error":
                    raise RuntimeError("barrier ping failed")
                delay = case.get("delay_ms", 0) / 1000
                if delay:
                    await asyncio.sleep(delay)
                if case.get("prior_responses_before_barrier"):
                    for request_id in prior_ids:
                        observer.observe(response_message(request_id))
                if response_kind == "missing":
                    return {}
                observer.observe(response_message(barrier_id))
                if not case.get("prior_responses_before_barrier"):
                    for request_id in prior_ids:
                        observer.observe(response_message(request_id))
                return {}

        transcript = []
        proof = await runner.quiesce_before_unknown_cancellation(
            FakeSession(), observer, transcript
        )
        expected_complete = bool(case.get("expected_complete"))
        result = {
            "name": "python:" + case["name"],
            "quiescence": proof,
            "expected_complete": expected_complete,
            "transcript": transcript,
        }
        if bool(proof.get("complete")) != expected_complete:
            failures.append(
                f"python:{case['name']}: barrier complete expected {expected_complete}, "
                f"got {proof.get('complete')}"
            )
        if transcript and transcript[0].get("kind") != "cancellation_drain":
            failures.append(f"python:{case['name']}: cancellation_drain was not recorded")
        if case.get("post_barrier"):
            test_id = allocator.take()
            ping_id = allocator.take()
            observer.begin([test_id] if case["post_barrier"] == "test_id_reply" else [])
            observer.expect(ping_id, window=True)
            observer.observe(response_message(ping_id))
            if case["post_barrier"] == "test_id_reply":
                observer.observe(response_message(test_id))
            else:
                observer.observe(response_message(allocator.take()))
            unknown = observer.finish()
            result["unknown_window"] = unknown
            result["projected"] = projected_result(unknown)
            if bool(unknown.get("reply_observed")) != bool(case.get("expected_reply_observed")):
                failures.append(
                    f"python:{case['name']}: post-barrier reply_observed mismatch"
                )
            if unknown.get("unmatched_responses") != case.get("expected_unmatched", 0):
                failures.append(
                    f"python:{case['name']}: post-barrier unmatched responses mismatch"
                )
        else:
            result["projected"] = {
                "check_outcome": "passed" if proof.get("complete") else "blocked",
                "qualification": False,
                "exit_code": 0 if proof.get("complete") else 2,
                "detail": "barrier complete" if proof.get("complete") else "barrier incomplete",
            }
        expected_outcome = case.get("expected_outcome")
        if expected_outcome and result["projected"].get("check_outcome") != expected_outcome:
            failures.append(
                f"python:{case['name']}: projected {result['projected'].get('check_outcome')!r}, "
                f"expected {expected_outcome!r}"
            )
        return result

    for case in cases:
        try:
            results.append(await one_case(case))
        except Exception as error:
            failures.append(f"python:{case['name']}: raised {type(error).__name__}: {error}")
    return results, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one JSON document")
    args = parser.parse_args()

    interpreter_problem = ensure_pinned_interpreter()
    python_check = mcp_version()
    node, node_problem = node_identity()
    gaps = []
    if interpreter_problem:
        gaps.append(interpreter_problem)
    if node_problem:
        gaps.append(node_problem)
    gaps.extend(python_runner_gaps())
    gaps.extend(ts_runner_gaps())
    gaps.extend(barrier_interface_gaps())

    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    barrier_cases = json.loads(BARRIER_CASES.read_text(encoding="utf-8")) \
        if BARRIER_CASES.is_file() else {"cases": []}
    observer_results = []
    observer_failures = []
    multiclient = None
    barrier_results = []
    barrier_failures = []
    barrier_executed = False
    if not interpreter_problem and PY_OBSERVER.is_file():
        observer_module = load_observer()
        types, SessionMessage = load_sdk_types()
        observer_results, observer_failures = asyncio.run(
            run_observer_cases(observer_module, SessionMessage, types, cases["cases"])
        )
        multiclient, multiclient_failures = asyncio.run(
            run_multiclient_identity(observer_module, SessionMessage, types)
        )
        observer_failures.extend(multiclient_failures)
        if (PY_RUNNER.is_file() and hasattr(observer_module.InboundObserver, "begin_barrier")
                and hasattr(observer_module.InboundObserver, "finish_barrier")):
            try:
                write_tracking, write_failures = asyncio.run(
                    run_python_write_tracking(observer_module, SessionMessage, types)
                )
                barrier_results.append({
                    "name": "python:outbound_request_tracking",
                    "write_tracking": write_tracking,
                    "projected": {"check_outcome": "passed", "qualification": False, "exit_code": 0},
                    "expected_complete": True,
                    "quiescence": {"complete": not write_failures},
                })
                barrier_failures.extend(write_failures)
                python_runner = load_python_runner()
                if hasattr(python_runner, "quiesce_before_unknown_cancellation"):
                    python_barrier_results, barrier_result_failures = asyncio.run(
                        run_python_barrier_cases(
                            python_runner, types, SessionMessage, barrier_cases.get("cases", [])
                        )
                    )
                    barrier_results.extend(python_barrier_results)
                    barrier_failures.extend(barrier_result_failures)
                    barrier_executed = True
            except Exception as error:
                barrier_failures.append(
                    f"Python barrier pipeline could not run: {type(error).__name__}: {error}"
                )

    ts_report, ts_results, ts_failures = run_typescript_observer(
        node["node"] if node else None, cases
    )
    observer_results.extend(ts_results)
    observer_failures.extend(ts_failures)
    ts_barrier_results, ts_barrier_failures = run_typescript_barrier(
        node["node"] if node else None, barrier_cases.get("cases", [])
    )
    barrier_results.extend(ts_barrier_results)
    barrier_failures.extend(ts_barrier_failures)
    if ts_barrier_results:
        barrier_executed = True

    runner_evidence = None
    runner_failures = []
    if not gaps:
        runner_evidence, runner_failures = run_actual_sdk_runners(
            node["node"] if node else None
        )
        if runner_evidence:
            barrier_executed = True

    if gaps:
        status, exit_code = "blocked", 2
    elif barrier_failures or observer_failures or runner_failures:
        status, exit_code = "failed", 1
    else:
        status, exit_code = "passed", 0

    document = {
        "schema_version": 1,
        "mode": "host-free-low-level-cancellation-observation",
        "status": status,
        "exit_code": exit_code,
        "qualification": False,
        "native_qualification": False,
        "python": {"pinned": PY_PIN, "observed": python_check},
        "typescript": node,
        "instrumentation_gaps": gaps,
        "barrier_cases_prepared": [case.get("name") for case in barrier_cases.get("cases", [])],
        "barrier_executed": barrier_executed,
        "barrier_results": barrier_results,
        "actual_sdk_runners": runner_evidence,
        "observer_cases": observer_results,
        "multiclient_identity": multiclient,
        "typescript_multiclient": (ts_report or {}).get("multiclient"),
        "failures": observer_failures + barrier_failures + runner_failures,
        "notes": [
            "Injected unsolicited responses are positive detection tests; their "
            "projected check is failed/exit1, not a native qualification pass.",
            "No reply window with only the correlated ping response is the measured pass case.",
            "Barrier tests use the actual Python observer/runner quiescence API and "
            "the actual TypeScript observer barrier API.",
            "Bounded fake stdio runner cases use the actual pinned Python and TypeScript SDK runners.",
            "No REAPER host, native setter, user profile, network or registry promotion is used.",
        ],
    }

    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(f"status={status} exit={exit_code} qualification=false")
        print(f"python={python_check} typescript={node}")
        for case in observer_results:
            print(
                f"{case['name']}: matched={case.get('matched')} "
                f"reply_observed={case.get('proof', {}).get('reply_observed')} "
                f"projected_check={case.get('projected', {}).get('check_outcome')}"
            )
        for case in barrier_results:
            proof = case.get("quiescence") or {}
            projected = case.get("projected") or {}
            print(
                f"{case['name']}: barrier_complete={proof.get('complete')} "
                f"projected_check={projected.get('check_outcome')}"
            )
        if runner_evidence:
            for label, row in runner_evidence.items():
                proof = (row.get("observation") or {}).get("quiescence") or {}
                print(
                    f"actual_sdk_runner:{label}: check_ok={row.get('check_ok')} "
                    f"barrier_complete={proof.get('complete')} "
                    f"elapsed_ms={proof.get('barrier_elapsed_ms')}"
                )
        if gaps:
            print("instrumentation gaps:")
            for gap in gaps:
                print(f"  - {gap}")
        if observer_failures:
            print("observation failures:")
            for failure in observer_failures:
                print(f"  - {failure}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
