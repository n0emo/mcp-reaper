#!/usr/bin/env python3
"""Thin adapter over the pinned independent Python MCP SDK client.

This file deliberately contains no JSON-RPC framing, initialize handshake or
response correlation. Those behaviors come from `mcp.ClientSession` and
`mcp.client.stdio.stdio_client`. MCP-01 uses this adapter only to drive the
public SDK API and report observations.
"""

import argparse
import asyncio
import json
import platform
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from observer import InboundObserver, ObservedReadStream, ObservedWriteStream

try:
    import mcp
    import importlib.metadata
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client
except Exception as error:  # pragma: no cover - exercised by the orchestrator
    print(
        "The pinned Python MCP client (mcp==1.30.0) is not importable by "
        f"{sys.executable}: {error}",
        file=sys.stderr,
    )
    raise SystemExit(2)


IMPLEMENTATION = "modelcontextprotocol/python-sdk"
TIMEOUT_SECONDS = 10.0


def event(transcript, kind, **fields):
    transcript.append({"kind": kind, **fields})


def check(ok, detail, transcript_path=None):
    value = {"ok": bool(ok), "detail": detail}
    if transcript_path is not None:
        value["transcript"] = transcript_path
    return value


async def call(session, transcript, name, arguments):
    started = time.monotonic()
    try:
        result = await session.call_tool(name, arguments)
        event(transcript, "tool_result", tool=name,
              elapsed_ms=round((time.monotonic() - started) * 1000),
              is_error=getattr(result, "isError", None))
        return result, None
    except Exception as error:
        event(transcript, "tool_error", tool=name,
              elapsed_ms=round((time.monotonic() - started) * 1000),
              error=type(error).__name__, message=str(error)[:512])
        return None, error


async def observe_extension_search(session, transcript):
    result, error = await call(session, transcript, "search_extensions", {"query": "", "limit": 100})
    if error is not None or result is None or result.isError:
        return None
    inventory = result.structuredContent
    if (isinstance(inventory, dict) and isinstance(inventory.get("entries"), list)
            and type(inventory.get("total")) is int):
        return inventory
    return None


async def exercise_tools(session, transcript):
    listed = await session.list_tools()
    names = [tool.name for tool in listed.tools]
    event(transcript, "tools_list", count=len(names))

    result, error = await call(session, transcript, "get_project_name", {})
    if error is not None or result is None:
        structured = check(False, f"get_project_name failed: {error}")
    elif getattr(result, "isError", False):
        structured = check(False, f"get_project_name unexpectedly errored: {result.content}")
    elif getattr(result, "structuredContent", None) is None:
        structured = check(False, "get_project_name omitted structuredContent")
    else:
        structured = check(True, "get_project_name returned structuredContent and text")

    result, error = await call(
        session, transcript, "get_project_name", {"extra": True}
    )
    if error is not None or result is None:
        tool_error = check(False, f"invalid arguments raised instead of a tool result: {error}")
    else:
        text = ""
        if getattr(result, "content", None):
            text = getattr(result.content[0], "text", "") or ""
        tool_error = check(
            bool(getattr(result, "isError", False)) and bool(text),
            "invalid arguments returned isError plus text" if getattr(result, "isError", False)
            else "invalid arguments did not set isError",
        )

    try:
        await session.call_tool("no_such_tool", {})
        unknown = check(False, "unknown tool did not raise a JSON-RPC error")
    except Exception as error:
        code = getattr(error, "code", None)
        data = getattr(error, "error", None)
        if code is None and data is not None:
            code = getattr(data, "code", None)
        unknown = check(
            code == -32602,
            f"unknown tool produced code {code!r}",
        )

    return names, structured, tool_error, unknown


