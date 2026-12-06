# Independent MCP client fixtures

MCP-01 requires two maintained stdio clients from **different implementations**.
This directory pins those clients and contains only thin adapters that call the
public SDK session APIs. The adapters do not implement JSON-RPC framing,
initialize negotiation or response correlation themselves:

| Client | Pinned implementation | Runtime |
| --- | --- | --- |
| Python | `modelcontextprotocol/python-sdk` (`mcp==1.30.0`) | Python 3.10+ |
| TypeScript | `@modelcontextprotocol/sdk@1.32.2` | Node.js 18+ |

Install them explicitly before running the qualification harness:

```sh
python3 -m venv .venv
.venv/bin/pip install -r tests/fixtures/mcp-clients/python/requirements.lock

npm ci --prefix tests/fixtures/mcp-clients/typescript
```

Then pass the interpreter that owns `mcp` with `--python` and Node with
`--node`. The harness exits 2 and prints these exact prerequisites when a
client is missing. It never substitutes the repository's JSON-RPC control
wrapper for either independent client.

The Python adapter uses `mcp.client.stdio.stdio_client` and
`mcp.ClientSession`. The TypeScript adapter uses
`@modelcontextprotocol/sdk/client/index.js` and
`@modelcontextprotocol/sdk/client/stdio.js`. Both spawn the real
`mcp-reaper` executable over stdio.

## Qualification rules

- A non-synthetic run must supply both the stock and extension profiles and at
  least one actual `--expected-extension` name. Without both, it exits 2 and
  never reports native qualification.
- An empty expected-extension list cannot make stock absence pass vacuously.
  Both extension absence/presence checks become blocked, and a native run
  exits 2.
- `in_flight_cancellation` is projected from the client observation. A true
  observation is `passed` with its transcript. The current server limitation is
  `unsupported`; an unexplained false observation is `failed`.
- `unknown_tool` and `unknown_cancellation` are required checks; the latter
  records unknown, completed, duplicate and no-client-reply cancellation
  notifications explicitly rather than a generic success string. Missing
  observations become `blocked`; observed failures remain `failed`.
- `unknown_cancellation` carries an `observation` proof measured by a low-level
  inbound-response observer installed before the probes. It counts expected,
  test-ID and unmatched responses. A measured test-ID reply or unmatched
  response forces `failed`; missing or insufficient proof blocks qualification.
  `qualification:true` is impossible with `reply_observed:true`, a nonempty
  reply-ID list, or an unmatched response.
- Before the unknown-cancellation window, both runners perform a real
  quiescence barrier: one bounded ping request after the in-flight probe. The
  observer tracks outbound request IDs and keeps locally abandoned IDs pending
  until their inbound response arrives. `quiescence.complete` is true only
  when every prior request settled before the barrier response and no prior
  response arrived later. Incomplete/out-of-order barrier proof is `blocked`;
  parallel-server ambiguity never becomes a pass. The transcript records a
  `cancellation_drain` event with the barrier ID, timing, prior/pending/late IDs
  and outcome.

  Shared observer API in both SDK adapters:

  ```text
  request_started(message)
  request_locally_abandoned(id, reason)
  pending_request_ids()
  begin_barrier(barrier_id, prior_ids)
  finish_barrier() -> quiescence proof
  ```

  Python wraps both SDK streams (`ObservedReadStream`, `ObservedWriteStream`);
  TypeScript wraps the transport `send` and `onmessage` hooks. The quiescence
  proof fields are `barrier_id`, `prior_ids`, `pending_prior_ids`,
  `late_prior_ids`, `barrier_elapsed_ms`, `barrier_pending`, `error`, and
  `complete`.
- `unsupported_version` is a required check and a failure is retained. The
  negotiated protocol from that retry is stored as
  `negotiated_after_unsupported`.
- `profile_kind` is `stock`, `extensions`, or `synthetic`. `qualification` is
  true only for a complete native stock+extension run whose applicable checks
  all passed. Synthetic protocol runs are always partial and never
  qualification.
- Exit codes: 1 for a failed check or runner failure, 2 for missing/blocked
  required native evidence, 0 only when the requested run has complete
  observations. Synthetic protocol-only runs may exit 0 but remain
  `qualification:false`.

Run the host-free projection tests with:

```sh
python3 scripts/test-mcp-client-records.py
```

With the pinned environment above, the same tests also run the actual-SDK in-memory
transport observer checks:

```sh
.venv/bin/python scripts/test-mcp-client-records.py
```

On Windows, use `.venv\Scripts\python.exe` and `.venv\Scripts\pip.exe`.
Keep virtual environments under the ignored `.venv/` directory or outside the
checkout so they do not become authenticated source files.
