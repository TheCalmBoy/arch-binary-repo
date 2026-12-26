// Mirror of scripts/validate-ai-patch.py classify_patch: deterministic
// gates decide first, no human review ever. The router rejects a patch
// crossing these bounds before it ever reaches the caller, which then
// keeps the deterministic recipe. Field comparison uses effective values
// (simple variable assignments expanded), comments never count as
// evidence and never trigger the fetch/URL scans.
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
    // Nested supplied support files (patches/fix.patch) are patchable;
    // package.toml is input-only at any depth and never a change target.
    if (parts[0] !== "packages" || parts[1] !== input.pkgbase ||
        parts.length < 3 || parts.length > 8 ||
        parts.slice(2).some((part) => !/^[A-Za-z0-9@._+-]+$/.test(part) ||
          part === "." || part === ".." || part === ".git" || part === ".github") ||
        !suppliedPaths.has(change.path) ||
        parts[parts.length - 1] === "package.toml" ||
        !safePackageFile(parts[parts.length - 1])) {
      throw kindError("invalid_patch_path");
    }
    const byteLength = new TextEncoder().encode(change.content).byteLength;
    totalBytes += byteLength;
    if (byteLength > MAX_CHANGE_BYTES || totalBytes > MAX_TOTAL_CHANGE_BYTES || seen.has(change.path)) throw kindError("invalid_patch_content");
    seen.add(change.path);
    changes.push({ path: change.path, content: change.content });
  }
  const originals = {};
  for (const file of input.files) {
    originals[file.path.split("/").slice(2).join("/")] = file.content;
  }
  const proposed = {};
  for (const change of changes) {
    proposed[change.path.split("/").slice(2).join("/")] = change.content;
  }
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

const FORBIDDEN_FIELDS = ["install", "replaces", "provides", "conflicts", "backup",
  "pkgbase", "pkgname"];
