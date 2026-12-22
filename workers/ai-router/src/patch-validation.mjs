// Mirror of scripts/validate-ai-patch.py classify_patch: deterministic
// gates decide first, no human review ever. The router rejects a patch
// crossing these bounds before it ever reaches the caller, which then
// keeps the deterministic recipe.
const MAX_CHANGE_BYTES = 24 * 1024;
const MAX_TOTAL_CHANGE_BYTES = 32 * 1024;

export function validateOutput(output, input, alias) {
  const reviewing = input.reason === "package_review";
  if (!output || typeof output !== "object" || !Array.isArray(output.changes) || output.changes.length > 8 ||
      (reviewing && !Array.isArray(output.findings))) {
    throw kindError("invalid_model_output");
  }
  if (!reviewing && output.changes.length === 0) throw kindError("insufficient_evidence");
  if (reviewing && output.findings.length > 12) throw kindError("invalid_model_output");
  const suppliedPaths = new Set(input.files.map((file) => file.path));
  const seen = new Set();
  const changes = [];
  let totalBytes = 0;
  for (const change of output.changes) {
    if (!change || typeof change.path !== "string" || typeof change.content !== "string") throw kindError("invalid_model_output");
    const parts = change.path.split("/");
    if (parts[0] !== "packages" || parts[1] !== input.pkgbase || parts.length !== 3 ||
        parts.some((part) => part === ".." || part === "" || part === ".git" || part === ".github") ||
        !suppliedPaths.has(change.path) || parts[2] === "package.toml" || !safePackageFile(parts[2])) {
      throw kindError("invalid_patch_path");
    }
    const byteLength = new TextEncoder().encode(change.content).byteLength;
    totalBytes += byteLength;
    if (byteLength > MAX_CHANGE_BYTES || totalBytes > MAX_TOTAL_CHANGE_BYTES || seen.has(change.path)) throw kindError("invalid_patch_content");
    seen.add(change.path);
    changes.push({ path: change.path, content: change.content });
  }
  const originals = {};
  for (const file of input.files) originals[file.path.split("/").pop()] = file.content;
  const proposed = {};
  for (const change of changes) proposed[change.path.split("/").pop()] = change.content;
  if (classifyPatch(originals, proposed, input).length) throw kindError("invalid_patch_content");
  const response = {
    status: "ok",
    account_alias: alias,
    summary: typeof output.summary === "string" ? output.summary.slice(0, 1_000) : "Candidate package recipe prepared.",
    changes,
  };
  // The caller requires the rationale and stores it next to the recipe;
  // dropping it here made every patch fail downstream validation.
  if (output.rationale && typeof output.rationale === "object" && !Array.isArray(output.rationale)) {
    response.rationale = output.rationale;
  }
  if (reviewing) response.findings = output.findings.map((finding) => validateFinding(finding, suppliedPaths));
  return response;
}