async def exercise_cancellation(session, transcript, observer, cancel_tool, cancel_arguments,
                                cancel_after_ms, ping_timeout_ms):
    if not cancel_tool:
        return check(False, "No suitable blocking tool was supplied."), None, None

    request_id = session._request_id
    task = asyncio.create_task(session.call_tool(cancel_tool, cancel_arguments))
    await asyncio.sleep(cancel_after_ms / 1000)
    notification = types.ClientNotification(
        types.CancelledNotification(
            params=types.CancelledNotificationParams(
                requestId=request_id, reason="MCP-01 in-flight cancellation probe"
            )
        )
    )
    await session.send_notification(notification)
    observer.request_locally_abandoned(request_id, "in-flight cancellation notification")
    event(transcript, "cancellation_sent", request_id=request_id, tool=cancel_tool)

    ping_started = time.monotonic()
    ping_id = session._request_id
    ping_progressed = False
    ping_error = None
    try:
        await asyncio.wait_for(session.send_ping(), timeout=ping_timeout_ms / 1000)
        ping_progressed = True
    except Exception as error:
        ping_error = f"{type(error).__name__}: {error}"
        observer.request_locally_abandoned(ping_id, "in-flight ping timeout")
    ping_ms = round((time.monotonic() - ping_started) * 1000)
    event(transcript, "ping", progressed=ping_progressed, elapsed_ms=ping_ms,
          error=ping_error)

    late_result = None
    late_error = None
    try:
        late_result = await asyncio.wait_for(task, timeout=TIMEOUT_SECONDS)
    except Exception as error:
        late_error = f"{type(error).__name__}: {error}"
    event(transcript, "cancelled_call_settled", late=late_result is not None,
          error=late_error)

    # The current stdio server handles one request before reading the next
    # line. A real notification must not invent a response; a later ping may
    # simply wait. Record the measured limitation rather than claiming support.
    detail = (
        "notifications/cancelled was accepted; ping progressed while the call "
        "settled"
        if ping_progressed
        else "notifications/cancelled was sent; ping did not progress while the "
        "single-threaded handler was still running"
    )
    return (
        check(False, detail + " (request cancellation unsupported by this server)"),
        late_result,
        late_error,
    )


async def quiesce_before_unknown_cancellation(session, observer, transcript):
    prior_ids = observer.pending_request_ids()
    barrier_id = session._request_id
    observer.begin_barrier(barrier_id, prior_ids)
    try:
        await asyncio.wait_for(session.send_ping(), timeout=TIMEOUT_SECONDS)
    except Exception as error:
        observer.barrier_error = f"{type(error).__name__}: {error}"[:240]
    proof = observer.finish_barrier()
    event(transcript, "cancellation_drain", **proof)
    return proof


async def exercise_unknown_cancellations(session, transcript, observer, quiescence):
    """Probe unknown, duplicate and completed cancellation IDs explicitly.

    The SDK read-stream observer is active before the first notification. It
    counts every inbound response by JSON-RPC ID so a stray reply to a test ID
    or an unmatched response is measured rather than assumed absent.
    """
    if not quiescence.get("complete"):
        detail = (
            "quiescence barrier was incomplete before the unknown-cancellation "
            f"window: barriers={quiescence}"
        )
        value = check(False, detail[:1024])
        value["observation"] = observer.proof()
        return value
    observations = []

    async def send(request_id, label):
        try:
            await session.send_notification(
                types.ClientNotification(
                    types.CancelledNotification(
                        params=types.CancelledNotificationParams(
                            requestId=request_id,
                            reason=f"MCP-01 {label} cancellation probe",
                        )
                    )
                )
            )
            event(
                transcript,
                "cancellation_notification_sent",
                label=label,
                request_id=request_id,
            )
            return None
        except Exception as error:
            problem = f"send {type(error).__name__}: {error}"
            event(
                transcript,
                "cancellation_notification_error",
                label=label,
                request_id=request_id,
                error=problem,
            )
            return problem

    async def ping(label):
        started = time.monotonic()
        observer.expect(session._request_id, window=True)
        try:
            await asyncio.wait_for(session.send_ping(), timeout=TIMEOUT_SECONDS)
            elapsed = round((time.monotonic() - started) * 1000)
            event(
                transcript,
                "cancellation_ping",
                label=label,
                progressed=True,
                elapsed_ms=elapsed,
            )
            return None
        except Exception as error:
            problem = f"ping {type(error).__name__}: {error}"
            event(
                transcript,
                "cancellation_ping",
                label=label,
                progressed=False,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                error=problem,
            )
            return problem

    async def probe(case, request_id, notifications=1):
        problems = []
        for _ in range(notifications):
            problem = await send(request_id, case)
            if problem:
                problems.append(problem)
        problem = await ping(case)
        if problem:
            problems.append(problem)
        observations.append(
            {
                "case": case,
                "request_id": request_id,
                "notifications": notifications,
                "ok": not problems,
                "problems": problems,
            }
        )

    unknown_id = 987654321
    observer.begin({unknown_id})
    await probe("unknown", unknown_id)
    await probe("duplicate", unknown_id, notifications=2)

    completed_id = session._request_id
    observer.expect(completed_id)
    result, error = await call(session, transcript, "get_project_name", {})
    if error is not None or result is None:
        observations.append(
            {
                "case": "completed",
                "request_id": completed_id,
                "notifications": 0,
                "ok": False,
                "problems": [f"completed request failed: {error}"],
            }
        )
    else:
        observer.add_test_id(completed_id)
        await probe("completed", completed_id)

    await asyncio.sleep(0.05)
    proof = observer.finish()
    measured_ok = (
        not proof["reply_observed"]
        and proof["unmatched_responses"] == 0
        and proof["observed_responses"] >= proof["probe_windows"]
        and proof["probe_windows"] >= 1
    )
    detail = "; ".join(
        f"{item['case']} id {item['request_id']}: "
        + (
            f"{item['notifications']} notification(s), ping ok"
            if item["ok"]
            else "; ".join(item["problems"])
        )
        for item in observations
    )
    detail += (
        f"; measured inbound responses={proof['observed_responses']} "
        f"windows={proof['probe_windows']} "
        f"test_reply_observed={proof['reply_observed']} "
        f"test_reply_ids={proof['reply_ids']} "
        f"unmatched={proof['unmatched_ids']}"
    )
    value = check(all(item["ok"] for item in observations) and measured_ok, detail)
    value["observation"] = proof
    return value


