// Low-level inbound-response observation for the pinned TypeScript SDK transport.
// The transport proxy observes messages before Protocol routes them and then
// invokes the original handler, preserving SDK request correlation.

export class InboundObserver {
  constructor(name = "typescript-sdk-transport") {
    this.name = name;
    this.active = false;
    this.testIds = new Set();
    this.expectedIds = new Set();
    this.observedResponses = 0;
    this.probeWindows = 0;
    this.replyIds = [];
    this.unmatchedIds = [];
    this.pendingRequests = new Map();
    this.abandonedRequests = new Map();
    this.barrierActive = false;
    this.barrierId = null;
    this.barrierPriorIds = [];
    this.barrierSeen = false;
    this.barrierPendingPriorIds = [];
    this.barrierLatePriorIds = [];
    this.barrierStarted = null;
    this.barrierElapsedMs = null;
    this.barrierError = null;
    this.barrierProof = null;
  }

  request_started(message) {
    if (!message || typeof message !== "object") return;
    if (typeof message.method !== "string" || message.id === undefined) return;
    this.pendingRequests.set(message.id, message.method);
  }

  request_locally_abandoned(requestId, reason) {
    if (this.pendingRequests.has(requestId)) {
      this.abandonedRequests.set(requestId, String(reason).slice(0, 240));
    }
  }

  pending_request_ids() {
    return [...this.pendingRequests.keys()];
  }

  begin_barrier(barrierId, priorIds) {
    this.barrierActive = true;
    this.barrierId = barrierId;
    this.barrierPriorIds = [...priorIds];
    this.barrierSeen = false;
    this.barrierPendingPriorIds = [];
    this.barrierLatePriorIds = [];
    this.barrierStarted = Date.now();
    this.barrierElapsedMs = null;
    this.barrierError = null;
  }

  finish_barrier() {
    if (this.barrierStarted !== null && this.barrierElapsedMs === null) {
      this.barrierElapsedMs = Math.max(0, Date.now() - this.barrierStarted);
    }
    const barrierPending = this.pendingRequests.has(this.barrierId);
    const complete =
      this.barrierSeen &&
      !barrierPending &&
      this.barrierPendingPriorIds.length === 0 &&
      this.barrierLatePriorIds.length === 0 &&
      this.barrierError === null;
    const proof = {
      barrier_id: this.barrierId,
      prior_ids: [...this.barrierPriorIds],
      pending_prior_ids: [...this.barrierPendingPriorIds],
      late_prior_ids: [...this.barrierLatePriorIds],
      barrier_elapsed_ms: this.barrierElapsedMs ?? 0,
      barrier_pending: barrierPending,
      error: this.barrierError,
      complete,
    };
    this.barrierProof = proof;
    this.barrierActive = false;
    return proof;
  }

  begin(testIds) {
    this.active = true;
    this.testIds = new Set(testIds);
    this.expectedIds = new Set();
    this.observedResponses = 0;
    this.probeWindows = 0;
    this.replyIds = [];
    this.unmatchedIds = [];
  }

  expect(requestId, { window = false } = {}) {
    this.expectedIds.add(requestId);
    if (window) this.probeWindows += 1;
  }

  addTestId(requestId) {
    this.testIds.add(requestId);
  }

  observe(message) {
    if (!message || typeof message !== "object") return;
    const isResponse =
      Object.prototype.hasOwnProperty.call(message, "id") &&
      (Object.prototype.hasOwnProperty.call(message, "result") ||
        Object.prototype.hasOwnProperty.call(message, "error")) &&
      !Object.prototype.hasOwnProperty.call(message, "method");
    if (!isResponse) return;
    const requestId = message.id;
    if (this.barrierActive) {
      if (requestId === this.barrierId) {
        this.barrierSeen = true;
        if (this.barrierStarted !== null) {
          this.barrierElapsedMs = Math.max(0, Date.now() - this.barrierStarted);
        }
        this.barrierPendingPriorIds = this.barrierPriorIds.filter((value) =>
          this.pendingRequests.has(value),
        );
      } else if (this.barrierSeen && this.barrierPriorIds.includes(requestId)) {
        this.barrierLatePriorIds.push(requestId);
      }
    }
    this.pendingRequests.delete(requestId);
    this.abandonedRequests.delete(requestId);
    if (!this.active) return;
    this.observedResponses += 1;
    if (this.testIds.has(requestId)) {
      this.replyIds.push(requestId);
      return;
    }
    if (this.expectedIds.has(requestId)) {
      this.expectedIds.delete(requestId);
      return;
    }
    this.unmatchedIds.push(requestId);
  }

  proof() {
    return {
      observer: this.name,
      reply_observed: this.replyIds.length > 0,
      observed_responses: this.observedResponses,
      unmatched_responses: this.unmatchedIds.length,
      probe_windows: this.probeWindows,
      responses_complete:
        this.probeWindows >= 1 && this.observedResponses >= this.probeWindows,
      reply_ids: [...this.replyIds],
      unmatched_ids: [...this.unmatchedIds],
      quiescence: this.barrierProof,
    };
  }

  finish() {
    const proof = this.proof();
    this.active = false;
    return proof;
  }
}

export function instrumentTransport(inner, observer) {
  return new Proxy(inner, {
    get(target, property) {
      const value = Reflect.get(target, property, target);
      if (property === "send") {
        return async (message, options) => {
          observer.request_started(message);
          return target.send(message, options);
        };
      }
      return typeof value === "function" ? value.bind(target) : value;
    },
    set(target, property, value) {
      if (property === "onmessage") {
        target.onmessage = (message, extra) => {
          observer.observe(message);
          if (typeof value === "function") value(message, extra);
        };
        return true;
      }
      target[property] = value;
      return true;
    },
  });
}
