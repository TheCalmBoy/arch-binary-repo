import test from "node:test";
import assert from "node:assert/strict";
import { resolvePending, PENDING_EXPIRY_MS } from "../src/pending-expiry.mjs";

const NOW = 1_800_000_000_000;

test("a stale flight with no reported spend keeps the original window", () => {
  const previous = { pending_baseline: 1000, pending_since: NOW - 60_000, total_neurons: 1000 };
  const first = resolvePending({
    previous, now: NOW, staleFlight: true, flightObserved: false, flightBaseline: 1000, totalNeurons: 1000,
  });
  assert.equal(first.pendingBaseline, 1000);
  assert.equal(first.pendingSince, NOW - 60_000);

  // Polling again must not push the window forward, or the expiry is unreachable.
  const second = resolvePending({
    previous: { ...previous, pending_since: first.pendingSince },
    now: NOW + 120_000, staleFlight: true, flightObserved: false, flightBaseline: 1000, totalNeurons: 1000,
  });
  assert.equal(second.pendingSince, NOW - 60_000);
});

test("a window older than the expiry is cleared", () => {
  const previous = {
    pending_baseline: 1000,
    pending_since: NOW - PENDING_EXPIRY_MS - 1,
    total_neurons: 1000,
  };
  const resolved = resolvePending({ previous, now: NOW, totalNeurons: 1000 });
  assert.equal(resolved.pendingBaseline, null);
  assert.equal(resolved.pendingSince, null);
  assert.equal(resolved.pendingExpired, true);
});

test("a counter that advanced clears the doubt", () => {
  const previous = { pending_baseline: 1000, pending_since: NOW - 1000, total_neurons: 1000 };
  const resolved = resolvePending({ previous, now: NOW, totalNeurons: 1200 });
  assert.equal(resolved.pendingBaseline, null);
  assert.equal(resolved.pendingSince, null);
});

test("a new usage day clears the doubt", () => {
  const previous = { pending_baseline: 1000, pending_since: NOW - 1000, total_neurons: 1000 };
  const resolved = resolvePending({ previous, now: NOW, totalNeurons: 1000, newUsageDay: true });
  assert.equal(resolved.pendingBaseline, null);
});

test("a stale flight that did spend does not leave a doubt behind", () => {
  const previous = { pending_baseline: 1000, pending_since: NOW - 1000, total_neurons: 1000 };
  const resolved = resolvePending({
    previous, now: NOW, staleFlight: true, flightObserved: true, flightBaseline: 1000, totalNeurons: 1300,
  });
  assert.equal(resolved.pendingBaseline, null);
  assert.equal(resolved.pendingSince, null);
});

test("a first-time stale flight starts the window now", () => {
  const previous = { pending_baseline: null, pending_since: null, total_neurons: 900 };
  const resolved = resolvePending({
    previous, now: NOW, staleFlight: true, flightObserved: false, flightBaseline: 900, totalNeurons: 900,
  });
  assert.equal(resolved.pendingBaseline, 900);
  assert.equal(resolved.pendingSince, NOW);
});

test("a clean observation leaves an unparked account unparked", () => {
  const resolved = resolvePending({ previous: { total_neurons: 10 }, now: NOW, totalNeurons: 10 });
  assert.equal(resolved.pendingBaseline, null);
  assert.equal(resolved.pendingSince, null);
});

test("the doubt window is short enough to recover within a run", () => {
  // A 45-minute park turned one dead request into a fleet-wide outage for the
  // rest of the day. The window only has to cover the usage-counter lag.
  assert.ok(PENDING_EXPIRY_MS <= 10 * 60 * 1000, `expiry is ${PENDING_EXPIRY_MS}ms`);
  assert.ok(PENDING_EXPIRY_MS >= 60 * 1000, "expiry must exceed the counter lag");
});
