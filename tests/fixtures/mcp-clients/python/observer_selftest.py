#!/usr/bin/env python3
"""Host-free actual-SDK transport test for inbound response observation.

Uses the pinned mcp==1.30.0 ClientSession over in-memory streams. It injects a
stray response with a test cancellation ID and proves the observer counter and
reply flag increment. It also proves the record gate turns that measured proof
into a failed outcome even when the runner claims ok:true.
"""

import anyio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, types
from mcp.shared.message import SessionMessage

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE))
from observer import InboundObserver, ObservedReadStream, ObservedWriteStream  # noqa: E402
from runner import observe_extension_search  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def transport_case(extra_id=None, *, extension_reply=None):
    client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
    server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
    observer = InboundObserver()
    async with ClientSession(
        ObservedReadStream(server_to_client_receive, observer),
        ObservedWriteStream(client_to_server_send, observer),
    ) as session:
        async with anyio.create_task_group() as group:
            async def fake_server():
                async with server_to_client_send:
                    async for item in client_to_server_receive:
                        root = item.message.root
                        method = getattr(root, "method", None)
                        if method == "initialize":
                            result = {
                                "protocolVersion": "2025-11-25",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "fixture", "version": "1"},
                            }
                        elif method == "ping":
                            result = {}
                        elif method == "tools/list":
                            result = {"tools": [{
                                "name": "search_extensions", "inputSchema": {"type": "object"},
                            }]}
                        elif method == "tools/call":
                            assert root.params["name"] == "search_extensions"
                            assert extension_reply is not None
                            result = extension_reply
                        else:
                            continue
                        await server_to_client_send.send(
                            SessionMessage(
                                types.JSONRPCMessage(
                                    types.JSONRPCResponse(
                                        jsonrpc="2.0", id=root.id, result=result
                                    )
                                )
                            )
                        )

            group.start_soon(fake_server)
            await session.initialize()
            if extension_reply is not None:
                transcript = []
                inventory = await observe_extension_search(session, transcript)
                group.cancel_scope.cancel()
                return inventory, transcript
            prior_ids = observer.pending_request_ids()
            barrier_id = session._request_id
            observer.begin_barrier(barrier_id, prior_ids)
            await session.send_ping()
            barrier = observer.finish_barrier()
            assert barrier["complete"] is True, barrier
            test_id = 987654321
            observer.begin({test_id})
            observer.expect(session._request_id, window=True)
            await session.send_ping()
            if extra_id is not None:
                await server_to_client_send.send(
                    SessionMessage(
                        types.JSONRPCMessage(
                            types.JSONRPCResponse(
                                jsonrpc="2.0", id=extra_id, result={}
                            )
                        )
                    )
                )
                await anyio.sleep(0.05)
            proof = observer.finish()
            group.cancel_scope.cancel()
    return proof


async def main():
    clean = await transport_case()
    assert clean["reply_observed"] is False, clean
    assert clean["observed_responses"] >= clean["probe_windows"] >= 1, clean
    assert clean["unmatched_responses"] == 0, clean

    stray = await transport_case(987654321)
    assert stray["reply_observed"] is True, stray
    assert 987654321 in stray["reply_ids"], stray

    unmatched = await transport_case(424242)
    assert unmatched["reply_observed"] is False, unmatched
    assert unmatched["unmatched_responses"] == 1, unmatched
    assert unmatched["unmatched_ids"] == [424242], unmatched

    harness = load_module("mcp_clients_harness", ROOT / "scripts" / "test-mcp-clients.py")
    with tempfile.TemporaryDirectory(prefix="mcp-client-observer-") as temporary:
        root = Path(temporary)
        transcript = root / "transcript.json"
        transcript.write_text(json.dumps({"fixture": True}), encoding="utf-8")
        result = {
            "client": "python-mcp-sdk",
            "client_version": "1.30.0",
            "implementation": "fixture",
            "requested_protocol": "2025-11-25",
            "negotiated_protocol": "2025-11-25",
            "checks": {
                "unknown_cancellation": {
                    "ok": True,
                    "detail": "fixture claims success",
                    "observation": stray,
                }
            },
        }
        record = harness.record_for(
            result,
            type("Args", (), {"expected_extension": []})(),
            "fixture",
            transcript,
            True,
            root,
            synthetic=True,
            profile_kind="synthetic",
            expected=[],
        )
        check = record["checks"]["unknown_cancellation"]
        assert check["outcome"] == "failed", check
        assert check["observation"]["reply_observed"] is True, check
        assert harness.record_exit_code([record], synthetic=True) == 1, record

        result["checks"]["unknown_cancellation"] = {
            "ok": True,
            "detail": "fixture clean measurement",
            "observation": clean,
        }
        record = harness.record_for(
            result,
            type("Args", (), {"expected_extension": []})(),
            "fixture",
            transcript,
            True,
            root,
            synthetic=True,
            profile_kind="synthetic",
            expected=[],
        )
        check = record["checks"]["unknown_cancellation"]
        assert check["outcome"] == "passed", check
        assert check["observation"]["reply_observed"] is False, check

        empty = {"entries": [], "total": 0}
        tool_error = {"content": [{"type": "text", "text": "The bridge did not answer."}], "isError": True}
        for reply, expected in (
            (tool_error, None),
            ({**tool_error, "structuredContent": empty}, None),
            ({"content": []}, None),
            ({"content": [], "structuredContent": {}}, None),
            ({"content": [], "structuredContent": {"entries": []}}, None),
            ({"content": [], "structuredContent": {"entries": [], "total": "0"}}, None),
            ({"content": [], "structuredContent": empty}, empty),
        ):
            inventory, observed = await transport_case(extension_reply=reply)
            assert inventory == expected, (reply, inventory)
            assert observed[0]["kind"] == "tool_result", observed
            assert bool(observed[0]["is_error"]) == reply.get("isError", False), observed
            checks = harness.extension_checks(inventory, {"sws"}, True, transcript, root)
            outcome = "passed" if expected is not None else "blocked"
            assert checks["extension_absence"]["outcome"] == outcome, (reply, checks)

    print("python observer actual-SDK transport, extension inventory, and gate checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(anyio.run(main))
