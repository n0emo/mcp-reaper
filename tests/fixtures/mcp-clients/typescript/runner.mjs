#!/usr/bin/env node
// Thin adapter over the pinned independent TypeScript MCP SDK client.
// JSON-RPC framing, initialize negotiation and response correlation come from
// @modelcontextprotocol/sdk. This file only drives its public Client API.

import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import process from "node:process";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { Protocol } from "@modelcontextprotocol/sdk/shared/protocol.js";
import {
  InitializeResultSchema,
  LATEST_PROTOCOL_VERSION,
  SUPPORTED_PROTOCOL_VERSIONS,
} from "@modelcontextprotocol/sdk/types.js";
import { InboundObserver, instrumentTransport } from "./observer.mjs";

const IMPLEMENTATION = "@modelcontextprotocol/sdk";
const TIMEOUT_MS = 10_000;

// Protocol is abstract; the low-level negotiation probe only needs transport
// request/response, not client capability gating.
class NegotiationProtocol extends Protocol {
  assertCapabilityForMethod() {}
  assertNotificationCapability() {}
  assertRequestHandlerCapability() {}
  assertTaskCapability() {}
  assertTaskHandlerCapability() {}
}

function event(transcript, kind, fields = {}) {
  transcript.push({ kind, ...fields });
}

function check(ok, detail) {
  return { ok: Boolean(ok), detail };
}

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function withTimeout(promise, milliseconds) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`timed out after ${milliseconds} ms`)), milliseconds);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function transportFor(args) {
  return new StdioClientTransport({
    command: args["server-binary"],
    args: ["--bridge-dir", args["bridge-dir"], "--timeout-ms", String(args["server-timeout-ms"])],
    stderr: "inherit",
  });
}

async function clientFor(args) {
  const client = new Client(
    { name: "mcp-reaper-independent-test", version: "1" },
    { capabilities: {} },
  );
  let negotiated = null;
  const original = client.request.bind(client);
  client.request = async (request, resultSchema, options) => {
    const result = await original(request, resultSchema, options);
    if (request?.method === "initialize") {
      negotiated = result?.protocolVersion ?? null;
    }
    return result;
  };
  const observer = new InboundObserver();
  await client.connect(instrumentTransport(transportFor(args), observer));
  client.__negotiatedProtocol = negotiated;
  client.__inboundObserver = observer;
  return client;
}

async function call(client, transcript, name, argumentsValue) {
  const started = Date.now();
  try {
    const result = await client.callTool({ name, arguments: argumentsValue });
    event(transcript, "tool_result", {
      tool: name,
      elapsed_ms: Date.now() - started,
      is_error: result.isError ?? null,
    });
    return { result };
  } catch (error) {
    event(transcript, "tool_error", {
      tool: name,
      elapsed_ms: Date.now() - started,
      error: error?.name ?? "Error",
      message: String(error?.message ?? error).slice(0, 512),
    });
    return { error };
  }
}

export async function observeExtensionSearch(client, transcript) {
  const { result } = await call(client, transcript, "search_extensions", { query: "", limit: 100 });
  if (!result || result.isError) return null;
  const inventory = result.structuredContent;
  if (Array.isArray(inventory?.entries) && Number.isInteger(inventory.total)) {
    return inventory;
  }
  return null;
}

async function exerciseTools(client, transcript) {
  const listed = await client.listTools();
  const names = listed.tools.map((tool) => tool.name);
  event(transcript, "tools_list", { count: names.length });

  let structured;
  {
    const { result, error } = await call(client, transcript, "get_project_name", {});
    if (error || !result) {
      structured = check(false, `get_project_name failed: ${error}`);
    } else if (result.isError) {
      structured = check(false, "get_project_name unexpectedly returned isError");
    } else if (result.structuredContent === undefined) {
      structured = check(false, "get_project_name omitted structuredContent");
    } else {
      structured = check(true, "get_project_name returned structuredContent and text");
    }
  }

  let toolError;
  {
    const { result, error } = await call(client, transcript, "get_project_name", { extra: true });
    if (error || !result) {
      toolError = check(false, `invalid arguments raised instead of a tool result: ${error}`);
    } else {
      const text = result.content?.[0]?.text ?? "";
      toolError = check(
        result.isError === true && text.length > 0,
        result.isError === true ? "invalid arguments returned isError plus text" : "invalid arguments did not set isError",
      );
    }
  }

  let unknownTool;
  try {
    await client.callTool({ name: "no_such_tool", arguments: {} });
    unknownTool = check(false, "unknown tool did not raise a JSON-RPC error");
  } catch (error) {
    unknownTool = check(error?.code === -32602, `unknown tool produced code ${error?.code ?? "null"}`);
  }
  return { names, structured, toolError, unknownTool };
}

