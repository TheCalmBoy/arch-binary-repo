import assert from "node:assert/strict";
import test from "node:test";
import { DatabaseSync } from "node:sqlite";
import worker, { RouterState } from "../src/index.js";

// Fake Durable Object over node:sqlite + fake Cloudflare fetch: no network,
// no secrets, every account/model outcome scripted per test.
function makeEnv(accountCount, behavior) {
  const db = new DatabaseSync(":memory:");
  const sql = {
    exec(statement, ...params) {
      const trimmed = statement.trim();
      if (!params.length && /;\s*\S/.test(trimmed.replace(/;\s*$/, ""))) {
        db.exec(statement);
        return { rowsWritten: 0, [Symbol.iterator]: () => [][Symbol.iterator]() };
      }
      const prepared = db.prepare(statement);
      if (/^(SELECT|PRAGMA)/i.test(trimmed)) {
        const rows = prepared.all(...params);
        return { rowsWritten: 0, [Symbol.iterator]: () => rows[Symbol.iterator]() };
      }
      const info = prepared.run(...params);
      return { rowsWritten: Number(info.changes), [Symbol.iterator]: () => [][Symbol.iterator]() };
    },
  };
  const state = new RouterState({ storage: { sql } });
  const env = {
    AI_ROUTER_AUTH: "test-token",
    ROUTER_STATE: {
      idFromName: () => "global",
      get: () => ({ fetch: (url, init) => state.fetch(new Request(url, init)) }),
    },
  };
  const ids = [];
  for (let i = 1; i <= accountCount; i += 1) {
    const id = i.toString(16).padStart(32, "0");
    ids.push(id);
    env[`CF_ACCOUNT_ID_${i}`] = id;
    env[`CF_API_TOKEN_${i}`] = `token-${i}`;
  }
  const calls = { analytics: 0, model: [] };
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    const href = String(url);
    if (href.includes("/graphql")) {
      calls.analytics += 1;
      if (behavior.analyticsDown) return new Response("down", { status: 503 });
      const date = new Date().toISOString().slice(0, 10);
      return Response.json({
        data: { viewer: { accounts: [{ aiInferenceAdaptiveGroups: [
          { sum: { totalNeurons: 0 }, dimensions: { date } },
        ] }] } },
      });
    }
    const accountId = /accounts\/([a-f0-9]{32})\//.exec(href)?.[1];
    const index = ids.indexOf(accountId) + 1;
    calls.model.push(index);
    return behavior.model(index, calls.model.filter((n) => n === index).length);
  };
  return { env, calls, state, restore: () => { globalThis.fetch = realFetch; } };
}

const PKGBUILD = "pkgname=a-bin\npkgver=1.0\npkgrel=1\narch=('x86_64')\n";
function input(overrides = {}) {
  return {
    request_id: "req-1",
    pkgbase: "a-bin",
    reason: "build_repair",
    session_key: "test",
    files: [{ path: "packages/a-bin/PKGBUILD", content: PKGBUILD }],
    upstream_evidence: "",
    build_log_excerpt: "failed",
    ...overrides,
  };
}
async function repair(env, body) {
  const response = await worker.fetch(new Request("https://router.invalid/v1/repair", {
    method: "POST",
    headers: { authorization: "Bearer test-token", "content-type": "application/json" },
    body: JSON.stringify(body),
  }), env);
  return { status: response.status, body: await response.json() };
}
const modelOk = (output) => () => Response.json({
  choices: [{ message: { content: JSON.stringify(output) } }],
});
const okPatch = { summary: "fix", changes: [{ path: "packages/a-bin/PKGBUILD", content: PKGBUILD }] };

test("every reason routes without a 500, including package_review", async () => {
  for (const reason of ["package_intake", "build_repair", "upstream_change", "package_review"]) {
    const output = reason === "package_review"
      ? { summary: "reviewed", findings: [], changes: [] }
      : okPatch;
    const { env, restore } = makeEnv(1, { model: modelOk(output) });
    try {
      const result = await repair(env, input({ reason, request_id: `req-${reason}` }));
      assert.equal(result.status, 200, `${reason}: ${JSON.stringify(result.body)}`);
    } finally { restore(); }
  }
  // package.toml is input-only and nested support files are accepted:
  // the exact payload request-ai-package-review.py builds must route.
  const reviewFiles = [
    { path: "packages/a-bin/PKGBUILD", content: PKGBUILD },
    { path: "packages/a-bin/.SRCINFO", content: "pkgbase = a-bin\n" },
    { path: "packages/a-bin/package.toml", content: 'pkgbase = "a-bin"\n' },
    { path: "packages/a-bin/patches/fix.patch", content: "--- a\n+++ b\n" },
  ];
  const nestedEdit = {
    summary: "reviewed", findings: [],
    changes: [{ path: "packages/a-bin/patches/fix.patch", content: "--- a\n+++ c\n" }],
  };
  const okEnv = makeEnv(1, { model: modelOk(nestedEdit) });
  try {
    const result = await repair(okEnv.env, input({
      reason: "package_review", request_id: "req-review-nested", files: reviewFiles,
    }));
    assert.equal(result.status, 200, JSON.stringify(result.body));
    assert.equal(result.body.changes[0].path, "packages/a-bin/patches/fix.patch");
  } finally { okEnv.restore(); }
  // ...but package.toml is never a patchable output, and unsafe paths 400.
  const tomlEdit = {
    summary: "reviewed", findings: [],
    changes: [{ path: "packages/a-bin/package.toml", content: 'pkgbase = "evil"\n' }],
  };
  const tomlEnv = makeEnv(1, { model: modelOk(tomlEdit) });
  try {
    const result = await repair(tomlEnv.env, input({
      reason: "package_review", request_id: "req-review-toml", files: reviewFiles,
    }));
    assert.equal(result.status, 503);
    assert.equal(result.body.accounts[0].error, "invalid_patch_path");
  } finally { tomlEnv.restore(); }
  const badEnv = makeEnv(1, { model: modelOk(okPatch) });
  try {
    const bad = await repair(badEnv.env, input({
      reason: "package_review",
      files: [
        { path: "packages/a-bin/PKGBUILD", content: PKGBUILD },
        { path: "packages/a-bin/.github/workflows/x.patch", content: "x" },
      ],
    }));
    assert.equal(bad.status, 400);
    assert.equal(bad.body.error, "invalid_file_path");
  } finally { badEnv.restore(); }
});

