#!/usr/bin/env node
// Host-free actual-SDK transport test for TypeScript inbound observation.
import assert from "node:assert/strict";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { LATEST_PROTOCOL_VERSION } from "@modelcontextprotocol/sdk/types.js";
import { InboundObserver, instrumentTransport } from "./observer.mjs";
import { observeExtensionSearch } from "./runner.mjs";

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

class FakeTransport {
  constructor(extensionReply) {
    this.onmessage = undefined;
    this.onclose = undefined;
    this.onerror = undefined;
    this.sent = [];
    this.extensionReply = extensionReply;
  }

  async start() {}

  async send(message) {
    this.sent.push(message);
    if (message.method === "initialize") {
      queueMicrotask(() => {
        this.onmessage?.({
          jsonrpc: "2.0",
          id: message.id,
          result: {
            protocolVersion: LATEST_PROTOCOL_VERSION,
            capabilities: { tools: {} },
            serverInfo: { name: "fixture", version: "1" },
          },
        });
      });
    } else if (message.method === "ping") {
      queueMicrotask(() => {
        this.onmessage?.({ jsonrpc: "2.0", id: message.id, result: {} });
      });
    } else if (message.method === "tools/list") {
      queueMicrotask(() => {
        this.onmessage?.({ jsonrpc: "2.0", id: message.id, result: {
          tools: [{ name: "search_extensions", inputSchema: { type: "object" } }],
        } });
      });
    } else if (message.method === "tools/call") {
      assert.equal(message.params.name, "search_extensions");
      assert.ok(this.extensionReply);
      queueMicrotask(() => {
        this.onmessage?.({ jsonrpc: "2.0", id: message.id, result: this.extensionReply });
      });
    }
  }

  async close() {}

  push(message) {
    this.onmessage?.(message);
  }

  setProtocolVersion(_version) {}
}

async function transportCase(extraId, extensionReply) {
  const client = new Client(
    { name: "mcp-reaper-observer-selftest", version: "1" },
    { capabilities: {} },
  );
  const observer = new InboundObserver();
  const transport = new FakeTransport(extensionReply);
  await client.connect(instrumentTransport(transport, observer));
  if (extensionReply !== undefined) {
    const transcript = [];
    const inventory = await observeExtensionSearch(client, transcript);
    await client.close();
    return { inventory, transcript };
  }

  const priorIds = observer.pending_request_ids();
  const barrierId = client._requestMessageId;
  observer.begin_barrier(barrierId, priorIds);
  await client.ping();
  const barrier = observer.finish_barrier();
  if (barrier.complete !== true) {
    throw new Error(`barrier did not complete: ${JSON.stringify(barrier)}`);
  }

  const testId = 987654321;
  observer.begin([testId]);
  observer.expect(client._requestMessageId, { window: true });
  await client.ping();
  if (extraId !== undefined) {
    transport.push({ jsonrpc: "2.0", id: extraId, result: {} });
    await sleep(10);
  }
  const proof = observer.finish();
  await client.close();
  return proof;
}

async function main() {
  const clean = await transportCase();
  if (clean.reply_observed || clean.unmatched_responses !== 0) {
    throw new Error(`clean observation failed: ${JSON.stringify(clean)}`);
  }
  if (clean.observed_responses < clean.probe_windows || clean.probe_windows < 1) {
    throw new Error(`observer counters did not increment: ${JSON.stringify(clean)}`);
  }

  const stray = await transportCase(987654321);
  if (!stray.reply_observed || !stray.reply_ids.includes(987654321)) {
    throw new Error(`stray test-ID reply was not observed: ${JSON.stringify(stray)}`);
  }

  const unmatched = await transportCase(424242);
  if (unmatched.reply_observed || unmatched.unmatched_responses !== 1) {
    throw new Error(`unmatched response was not measured: ${JSON.stringify(unmatched)}`);
  }
  if (!unmatched.unmatched_ids.includes(424242)) {
    throw new Error(`unmatched ID missing: ${JSON.stringify(unmatched)}`);
  }

  const empty = { entries: [], total: 0 };
  const toolError = {
    content: [{ type: "text", text: "The bridge did not answer." }], isError: true,
  };
  for (const [reply, expected] of [
    [toolError, null],
    [{ ...toolError, structuredContent: empty }, null],
    [{ content: [] }, null],
    [{ content: [], structuredContent: {} }, null],
    [{ content: [], structuredContent: { entries: [] } }, null],
    [{ content: [], structuredContent: { entries: [], total: "0" } }, null],
    [{ content: [], structuredContent: empty }, empty],
  ]) {
    const { inventory, transcript } = await transportCase(undefined, reply);
    assert.deepEqual(inventory, expected, JSON.stringify(reply));
    assert.equal(transcript[0].kind, "tool_result");
    assert.equal(Boolean(transcript[0].is_error), reply.isError ?? false);
  }

  console.log("typescript observer actual-SDK transport and extension inventory checks passed");
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