async function exerciseCancellation(client, transcript, observer, cancelTool, cancelArguments, cancelAfterMs, pingTimeoutMs) {
  if (!cancelTool) {
    return { cancellation: check(false, "No blocking tool was supplied.") };
  }
  const controller = new AbortController();
  const requestId = client._requestMessageId;
  const pending = client
    .callTool({ name: cancelTool, arguments: cancelArguments }, undefined, {
      signal: controller.signal,
      timeout: TIMEOUT_MS,
    })
    .then((result) => ({ result }))
    .catch((error) => ({ error }));
  await sleep(cancelAfterMs);
  controller.abort("MCP-01 in-flight cancellation probe");
  observer.request_locally_abandoned(requestId, "in-flight cancellation abort");
  event(transcript, "cancellation_sent", { tool: cancelTool });

  const pingStarted = Date.now();
  const pingId = client._requestMessageId;
  let pingProgressed = false;
  let pingError = null;
  try {
    await withTimeout(client.ping(), pingTimeoutMs);
    pingProgressed = true;
  } catch (error) {
    pingError = String(error?.message ?? error);
    observer.request_locally_abandoned(pingId, "in-flight ping timeout");
  }
  event(transcript, "ping", {
    progressed: pingProgressed,
    elapsed_ms: Date.now() - pingStarted,
    error: pingError,
  });
  const settled = await withTimeout(pending, TIMEOUT_MS).catch((error) => ({ error }));
  event(transcript, "cancelled_call_settled", {
    late: Boolean(settled.result),
    error: settled.error ? String(settled.error?.message ?? settled.error) : null,
  });
  const detail = pingProgressed
    ? "SDK sent notifications/cancelled; ping progressed while the call settled"
    : "SDK sent notifications/cancelled; ping did not progress while the single-threaded handler was still running";
  return {
    cancellation: check(false, `${detail} (request cancellation unsupported by this server)`),
    settled,
  };
}

async function quiesceBeforeUnknownCancellation(client, observer, transcript) {
  const priorIds = observer.pending_request_ids();
  const barrierId = client._requestMessageId;
  observer.begin_barrier(barrierId, priorIds);
  const started = Date.now();
  try {
    await withTimeout(client.ping(), TIMEOUT_MS);
  } catch (error) {
    observer.barrierError = String(error?.message ?? error).slice(0, 240);
  }
  const proof = observer.finish_barrier();
  event(transcript, "cancellation_drain", proof);
  return proof;
}

async function exerciseUnknownCancellations(client, transcript, observer, quiescence) {
  // The SDK transport observer is active before the first notification and
  // counts every inbound response by JSON-RPC ID.
  if (!quiescence.complete) {
    const value = check(
      false,
      `quiescence barrier was incomplete before the unknown-cancellation window: ${JSON.stringify(quiescence)}`,
    );
    value.observation = observer.proof();
    return value;
  }
  const observations = [];

  async function send(requestId, label) {
    try {
      await client.notification({
        method: "notifications/cancelled",
        params: { requestId, reason: `MCP-01 ${label} cancellation probe` },
      });
      event(transcript, "cancellation_notification_sent", { label, request_id: requestId });
      return null;
    } catch (error) {
      const problem = `send ${error?.name ?? "Error"}: ${error?.message ?? error}`;
      event(transcript, "cancellation_notification_error", {
        label,
        request_id: requestId,
        error: problem,
      });
      return problem;
    }
  }

  async function ping(label) {
    const started = Date.now();
    observer.expect(client._requestMessageId, { window: true });
    try {
      await withTimeout(client.ping(), TIMEOUT_MS);
      event(transcript, "cancellation_ping", {
        label,
        progressed: true,
        elapsed_ms: Date.now() - started,
      });
      return null;
    } catch (error) {
      const problem = `ping ${error?.name ?? "Error"}: ${error?.message ?? error}`;
      event(transcript, "cancellation_ping", {
        label,
        progressed: false,
        elapsed_ms: Date.now() - started,
        error: problem,
      });
      return problem;
    }
  }

  async function probe(caseName, requestId, notifications = 1) {
    const problems = [];
    for (let index = 0; index < notifications; index += 1) {
      const problem = await send(requestId, caseName);
      if (problem) problems.push(problem);
    }
    const problem = await ping(caseName);
    if (problem) problems.push(problem);
    observations.push({
      case: caseName,
      request_id: requestId,
      notifications,
      ok: problems.length === 0,
      problems,
    });
  }

  const unknownId = 987654321;
  observer.begin([unknownId]);
  await probe("unknown", unknownId);
  await probe("duplicate", unknownId, 2);

  const completedId = client._requestMessageId;
  observer.expect(completedId);
  const completed = await call(client, transcript, "get_project_name", {});
  if (completed.error || !completed.result) {
    observations.push({
      case: "completed",
      request_id: completedId,
      notifications: 0,
      ok: false,
      problems: [`completed request failed: ${completed.error ?? "no result"}`],
    });
  } else {
    observer.addTestId(completedId);
    await probe("completed", completedId);
  }

  await sleep(50);
  const proof = observer.finish();
  const measuredOk =
    !proof.reply_observed &&
    proof.unmatched_responses === 0 &&
    proof.observed_responses >= proof.probe_windows &&
    proof.probe_windows >= 1;
  const detail =
    observations
      .map((item) =>
        item.ok
          ? `${item.case} id ${item.request_id}: ${item.notifications} notification(s), ping ok`
          : `${item.case} id ${item.request_id}: ${item.problems.join("; ")}`,
      )
      .join("; ") +
    `; measured inbound responses=${proof.observed_responses} windows=${proof.probe_windows}` +
    ` test_reply_observed=${proof.reply_observed} test_reply_ids=${JSON.stringify(proof.reply_ids)}` +
    ` unmatched=${JSON.stringify(proof.unmatched_ids)}`;
  const value = check(observations.every((item) => item.ok) && measuredOk, detail);
  value.observation = proof;
  return value;
}

