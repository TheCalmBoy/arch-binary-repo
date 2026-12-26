// Maintenance heartbeat: dispatch daily-maintenance on a cron.
//
// Health is honest: /health reports 503 when configuration is missing
// (names only, never values), and a dispatch that ultimately fails
// throws so the scheduled invocation is visibly failed instead of
// silently returning.  Retry-After / rate-limit reset signals from
// GitHub are honoured (capped), 403 secondary-rate-limit responses are
// retryable, and error logs retain status, request id and the response
// message so a dead token is distinguishable from a validation error.
// Known residual: a lost response after GitHub accepted the dispatch
// can still duplicate one run; receiver-side same-date dedup on
// client_payload.scheduled_for belongs to the workflow.
const API_VERSION = "2022-11-28";
const EVENT_TYPE = "daily-maintenance";
const MAX_RETRY_DELAY_MS = 120_000;
const REQUIRED_ENV = ["GITHUB_DISPATCH_TOKEN", "GITHUB_OWNER", "GITHUB_REPO"];

function configured(env) {
  const values = {};
  const missing = [];
  for (const name of REQUIRED_ENV) {
    const value = typeof env?.[name] === "string" ? env[name].trim() : "";
    if (value) values[name] = value;
    else missing.push(name);
  }
  return { values, missing };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if ((request.method === "GET" || request.method === "HEAD")
        && url.pathname === "/health") {
      const { missing } = configured(env);
      const healthy = missing.length === 0;
      const body = healthy
        ? { status: "ok", configured: true }
        : { status: "unhealthy", configured: false, missing };
      return new Response(request.method === "HEAD" ? null : JSON.stringify(body), {
        status: healthy ? 200 : 503,
        headers: { "cache-control": "no-store", "content-type": "application/json" },
      });
    }
    return Response.json({ error: "not_found" }, { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    ctx.waitUntil(dispatchMaintenance(env, controller.scheduledTime));
  },
};

function parseRetryAfter(response, now = Date.now()) {
  const header = response.headers.get("retry-after");
  if (header) {
    const seconds = Number(header);
    if (Number.isFinite(seconds) && seconds >= 0) {
      return Math.min(seconds * 1000, MAX_RETRY_DELAY_MS);
    }
    const when = Date.parse(header);
    if (Number.isFinite(when)) {
      return Math.min(Math.max(when - now, 0), MAX_RETRY_DELAY_MS);
    }
  }
  const reset = Number(response.headers.get("x-ratelimit-reset"));
  if (Number.isFinite(reset) && reset > 0) {
    return Math.min(Math.max(reset * 1000 - now, 0), MAX_RETRY_DELAY_MS);
  }
  return null;
}

async function dispatchMaintenance(env, scheduledTime, fetchImpl = fetch, sleep = delay) {
  const { values, missing } = configured(env);
  if (missing.length) {
    const detail = `maintenance dispatch is not configured: missing ${missing.join(", ")}`;
    console.error(JSON.stringify({ event: EVENT_TYPE, error: "not_configured", missing }));
    throw new Error(detail);
  }
  let when = new Date(scheduledTime);
  if (!Number.isFinite(when.getTime())) {
    console.error(JSON.stringify({
      event: EVENT_TYPE, error: "invalid_scheduled_time",
      scheduled_time: String(scheduledTime).slice(0, 64),
    }));
    when = new Date();
  }
  const date = when.toISOString().slice(0, 10);
  const endpoint = `https://api.github.com/repos/${encodeURIComponent(values.GITHUB_OWNER)}/${encodeURIComponent(values.GITHUB_REPO)}/dispatches`;
  const payload = JSON.stringify({
    event_type: EVENT_TYPE,
    client_payload: { scheduled_for: date, source: "cloudflare-heartbeat" },
  });

  let lastError = "no attempt made";
  for (let attempt = 0; attempt < 3; attempt += 1) {
    let response;
    try {
      response = await fetchImpl(endpoint, {
        method: "POST",
        headers: {
          accept: "application/vnd.github+json",
          authorization: `Bearer ${values.GITHUB_DISPATCH_TOKEN}`,
          "content-type": "application/json",
          "x-github-api-version": API_VERSION,
          "user-agent": "arch-binary-repository-heartbeat",
        },
        body: payload,
        signal: AbortSignal.timeout(10_000),
      });
    } catch (error) {
      lastError = `network error: ${String(error?.message || error).slice(0, 200)}`;
      console.error(JSON.stringify({
        event: EVENT_TYPE, date, attempt: attempt + 1, error: lastError,
      }));
      if (attempt < 2) await sleep(500 * (attempt + 1));
      continue;
    }
    if (response.status === 204) {
      console.log(JSON.stringify({ event: EVENT_TYPE, date, dispatched: true }));
      return;
    }
    let message = "";
    try {
      const text = (await response.text()).slice(0, 2000);
      try {
        message = String(JSON.parse(text)?.message || text).slice(0, 300);
      } catch {
        message = text.slice(0, 300);
      }
    } catch {
      message = "";
    }
    const requestId = response.headers.get("x-github-request-id") || "";
    const retryAfterMs = parseRetryAfter(response);
    const rateLimited = response.status === 429
      || (response.status === 403 && (retryAfterMs !== null
          || response.headers.get("x-ratelimit-remaining") === "0"
          || /rate limit/i.test(message)));
    const retryable = rateLimited || response.status >= 500;
    lastError = `GitHub dispatch failed: HTTP ${response.status}`
      + (message ? ` ${message}` : "")
      + (requestId ? ` (request ${requestId})` : "");
    console.error(JSON.stringify({
      event: EVENT_TYPE, date, attempt: attempt + 1,
      status: response.status, request_id: requestId, message,
      retry_after_ms: retryAfterMs,
    }));
    if (!retryable || attempt === 2) break;
    await sleep(retryAfterMs ?? 500 * (attempt + 1));
  }
  throw new Error(lastError);
}

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

// Test hooks (fake fetch/sleep); not used by the Worker runtime.
export const __test = { configured, parseRetryAfter, dispatchMaintenance };
