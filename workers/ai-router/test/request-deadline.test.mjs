import test from "node:test";
import assert from "node:assert/strict";
import {
  MODEL_ATTEMPT_MAX_MS,
  ANALYTICS_BATCH_MAX_MS,
  ANALYTICS_SCAN_MAX_MS,
  REQUEST_DEADLINE_MS,
  RESPONSE_RESERVE_MS,
  analyticsBatchBudgetMs,
  modelAttemptTimeoutMs,
} from "../src/request-deadline.mjs";

test("model calls receive a bounded timeout", () => {
  const now = 1_000;
  const deadline = now + REQUEST_DEADLINE_MS;
  assert.equal(modelAttemptTimeoutMs(deadline, () => now), MODEL_ATTEMPT_MAX_MS);
});

test("fallback time shrinks with the shared request deadline", () => {
  const now = 1_000;
  const deadline = now + REQUEST_DEADLINE_MS;
  assert.equal(modelAttemptTimeoutMs(deadline, () => now + 80_000), 15_000);
});

test("five fully timed-out model attempts stay inside the router deadline", () => {
  const start = 1_000;
  const deadline = start + REQUEST_DEADLINE_MS;
  let now = start;
  while (true) {
    const timeout = modelAttemptTimeoutMs(deadline, () => now);
    if (timeout === 0) break;
    assert.ok(timeout > 0);
    now += timeout;
  }
  assert.ok(now <= deadline - RESPONSE_RESERVE_MS);
});

test("a previous slow attempt reduces later fallback time", () => {
  const start = 1_000;
  const deadline = start + REQUEST_DEADLINE_MS;
  const now = () => start + 70_000;
  assert.equal(modelAttemptTimeoutMs(deadline, now), 25_000);
});

test("no model call starts when the response reserve is exhausted", () => {
  const now = 1_000;
  const deadline = now + RESPONSE_RESERVE_MS;
  assert.equal(modelAttemptTimeoutMs(deadline, () => now), 0);
});

test("analytics scans are capped and budgeted across every configured account batch", () => {
  const now = 1_000;
  const deadline = now + ANALYTICS_SCAN_MAX_MS;
  const remainingBatches = 20;
  const perBatch = analyticsBatchBudgetMs(deadline, remainingBatches, () => now);
  assert.equal(perBatch, Math.floor(ANALYTICS_SCAN_MAX_MS / remainingBatches));
  assert.ok(perBatch < ANALYTICS_BATCH_MAX_MS);
});

test("analytics batches never receive time after their shared deadline", () => {
  const now = 1_000;
  assert.equal(analyticsBatchBudgetMs(now, 1, () => now), 0);
  assert.equal(analyticsBatchBudgetMs(now + ANALYTICS_BATCH_MAX_MS, 0, () => now), 0);
});