test("validation failure retries other accounts up to the billed cap", async () => {
  const badPatch = {
    summary: "evil",
    changes: [{ path: "packages/a-bin/PKGBUILD", content: `${PKGBUILD}provides=('pacman')\n` }],
  };
  const { env, calls, restore } = makeEnv(5, { model: modelOk(badPatch) });
  try {
    const result = await repair(env, input());
    assert.equal(result.status, 503);
    // One bad sample does not stop routing; the billed-attempt cap does.
    assert.equal(calls.model.length, 3, `model calls: ${calls.model}`);
    // Cached terminal failure replays as 503, never 200, for the same payload...
    const replay = await repair(env, input());
    assert.equal(replay.status, 503);
    assert.equal(calls.model.length, 3);
    // ...while the same id with a changed payload is a new attempt (job
    // re-run without an attempt in the id), not a payload-mismatch 409.
    const rerun = await repair(env, input({ build_log_excerpt: "different" }));
    assert.equal(rerun.status, 503);
    assert.equal(calls.model.length, 6, `model calls: ${calls.model}`);
  } finally { restore(); }
});

test("billed attempts are capped across the fleet", async () => {
  const invalidJson = () => Response.json({
    choices: [{ message: { content: "not json" } }],
  });
  const { env, calls, restore } = makeEnv(10, { model: invalidJson });
  try {
    const result = await repair(env, input());
    assert.equal(result.status, 503);
    assert.equal(calls.model.length, 3, `model calls: ${calls.model}`);
  } finally { restore(); }
});

test("provider 4xx falls through to another account, bounded by attempts", async () => {
  const badRequest = () => Response.json(
    { errors: [{ code: 1000, message: "model not enabled" }] }, { status: 400 },
  );
  // Account-specific provider error: the next account can still serve.
  const mixed = makeEnv(3, {
    model: (index) => index === 1 ? badRequest() : modelOk(okPatch)(),
  });
  try {
    const result = await repair(mixed.env, input());
    assert.equal(result.status, 200, JSON.stringify(result.body));
    assert.deepEqual(mixed.calls.model, [1, 2]);
  } finally { mixed.restore(); }
  const { env, calls, restore } = makeEnv(5, { model: badRequest });
  try {
    const result = await repair(env, input());
    assert.equal(result.status, 503);
    assert.equal(calls.model.length, 5, `model calls: ${calls.model}`);
  } finally { restore(); }
});

test("capacity retry is bounded per account, then falls through", async () => {
  const behavior = {
    model: (index) => index === 1
      ? Response.json({ errors: [{ code: 3040, message: "out of capacity" }] }, { status: 503 })
      : modelOk(okPatch)(),
  };
  const { env, calls, restore } = makeEnv(3, behavior);
  try {
    const result = await repair(env, input());
    assert.equal(result.status, 200);
    assert.deepEqual(calls.model, [1, 1, 2]);
  } finally { restore(); }
});

test("retryable 503 is not cached: same id succeeds once accounts recover", async () => {
  const behavior = { analyticsDown: true, model: modelOk(okPatch) };
  const { env, calls, restore } = makeEnv(2, behavior);
  try {
    const first = await repair(env, input());
    assert.equal(first.status, 503);
    behavior.analyticsDown = false;
    const second = await repair(env, input());
    assert.equal(second.status, 200, JSON.stringify(second.body));
    // Success replay: 200, no extra model spend.
    const replay = await repair(env, input());
    assert.equal(replay.status, 200);
    assert.equal(calls.model.length, 1);
  } finally { restore(); }
});

test("baseline_mismatch is retryable and frees the request_id", async () => {
  const { env, calls, state, restore } = makeEnv(1, { model: modelOk(okPatch) });
  try {
    // Advance the stored total between snapshot and the first reserve, as
    // a concurrent request's snapshot would.
    const realGet = env.ROUTER_STATE.get;
    let sabotaged = false;
    env.ROUTER_STATE.get = (id) => {
      const stub = realGet(id);
      return {
        fetch: async (url, init) => {
          if (!sabotaged && String(url).endsWith("/reserve")) {
            sabotaged = true;
            const date = new Date().toISOString().slice(0, 10);
            await state.fetch(new Request("https://router-state/snapshot", {
              method: "POST", headers: { "content-type": "application/json" },
              body: JSON.stringify({ alias: "account-1", total_neurons: 50, utc_day: date }),
            }));
          }
          return stub.fetch(url, init);
        },
      };
    };
    const first = await repair(env, input());
    assert.equal(first.status, 503, JSON.stringify(first.body));
    assert.equal(first.body.retryable, true);
    assert.equal(first.body.accounts[0].error, "baseline_mismatch");
    assert.equal(calls.model.length, 0);
    // Same id + payload retries for real instead of replaying a cached 503.
    const second = await repair(env, input());
    assert.equal(second.status, 200, JSON.stringify(second.body));
    assert.equal(calls.model.length, 1);
  } finally { restore(); }
});