const FORBIDDEN_FIELDS = ["install", "replaces", "provides", "conflicts", "backup", "pkgbase", "pkgname"];
const CHECKSUM_FIELDS = ["md5sums", "sha1sums", "sha224sums", "sha256sums", "sha384sums", "sha512sums", "b2sums"];
const URL_RE = /https?:\/\/[^\s"'<>)\]]+/g;
const FETCH_RE = /(?<![\w./-])(curl|wget|aria2c)(?![\w-])|\bgit\s+(clone|fetch|pull)\b|\b(pip|pip3)\s+(install|download)\b|\bnpm\s+(install|ci)\b|\byarn\s+(add|install)\b|\bgo\s+get\b|\bcargo\s+install\b/;
const PIPE_SHELL_RE = /\|\s*(sudo\s+)?(sh|bash|zsh|dash)\b|\beval\s+\$\(|\b(base64\s+(-d|--decode)|xxd\s+-r)\b[^\n]*\|/;
const SETUID_RE = /\bchmod\b[^\n#]*?(?:\b[ugoa]*\+s\b|\b[2467][0-7]{3}\b|\b777\b)|\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])[2467][0-7]{3}\b/;

function tokens(text) {
  return new Set((text.match(/[^\s()]+/g) || []).map((t) => t.replace(/^["']|["']$/g, "")).filter(Boolean));
}

function fieldValues(name, content, srcinfo) {
  const values = new Set();
  if (srcinfo) {
    for (const line of content.split("\n")) {
      const eq = line.indexOf("=");
      if (eq > 0 && line.slice(0, eq).trim() === name) {
        for (const token of tokens(line.slice(eq + 1))) values.add(token);
      }
    }
    return values;
  }
  const pattern = new RegExp(`^[ \t]*${name}\\s*\\+?=\\s*(\\([^)]*\\)|[^\\n#]*)`, "gms");
  for (const match of content.matchAll(pattern)) {
    for (const token of tokens(match[1])) values.add(token);
  }
  return values;
}

function evidenceFacts(input) {
  try {
    const parsed = JSON.parse(input.upstream_evidence || "{}");
    return { assetUrl: parsed.asset_url || "", checksum: parsed.asset_sha256 || "" };
  } catch { return { assetUrl: "", checksum: "" }; }
}

export function classifyPatch(originals, proposed, input) {
  const { assetUrl, checksum } = evidenceFacts(input || {});
  const reasons = [];
  for (const [name, content] of Object.entries(proposed)) {
    const original = originals[name] ?? "";
    if (content === original) continue;
    if (name.endsWith(".install")) reasons.push(`${name}: .install scriptlet change`);
    const oldLines = new Set(original.split("\n").map((l) => l.trim()).filter(Boolean));
    for (const line of content.split("\n")) {
      const stripped = line.trim();
      if (!stripped || oldLines.has(stripped) || stripped.startsWith("#")) continue;
      if (PIPE_SHELL_RE.test(line)) reasons.push(`${name}: pipe-to-shell/eval`);
      if (SETUID_RE.test(line)) reasons.push(`${name}: setuid/setgid/world-writable chmod`);
    }
  }
  for (const name of ["PKGBUILD", ".SRCINFO"]) {
    if (!(name in proposed)) continue;
    const original = originals[name] ?? "";
    const content = proposed[name];
    const srcinfo = name === ".SRCINFO";
    for (const field of FORBIDDEN_FIELDS) {
      const before = fieldValues(field, original, srcinfo);
      const after = fieldValues(field, content, srcinfo);
      if (before.size !== after.size || [...before].some((v) => !after.has(v))) {
        reasons.push(`${name}: ${field}= change`);
      }
    }
    for (const token of fieldValues("source", content, srcinfo)) {
      if (!fieldValues("source", original, srcinfo).has(token) &&
          (!assetUrl || !token.includes(assetUrl))) {
        reasons.push(`${name}: extra source beyond verified evidence`);
      }
    }
    const oldUrls = new Set(original.match(URL_RE) || []);
    for (const url of content.match(URL_RE) || []) {
      if (!oldUrls.has(url) && url !== assetUrl) {
        reasons.push(`${name}: extra source URL beyond verified evidence`);
      }
    }
    for (const field of CHECKSUM_FIELDS) {
      for (const token of fieldValues(field, content, srcinfo)) {
        if (!fieldValues(field, original, srcinfo).has(token) && token !== checksum) {
          reasons.push(`${name}: unverified ${field} entry`);
        }
      }
    }
    if (!srcinfo) {
      if (/^\s*(pre|post)_(install|upgrade|remove)\s*\(\s*\)/m.test(content) &&
          !/^\s*(pre|post)_(install|upgrade|remove)\s*\(\s*\)/m.test(original)) {
        reasons.push(`${name}: install scriptlet function`);
      }
      const oldLines = new Set(original.split("\n").map((l) => l.trim()));
      for (const match of content.matchAll(/^(\w+)\s*\(\s*\)\s*\{/gm)) {
        const fn = match[1];
        if (!["build", "package", "prepare", "check"].includes(fn) && !fn.startsWith("package_")) continue;
        let depth = 1, index = match.index + match[0].length;
        while (index < content.length && depth) {
          if (content[index] === "{") depth += 1;
          if (content[index] === "}") depth -= 1;
          index += 1;
        }
        for (const line of content.slice(match.index + match[0].length, index).split("\n")) {
          const stripped = line.trim();
          if (stripped && !oldLines.has(stripped) && FETCH_RE.test(stripped)) {
            reasons.push(`${name}: network fetch in ${fn}()`);
          }
        }
      }
    }
  }
  return [...new Set(reasons)];
}

function safePackageFile(name) {
  return ["PKGBUILD", ".SRCINFO", "README.md", "install.sh"].includes(name) ||
    /\.(install|patch|service|desktop|conf)$/.test(name);
}

function validateFinding(finding, suppliedPaths) {
  if (!finding || typeof finding !== "object" ||
      !["high", "medium", "low", "info"].includes(finding.severity) ||
      typeof finding.path !== "string" || !suppliedPaths.has(finding.path) ||
      !(finding.line === null || (Number.isInteger(finding.line) && finding.line > 0)) ||
      typeof finding.issue !== "string" || !finding.issue.trim() || finding.issue.length > 600 ||
      typeof finding.recommendation !== "string" || !finding.recommendation.trim() || finding.recommendation.length > 600 ||
      typeof finding.confidence !== "number" || finding.confidence < 0 || finding.confidence > 1) {
    throw kindError("invalid_model_output");
  }
  return {
    severity: finding.severity,
    path: finding.path,
    line: finding.line,
    issue: finding.issue,
    recommendation: finding.recommendation,
    confidence: finding.confidence,
  };
}

function kindError(kind) {
  const error = new Error(kind);
  error.kind = kind;
  return error;
}
