# Windows Lua asynchronous integration contract

This complements `windows-bridge-fs.md`; it does not change the native slot
format. Fast mode requires a verified installed or archive companion.

## Mailbox/store layer

`runtime.bridge_fs` remains the client object. It provides:

- `client:enqueue(op, fields, options)` → a ticket.
- `client:step()` → one bounded, nonblocking progress pass; never waits or
  consumes another ticket's response.
- `client:await(op, fields, options)` → the complete validated reply. This is
  coroutine-only. It enqueues once and yields while its ticket is unfinished.
- `client:enabled()` → whether a verified fast-mode candidate is configured.
- `client:attached()` → whether its authenticated mailbox is attached.

A ticket has `ready`, `response`, and optionally `error`. Cancellation,
stale generation, helper loss and bounded timeouts settle tickets explicitly.
They must not be reported as durable success.

While waiting, `await` yields exactly:

```lua
{__mcp_bridge_fs_wait_v1 = true, ticket = ticket}
```

The scheduler resumes that coroutine only after `ticket.ready` becomes true.
`await` checks the settled ticket after resumption and either returns its reply
or raises its recorded failure. The scheduler may set `ticket.error` and
`ticket.ready` before resuming when the target project has closed.

One slot exchange may be in flight; other tickets queue with explicit bounds.
Replies belong to their ticket, including heartbeat replies. The request ID
is retained for an identical retry. Slot framing and large-body processing
must remain bounded per deferred turn.

`runtime.store` routes normal Windows fast-mode private reads, inventories,
writes, heartbeat publication, worker settlement and staging/control operations
through this client. Initialization may perform one-time bootstrap before the
verified helper becomes available. Steady-state fast mode must not silently
fall back to synchronous PowerShell. A Lua-only compatibility installation
must identify itself as degraded.

## Deferred scheduler

The main bridge drives `client:step()` on deferred turns, outside waiting
request coroutines. It retains each claimed `.run` file while its handler or
durability acknowledgement is pending, and publishes the response only after
the handler completes. Client disappearance does not prove that a mutation
failed: finish/reconcile its journal, but discard a late public response.

Runtime maintenance also runs resumably; there must never be overlapping
executions of `runtime.tick`. Managed job coroutines recognize the same wait
marker and do not advance until their ticket settles.

Project selection is restored before a metadata wait and revalidated/reselected
before resumption. A closed/replaced project causes failure before another
native edit. Never suspend across an open undo block, UI-refresh suppression,
or a borrowed native resource. Move journal waits outside native critical
sections rather than weakening that rule.

Use a cheap process-local bridge-generation guard for native request admission;
do not perform a synchronous filesystem ownership probe every deferred turn.
Durable generation ownership remains governed by the native helper's fence.
Shutdown/drain must not busy-wait in a normal REAPER callback.

Public MCP names, response shapes, recovery semantics and the POSIX synchronous
path remain compatible.
