import { isPendingExpired, resolvePending } from "./pending-expiry.mjs";

const MAX_RESPONSE_CHARS = 40_000;
const REQUEST_RETENTION_MS = 7 * 24 * 60 * 60 * 1000;
const STALE_FLIGHT_MS = 120_000;
const SNAPSHOT_FRESH_MS = 120_000;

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
  updated_at INTEGER NOT NULL,
  payload_hash TEXT,
  http_status INTEGER,
  uncertain INTEGER NOT NULL DEFAULT 0
);
`;

// Columns added after first deploy: CREATE TABLE IF NOT EXISTS never
// migrates an existing Durable Object, so add them explicitly.
const REQUEST_MIGRATIONS = [
  ["payload_hash", "TEXT"],
  ["http_status", "INTEGER"],
  ["uncertain", "INTEGER NOT NULL DEFAULT 0"],
];

export class RouterState {
  constructor(ctx) {
    this.ctx = ctx;
    this.sql.exec(SQL);
    const columns = new Set(
      [...this.sql.exec("PRAGMA table_info(requests)")].map((row) => row.name),
    );
    for (const [name, type] of REQUEST_MIGRATIONS) {
      if (!columns.has(name)) {
        this.sql.exec(`ALTER TABLE requests ADD COLUMN ${name} ${type}`);
      }
    }
  }

  get sql() {
    return this.ctx.storage.sql;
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
    if (!input || typeof input !== "object" || Array.isArray(input)) {
      return json({ error: "invalid_request" }, 400);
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
    const payloadHash = input.payload_hash ?? null;
    if (payloadHash !== null && !/^[a-f0-9]{64}$/.test(payloadHash)) {
      return json({ error: "invalid_payload_hash" }, 400);
    }
    this.sql.exec("DELETE FROM requests WHERE updated_at < ?", now - REQUEST_RETENTION_MS);
    const old = this.requestRow(input.request_id);
    if (old) {
      // A request_id is bound to the payload that first used it: replaying
      // package A's patch for package B because an id collided is exactly
      // the failure this check exists to stop. Legacy rows without a hash
      // cannot be verified and keep their old behaviour.
      if (payloadHash && old.payload_hash && payloadHash !== old.payload_hash) {
        return json({ disposition: "payload_mismatch", error: "request_id_payload_mismatch" }, 409);
      }
      if (old.status === "complete") {
        const response = parseStoredResponse(old.response_json);
        return json({
          disposition: "replay",
          response,
          http_status: storedHttpStatus(old, response),
        });
      }
      if (old.status === "uncertain") {
        const response = { error: "inference_result_unknown", retryable: false };
        this.sql.exec(
          `UPDATE requests SET status='complete', response_json=?, http_status=503, updated_at=?
           WHERE request_id=? AND status='uncertain'`,
          JSON.stringify(response),
          now,
          input.request_id,
        );
        return json({ disposition: "replay", response, http_status: 503 });
      }
      return json({ disposition: "in_progress", status: old.status }, 409);
    }
    this.sql.exec(
      "INSERT INTO requests (request_id, status, updated_at, payload_hash) VALUES (?, 'routing', ?, ?)",
      input.request_id,
      now,
      payloadHash,
    );
    return json({ disposition: "new" });
  }

  snapshot(input, now) {
    if (!validAlias(input.alias) || !isFiniteNonNegative(input.total_neurons) ||
        !validUtcDay(input.utc_day, now)) {
      return json({ error: "invalid_snapshot" }, 400);
    }
    const previous = this.account(input.alias);
    if (previous?.usage_day && input.utc_day < previous.usage_day) {
      // A delayed analytics fetch for an older day must not rewind the
      // account: stale data stamped fresh makes the cap advisory.
      return json({ error: "stale_snapshot", account: previous }, 409);
    }
    const newUsageDay = Boolean(previous?.usage_day && previous.usage_day !== input.utc_day);
    const sameDayDecrease = Boolean(
      previous && !newUsageDay && input.total_neurons < previous.total_neurons,
    );
    // Same-day usage is monotonic: a lower total is a stale replica (or a
    // downward analytics correction), so the stored total stands and the
    // cap stays conservative. observed_at must still advance, though:
    // freezing it made every later snapshot "stale", reserve failed
    // analytics_stale after 120s, and the account was dead for the rest of
    // the UTC day despite fresh fetches arriving.
    const effectiveTotal = sameDayDecrease ? previous.total_neurons : input.total_neurons;
    const observedAt = now;
    const staleFlight = Boolean(
      previous?.in_flight && now - previous.in_flight_since > STALE_FLIGHT_MS,
    );
    const flightBaseline = newUsageDay ? 0 : previous?.total_neurons ?? 0;
    const flightObserved = Boolean(staleFlight && effectiveTotal > flightBaseline);
    const resolved = resolvePending({
      previous,
      now,
      staleFlight,
      flightObserved,
      flightBaseline,
      totalNeurons: effectiveTotal,
      newUsageDay,
    });
    this.sql.exec(
      `INSERT INTO accounts (alias, total_neurons, usage_day, observed_at, pending_baseline, pending_since)
       VALUES (?, ?, ?, ?, ?, ?)
       ON CONFLICT(alias) DO UPDATE SET
         total_neurons=excluded.total_neurons,
         usage_day=excluded.usage_day,
         observed_at=excluded.observed_at,
         pending_baseline=excluded.pending_baseline,
         pending_since=excluded.pending_since,
         in_flight=CASE WHEN ? THEN NULL ELSE accounts.in_flight END,
         in_flight_since=CASE WHEN ? THEN NULL ELSE accounts.in_flight_since END,
         exhausted_until=CASE WHEN ? THEN 0 ELSE accounts.exhausted_until END`,
      input.alias,
      effectiveTotal,
      input.utc_day,
      observedAt,
      resolved.pendingBaseline,
      resolved.pendingSince,
      staleFlight ? 1 : 0,
      staleFlight ? 1 : 0,
      newUsageDay ? 1 : 0,
    );
    if (staleFlight) {
      const requestResponse = { error: "inference_result_unknown", retryable: false };
      this.sql.exec(
        `UPDATE requests SET status='complete', response_json=?, http_status=503, updated_at=?
         WHERE request_id=? AND status='inference'`,
        JSON.stringify(requestResponse),
        now,
        previous.in_flight,
      );
    }
    return json({ account: this.account(input.alias), stale: sameDayDecrease });
  }

  reserve(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id) ||
        !isFiniteNonNegative(input.cap) || input.cap <= 0 ||
        !isFiniteNonNegative(input.baseline)) {
      return json({ error: "invalid_reservation" }, 400);
    }
    // Claim binding: the request must exist and be routing, and no other
    // account may already hold it. A phantom or double reservation is a
    // double spend, and this object is the deterministic quota guard.
    const request = this.requestRow(input.request_id);
    if (!request) return json({ error: "request_not_found" }, 409);
    if (request.status !== "routing") {
      return json({ error: "request_not_routing", status: request.status }, 409);
    }
    const holder = first(this.sql.exec(
      "SELECT alias FROM accounts WHERE in_flight = ?",
      input.request_id,
    ));
    if (holder) return json({ error: "request_already_reserved", account: holder.alias }, 409);
    const account = this.account(input.alias);
    if (!account) return json({ error: "analytics_unknown" }, 409);
    if (account.observed_at < now - SNAPSHOT_FRESH_MS) {
      return json({ error: "analytics_stale", observed_at: account.observed_at }, 409);
    }
    if (input.baseline !== account.total_neurons) {
      return json({ error: "baseline_mismatch", total_neurons: account.total_neurons }, 409);
    }
    if (account.total_neurons >= input.cap) return json({ error: "quota_exhausted" }, 409);
    if (account.pending_baseline != null && !isPendingExpired(account, now)) {
      return json({
        error: "analytics_pending",
        pending_since: account.pending_since ?? null,
        pending_baseline: account.pending_baseline,
      }, 409);
    }
    if (account.exhausted_until > now) return json({ error: "quota_exhausted" }, 409);
    if (account.in_flight) return json({ error: "account_busy" }, 409);
    const claimed = this.sql.exec(
      "UPDATE accounts SET in_flight = ?, in_flight_since = ? WHERE alias = ? AND in_flight IS NULL",
      input.request_id,
      now,
      input.alias,
    );
    if (!rowsWritten(claimed)) return json({ error: "account_busy" }, 409);
    const transitioned = this.sql.exec(
      "UPDATE requests SET status = 'inference', updated_at = ? WHERE request_id = ? AND status = 'routing'",
      now,
      input.request_id,
    );
    if (!rowsWritten(transitioned)) {
      this.sql.exec(
        "UPDATE accounts SET in_flight=NULL, in_flight_since=NULL WHERE alias=? AND in_flight=?",
        input.alias,
        input.request_id,
      );
      return json({ error: "request_not_routing" }, 409);
    }
    return json({ reserved: true, baseline: input.baseline });
  }

  release(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id)) {
      return json({ error: "invalid_release" }, 400);
    }
    const row = this.account(input.alias);
    if (!row || row.in_flight !== input.request_id) {
      return json({ error: "reservation_not_found" }, 409);
    }
    const pending = input.pending === true;
    // Clamp: a unit slip (µs/ns) must not park an account forever.
    const exhaustedUntil = Number.isSafeInteger(input.exhausted_until)
      ? Math.min(Math.max(input.exhausted_until, 0), now + 48 * 60 * 60 * 1000)
      : 0;
    this.sql.exec(
      `UPDATE accounts SET in_flight=NULL, in_flight_since=NULL,
       pending_baseline=CASE WHEN ? THEN total_neurons ELSE pending_baseline END,
       pending_since=CASE WHEN ? THEN ? ELSE pending_since END,
       exhausted_until=MAX(exhausted_until, ?) WHERE alias=? AND in_flight=?`,
      pending ? 1 : 0,
      pending ? 1 : 0,
      now,
      exhaustedUntil,
      input.alias,
      input.request_id,
    );
    // Back to routing so the next account can be claimed; `uncertain`
    // remembers a possibly-billed attempt so a retryable /finish cannot
    // silently make the request re-runnable.
    this.sql.exec(
      `UPDATE requests SET status='routing', uncertain=MAX(uncertain, ?), updated_at=?
       WHERE request_id=? AND status='inference'`,
      pending ? 1 : 0,
      now,
      input.request_id,
    );
    return json({ released: true, pending });
  }

  complete(input, now) {
    if (!validAlias(input.alias) || !validRequestId(input.request_id) ||
        !isPlainObject(input.response)) {
      return json({ error: "invalid_completion" }, 400);
    }
    const row = this.account(input.alias);
    if (!row || row.in_flight !== input.request_id) {
      return json({ error: "reservation_not_found" }, 409);
    }
    const encoded = JSON.stringify(input.response);
    if (encoded.length > MAX_RESPONSE_CHARS) {
      // The spend happened and the result is unstoreable: clear the
      // reservation, park the account, and record a terminal marker so the
      // caller cannot mistake this for a free retry on the next account.
      const marker = { error: "inference_result_unknown", retryable: false };
      this.sql.exec(
        `UPDATE accounts SET in_flight=NULL, in_flight_since=NULL,
         pending_baseline=total_neurons, pending_since=? WHERE alias=? AND in_flight=?`,
        now,
        input.alias,
        input.request_id,
      );
      this.sql.exec(
        `UPDATE requests SET status='complete', response_json=?, http_status=503, updated_at=?
         WHERE request_id=? AND status='inference'`,
        JSON.stringify(marker),
        now,
        input.request_id,
      );
      return json({ complete: true, error: "response_too_large", response: marker }, 413);
    }
    // A completed inference is a known spend: the cap check on total_neurons
    // already guards the overshoot. Parking here made every request that
    // outran the provider's usage reporting burn an account.
    this.sql.exec(
      "UPDATE accounts SET in_flight=NULL, in_flight_since=NULL WHERE alias=? AND in_flight=?",
      input.alias,
      input.request_id,
    );
    const transitioned = this.sql.exec(
      `UPDATE requests SET status='complete', response_json=?, http_status=200, updated_at=?
       WHERE request_id=? AND status='inference'`,
      encoded,
      now,
      input.request_id,
    );
    if (!rowsWritten(transitioned)) return json({ error: "request_not_inference" }, 409);
    return json({ complete: true });
  }

  finish(input, now) {
    if (!validRequestId(input.request_id) || !isPlainObject(input.response)) {
      return json({ error: "invalid_finish" }, 400);
    }
    const httpStatus = Number.isSafeInteger(input.http_status) &&
      input.http_status >= 400 && input.http_status <= 599
      ? input.http_status : 503;
    const request = this.requestRow(input.request_id);
    if (!request) return json({ error: "request_not_found" }, 404);
    if (request.status === "complete") {
      return json({ error: "request_already_complete" }, 409);
    }
    // Any reservation still held for this request (deadline path) is
    // released and parked: the spend may have happened.
    this.sql.exec(
      `UPDATE accounts SET pending_baseline=total_neurons, pending_since=?,
       in_flight=NULL, in_flight_since=NULL WHERE in_flight=?`,
      now,
      input.request_id,
    );
    if (input.retryable === true && !request.uncertain && request.status === "routing") {
      // A retryable failure is not a terminal disposition: delete the row
      // so the same request_id can actually retry instead of replaying a
      // cached 503 for seven days.
      this.sql.exec(
        "DELETE FROM requests WHERE request_id=? AND status='routing'",
        input.request_id,
      );
      return json({ complete: false, retryable: true });
    }
    const encoded = JSON.stringify(input.response);
    const tooLarge = encoded.length > MAX_RESPONSE_CHARS;
    const stored = tooLarge
      ? JSON.stringify({ error: "inference_result_unknown", retryable: false })
      : encoded;
    const transitioned = this.sql.exec(
      `UPDATE requests SET status='complete', response_json=?, http_status=?, updated_at=?
       WHERE request_id=? AND status IN ('routing', 'inference', 'uncertain')`,
      stored,
      httpStatus,
      now,
      input.request_id,
    );
    if (!rowsWritten(transitioned)) return json({ error: "request_already_complete" }, 409);
    if (tooLarge) return json({ complete: true, error: "response_too_large" }, 413);
    return json({ complete: true });
  }

  account(alias) {
    return first(this.sql.exec(
      `SELECT alias, total_neurons, usage_day, observed_at, pending_baseline, pending_since,
       in_flight, in_flight_since, exhausted_until FROM accounts WHERE alias = ?`,
      alias,
    ));
  }

  requestRow(requestId) {
    return first(this.sql.exec(
      `SELECT request_id, status, response_json, payload_hash, http_status, uncertain
       FROM requests WHERE request_id = ?`,
      requestId,
    ));
  }
}

function first(cursor) {
  for (const row of cursor) return row;
  return null;
}

function rowsWritten(cursor) {
  // Durable Object SQL cursors expose rowsWritten; a plain iterable in
  // tests may not, in which case the guarded UPDATE is trusted.
  return typeof cursor?.rowsWritten === "number" ? cursor.rowsWritten : 1;
}

function parseStoredResponse(encoded) {
  try {
    const parsed = JSON.parse(encoded);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
  } catch {
    // Corrupt stored JSON must not 500 every replay for seven days.
  }
  return { error: "inference_result_unknown", retryable: false };
}

function storedHttpStatus(row, response) {
  if (Number.isSafeInteger(row.http_status) && row.http_status >= 100 && row.http_status <= 599) {
    return row.http_status;
  }
  // Legacy rows cached failures without a status; an error body was never
  // a 200 when first returned and must not become one on replay.
  return response && typeof response === "object" && "error" in response ? 503 : 200;
}

function validAlias(value) {
  return typeof value === "string" && /^account-(?:[1-9]|[1-9][0-9]|100)$/.test(value);
}

function validRequestId(value) {
  return typeof value === "string" && /^[A-Za-z0-9._:-]{1,128}$/.test(value);
}

function validUtcDay(value, now) {
  if (typeof value !== "string") return false;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return false;
  const [year, month, day] = match.slice(1).map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 ||
      date.getUTCDate() !== day) {
    return false;
  }
  // Analytics reports today (UTC); allow one day of clock skew, no more.
  const tomorrow = new Date(now + 24 * 60 * 60 * 1000).toISOString().slice(0, 10);
  return value <= tomorrow;
}

function isFiniteNonNegative(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function json(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}
