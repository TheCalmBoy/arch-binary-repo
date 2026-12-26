import assert from "node:assert/strict";
import test from "node:test";
import { DatabaseSync } from "node:sqlite";
import { RouterState } from "../src/state.js";

// Minimal Durable Object SQL adapter over node:sqlite: exec(sql, ...params)
// returns an iterable cursor with rowsWritten, like the real thing.
function makeState(legacySchema = false) {
  const db = new DatabaseSync(":memory:");
  const sql = {
    exec(statement, ...params) {
      const trimmed = statement.trim();
      if (!params.length && /;\s*\S/.test(trimmed.replace(/;\s*$/, ""))) {
        db.exec(statement);
        return cursor([], 0);
      }
      const prepared = db.prepare(statement);
      if (/^(SELECT|PRAGMA)/i.test(trimmed)) return cursor(prepared.all(...params), 0);
      const info = prepared.run(...params);
      return cursor([], Number(info.changes));
    },
  };
  if (legacySchema) {
    db.exec(`CREATE TABLE accounts (alias TEXT PRIMARY KEY, total_neurons REAL NOT NULL DEFAULT 0,
      usage_day TEXT, observed_at INTEGER NOT NULL DEFAULT 0, pending_baseline REAL,
      pending_since INTEGER, in_flight TEXT, in_flight_since INTEGER,
      exhausted_until INTEGER NOT NULL DEFAULT 0);
      CREATE TABLE requests (request_id TEXT PRIMARY KEY, status TEXT NOT NULL,
      response_json TEXT, updated_at INTEGER NOT NULL);
      INSERT INTO requests VALUES ('legacy-1', 'complete', '{"error":"all_accounts_unavailable"}', 1);`);
    // Keep the legacy row inside the retention window.
    db.prepare("UPDATE requests SET updated_at = ?").run(Date.now());
  }
  const state = new RouterState({ storage: { sql } });
  const call = async (path, body) => {
    const response = await state.fetch(new Request(`https://router-state${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: typeof body === "string" ? body : JSON.stringify(body),
    }));
    return { status: response.status, body: await response.json() };
  };
  return { state, call, db };
}
function cursor(rows, rowsWritten) {
  return { rowsWritten, [Symbol.iterator]: () => rows[Symbol.iterator]() };
}
const today = () => new Date().toISOString().slice(0, 10);
const dayOffset = (days) =>
  new Date(Date.now() + days * 86_400_000).toISOString().slice(0, 10);
const HASH_A = "a".repeat(64);
const HASH_B = "b".repeat(64);

async function startAndSnapshot(call, id = "req-1", total = 100) {
  assert.equal((await call("/start", { request_id: id, payload_hash: HASH_A })).body.disposition, "new");
  const snap = await call("/snapshot", { alias: "account-1", total_neurons: total, utc_day: today() });
  assert.equal(snap.status, 200);
  return snap.body.account;
}

test("first-ever snapshot for a new account does not crash", async () => {
  const { call } = makeState();
  const snap = await call("/snapshot", { alias: "account-1", total_neurons: 5, utc_day: today() });
  assert.equal(snap.status, 200);
  assert.equal(snap.body.account.total_neurons, 5);
});

test("malformed bodies are 400, not crashes", async () => {
  const { call } = makeState();
  assert.equal((await call("/start", "null")).status, 400);
  assert.equal((await call("/start", "[1]")).status, 400);
  assert.equal((await call("/finish", "null")).status, 400);
});

test("/finish: phantom id, overwrite of completed, and size cap", async () => {
  const { call } = makeState();
  const phantom = await call("/finish", { request_id: "ghost", response: { error: "x" } });
  assert.equal(phantom.status, 404);

  await startAndSnapshot(call);
  const done = await call("/finish", {
    request_id: "req-1", response: { error: "all_accounts_unavailable" }, http_status: 503,
  });
  assert.equal(done.status, 200);
  const overwrite = await call("/finish", { request_id: "req-1", response: { status: "ok" } });
  assert.equal(overwrite.status, 409);
  const replay = await call("/start", { request_id: "req-1", payload_hash: HASH_A });
  assert.equal(replay.body.disposition, "replay");
  assert.equal(replay.body.http_status, 503);
  assert.equal(replay.body.response.error, "all_accounts_unavailable");

  await call("/start", { request_id: "req-2", payload_hash: HASH_A });
  const huge = await call("/finish", {
    request_id: "req-2", response: { blob: "x".repeat(200_000) }, http_status: 503,
  });
  assert.equal(huge.status, 413);
  const replay2 = await call("/start", { request_id: "req-2", payload_hash: HASH_A });
  assert.equal(replay2.body.response.error, "inference_result_unknown");
  assert.ok(JSON.stringify(replay2.body.response).length < 1000);
});

test("retryable /finish frees the id; uncertain spend stays terminal", async () => {
  const { call } = makeState();
  await startAndSnapshot(call);
  const retryable = await call("/finish", {
    request_id: "req-1", response: { error: "no_accounts_available", retryable: true },
    http_status: 503, retryable: true,
  });
  assert.deepEqual(retryable.body, { complete: false, retryable: true });
  // Same id can run again instead of replaying a cached 503 for 7 days.
  assert.equal((await call("/start", { request_id: "req-1", payload_hash: HASH_A })).body.disposition, "new");

  // Reserve, release as pending (possibly billed), then retryable finish:
  // the unknown spend must not become silently re-runnable.
  const reserve = await call("/reserve", {
    alias: "account-1", request_id: "req-1", cap: 10_000, baseline: 100,
  });
  assert.equal(reserve.body.reserved, true);
  await call("/release", { alias: "account-1", request_id: "req-1", pending: true });
  const finish = await call("/finish", {
    request_id: "req-1", response: { error: "all_accounts_unavailable", retryable: true },
    http_status: 503, retryable: true,
  });
  assert.equal(finish.body.complete, true);
  const replay = await call("/start", { request_id: "req-1", payload_hash: HASH_A });
  assert.equal(replay.body.disposition, "replay");
  assert.equal(replay.body.http_status, 503);
});

test("request_id is bound to its payload hash", async () => {
  const { call } = makeState();
  await startAndSnapshot(call);
  await call("/finish", { request_id: "req-1", response: { status: "ok" }, http_status: 503 });
  const mismatch = await call("/start", { request_id: "req-1", payload_hash: HASH_B });
  assert.equal(mismatch.status, 409);
  assert.equal(mismatch.body.disposition, "payload_mismatch");
  const same = await call("/start", { request_id: "req-1", payload_hash: HASH_A });
  assert.equal(same.body.disposition, "replay");
});

test("/reserve: phantom, double-account, completed, and baseline binding", async () => {
  const { call } = makeState();
  await call("/snapshot", { alias: "account-1", total_neurons: 100, utc_day: today() });
  await call("/snapshot", { alias: "account-2", total_neurons: 100, utc_day: today() });
  const phantom = await call("/reserve", {
    alias: "account-1", request_id: "ghost", cap: 10_000, baseline: 100,
  });
  assert.equal(phantom.status, 409);
  assert.equal(phantom.body.error, "request_not_found");

  await call("/start", { request_id: "req-1", payload_hash: HASH_A });
  const wrongBaseline = await call("/reserve", {
    alias: "account-1", request_id: "req-1", cap: 10_000, baseline: 999,
  });
  assert.equal(wrongBaseline.body.error, "baseline_mismatch");
  const first = await call("/reserve", {
    alias: "account-1", request_id: "req-1", cap: 10_000, baseline: 100,
  });
  assert.equal(first.body.reserved, true);
  const second = await call("/reserve", {
    alias: "account-2", request_id: "req-1", cap: 10_000, baseline: 100,
  });
  assert.equal(second.status, 409);

  await call("/complete", { alias: "account-1", request_id: "req-1", response: { status: "ok" } });
  const afterComplete = await call("/reserve", {
    alias: "account-2", request_id: "req-1", cap: 10_000, baseline: 100,
  });
  assert.equal(afterComplete.status, 409);
  assert.equal(afterComplete.body.error, "request_not_routing");
});

test("snapshot is monotonic, rejects day regression and invalid days", async () => {
  const { call } = makeState();
  await call("/snapshot", { alias: "account-1", total_neurons: 9999, utc_day: today() });
  const rewound = await call("/snapshot", { alias: "account-1", total_neurons: 10, utc_day: today() });
  assert.equal(rewound.body.account.total_neurons, 9999);
  assert.equal(rewound.body.stale, true);

  const olderDay = await call("/snapshot", {
    alias: "account-1", total_neurons: 0, utc_day: dayOffset(-1),
  });
  assert.equal(olderDay.status, 409);
  assert.equal(olderDay.body.account.total_neurons, 9999);

  for (const day of ["9999-99-99", "2026-02-30", "not-a-day", dayOffset(30)]) {
    const bad = await call("/snapshot", { alias: "account-1", total_neurons: 0, utc_day: day });
    assert.equal(bad.status, 400, day);
  }
  // A genuine new day resets the total and clears exhaustion parking.
  const tomorrow = await call("/snapshot", {
    alias: "account-1", total_neurons: 3, utc_day: dayOffset(1),
  });
  assert.equal(tomorrow.body.account.total_neurons, 3);
});

test("response_too_large on /complete clears in_flight and parks", async () => {
  const { call } = makeState();
  await startAndSnapshot(call);
  await call("/reserve", { alias: "account-1", request_id: "req-1", cap: 10_000, baseline: 100 });
  const tooLarge = await call("/complete", {
    alias: "account-1", request_id: "req-1", response: { blob: "x".repeat(50_000) },
  });
  assert.equal(tooLarge.status, 413);
  assert.equal(tooLarge.body.error, "response_too_large");
  const snap = await call("/snapshot", { alias: "account-1", total_neurons: 100, utc_day: today() });
  assert.equal(snap.body.account.in_flight, null);
  assert.equal(snap.body.account.pending_baseline, 100);
  const replay = await call("/start", { request_id: "req-1", payload_hash: HASH_A });
  assert.equal(replay.body.http_status, 503);
  assert.equal(replay.body.response.error, "inference_result_unknown");
});

test("/finish clears a held reservation; exhausted_until is clamped", async () => {
  const { call } = makeState();
  await startAndSnapshot(call);
  await call("/reserve", { alias: "account-1", request_id: "req-1", cap: 10_000, baseline: 100 });
  const finish = await call("/finish", {
    request_id: "req-1", response: { error: "request_deadline" }, http_status: 503, retryable: true,
  });
  assert.equal(finish.body.complete, true);
  const snap = await call("/snapshot", { alias: "account-1", total_neurons: 100, utc_day: today() });
  assert.equal(snap.body.account.in_flight, null);
  assert.equal(snap.body.account.pending_baseline, 100);

  await call("/start", { request_id: "req-9", payload_hash: HASH_A });
  await call("/snapshot", { alias: "account-2", total_neurons: 0, utc_day: today() });
  await call("/reserve", { alias: "account-2", request_id: "req-9", cap: 10_000, baseline: 0 });
  await call("/release", {
    alias: "account-2", request_id: "req-9", exhausted_until: 999_999_999_999_999,
  });
  const snap2 = await call("/snapshot", { alias: "account-2", total_neurons: 0, utc_day: today() });
  assert.ok(snap2.body.account.exhausted_until <= Date.now() + 48 * 3600_000);
});

test("legacy DO schema migrates; legacy cached 503 replays as 503", async () => {
  const { call } = makeState(true);
  const replay = await call("/start", { request_id: "legacy-1", payload_hash: HASH_A });
  assert.equal(replay.body.disposition, "replay");
  assert.equal(replay.body.http_status, 503);
  const fresh = await call("/start", { request_id: "legacy-2", payload_hash: HASH_A });
  assert.equal(fresh.body.disposition, "new");
});

test("same-day analytics decrease keeps total but advances observed_at", async () => {
  const { call, db } = makeState();
  await call("/snapshot", { alias: "account-1", total_neurons: 9999, utc_day: today() });
  // Age the snapshot past the freshness window, then report a lower total
  // (downward correction / lagging replica) with a fresh fetch.
  db.prepare("UPDATE accounts SET observed_at = ?").run(Date.now() - 600_000);
  const decreased = await call("/snapshot", {
    alias: "account-1", total_neurons: 10, utc_day: today(),
  });
  assert.equal(decreased.body.account.total_neurons, 9999);
  assert.ok(decreased.body.account.observed_at > Date.now() - 60_000,
    `observed_at frozen at ${decreased.body.account.observed_at}`);
  // Reserve against the monotonic total works instead of analytics_stale.
  await call("/start", { request_id: "req-fresh", payload_hash: HASH_A });
  const reserve = await call("/reserve", {
    alias: "account-1", request_id: "req-fresh", cap: 100_000, baseline: 9999,
  });
  assert.equal(reserve.body.reserved, true, JSON.stringify(reserve.body));
});
