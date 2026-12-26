import { readFile, writeFile, chmod, rm } from "node:fs/promises";
import { join } from "node:path";

const API = "https://api.cloudflare.com/client/v4";
const ACCOUNT_ID = process.env.CLOUDFLARE_ACCOUNT_ID;
const API_TOKEN = process.env.CLOUDFLARE_API_TOKEN;
const WORKER = "arch-package-ai-router";
const CONFIG_PATH = join("workers", "ai-router", "wrangler.recovery.toml");
const RECOVERY_STATE = join(process.env.RUNNER_TEMP || "/tmp", "ai-router-recovery.json");

async function cf(path, options = {}) {
  const response = await fetch(`${API}${path}`, {
    ...options,
    headers: {
      authorization: `Bearer ${API_TOKEN}`,
      "content-type": "application/json",
      ...options.headers,
    },
  });
  let body;
  try {
    body = await response.json();
  } catch {
    throw new Error(`Cloudflare returned a non-JSON response (${response.status}).`);
  }
  if (!response.ok || body.success !== true) {
    const codes = (body.errors || []).map((error) => error.code).filter(Boolean).join(",");
    throw new Error(`Cloudflare API request failed (${response.status}${codes ? `; error ${codes}` : ""}).`);
  }
  return body.result;
}

function requireCloudflareAuth() {
  if (!/^[a-f0-9]{32}$/i.test(ACCOUNT_ID || "") || !API_TOKEN) {
    throw new Error("Cloudflare deploy credentials are unavailable to this workflow.");
  }
}

function readBindings(version) {
  const raw = version.bindings || version.env && Object.entries(version.env).map(([name, value]) => ({ name, ...value })) || [];
  if (!Array.isArray(raw)) return null;
  const bindings = raw.filter((binding) => binding && typeof binding === "object");
  const ids = new Map();
  const tokens = new Map();
  for (const binding of bindings) {
    const idMatch = /^CF_ACCOUNT_ID_(\d+)$/.exec(binding.name || "");
    const tokenMatch = /^CF_API_TOKEN_(\d+)$/.exec(binding.name || "");
    if (binding.type !== "plain_text" || typeof binding.text !== "string") continue;
    if (idMatch) {
      if (ids.has(Number(idMatch[1]))) return null;
      ids.set(Number(idMatch[1]), binding.text);
    }
    if (tokenMatch) {
      if (tokens.has(Number(tokenMatch[1]))) return null;
      tokens.set(Number(tokenMatch[1]), binding.text);
    }
  }
  const indices = [...ids.keys()].sort((a, b) => a - b);
  if (!indices.length || indices.length !== tokens.size ||
      indices.some((index, offset) => index !== offset + 1 || !tokens.has(index))) return null;
  if (indices.some((index) => !/^[a-f0-9]{32}$/i.test(ids.get(index)) || !tokens.get(index))) return null;
  return { ids, tokens, bindings };
}

async function findRecoverySource() {
  const versions = [];
  for (let page = 1; page <= 100; page += 1) {
    const result = await cf(`/accounts/${ACCOUNT_ID}/workers/workers/${WORKER}/versions?per_page=100&page=${page}`);
    versions.push(...(result || []));
    if (!result || result.length < 100) break;
  }
  versions.sort((a, b) => Date.parse(b.created_on || 0) - Date.parse(a.created_on || 0));
  for (const version of versions) {
    if (!version.id || !Array.isArray(version.bindings)) continue;
    const recovered = readBindings(version);
    if (recovered) return { ...recovered, versionId: version.id };
  }
  throw new Error("No prior Worker version contains a complete indexed account ID and API token list; nothing was changed.");
}

function tomlString(value) {
  return JSON.stringify(value);
}

// Workflow-command escaping: a recovered value containing a newline must
// not be able to inject its own ::command:: lines via add-mask.
function addMask(value) {
  const escaped = String(value).replace(/%/g, "%25").replace(/\r/g, "%0D").replace(/\n/g, "%0A");
  process.stdout.write(`::add-mask::${escaped}\n`);
}

// Plain-text vars are visible in the dashboard and version history, so the
// restore is an allowlist, not a denylist: only the router's known
// non-secret configuration may come back as a var.  Anything else (a
// credential under a name no denylist guessed) aborts the recovery.
const ALLOWED_VARS = [
  /^CF_ACCOUNT_ID_\d+$/,
  /^DAILY_NEURON_CAP(?:_\d+)?$/,
  /^MAX_COMPLETION_TOKENS$/,
];