async def exercise_job_cancellation(session, transcript, enabled):
    listed = await session.list_tools()
    names = {tool.name for tool in listed.tools}
    required = {"start_lua_job", "cancel_job", "get_job", "list_instances", "list_projects"}
    if not enabled:
        return check(False, "Cooperative job cancellation was not requested for this profile.")
    if not required.issubset(names):
        return check(False, "Required job tools are not registered.")

    result, error = await call(session, transcript, "list_instances", {})
    if error is not None or result is None:
        return check(False, f"list_instances failed: {error}")
    discovery = result.structuredContent or {}
    available = [row for row in discovery.get("instances", []) if row.get("available")]
    if not available:
        return check(False, "No live REAPER instance is available for a job probe.")
    instance_id = available[0]["instance_id"]
    result, error = await call(
        session, transcript, "list_projects", {"target": {"instance_id": instance_id}}
    )
    if error is not None or result is None:
        return check(False, f"list_projects failed: {error}")
    projects = (result.structuredContent or {}).get("projects", [])
    if not projects:
        return check(False, "No project is available for a job probe.")
    target = {"instance_id": instance_id, "project_id": projects[0]["project_id"]}
    result, error = await call(
        session,
        transcript,
        "start_lua_job",
        {
            "target": target,
            "source": "for i = 1, 400 do coroutine.yield(0.01) end return 'finished'",
            "deadline_seconds": 20,
        },
    )
    if error is not None or result is None:
        return check(False, f"start_lua_job failed: {error}")
    job = (result.structuredContent or {}).get("job", {})
    job_id = job.get("job_id")
    if not job_id:
        return check(False, "start_lua_job omitted a job_id")
    await call(session, transcript, "cancel_job", {"job_id": job_id})
    result, error = await call(session, transcript, "get_job", {"job_id": job_id})
    if error is not None or result is None:
        return check(False, f"get_job failed: {error}")
    observed = (result.structuredContent or {}).get("job", {})
    return check(
        observed.get("state") in {"cancelled", "completed"},
        f"terminal cooperative job state was {observed.get('state')!r}",
    )


async def exercise_disconnect_recovery(params, transcript, cancel_tool, cancel_arguments):
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                task = asyncio.create_task(
                    session.call_tool(cancel_tool, cancel_arguments)
                )
                await asyncio.sleep(0.15)
                task.cancel()
    except Exception as error:
        event(transcript, "disconnect", error=f"{type(error).__name__}: {error}")

    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await asyncio.wait_for(session.send_ping(), timeout=TIMEOUT_SECONDS)
        return check(True, "A fresh stdio session initialized and pinged after disconnect.")
    except Exception as error:
        return check(False, f"Fresh stdio session failed after disconnect: {error}")