async function exerciseJobCancellation(client, transcript, enabled) {
  if (!enabled) {
    return check(false, "Cooperative job cancellation was not requested for this profile.");
  }
  const listed = await client.listTools();
  const names = new Set(listed.tools.map((tool) => tool.name));
  const required = ["start_lua_job", "cancel_job", "get_job", "list_instances", "list_projects"];
  if (!required.every((name) => names.has(name))) {
    return check(false, "Required job tools are not registered.");
  }
  const instances = await call(client, transcript, "list_instances", {});
  const available = (instances.result?.structuredContent?.instances ?? []).filter((row) => row.available);
  if (available.length === 0) {
    return check(false, "No live REAPER instance is available for a job probe.");
  }
  const instanceId = available[0].instance_id;
  const projects = await call(client, transcript, "list_projects", {
    target: { instance_id: instanceId },
  });
  const project = projects.result?.structuredContent?.projects?.[0];
  if (!project) {
    return check(false, "No project is available for a job probe.");
  }
  const target = { instance_id: instanceId, project_id: project.project_id };
  const started = await call(client, transcript, "start_lua_job", {
    target,
    source: "for i = 1, 400 do coroutine.yield(0.01) end return 'finished'",
    deadline_seconds: 20,
  });
  const jobId = started.result?.structuredContent?.job?.job_id;
  if (!jobId) {
    return check(false, `start_lua_job omitted a job_id: ${started.error ?? "no structured result"}`);
  }
  await call(client, transcript, "cancel_job", { job_id: jobId });
  const observed = await call(client, transcript, "get_job", { job_id: jobId });
  const state = observed.result?.structuredContent?.job?.state;
  return check(
    state === "cancelled" || state === "completed",
    `terminal cooperative job state was ${JSON.stringify(state)}`,
  );
}

async function exerciseNegotiationRetry(args, transcript) {
  let transport;
  let protocol;
  try {
    transport = transportFor(args);
    protocol = new NegotiationProtocol({});
    await protocol.connect(transport);
    const result = await protocol.request(
      {
        method: "initialize",
        params: {
          protocolVersion: "1999-01-01",
          capabilities: {},
          clientInfo: { name: "mcp-reaper-independent-test", version: "1" },
        },
      },
      InitializeResultSchema,
    );
    event(transcript, "unsupported_negotiation", { negotiated: result.protocolVersion });
    const accepted = SUPPORTED_PROTOCOL_VERSIONS.includes(result.protocolVersion);
    return {
      check: check(
        accepted && result.protocolVersion === LATEST_PROTOCOL_VERSION,
        `unsupported request negotiated ${result.protocolVersion}`,
      ),
      negotiated: result.protocolVersion,
    };
  } catch (error) {
    return {
      check: check(false, `unsupported-version negotiation failed: ${error?.message ?? error}`),
      negotiated: null,
    };
  } finally {
    await protocol?.close().catch(() => {});
  }
}