async function prepare() {
  requireCloudflareAuth();
  const source = await findRecoverySource();
  const original = await readFile("workers/ai-router/wrangler.toml", "utf8");
  // Line-anchored: the header comment itself mentions [vars], and a plain
  // indexOf("[vars]") matched inside that comment and corrupted the config.
  const varsHeader = /^\[vars\][ \t]*$/m.exec(original);
  const varsStart = varsHeader ? varsHeader.index : -1;
  const varsBodyStart = varsStart < 0 ? -1 : varsStart + varsHeader[0].length;
  const nextSection = varsBodyStart < 0 ? null
    : /^\[[A-Za-z0-9_.-]+\][ \t]*$/m.exec(original.slice(varsBodyStart));
  const varsEnd = nextSection ? varsBodyStart + nextSection.index : -1;
  const head = varsStart < 0 ? "" : original.slice(0, varsStart);
  if (varsStart < 0 || varsEnd < 0 || !/^keep_vars[ \t]*=[ \t]*true[ \t]*$/m.test(head)) {
    throw new Error("The router Wrangler config is missing its expected vars section or keep_vars setting.");
  }

  const existingVars = original.slice(varsBodyStart, varsEnd).trim();
  const vars = new Map();
  for (const line of existingVars.split(/\r?\n/)) {
    const match = /^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$/.exec(line.trim());
    if (match && ALLOWED_VARS.some((pattern) => pattern.test(match[1]))) {
      vars.set(match[1], match[2].trim());
    }
  }
  for (const binding of source.bindings) {
    if (binding.type !== "plain_text" || typeof binding.text !== "string") continue;
    if (typeof binding.name !== "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(binding.name)) {
      throw new Error("A recovered binding has an invalid name; nothing was deployed.");
    }
    if (/^CF_API_TOKEN_\d+$/.test(binding.name)) continue; // tokens restore as secrets
    if (binding.name === "CF_ACCOUNT_IDS") continue; // legacy, deleted by remove-legacy
    if (!ALLOWED_VARS.some((pattern) => pattern.test(binding.name))) {
      throw new Error(`Variable ${binding.name} is not in the deterministic plain-var allowlist; nothing was deployed.`);
    }
    vars.set(binding.name, tomlString(binding.text));
  }
  for (const [index, id] of source.ids) {
    vars.set(`CF_ACCOUNT_ID_${index}`, tomlString(id));
    addMask(id);
  }
  for (const token of source.tokens.values()) addMask(token);

  const recoveredVars = [...vars.entries()].sort(([a], [b]) => a.localeCompare(b))
    .map(([name, value]) => `${name} = ${value}`).join("\n");
  const recoveryConfig = `${head.replace(/^keep_vars[ \t]*=[ \t]*true[ \t]*$/m, "keep_vars = false")}[vars]\n${recoveredVars}\n${original.slice(varsEnd)}`;
  await writeFile(CONFIG_PATH, recoveryConfig, { mode: 0o600 });
  await chmod(CONFIG_PATH, 0o600);
  await writeFile(RECOVERY_STATE, JSON.stringify({ versionId: source.versionId, accountCount: source.ids.size, tokens: Object.fromEntries([...source.tokens].map(([i, v]) => [`CF_API_TOKEN_${i}`, v])) }), { mode: 0o600 });
  await chmod(RECOVERY_STATE, 0o600);
  console.log(`Prepared ${source.ids.size} account bindings from prior Worker version ${source.versionId}. Token values are masked in this job.`);
}

async function removePreviousBindings() {
  requireCloudflareAuth();
  const state = JSON.parse(await readFile(RECOVERY_STATE, "utf8"));
  // Restore tokens as Worker secrets (encrypted), never plain-text vars.
  for (const [name, text] of Object.entries(state.tokens || {})) {
    await cf(`/accounts/${ACCOUNT_ID}/workers/scripts/${WORKER}/secrets`, {
      method: "PUT", body: JSON.stringify({ name, text, type: "secret_text" }),
    });
  }
  const current = await cf(`/accounts/${ACCOUNT_ID}/workers/scripts/${WORKER}/secrets`);
  const names = new Set((current || []).map((binding) => binding.name));
  if (names.has("CF_ACCOUNT_IDS")) {
    await cf(`/accounts/${ACCOUNT_ID}/workers/scripts/${WORKER}/secrets/CF_ACCOUNT_IDS`, { method: "DELETE" });
  }
  // Delete surplus indexed token secrets: a dormant CF_API_TOKEN_<k> would
  // silently re-pair if the account count later grew back to k.
  for (const name of names) {
    if (/^CF_API_TOKEN_\d+$/.test(name) && !(name in (state.tokens || {}))) {
      await cf(`/accounts/${ACCOUNT_ID}/workers/scripts/${WORKER}/secrets/${name}`, { method: "DELETE" });
    }
  }
  const missing = Object.keys(state.tokens || {}).filter((name) => !names.has(name));
  if (missing.length) throw new Error("Token secret bindings missing after restore.");
  console.log(`Restored ${Object.keys(state.tokens || {}).length} token bindings as Worker secrets.`);
}

async function verifyStatus() {
  const state = JSON.parse(await readFile(RECOVERY_STATE, "utf8"));
  const baseUrl = process.env.AI_ROUTER_URL?.replace(/\/$/, "");
  const auth = process.env.AI_ROUTER_AUTH;
  if (!baseUrl || !auth) {
    throw new Error("Status verification cannot run: AI_ROUTER_URL or AI_ROUTER_AUTH is not configured.");
  }
  if (!baseUrl.startsWith("https://")) {
    throw new Error("AI_ROUTER_URL must be https://; refusing to send the router auth token over plaintext.");
  }
  const response = await fetch(`${baseUrl}/v1/status`, { headers: { authorization: `Bearer ${auth}` } });
  const data = await response.json();
  if (!response.ok || data.account_count !== state.accountCount) {
    throw new Error(`Router status did not confirm the restored account count (${response.status}).`);
  }
  const bad = (data.accounts || []).filter(({ status }) => ["not_configured", "invalid_credentials", "analytics_unavailable"].includes(status));
  if (bad.length) throw new Error(`Router restored ${state.accountCount} accounts, but ${bad.length} need credential or analytics attention.`);
  console.log(`Router confirms ${state.accountCount} configured accounts; all credentials returned usable analytics status.`);
}

async function cleanup() {
  await Promise.all([
    rm(CONFIG_PATH, { force: true }),
    rm(RECOVERY_STATE, { force: true }),
  ]);
}

const command = process.argv[2];
try {
  if (command === "prepare") await prepare();
  else if (command === "remove-legacy") await removePreviousBindings();
  else if (command === "verify") await verifyStatus();
  else if (command === "cleanup") await cleanup();
  else throw new Error("Use prepare, remove-legacy, verify, or cleanup.");
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
