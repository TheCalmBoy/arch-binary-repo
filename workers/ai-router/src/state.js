import { PENDING_EXPIRY_MS, isPendingExpired } from "./pending-expiry.mjs";

const SQL = `
CREATE TABLE IF NOT EXISTS accounts (
  alias TEXT PRIMARY KEY,
  total_neurons REAL NOT NULL DEFAULT 0,
  usage_day TEXT,
  observed_at INTEGER NOT NULL DEFAULT 0,
  pending_baseline REAL,
  pending_since INTEGER,
  in_flight TEXT,
  in_flight_since INTEGER,
  exhausted_until INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  response_json TEXT,
  updated_at INTEGER NOT NULL
);
`;

export class RouterState {
  constructor(ctx) {
    this.ctx = ctx;
    this.ctx.storage.sql.exec(SQL);
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method !== "POST") return json({ error: "method_not_allowed" }, 405);

    let input;
    try {
      input = await request.json();
    } catch {
      return json({ error: "invalid_json" }, 400);
    }

    const now = Date.now();
    switch (url.pathname) {
      case "/start":
        return this.start(input, now);
      case "/snapshot":
        return this.snapshot(input, now);
      case "/reserve":
        return this.reserve(input, now);
      case "/release":
        return this.release(input, now);
      case "/complete":
        return this.complete(input, now);
      case "/finish":
        return this.finish(input, now);
      default:
        return json({ error: "not_found" }, 404);
    }
  }

  start(input, now) {
    if (!validRequestId(input.request_id)) return json({ error: "invalid_request_id" }, 400);
    this.ctx.storage.sql.exec("DELETE FROM requests WHERE updated_at < ?", now - 7 * 24 * 60 * 60 * 1000);
    const old = first(this.ctx.storage.sql.exec(
      "SELECT status, response_json FROM requests WHERE request_id = ?",
      input.request_id,
    ));
    if (old?.status === "complete") {
      return json({ disposition: "replay", response: JSON.parse(old.response_json) });
    }
    if (old?.status === "uncertain") {
      const response = { error: "inference_result_unknown", retryable: false };
      this.ctx.storage.sql.exec(
        "UPDATE requests SET status='complete', response_json=?, updated_at=? WHERE request_id=?",
        JSON.stringify(response),
        now,
        input.request_id,
      );
      return json({ disposition: "replay", response });
    }
    if (old) return json({ disposition: "in_progress", status: old.status }, 409);
    this.ctx.storage.sql.exec(
      "INSERT INTO requests (request_id, status, updated_at) VALUES (?, 'routing', ?)",
      input.request_id,
      now,
    );
    return json({ disposition: "new" });
  }

  snapshot(input, now) {
    if (!validAlias(input.alias) || !isFiniteNonNegative(input.total_neurons) || !/^\d{4}-\d{2}-\d{2}$/.test(input.utc_day || "")) {
      return json({ error: "invalid_snapshot" }, 400);
    }
    const previous = first(this.ctx.storage.sql.exec(
      `SELECT pending_baseline, pending_since, in_flight, in_flight_since,
       total_neurons, observed_at, usage_day FROM accounts WHERE alias = ?`,
      input.alias,
    ));
    this.ctx.storage.sql.exec(
      "INSERT OR IGNORE INTO accounts (alias, total_neurons, usage_day, observed_at) VALUES (?, ?, ?, ?)",
      input.alias,
      input.total_neurons,
      input.utc_day,
      now,
    );
    const staleFlight = Boolean(previous?.in_flight && now - previous.in_flight_since > 120_000);
    const newUsageDay = Boolean(previous?.usage_day && previous.usage_day !== input.utc_day);
    const flightBaseline = newUsageDay ? 0 : previous?.total_neurons ?? 0;
    const flightObserved = Boolean(staleFlight && input.total_neurons > flightBaseline);
    const pendingExpired = isPendingExpired(previous, now);
    let pendingBaseline = (newUsageDay || pendingExpired) ? null : previous?.pending_baseline ?? null;
    let pendingSince = (newUsageDay || pendingExpired) ? null : previous?.pending_since ?? null;
    if (pendingBaseline != null && input.total_neurons > pendingBaseline) {
      pendingBaseline = null;
      pendingSince = null;
    }
    if (staleFlight) {
      // Keep the original start of an existing doubt window. Re-stamping it on
      // every snapshot means the expiry in isPendingExpired can never elapse,
      // because status polling itself keeps the account parked forever.
      pendingBaseline = flightObserved ? null : previous?.pending_baseline ?? flightBaseline;
      pendingSince = flightObserved
        ? null
        : previous?.pending_baseline != null ? previous.pending_since ?? now : now;
    }
    this.ctx.storage.sql.exec(
      `UPDATE accounts SET total_neurons=?, usage_day=?, observed_at=?, pending_baseline=?, pending_since=?,
       in_flight=?, in_flight_since=? WHERE alias=?`,
      input.total_neurons,
      input.utc_day,
      now,
      pendingBaseline,
      pendingSince,
      staleFlight ? null : previous?.in_flight ?? null,
      staleFlight ? null : previous?.in_flight_since ?? null,
      input.alias,
    );
    if (staleFlight) {
      const requestResponse = { error: "inference_result_unknown", retryable: false };
      this.ctx.storage.sql.exec(
        `UPDATE requests SET status='complete', response_json=?, updated_at=?
         WHERE request_id=? AND status='inference'`,
        JSON.stringify(requestResponse),
        now,
        previous.in_flight,
      );
    }
    return json({ account: this.account(input.alias) });
  }

  reserve(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id) ||
        !isFiniteNonNegative(input.cap) || !isFiniteNonNegative(input.baseline)) {
      return json({ error: "invalid_reservation" }, 400);
    }
    const account = this.account(input.alias);
    if (!account) return json({ error: "analytics_unknown" }, 409);
    if (account.observed_at < now - 120_000) return json({ error: "analytics_stale", observed_at: account.observed_at }, 409);
    if (account.total_neurons >= input.cap) return json({ error: "quota_exhausted" }, 409);
    if (account.pending_baseline != null && !isPendingExpired(account, now)) {
      return json({ error: "analytics_pending", pending_since: account.pending_since ?? null, pending_baseline: account.pending_baseline }, 409);
    }
    if (account.exhausted_until > now) return json({ error: "quota_exhausted" }, 409);
    if (account.in_flight) return json({ error: "account_busy" }, 409);
    this.ctx.storage.sql.exec(
      "UPDATE accounts SET in_flight = ?, in_flight_since = ? WHERE alias = ? AND in_flight IS NULL",
      input.request_id,
      now,
      input.alias,
    );
    this.ctx.storage.sql.exec(
      "UPDATE requests SET status = 'inference', updated_at = ? WHERE request_id = ?",
      now,
      input.request_id,
    );
    return json({ reserved: true, baseline: input.baseline });
  }

  release(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id)) {
      return json({ error: "invalid_release" }, 400);
    }
    const row = this.account(input.alias);
    if (!row || row.in_flight !== input.request_id) return json({ error: "reservation_not_found" }, 409);
    const pending = input.pending === true;
    const exhaustedUntil = Number.isSafeInteger(input.exhausted_until) ? input.exhausted_until : 0;
    this.ctx.storage.sql.exec(
      `UPDATE accounts SET in_flight=NULL, in_flight_since=NULL,
       pending_baseline=CASE WHEN ? THEN total_neurons ELSE pending_baseline END,
       pending_since=CASE WHEN ? THEN ? ELSE pending_since END,
       exhausted_until=MAX(exhausted_until, ?) WHERE alias=?`,
      pending ? 1 : 0,
      pending ? 1 : 0,
      now,
      exhaustedUntil,
      input.alias,
    );
    this.ctx.storage.sql.exec(
      "UPDATE requests SET status = ?, updated_at = ? WHERE request_id = ?",
      pending ? "uncertain" : "routing",
      now,
      input.request_id,
    );
    return json({ released: true, pending });
  }

  complete(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id) ||
        typeof input.response !== "object" || input.response === null) {
      return json({ error: "invalid_completion" }, 400);
    }
    const row = this.account(input.alias);
    if (!row || row.in_flight !== input.request_id) return json({ error: "reservation_not_found" }, 409);
    const encoded = JSON.stringify(input.response);
    if (encoded.length > 40_000) return json({ error: "response_too_large" }, 413);
    // A completed inference is a known spend: the cap check on total_neurons already
    // guards the overshoot of at most one request. Parking here made every request
    // that outran the provider's usage reporting burn an account for 45 minutes.
    this.ctx.storage.sql.exec(
      "UPDATE accounts SET in_flight=NULL, in_flight_since=NULL WHERE alias=?",
      input.alias,
    );
    this.ctx.storage.sql.exec(
      "UPDATE requests SET status = 'complete', response_json = ?, updated_at = ? WHERE request_id = ?",
      encoded,
      now,
      input.request_id,
    );
    return json({ complete: true });
  }

  finish(input, now) {
    if (!validRequestId(input.request_id) || typeof input.response !== "object" || input.response === null) {
      return json({ error: "invalid_finish" }, 400);
    }
    const encoded = JSON.stringify(input.response);
    this.ctx.storage.sql.exec(
      "UPDATE requests SET status = 'complete', response_json = ?, updated_at = ? WHERE request_id = ?",
      encoded,
      now,
      input.request_id,
    );
    return json({ complete: true });
  }

  account(alias) {
    return first(this.ctx.storage.sql.exec(
      `SELECT alias, total_neurons, usage_day, observed_at, pending_baseline, pending_since,
       in_flight, in_flight_since, exhausted_until FROM accounts WHERE alias = ?`,
      alias,
    ));
  }
}

function first(cursor) {
  for (const row of cursor) return row;
  return null;
}

function validAlias(value) {
  return typeof value === "string" && /^account-(?:[1-9]|[1-9][0-9]|100)$/.test(value);
}

function validRequestId(value) {
  return typeof value === "string" && /^[A-Za-z0-9._:-]{1,128}$/.test(value);
}

function isFiniteNonNegative(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function json(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}