// arch/epoch/validpgpkeys have classic legit repairs (any->x86_64, adding
// epoch=1, key rotation), so they are checked by narrow transition rules
// in fieldChangeAllowed() instead of a blanket ban. NOTE: mirror these
// false-positive fixes in scripts/validate-ai-patch.py classify_patch.
const SOURCE_RE = /^source(?:_[A-Za-z0-9_]+)?$/;
const CHECKSUM_RE = /^(?:md5|sha1|sha224|sha256|sha384|sha512|b2)sums(?:_[A-Za-z0-9_]+)?$/;
const URL_RE = /https?:\/\/[^\s"'<>)\]]+/g;
const HOST_RE = /^(?:[A-Za-z][A-Za-z0-9+.-]*:\/\/)(?:[^/@\s]+@)?([^/:\s]+)/;
// Fetch/exec names only count in command position (start, after ;|&(`,
// then/do/else, or behind a common command prefix). As bare arguments they
// are legit: `echo exec /opt/foo/foo >> wrapper`, `depends=(curl)`,
// `install -Dm755 nc "$pkgdir/usr/bin/nc"` must not read as fetch/exec.
// rsync is handled separately: local rsync is a copy, remote rsync fetches.
const CMD_POS = String.raw`(?:^\s*\(?\s*|[;|&]\s*\(?\s*|\$\(\s*|` + "`" + String.raw`\s*|\{(?=\s)\s*|!\s*|\b(?:then|do|else|if|elif|while|until)\s+)(?:(?:sudo|command|env|exec|xargs|nohup|nice|busybox)\s+|timeout\s+\S+\s+|[A-Za-z_][A-Za-z0-9_]*=[^\s()]*\s+)*`;
const FETCH_RE = new RegExp(CMD_POS + String.raw`(?:\S*\/)?(curl|wget|aria2c|nc|ncat|netcat|socat|npx|bunx|scp|sftp)(?![\w-])` +
  String.raw`|\b(?:pnpm|yarn)\s+dlx\b|\bgit\s+(clone|fetch|pull|ls-remote|submodule)\b|\b(pip|pip3)\s+(install|download)\b|\bpython[0-9.]*\s+-m\s+pip\b|\bnpm\s+(install|ci|exec)\b|\byarn\s+(add|install)\b|\bgo\s+(get|install)\b|\bgo\s+mod\s+download\b|\bcargo\s+(install|fetch)\b|\bpacman\s+-[A-Za-z]*S|\b(?:svn|hg|bzr)\s+(checkout|co|clone|export|update|pull)\b|\bgem\s+install\b|\bcomposer\s+(require|install|update)\b|\bssh\s+(?![-\s]*$)[^\s]+\s`);
const RSYNC_RE = new RegExp(CMD_POS + String.raw`(?:\S*\/)?rsync(?![\w-])`);
const RSYNC_REMOTE_RE = /\brsync:\/\/|\S+@\S+:|\s[^\s"']*::|\s[A-Za-z0-9][A-Za-z0-9.-]*:[^\s"']/;
const INTERPRETER_RE = /\b(python[0-9.]*|perl|ruby|node|php)\b[^\n]*\b(urllib|urlretrieve|requests|http\.client|socket|os\.system|subprocess|system\s*\(|exec\s*\(|eval\s*\(|fetch\s*\(|LWP|open-uri|Net::HTTP)\b/;
const PIPE_SHELL_RE = /\|\s*(sudo\s+)?(\S+\/)?(sh|bash|zsh|dash|python[0-9.]*|perl|ruby|node)\b|(?<![\w-])eval(?![\w-])|\b(base64\s+(-d|--decode)|xxd\s+-r)\b[^\n]*\|/;
const EXEC_RE = new RegExp(CMD_POS +
  String.raw`(?:exec\s+\S|(?:\S*\/)?(sh|bash|zsh|dash)\s+-c\b|(?:\S*\/)?(python[0-9.]*|perl|ruby|node|php)\s+-[ce]\b)`);
const SETUID_RE = /\bchmod\b[^\n#]*?(?:\b[ugoa]*\+s\b|\b[ugoa]*[+=]rwx\b|\b[0-7]*[2467][0-7]{3}\b|\b0?777\b|\b0?666\b)|\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])[0-7]*[2467][0-7]{3}\b|\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])0?[67]66\b|\bsetcap\b|\bcp\b[^\n#]*--preserve(?:=[^\s]*)?\b[^\n#]*\bmode\b/;
const ASSIGN_RE = /(?:^|[;\s])(?:(?:declare|typeset|local|export|readonly)\s+(?:-[A-Za-z]+\s+)*)?([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\s*(\+?=)\s*/g;
const VAR_REF_RE = /\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)/g;
const EXECUTABLE_SUFFIXES = [".install", ".service", ".desktop", ".patch", ".conf"];

function tokens(text) {
  return (text.match(/[^\s()]+/g) || []).map((t) => t.replace(/^["']|["']$/g, "")).filter(Boolean);
}

function stripComment(line) {
  let quote = null;
  for (let index = 0; index < line.length; index += 1) {
    const char = line[index];
    if (quote) {
      if (char === quote) quote = null;
    } else if (char === '"' || char === "'") quote = char;
    else if (char === "#" && (index === 0 || " \t;".includes(line[index - 1]))) {
      return line.slice(0, index);
    }
  }
  return line;
}

function codeLines(content) {
  return content.split("\n").map(stripComment);
}

function blankQuotes(line) {
  return line.replace(/'[^']*'|"[^"]*"/g, "''");
}

function parseAssignments(content) {
  const assignments = {};
  const every = {};
  const text = codeLines(content).join("\n");
  for (const match of text.matchAll(ASSIGN_RE)) {
    const [, name, operator] = match;
    const rest = text.slice(match.index + match[0].length);
    let values;
    if (rest.startsWith("(")) {
      let depth = 0, quote = null, index = 0;
      while (index < rest.length) {
        const char = rest[index];
        if (quote) {
          if (char === quote) quote = null;
        } else if (char === '"' || char === "'") quote = char;
        else if (char === "(") depth += 1;
        else if (char === ")") {
          depth -= 1;
          if (depth === 0) break;
        }
        index += 1;
      }
      values = tokens(rest.slice(1, index));
    } else {
      values = tokens(rest.split("\n", 1)[0].split(";", 1)[0]).slice(0, 1);
    }
    // Every occurrence kept: a conditional branch assigning
    // provides=('evil') must not hide behind a later branch assigning
    // provides=('foo') under last-wins effective values.
    (every[name] ??= []).push(values);
    assignments[name] = operator === "+=" && assignments[name]
      ? [...assignments[name], ...values] : values;
  }
  assignments["\x00all"] = every;
  return assignments;
}

function globToRegExp(pattern, anchored) {
  let out = "";
  for (let i = 0; i < pattern.length; i += 1) {
    const char = pattern[i];
    if (char === "*") out += ".*";
    else if (char === "?") out += ".";
    else if (char === "[") {
      const close = pattern.indexOf("]", i + 1);
      if (close > i + 1) {
        out += `[${pattern.slice(i + 1, close).replace(/^!/, "^")}]`;
        i = close;
      } else out += "\\[";
    } else out += char.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }
  return new RegExp(anchored === "start" ? `^${out}` : anchored === "end" ? `${out}$` : out, "g");
}

// Apply a ${var<op>...} suffix to the variable's value, or return null for
// an operator we do not model (caller fails closed with a sentinel).
// Common recipe idioms must expand for real: source URLs built with
// ${pkgver//_/-}, ${pkgver%%.*} etc. otherwise never equal the verified
// asset URL and every patch to such a recipe is rejected.
function applyExpansion(value, suffix, assignments, depth) {
  let match;
  if ((match = suffix.match(/^(\/\/|\/)([\s\S]*)$/))) {
    // ${var/pat/repl} / ${var//pat/repl}; repl may be empty/absent.
    const rest = match[2];
    const slash = rest.indexOf("/");
    const pattern = expand(slash === -1 ? rest : rest.slice(0, slash), assignments, depth + 1);
    const replacement = slash === -1 ? "" : expand(rest.slice(slash + 1), assignments, depth + 1);
    if (pattern.includes("\x00") || replacement.includes("\x00")) return null;
    const regex = globToRegExp(pattern, null);
    return match[1] === "//"
      ? value.replace(regex, () => replacement)
      : value.replace(new RegExp(regex.source), () => replacement);
  }
  if ((match = suffix.match(/^(##|#|%%|%)([\s\S]*)$/))) {
    const pattern = expand(match[2], assignments, depth + 1);
    if (pattern.includes("\x00")) return null;
    const anchored = match[1].startsWith("#") ? "start" : "end";
    // #/% remove the shortest match, ##/%% the longest: try pattern with
    // lazy vs greedy stars accordingly by testing candidate lengths.
    const greedy = match[1].length === 2;
    const regex = globToRegExp(pattern, anchored);
    const found = value.match(regex);
    if (!found) return value;
    if (greedy) return anchored === "start" ? value.slice(found[0].length) : value.slice(0, value.length - found[0].length);
    // Shortest: shrink a trailing/leading .* by re-matching prefixes.
    for (let len = 0; len <= value.length; len += 1) {
      const candidate = anchored === "start" ? value.slice(0, len) : value.slice(value.length - len);
      if (new RegExp(`^${globToRegExp(pattern, null).source}$`).test(candidate)) {
        return anchored === "start" ? value.slice(len) : value.slice(0, value.length - len);
      }
    }
    return value;
  }
  if ((match = suffix.match(/^:(-?\d+)(?::(-?\d+))?$/))) {
    const offset = Number(match[1]) < 0 ? value.length + Number(match[1]) : Number(match[1]);
    return match[2] === undefined
      ? value.slice(offset)
      : value.slice(offset, offset + Number(match[2]));
  }
  if (suffix === "^^") return value.toUpperCase();
  if (suffix === ",,") return value.toLowerCase();
  if (suffix === "^") return value.charAt(0).toUpperCase() + value.slice(1);
  if (suffix === ",") return value.charAt(0).toLowerCase() + value.slice(1);
  if (suffix === "[@]" || suffix === "[*]") return value;
  return null;
}

function expand(token, assignments, depth = 0) {
  if (depth > 8) return token;
  const expanded = token.replace(VAR_REF_RE, (whole, braced, suffix, plain) => {
    const name = braced || plain;
    const values = assignments[name];
    if (suffix) {
      const fallback = suffix.match(/^(:-|-|:=|=|:\?|\?|:\+|\+)([\s\S]*)$/);
      if (fallback) {
        const present = Boolean(values && values.length && values[0]);
        if (fallback[1].endsWith("+")) {
          return present ? expand(fallback[2], assignments, depth + 1) : "";
        }
        return present
          ? expand(values.join(" "), assignments, depth + 1)
          : expand(fallback[2], assignments, depth + 1);
      }
      if (values && values.length) {
        const applied = applyExpansion(expand(values.join(" "), assignments, depth + 1),
          suffix, assignments, depth);
        if (applied !== null) return applied;
      }
      return `\x00${name}${suffix}\x00`;
    }
    if (!values) return `\${${name}}`;
    return expand(values.join(" "), assignments, depth + 1);
  });
  return expanded.includes("$(") || expanded.includes("`")
    ? `\x00cmd:${expanded}\x00` : expanded;
}

function fieldValues(name, content, srcinfo, assignments) {
  if (srcinfo) {
    const values = [];
    for (const line of codeLines(content)) {
      const eq = line.indexOf("=");
      if (eq > 0 && line.slice(0, eq).trim() === name) values.push(...tokens(line.slice(eq + 1)));
    }
    return values;
  }
  const parsed = assignments ?? parseAssignments(content);
  const occurrences = parsed["\x00all"]?.[name];
  if (!occurrences) return (parsed[name] || []).map((token) => expand(token, parsed));
  return occurrences.flatMap((values) => values.map((token) => expand(token, parsed)));
}

function allFieldNames(content, srcinfo) {
  if (srcinfo) {
    const names = new Set();
    for (const line of codeLines(content)) {
      const eq = line.indexOf("=");
      if (eq > 0 && /^[A-Za-z_][A-Za-z0-9_]*$/.test(line.slice(0, eq).trim())) {
        names.add(line.slice(0, eq).trim());
      }
    }
    return names;
  }
  return new Set(Object.keys(parseAssignments(content)).filter((n) => !n.startsWith("\x00")));
}

function counter(values) {
  const counts = new Map();
  for (const value of values) counts.set(value, (counts.get(value) || 0) + 1);
  return counts;
}

function counterEqual(a, b) {
  return a.size === b.size && [...a].every(([key, count]) => b.get(key) === count);
}

function counterMinus(a, b) {
  const result = [];
  for (const [key, count] of a) {
    for (let i = 0; i < count - (b.get(key) || 0); i += 1) result.push(key);
  }
  return result;
}

function introduced(original, proposed) {
  const remaining = counter(codeLines(original).map((l) => l.trim()).filter(Boolean));
  const lines = [];
  for (const line of codeLines(proposed)) {
    const stripped = line.trim();
    if (!stripped) continue;
    if (remaining.get(stripped)) remaining.set(stripped, remaining.get(stripped) - 1);
    else lines.push(line);
  }
  return lines;
}

function functionRanges(content) {
  const ranges = [];
  const pattern = /^[ \t]*(?:function[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*(?:\(\s*\))?[ \t]*\{/gm;
  for (const match of content.matchAll(pattern)) {
    let depth = 1, index = match.index + match[0].length, quote = null;
    while (index < content.length && depth) {
      const char = content[index];
      if (quote) {
        if (char === quote) quote = null;
      } else if (char === '"' || char === "'") quote = char;
      else if (char === "{") depth += 1;
      else if (char === "}") depth -= 1;
      index += 1;
    }
    ranges.push([match[1], match.index, index]);
  }
  return ranges;
}

function topLevelLines(content) {
  const ranges = functionRanges(content);
  const lines = [];
  let offset = 0;
  for (const line of content.split("\n")) {
    if (!ranges.some(([, start, end]) => start <= offset && offset < end)) {
      lines.push(stripComment(line));
    }
    offset += line.length + 1;
  }
  return lines;
}

function hostOf(value) {
  const match = value.replace(/^["']|["']$/g, "").match(HOST_RE);
  return match ? match[1].toLowerCase().replace(/\.$/, "") : "";
}

function isEvidenceSource(token, assetUrl) {
  return Boolean(assetUrl) && (token === assetUrl || token.split("::").pop() === assetUrl);
}

function effectiveEvidencePresent(content, srcinfo, assetUrl, checksum) {
  const assignments = srcinfo ? null : parseAssignments(content);
  const fields = [...allFieldNames(content, srcinfo)];
  const sources = fields.filter((f) => SOURCE_RE.test(f))
    .flatMap((f) => fieldValues(f, content, srcinfo, assignments));
  const checksums = fields.filter((f) => CHECKSUM_RE.test(f))
    .flatMap((f) => fieldValues(f, content, srcinfo, assignments));
  return [sources.some((token) => isEvidenceSource(token, assetUrl)),
    Boolean(checksum) && checksums.includes(checksum)];
}

function evidenceFacts(input) {
  try {
    const parsed = JSON.parse(input.upstream_evidence || "{}");
    return {
      assetUrl: typeof parsed.asset_url === "string" ? parsed.asset_url : "",
      checksum: typeof parsed.asset_sha256 === "string" ? parsed.asset_sha256 : "",
    };
  } catch { return { assetUrl: "", checksum: "" }; }
}

// Narrow legit transitions for fields that are otherwise gate territory:
// arch may narrow 'any' to specific arches or add a specific arch, never
// widen to 'any' or invent an arch token; epoch may be added as 1 or
// incremented by one, never jumped/removed; validpgpkeys may rotate to
// full 40-hex fingerprints without dropping keys.
function fieldChangeAllowed(field, before, after) {
  if (field === "arch") {
    const known = new Set(["x86_64", "aarch64", "armv7h", "i686", "pentium4", "riscv64"]);
    return after.length > 0 && after.every((arch) => known.has(arch)) &&
      (before.includes("any") || before.every((arch) => after.includes(arch)));
  }
  if (field === "epoch") {
    const oldEpoch = before.length ? Number(before[0]) : 0;
    const newEpoch = after.length === 1 ? Number(after[0]) : NaN;
    return Number.isInteger(oldEpoch) && Number.isInteger(newEpoch) &&
      newEpoch === oldEpoch + 1;
  }
  if (field === "validpgpkeys") {
    return after.length >= Math.max(before.length, 1) &&
      after.every((key) => /^[0-9A-Fa-f]{40}$/.test(key));
  }
  return false;
}

export function classifyPatch(originals, proposed, input) {
  const { assetUrl, checksum } = evidenceFacts(input || {});
  const reasons = [];
  for (const [name, content] of Object.entries(proposed)) {
    const original = originals[name] ?? "";
    if (content === original) continue;
    const base = name.split("/").pop();
    if (base.endsWith(".install")) reasons.push(`${name}: .install scriptlet change`);
    const executable = base === "PKGBUILD" || base === "install.sh" ||
      EXECUTABLE_SUFFIXES.some((suffix) => base.endsWith(suffix));
    for (const line of introduced(original, content)) {
      const stripped = line.trim();
      if (PIPE_SHELL_RE.test(blankQuotes(line)) ||
          /(?:^\s*|[;|&]\s*)["']eval["'](?![\w-])/.test(line)) {
        reasons.push(`${name}: pipe-to-shell/eval`);
      }
      if (executable && new RegExp(
          "(?:^\\s*|[;|&]\\s*)(?:read|mapfile|readarray)\\b[^;|&]*\\b(" +
          FORBIDDEN_FIELDS.join("|") + ")\\b").test(line)) {
        reasons.push(`${name}: indirect field write`);
      }
      if (executable && /\b(?:declare|typeset|local)\s+-[A-Za-z]*n\b/.test(line)) {
        reasons.push(`${name}: nameref`);
      }
      if (SETUID_RE.test(line)) reasons.push(`${name}: setuid/setgid/world-writable chmod`);
      if (executable && (FETCH_RE.test(blankQuotes(line)) ||
          (RSYNC_RE.test(blankQuotes(line)) && RSYNC_REMOTE_RE.test(line)) ||
          INTERPRETER_RE.test(line) ||
          (/\b(system|popen|exec[lvp]*)\s*\(/.test(line) &&
            /\b(curl|wget|nc|npx)\b|https?:\/\//.test(line)))) {
        reasons.push(`${name}: network fetch`);
      }
      if (executable && EXEC_RE.test(blankQuotes(line))) reasons.push(`${name}: exec command`);
      if ((base.endsWith(".service") || base.endsWith(".desktop")) &&
          /^(ExecStart|Exec)\s*=/.test(stripped) &&
          (URL_RE.test(line) ||
            /(?:^|[\s=])(\S*\/)?(sh|bash|zsh|dash|python[0-9.]*|perl|ruby|node|curl|wget|nc|npx)\b/.test(line))) {
        reasons.push(`${name}: download/exec Exec line`);
      }
      URL_RE.lastIndex = 0;
    }
  }
  for (const name of ["PKGBUILD", ".SRCINFO"]) {
    if (!(name in proposed)) continue;
    const original = originals[name] ?? "";
    const content = proposed[name];
    const srcinfo = name === ".SRCINFO";
    const oldAssign = srcinfo ? null : parseAssignments(original);
    const newAssign = srcinfo ? null : parseAssignments(content);
    const values = (field, text, assignments) => fieldValues(field, text, srcinfo, assignments);
    for (const field of FORBIDDEN_FIELDS) {
      if (!counterEqual(counter(values(field, original, oldAssign)),
          counter(values(field, content, newAssign)))) {
        reasons.push(`${name}: ${field}= change`);
      }
    }
    for (const field of ["arch", "epoch", "validpgpkeys"]) {
      const before = values(field, original, oldAssign);
      const after = values(field, content, newAssign);
      if (!counterEqual(counter(before), counter(after)) &&
          !fieldChangeAllowed(field, before, after)) {
        reasons.push(`${name}: ${field}= change`);
      }
    }
    const oldUrls = values("url", original, oldAssign);
    const newUrls = values("url", content, newAssign);
    if (!counterEqual(counter(oldUrls), counter(newUrls))) {
      const oldHosts = new Set(oldUrls.map(hostOf));
      const newHosts = new Set(newUrls.map(hostOf));
      if (oldHosts.size !== newHosts.size || [...newHosts].some((h) => !oldHosts.has(h)) ||
          newHosts.has("")) {
        reasons.push(`${name}: url= host change`);
      }
    }
    const fields = new Set([...allFieldNames(original, srcinfo),
      ...allFieldNames(content, srcinfo)]);
    for (const field of [...fields].filter((f) => SOURCE_RE.test(f)).sort()) {
      const added = counterMinus(counter(values(field, content, newAssign)),
        counter(values(field, original, oldAssign)));
      for (const token of added.sort()) {
        if (!isEvidenceSource(token, assetUrl)) {
          reasons.push(`${name}: extra source beyond verified evidence`);
        }
      }
    }
    const oldCode = codeLines(original).join("\n");
    const newCode = codeLines(content).join("\n");
    const oldUrlsFound = new Set(oldCode.match(URL_RE) || []);
    const sameHostUrl = new Set(newUrls.filter((url) =>
      hostOf(url) && oldUrls.map(hostOf).includes(hostOf(url))));
    for (const url of new Set(newCode.match(URL_RE) || [])) {
      if (!oldUrlsFound.has(url) && url !== assetUrl && !sameHostUrl.has(url)) {
        reasons.push(`${name}: extra source URL beyond verified evidence`);
      }
    }
    for (const field of [...fields].filter((f) => CHECKSUM_RE.test(f)).sort()) {
      const before = counter(values(field, original, oldAssign));
      const after = counter(values(field, content, newAssign));
      for (const token of counterMinus(after, before).sort()) {
        if (token === "SKIP") reasons.push(`${name}: SKIP checksum in ${field}=`);
        else if (token !== checksum) reasons.push(`${name}: unverified ${field} entry`);
      }
      const total = (counts) => [...counts.values()].reduce((sum, n) => sum + n, 0);
      if (total(after) < total(before)) reasons.push(`${name}: checksum entries removed from ${field}=`);
    }
    if (assetUrl || checksum) {
      const [hasSource, hasChecksum] = effectiveEvidencePresent(content, srcinfo, assetUrl, checksum);
      if (assetUrl && !hasSource) reasons.push(`${name}: evidence URL not an effective source entry`);
      if (checksum && !hasChecksum) reasons.push(`${name}: evidence SHA-256 not an effective checksum entry`);
    }
    if (!srcinfo) {
      const scriptlets = (text) => {
        const found = {};
        for (const [fn, start, end] of functionRanges(text)) {
          if (/^(pre|post)_(install|upgrade|remove)$/.test(fn)) {
            found[fn] = text.slice(start, end).replace(/\s+/g, " ").trim();
          }
        }
        return found;
      };
      const before = scriptlets(original);
      const after = scriptlets(content);
      if (JSON.stringify(before) !== JSON.stringify(after)) {
        reasons.push(`${name}: install scriptlet function change`);
      }
      const oldTop = counter(topLevelLines(original).map((l) => l.trim()).filter(Boolean));
      let openArray = false;
      for (const line of topLevelLines(content)) {
        const stripped = line.trim();
        if (!stripped) continue;
        const wasOpen = openArray;
        const blanked = blankQuotes(line);
        const opens = (blanked.match(/\(/g) || []).length;
        const closes = (blanked.match(/\)/g) || []).length;
        if (opens > closes) openArray = true;
        else if (closes > opens) openArray = false;
        if (oldTop.get(stripped)) {
          oldTop.set(stripped, oldTop.get(stripped) - 1);
          continue;
        }
        if (wasOpen || [")", "}", "fi", "done", "esac", "then", "else", ";;"].includes(stripped)) continue;
        // Conditional arch deps are idiomatic PKGBUILD:
        //   if [[ $CARCH == x86_64 ]]; then depends+=(...); fi
        // Only a pure [ ]/[[ ]]/test guard (no substitution, pipes or
        // redirection) may be introduced at top level; the assignments it
        // guards still go through the assignment path below.
        if (/^(?:if|elif)\s+(?:\[\[[^\]]*\]\]|\[[^\]]*\]|test\s+[^;&|<>`]+)\s*(?:;\s*then)?$/.test(stripped) &&
            !line.includes("$(") && !line.includes("`")) continue;
        if (/^case\s+\$\{?[A-Za-z_][A-Za-z0-9_]*\}?\s+in$/.test(stripped)) continue;
        if (/^[A-Za-z0-9_|*+\-]+\s*\)$/.test(stripped)) continue;
        if (/^(?:function\s+)?[A-Za-z_][A-Za-z0-9_]*\s*(?:\(\s*\))?\s*\{?$/.test(stripped)) continue;
        const assign = new RegExp(ASSIGN_RE.source.replace(/g$/, ""));
        // Leading indent is normal inside a top-level if/case guard.
        if (/^\s*(?:(?:declare|typeset|local|export|readonly)\s+(?:-[A-Za-z]+\s+)*)?[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\s*\+?=/.test(line)) {
          if (line.includes("$(") || line.includes("`")) {
            reasons.push(`${name}: top-level command substitution`);
          }
          for (const segment of blankQuotes(line).split(";").slice(1)) {
            const part = segment.trim();
            if (part && !assign.test(part) && !/^[)\]}]+$/.test(part)) {
              reasons.push(`${name}: top-level command outside functions`);
              break;
            }
          }
          continue;
        }
        reasons.push(`${name}: top-level command outside functions`);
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