async function exerciseDisconnectRecovery(args, transcript, cancelTool, cancelArguments) {
  let client;
  try {
    client = await clientFor(args);
    const pending = client
      .callTool({ name: cancelTool, arguments: cancelArguments }, undefined, { timeout: TIMEOUT_MS })
      .catch(() => undefined);
    await sleep(150);
    await client.close();
    pending.catch(() => {});
  } catch (error) {
    event(transcript, "disconnect", { error: String(error?.message ?? error) });
  }
  try {
    const recovered = await clientFor(args);
    await withTimeout(recovered.ping(), TIMEOUT_MS);
    await recovered.close();
    return check(true, "A fresh stdio session initialized and pinged after a dropped transport.");
  } catch (error) {
    return check(false, `fresh stdio session failed after a dropped transport: ${error?.message ?? error}`);
  }
}

async function run(args) {
  const transcript = [];
  const cancelArguments = args["cancel-arguments"] ? JSON.parse(args["cancel-arguments"]) : {};
  const client = await clientFor(args);
  const initialized = client.getServerVersion();
  event(transcript, "initialize", {
    server: initialized?.name ?? null,
    version: initialized?.version ?? null,
  });
  const tools = await exerciseTools(client, transcript);
  const negotiatedProtocol = client.__negotiatedProtocol ?? LATEST_PROTOCOL_VERSION;

  let extension = null;
  if (args["extension-search"] && tools.names.includes("search_extensions")) {
    extension = await observeExtensionSearch(client, transcript);
  }

  const { cancellation } = await exerciseCancellation(
    client,
    transcript,
    client.__inboundObserver,
    args["cancel-tool"],
    cancelArguments,
    Number(args["cancel-after-ms"]),
    Number(args["ping-timeout-ms"]),
  );
  const quiescence = await quiesceBeforeUnknownCancellation(
    client,
    client.__inboundObserver,
    transcript,
  );
  const unknownCancellation = await exerciseUnknownCancellations(
    client,
    transcript,
    client.__inboundObserver,
    quiescence,
  );
  const jobCancellation = await exerciseJobCancellation(client, transcript, args["job-cancellation"]);
  await client.close();

  const negotiation = await exerciseNegotiationRetry(args, transcript);
  const disconnect = await exerciseDisconnectRecovery(
    args,
    transcript,
    args["cancel-tool"],
    cancelArguments,
  );

  const packageJson = JSON.parse(
    readFileSync(new URL("./node_modules/@modelcontextprotocol/sdk/package.json", import.meta.url), "utf8"),
  );
  return {
    schema_version: 1,
    client: "typescript-mcp-sdk",
    client_version: packageJson.version,
    implementation: IMPLEMENTATION,
    runtime: `node ${process.version}`,
    requested_protocol: LATEST_PROTOCOL_VERSION,
    negotiated_protocol: negotiatedProtocol,
    server_info: { name: initialized?.name ?? null, version: initialized?.version ?? null },
    tools: tools.names,
    checks: {
      initialize: check(Boolean(initialized), `connected to ${initialized?.name ?? "unknown server"}`),
      structured_result: tools.structured,
      tool_error: tools.toolError,
      unknown_tool: tools.unknownTool,
      unsupported_version: negotiation.check,
      negotiated_after_unsupported: negotiation.negotiated,
      extension_search: extension,
      in_flight_cancellation: cancellation,
      unknown_cancellation: unknownCancellation,
      cooperative_job_cancellation: jobCancellation,
      disconnect_recovery: disconnect,
    },
    transcript,
  };
}

async function main() {
  const { values: args } = parseArgs({
    options: {
      "server-binary": { type: "string" },
      "bridge-dir": { type: "string" },
      "server-timeout-ms": { type: "string", default: "5000" },
      "cancel-tool": { type: "string", default: "" },
      "cancel-arguments": { type: "string", default: "" },
      "cancel-after-ms": { type: "string", default: "150" },
      "ping-timeout-ms": { type: "string", default: "400" },
      "job-cancellation": { type: "boolean", default: false },
      "extension-search": { type: "boolean", default: false },
      output: { type: "string" },
    },
  });

  if (!args["server-binary"] || !args["bridge-dir"] || !args.output) {
    console.error("--server-binary, --bridge-dir and --output are required");
    process.exit(2);
  }
  const result = await run(args);
  writeFileSync(args.output, `${JSON.stringify(result, null, 2)}\n`);
}

if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  main().catch((error) => {
    console.error(error);
    process.exit(1);
  });
}