async def exercise_unsupported_version(params, transcript):
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                result = await session.send_request(
                    types.ClientRequest(
                        types.InitializeRequest(
                            params=types.InitializeRequestParams(
                                protocolVersion="1999-01-01",
                                capabilities=types.ClientCapabilities(),
                                clientInfo=types.Implementation(
                                    name="mcp-reaper-independent-test", version="1"
                                ),
                            )
                        )
                    ),
                    types.InitializeResult,
                )
                event(transcript, "unsupported_negotiation",
                      negotiated=result.protocolVersion)
                return check(
                    result.protocolVersion == "2025-11-25",
                    f"unsupported request negotiated {result.protocolVersion}",
                ), result.protocolVersion
    except Exception as error:
        event(transcript, "unsupported_negotiation_error",
              error=f"{type(error).__name__}: {error}")
        return check(False, f"unsupported-version negotiation failed: {error}"), None


async def run(args):
    transcript = []
    params = StdioServerParameters(
        command=args.server_binary,
        args=["--bridge-dir", args.bridge_dir, "--timeout-ms", str(args.server_timeout_ms)],
        env=None,
    )
    observer = InboundObserver()
    async with stdio_client(params) as (read, write):
        async with ClientSession(
            ObservedReadStream(read, observer),
            ObservedWriteStream(write, observer),
        ) as session:
            initialized = await session.initialize()
            event(transcript, "initialize", protocol=initialized.protocolVersion,
                  server=initialized.serverInfo.name, version=initialized.serverInfo.version)
            names, structured, tool_error, unknown = await exercise_tools(
                session, transcript
            )
            extension = None
            if args.extension_search and "search_extensions" in names:
                extension = await observe_extension_search(session, transcript)
            cancellation, late_result, late_error = await exercise_cancellation(
                session,
                transcript,
                observer,
                args.cancel_tool,
                json.loads(args.cancel_arguments) if args.cancel_arguments else {},
                args.cancel_after_ms,
                args.ping_timeout_ms,
            )
            quiescence = await quiesce_before_unknown_cancellation(
                session, observer, transcript
            )
            unknown_cancellations = await exercise_unknown_cancellations(
                session, transcript, observer, quiescence
            )
            job_cancellation = await exercise_job_cancellation(
                session, transcript, args.job_cancellation
            )

    negotiation, negotiated = await exercise_unsupported_version(params, transcript)
    disconnect = await exercise_disconnect_recovery(
        params,
        transcript,
        args.cancel_tool,
        json.loads(args.cancel_arguments) if args.cancel_arguments else {},
    )

    return {
        "schema_version": 1,
        "client": "python-mcp-sdk",
        "client_version": importlib.metadata.version("mcp"),
        "implementation": IMPLEMENTATION,
        "runtime": f"python {platform.python_version()}",
        "requested_protocol": "2025-11-25",
        "negotiated_protocol": initialized.protocolVersion,
        "server_info": {
            "name": initialized.serverInfo.name,
            "version": initialized.serverInfo.version,
        },
        "tools": names,
        "checks": {
            "initialize": check(
                bool(initialized.protocolVersion),
                f"initialized {initialized.protocolVersion}",
            ),
            "structured_result": structured,
            "tool_error": tool_error,
            "unknown_tool": unknown,
            "unsupported_version": negotiation,
            "negotiated_after_unsupported": negotiated,
            "extension_search": extension,
            "in_flight_cancellation": cancellation,
            "unknown_cancellation": unknown_cancellations,
            "cooperative_job_cancellation": job_cancellation,
            "disconnect_recovery": disconnect,
        },
        "transcript": transcript,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-binary", required=True)
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--server-timeout-ms", type=int, default=5000)
    parser.add_argument("--cancel-tool", default="")
    parser.add_argument("--cancel-arguments", default="")
    parser.add_argument("--cancel-after-ms", type=int, default=150)
    parser.add_argument("--ping-timeout-ms", type=int, default=400)
    parser.add_argument("--job-cancellation", action="store_true")
    parser.add_argument("--extension-search", action="store_true")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = asyncio.run(run(args))
    Path(args.output).write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
