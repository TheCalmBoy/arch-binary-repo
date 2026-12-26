import test from "node:test";
import assert from "node:assert/strict";
import { PENDING_EXPIRY_MS, isPendingExpired } from "../src/pending-expiry.mjs";

const parked = { pending_baseline: 1200, pending_since: 1_000_000 };

test("a fresh parked account still blocks", () => {
  assert.equal(isPendingExpired(parked, 1_000_000 + 60_000), false);
});

test("a parked account expires once the doubt has outlived the window", () => {
  assert.equal(isPendingExpired(parked, 1_000_000 + PENDING_EXPIRY_MS + 1), true);
});

test("an account that was never parked never expires", () => {
  assert.equal(isPendingExpired({ pending_baseline: null, pending_since: null }, 9_999_999), false);
  assert.equal(isPendingExpired({}, 9_999_999), false);
  assert.equal(isPendingExpired(null, 9_999_999), false);
});

test("a baseline without a timestamp is left alone rather than guessed", () => {
  assert.equal(isPendingExpired({ pending_baseline: 10, pending_since: null }, 9_999_999), false);
});

test("the expiry value and boundary are pinned", () => {
  assert.equal(PENDING_EXPIRY_MS, 180_000);
  assert.equal(isPendingExpired(parked, 1_000_000 + PENDING_EXPIRY_MS - 1), false);
  assert.equal(isPendingExpired(parked, 1_000_000 + PENDING_EXPIRY_MS), true);
  assert.equal(isPendingExpired(parked, 1_000_000 + PENDING_EXPIRY_MS + 1), true);
});

test("hostile timestamps do not park forever", () => {
  assert.equal(isPendingExpired({ pending_baseline: 0, pending_since: 0 }, PENDING_EXPIRY_MS), true);
  assert.equal(isPendingExpired({ pending_baseline: 10, pending_since: NaN }, 9_999_999), true);
  assert.equal(isPendingExpired({ pending_baseline: 10, pending_since: "soon" }, 9_999_999), true);
  assert.equal(isPendingExpired(undefined, 9_999_999), false);
});
