"""Low-level inbound-response observation for the pinned Python SDK transport.

The wrapper is installed before cancellation probes. It observes every JSON-RPC
message yielded by the SDK's read stream, passes it through unchanged, and
counts responses by routing ID. Test cancellation IDs and unmatched response
IDs are measured, not declared.
"""

import time

from mcp import types


class InboundObserver:
    def __init__(self, name="python-sdk-read-stream"):
        self.name = name
        self.active = False
        self.test_ids = set()
        self.expected_ids = set()
        self.observed_responses = 0
        self.probe_windows = 0
        self.reply_ids = []
        self.unmatched_ids = []
        self.pending_requests = {}
        self.abandoned_requests = {}
        self.barrier_active = False
        self.barrier_id = None
        self.barrier_prior_ids = []
        self.barrier_seen = False
        self.barrier_pending_prior_ids = []
        self.barrier_late_prior_ids = []
        self.barrier_started = None
        self.barrier_elapsed_ms = None
        self.barrier_error = None
        self.barrier_proof = None

    def request_started(self, message):
        root = getattr(message, "root", message)
        if not isinstance(root, types.JSONRPCRequest):
            return
        request_id = getattr(root, "id", None)
        if request_id is None:
            return
        self.pending_requests[request_id] = getattr(root, "method", "unknown")

    def request_locally_abandoned(self, request_id, reason):
        # The wire request remains pending until its inbound response arrives.
        if request_id in self.pending_requests:
            self.abandoned_requests[request_id] = str(reason)[:240]

    def pending_request_ids(self):
        return list(self.pending_requests)

    def begin_barrier(self, barrier_id, prior_ids):
        self.barrier_active = True
        self.barrier_id = barrier_id
        self.barrier_prior_ids = list(prior_ids)
        self.barrier_seen = False
        self.barrier_pending_prior_ids = []
        self.barrier_late_prior_ids = []
        self.barrier_started = time.monotonic()
        self.barrier_elapsed_ms = None
        self.barrier_error = None

    def finish_barrier(self):
        if self.barrier_started is not None and self.barrier_elapsed_ms is None:
            self.barrier_elapsed_ms = max(
                0, int(round((time.monotonic() - self.barrier_started) * 1000))
            )
        barrier_pending = self.barrier_id in self.pending_requests
        complete = (
            self.barrier_seen
            and not barrier_pending
            and not self.barrier_pending_prior_ids
            and not self.barrier_late_prior_ids
            and self.barrier_error is None
        )
        proof = {
            "barrier_id": self.barrier_id,
            "prior_ids": list(self.barrier_prior_ids),
            "pending_prior_ids": list(self.barrier_pending_prior_ids),
            "late_prior_ids": list(self.barrier_late_prior_ids),
            "barrier_elapsed_ms": self.barrier_elapsed_ms
            if self.barrier_elapsed_ms is not None
            else 0,
            "barrier_pending": barrier_pending,
            "error": self.barrier_error,
            "complete": complete,
        }
        self.barrier_proof = proof
        self.barrier_active = False
        return proof

    def begin(self, test_ids):
        self.active = True
        self.test_ids = set(test_ids)
        self.expected_ids = set()
        self.observed_responses = 0
        self.probe_windows = 0
        self.reply_ids = []
        self.unmatched_ids = []

    def expect(self, request_id, *, window=False):
        self.expected_ids.add(request_id)
        if window:
            self.probe_windows += 1

    def add_test_id(self, request_id):
        self.test_ids.add(request_id)

    def observe(self, message):
        root = getattr(message, "root", message)
        if not isinstance(root, (types.JSONRPCResponse, types.JSONRPCError)):
            return
        request_id = getattr(root, "id", None)
        if self.barrier_active:
            if request_id == self.barrier_id:
                self.barrier_seen = True
                if self.barrier_started is not None:
                    self.barrier_elapsed_ms = max(
                        0, int(round((time.monotonic() - self.barrier_started) * 1000))
                    )
                self.barrier_pending_prior_ids = [
                    value
                    for value in self.barrier_prior_ids
                    if value in self.pending_requests
                ]
            elif request_id in self.barrier_prior_ids and self.barrier_seen:
                self.barrier_late_prior_ids.append(request_id)
        self.pending_requests.pop(request_id, None)
        self.abandoned_requests.pop(request_id, None)
        if not self.active:
            return
        self.observed_responses += 1
        if request_id in self.test_ids:
            self.reply_ids.append(request_id)
            return
        if request_id in self.expected_ids:
            self.expected_ids.discard(request_id)
            return
        self.unmatched_ids.append(request_id)

    def proof(self):
        return {
            "observer": self.name,
            "reply_observed": bool(self.reply_ids),
            "observed_responses": self.observed_responses,
            "unmatched_responses": len(self.unmatched_ids),
            "probe_windows": self.probe_windows,
            "responses_complete": (
                self.probe_windows >= 1
                and self.observed_responses >= self.probe_windows
            ),
            "reply_ids": list(self.reply_ids),
            "unmatched_ids": list(self.unmatched_ids),
            "quiescence": self.barrier_proof,
        }

    def finish(self):
        proof = self.proof()
        self.active = False
        return proof


class ObservedWriteStream:
    """Async write-stream proxy that records outbound JSON-RPC requests."""

    def __init__(self, stream, observer):
        self._stream = stream
        self._observer = observer

    async def __aenter__(self):
        entered = getattr(self._stream, "__aenter__", None)
        if entered is not None:
            await entered()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        exited = getattr(self._stream, "__aexit__", None)
        if exited is not None:
            return await exited(exc_type, exc, tb)
        return False

    async def aclose(self):
        close = getattr(self._stream, "aclose", None)
        if close is not None:
            await close()

    async def send(self, item):
        message = getattr(item, "message", None)
        if message is not None:
            self._observer.request_started(message)
        return await self._stream.send(item)


class ObservedReadStream:
    """Async stream proxy that observes messages before the SDK routes them."""

    def __init__(self, stream, observer):
        self._stream = stream
        self._observer = observer

    async def __aenter__(self):
        entered = getattr(self._stream, "__aenter__", None)
        if entered is not None:
            await entered()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        exited = getattr(self._stream, "__aexit__", None)
        if exited is not None:
            return await exited(exc_type, exc, tb)
        return False

    async def aclose(self):
        close = getattr(self._stream, "aclose", None)
        if close is not None:
            await close()

    async def receive(self):
        item = await self._stream.receive()
        message = getattr(item, "message", None)
        if message is not None:
            self._observer.observe(message)
        return item

    async def _iterate(self):
        async for item in self._stream:
            message = getattr(item, "message", None)
            if message is not None:
                self._observer.observe(message)
            yield item

    def __aiter__(self):
        return self._iterate()
