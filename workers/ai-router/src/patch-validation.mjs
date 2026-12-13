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
  const response = {
    status: "ok",
    account_alias: alias,
    summary: typeof output.summary === "string" ? output.summary.slice(0, 1_000) : "Candidate package recipe prepared.",
    changes,
  };
  if (reviewing) response.findings = output.findings.map((finding) => validateFinding(finding, suppliedPaths));
  return response;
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
