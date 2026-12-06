// Independent low-level probe for the actual TypeScript barrier observer API.
//
// Usage:
//   node ts_barrier_probe.mjs <barrier_cases.json> <observer.mjs>
//
// It imports the real InboundObserver and drives request_started,
// begin_barrier, inbound responses, finish_barrier and post-barrier windows.
// No MCP client, server, REAPER instance or network access is used.

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [casesPath, observerPath] = process.argv.slice(2);
if (!casesPath || !observerPath) {
  throw new Error("usage: node ts_barrier_probe.mjs <barrier_cases.json> <observer.mjs>");
}

const { InboundObserver, instrumentTransport } = await import(pathToFileURL(observerPath).href);
const document = JSON.parse(readFileSync(casesPath, "utf8"));

let next = 2000;
function take() {
  const value = next;
  next += 1;
  return value;
}

function request(id, method) {
  return { jsonrpc: "2.0", id, method, params: {} };
}

function response(id) {
  return { jsonrpc: "2.0", id, result: {} };
}

function project(proof) {
  const failed = Boolean(proof.reply_observed) || Number(proof.unmatched_responses) > 0;
  return {
    check_outcome: failed ? "failed" : "passed",
    qualification: false,
    exit_code: failed ? 1 : 0,
  };
}

function oneCase(testCase) {
  const observer = new InboundObserver(`barrier-${testCase.name}`);
  const priorIds = [];
  for (let index = 0; index < (testCase.prior_requests || 0); index += 1) {
    const id = take();
    priorIds.push(id);
    observer.request_started(request(id, index === 0 ? "tools/call" : "ping"));
    if (testCase.locally_abandoned_prior) {
      observer.request_locally_abandoned(id, "local timeout or cancellation");
    }
  }
  const barrierId = take();
  observer.begin_barrier(barrierId, priorIds);
  observer.request_started(request(barrierId, "ping"));
  if (testCase.barrier_response === "timeout" || testCase.barrier_response === "error") {
    observer.barrierError =
      testCase.barrier_response === "timeout" ? "barrier ping timed out" : "barrier ping failed";
  } else {
    if (testCase.prior_responses_before_barrier) {
      for (const id of priorIds) observer.observe(response(id));
    }
    if (testCase.barrier_response !== "missing") observer.observe(response(barrierId));
    if (!testCase.prior_responses_before_barrier) {
      for (const id of priorIds) observer.observe(response(id));
    }
  }
  const proof = observer.finish_barrier();
  const result = {
    name: `typescript:${testCase.name}`,
    expected_complete: Boolean(testCase.expected_complete),
    quiescence: proof,
  };
  if (testCase.post_barrier) {
    const testId = take();
    const pingId = take();
    observer.begin(testCase.post_barrier === "test_id_reply" ? [testId] : []);
    observer.expect(pingId, { window: true });
    observer.observe(response(pingId));
    observer.observe(response(testCase.post_barrier === "test_id_reply" ? testId : take()));
    const unknown = observer.finish();
    result.unknown_window = unknown;
    result.projected = project(unknown);
  } else {
    result.projected = {
      check_outcome: proof.complete ? "passed" : "blocked",
      qualification: false,
      exit_code: proof.complete ? 0 : 2,
    };
  }
  return result;
}

process.stdout.write(JSON.stringify({
  schema_version: 1,
  observer: "typescript-sdk-transport",
  cases: document.cases.map(oneCase),
  outbound: await (async () => {
    const observer = new InboundObserver("write-tracking");
    const sent = [];
    const inner = {
      async send(message) {
        sent.push(message);
        return "sent";
      },
      onmessage: null,
    };
    const transport = instrumentTransport(inner, observer);
    const id = take();
    const message = request(id, "tools/call");
    const result = await transport.send(message);
    return {
      result,
      sent: sent.length,
      same_message: sent[0] === message,
      pending_request_ids: observer.pending_request_ids(),
    };
  })(),
}));
