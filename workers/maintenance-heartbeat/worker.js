const API_VERSION = "2022-11-28";
const EVENT_TYPE = "daily-maintenance";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return Response.json({ status: "ok" }, { headers: { "cache-control": "no-store" } });
    }
    return Response.json({ error: "not_found" }, { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    ctx.waitUntil(dispatchMaintenance(env, controller.scheduledTime));
  },
};

async function dispatchMaintenance(env, scheduledTime) {
  if (!env.GITHUB_DISPATCH_TOKEN || !env.GITHUB_OWNER || !env.GITHUB_REPO) {
    console.error("maintenance dispatch is not configured");
    return;
  }
  const date = new Date(scheduledTime).toISOString().slice(0, 10);
  const endpoint = `https://api.github.com/repos/${encodeURIComponent(env.GITHUB_OWNER)}/${encodeURIComponent(env.GITHUB_REPO)}/dispatches`;
  const payload = JSON.stringify({
    event_type: EVENT_TYPE,
    client_payload: { scheduled_for: date, source: "cloudflare-heartbeat" },
  });

  for (let attempt = 0; attempt < 3; attempt += 1) {
    let response;
    try {
      response = await fetch(endpoint, {
        method: "POST",
        headers: {
          accept: "application/vnd.github+json",
          authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
          "content-type": "application/json",
          "x-github-api-version": API_VERSION,
          "user-agent": "arch-binary-repository-heartbeat",
        },
        body: payload,
        signal: AbortSignal.timeout(10_000),
      });
    } catch (error) {
      console.error(JSON.stringify({ event: EVENT_TYPE, date, attempt: attempt + 1, error: "network_error" }));
      if (attempt < 2) await delay(500 * (attempt + 1));
      continue;
    }
    if (response.status === 204) {
      console.log(JSON.stringify({ event: EVENT_TYPE, date, dispatched: true }));
      return;
    }
    const retryable = response.status === 429 || response.status >= 500;
    console.error(JSON.stringify({ event: EVENT_TYPE, date, attempt: attempt + 1, status: response.status }));
    if (!retryable || attempt === 2) return;
    await delay(500 * (attempt + 1));
  }
}

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}
