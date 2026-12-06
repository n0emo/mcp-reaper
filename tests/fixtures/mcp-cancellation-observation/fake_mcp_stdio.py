#!/usr/bin/env python3
"""Bounded fake MCP stdio server for cancellation/barrier runner tests.

The server never reads a project, launches REAPER or exposes a native setter.
It implements only the JSON-RPC methods needed by the pinned Python and
TypeScript SDK runners. An execute_lua_typed response is delayed by 650 ms and
the queued ping response by another 650 ms so the client's 400 ms in-flight
ping timeout expires before the real barrier. The barrier ping must wait for
those prior responses before the unknown-cancellation window opens.
"""

import json
import sys
import time

DELAY_SECONDS = 0.65
delay_next_ping = False


def send(document):
    sys.stdout.write(json.dumps(document, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def result(request_id, value):
    send({"jsonrpc": "2.0", "id": request_id, "result": value})


def error(request_id, code, message):
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def tool(name):
    return {
        "name": name,
        "description": f"fake {name}",
        "inputSchema": {"type": "object", "properties": {}},
    }


TOOLS = [
    tool("get_project_name"),
    tool("execute_lua_typed"),
    tool("start_lua_job"),
    tool("cancel_job"),
    tool("get_job"),
    tool("list_instances"),
    tool("list_projects"),
    tool("search_extensions"),
]


def handle(message):
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        result(request_id, {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-mcp-reaper", "version": "1"},
        })
        return
    if method in ("notifications/initialized", "notifications/cancelled"):
        return
    if method == "ping":
        global delay_next_ping
        if delay_next_ping:
            delay_next_ping = False
            time.sleep(DELAY_SECONDS)
        result(request_id, {})
        return
    if method == "tools/list":
        result(request_id, {"tools": TOOLS})
        return
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "no_such_tool":
            error(request_id, -32602, "Unknown tool")
            return
        if name == "get_project_name":
            if arguments:
                result(request_id, {
                    "content": [{"type": "text", "text": "invalid arguments"}],
                    "isError": True,
                })
            else:
                result(request_id, {
                    "content": [{"type": "text", "text": "fake.rpp"}],
                    "structuredContent": {"name": "fake.rpp"},
                })
            return
        if name == "execute_lua_typed":
            time.sleep(DELAY_SECONDS)
            delay_next_ping = True
            result(request_id, {
                "content": [{"type": "text", "text": "executed"}],
                "structuredContent": {
                    "status": "ok", "started": True, "values": [], "log": "",
                    "log_truncated": False, "wire_version": 1,
                    "instance_id": "fake-instance", "session_id": "fake-session",
                    "project_id": "fake-project",
                },
            })
            return
        result(request_id, {
            "content": [{"type": "text", "text": "fake"}],
            "structuredContent": {"status": "ok", "fake": True},
        })
        return
    if request_id is not None:
        error(request_id, -32601, "Method not found")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        handle(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
