// Independent low-level probe for the actual TypeScript observer fixture.
//
// Usage:
//   node ts_observer_probe.mjs <cases.json> <observer.mjs>
//
// It imports the real observer module and feeds JSON-RPC response/error frames
// through the actual instrumentTransport onmessage hook. No MCP client, server,
// REAPER instance or network access is used.

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [casesPath, observerPath] = process.argv.slice(2);
if (!casesPath || !observerPath) {
  throw new Error("usage: node ts_observer_probe.mjs <cases.json> <observer.mjs>");
}

const { InboundObserver, instrumentTransport } = await import(
  pathToFileURL(observerPath).href
);
const document = JSON.parse(readFileSync(casesPath, "utf8"));

function payload(event) {
  if (event.kind === "error") {
    return {
      jsonrpc: "2.0",
      id: event.id,
      error: { code: -32600, message: "unsolicited cancellation response" },
    };
  }
  return { jsonrpc: "2.0", id: event.id, result: {} };
}

function observeCase(testCase) {
  const observer = new InboundObserver(`test-${testCase.name}`);
  observer.begin(testCase.test_ids);
  for (const requestId of testCase.expected_ids) {
    observer.expect(requestId, { window: true });
  }
  const inner = { onmessage: null };
  const transport = instrumentTransport(inner, observer);
  const received = [];
  transport.onmessage = (message) => received.push(message);
  for (const event of testCase.events) {
    const message = payload(event);
    inner.onmessage(message, {});
    if (received.at(-1) !== message) {
      throw new Error(`${testCase.name}: observed message identity changed`);
    }
  }
  return observer.finish();
}

function multiclient() {
  const make = (testIds, expectedIds) => {
    const observer = new InboundObserver();
    observer.begin(testIds);
    for (const requestId of expectedIds) observer.expect(requestId, { window: true });
    const inner = { onmessage: null };
    const transport = instrumentTransport(inner, observer);
    transport.onmessage = () => {};
    return { observer, inner };
  };
  const first = make([1], [100]);
  const second = make([2], [100]);
  const ping = { jsonrpc: "2.0", id: 100, result: {} };
  const foreign = { jsonrpc: "2.0", id: 1, result: {} };
  first.inner.onmessage(ping, {});
  first.inner.onmessage(foreign, {});
  second.inner.onmessage(ping, {});
  second.inner.onmessage(foreign, {});
  return {
    first: first.observer.finish(),
    second: second.observer.finish(),
  };
}

const cases = document.cases.map((testCase) => ({
  name: testCase.name,
  expected_reply_observed: Boolean(testCase.reply_observed),
  proof: observeCase(testCase),
}));
process.stdout.write(JSON.stringify({
  schema_version: 1,
  observer: "typescript-sdk-transport",
  cases,
  multiclient: multiclient(),
}));
