"""Record why a package recipe looks the way it does.

Every change to a generated recipe is either an AI patch or a deterministic
repair. Both write a section into `packages/<pkgbase>/RATIONALE.md`, newest
first. The file is not installable payload and the AI cannot edit it: it is the
answer to "why did this line appear", for the next model run and for a human
diagnosing a repeat mistake.
"""
import datetime
import re

RATIONALE_NAME = "RATIONALE.md"
MAX_BYTES = 16 * 1024
MAX_SECTIONS = 8
MAX_TEXT = 300
MAX_ITEMS = 6
HEADER = (
    "# Why this recipe looks like this\n\n"
    "_Written automatically after each AI patch and automatic repair; newest first. "
    "Do not edit by hand._\n"
)

FIELD_LIMITS = {"change": 200, "reason": 200, "evidence": 200, "option": 200}


class RationaleError(ValueError):
    """Raised when a rationale is missing or does not fit the budget."""


_ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# Bidi overrides/isolates, zero-width and other format controls: they spoof
# the rendered file and the next LLM run that reads it as previous rationale.
_FORMAT_CONTROLS = dict.fromkeys(
    [0x00AD, 0x061C, 0x180E, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F,
     0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2060, 0x2066, 0x2067,
     0x2068, 0x2069, 0xFEFF], None)


def _sanitize(value):
    """Strip terminal/bidi payloads and neutralise markdown link/image/HTML."""
    value = _ANSI.sub("", value)
    value = value.translate(_FORMAT_CONTROLS)
    value = "".join(char if char >= " " and char != "\x7f" else " " for char in value)
    value = " ".join(value.split())
    # Escape the constructs that turn prose into a beacon/link/HTML in the
    # committed RATIONALE.md; plain identifiers (elf_evidence.needed) pass.
    return re.sub(r"([\\`\[\]<>~|])", r"\\\1", value).replace("![", "!\\[")


def _text(value, limit, field):
    if not isinstance(value, str) or not value.strip():
        raise RationaleError(f"rationale field {field} must be a non-empty string")
    value = _sanitize(value)
    if not value:
        raise RationaleError(f"rationale field {field} must be a non-empty string")
    if len(value) > limit:
        raise RationaleError(f"rationale field {field} exceeds {limit} characters")
    return value


def _items(rationale, field):
    value = rationale.get(field)
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise RationaleError(f"rationale.{field} must be a list of at most {MAX_ITEMS}")
    return value


def validate(rationale, *, require=True, require_items=True):
    """Validate the shape and budget of a rationale object."""
    if rationale is None:
        if require:
            raise RationaleError("the response has no rationale")
        return None
    if not isinstance(rationale, dict):
        raise RationaleError("rationale must be an object")
    intent = _text(rationale.get("intent"), MAX_TEXT, "intent")

    decisions = _items(rationale, "decisions")
    clean_decisions = []
    for item in decisions:
        if not isinstance(item, dict):
            raise RationaleError("each decision must be an object")
        entry = {key: _text(item.get(key), FIELD_LIMITS[key], f"decisions.{key}")
                 for key in ("change", "reason")}
        if item.get("evidence") is not None:
            entry["evidence"] = _text(item["evidence"], FIELD_LIMITS["evidence"], "decisions.evidence")
        clean_decisions.append(entry)

    rejected = _items(rationale, "rejected")
    clean_rejected = []
    for item in rejected:
        if not isinstance(item, dict):
            raise RationaleError("each rejected option must be an object")
        clean_rejected.append({key: _text(item.get(key), FIELD_LIMITS[key], f"rejected.{key}")
                               for key in ("option", "reason")})

    risks = _items(rationale, "risks")
    clean_risks = [_text(item, FIELD_LIMITS["reason"], "risks") for item in risks]

    if require_items and not clean_decisions and not clean_rejected:
        raise RationaleError("rationale must record at least one decision or rejected option")
    return {"intent": intent, "decisions": clean_decisions,
            "rejected": clean_rejected, "risks": clean_risks}


def render_section(title, rationale, when=None):
    """Render one rationale entry as a markdown section."""
    day = (when or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d")
    title = _sanitize(str(title))[:120]
    lines = [f"## {day} — {title}", ""]
    lines += [f"**Intent.** {rationale['intent']}", ""]
    if rationale["decisions"]:
        lines.append("**Decisions.**")
        for item in rationale["decisions"]:
            detail = f"- {item['change']} — {item['reason']}"
            if item.get("evidence"):
                detail += f" _(evidence: {item['evidence']})_"
            lines.append(detail)
        lines.append("")
    if rationale["rejected"]:
        lines.append("**Considered and rejected.**")
        lines += [f"- {item['option']} — {item['reason']}" for item in rationale["rejected"]]
        lines.append("")
    if rationale["risks"]:
        lines.append("**Risks.**")
        lines += [f"- {item}" for item in rationale["risks"]]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def merge(existing, section):
    """Put the newest section first and keep the file inside its byte budget.

    Oldest sections are dropped first; the incoming section is never dropped
    (a multibyte rationale used to pop sections until even the new one was
    gone and return the bare header).  If it alone exceeds the budget it is
    truncated on a character boundary with a marker, so the audit trail
    always records that something happened and why it started.
    """
    body = existing or HEADER
    if body.startswith(HEADER):
        head, rest = HEADER, body[len(HEADER):]
    else:
        head, rest = HEADER, body
    sections = [part for part in re.split(r"(?m)^(?=## )", rest) if part.strip()]
    sections.insert(0, section)
    while len(sections) > 1 and (
            len((head + "\n" + "\n".join(sections)).encode("utf-8")) > MAX_BYTES
            or len(sections) > MAX_SECTIONS):
        sections = sections[:-1]
    merged = head + "\n" + "\n".join(sections)
    if len(merged.encode("utf-8")) > MAX_BYTES:
        marker = "\n\n_[truncated to the rationale byte budget]_\n"
        budget = MAX_BYTES - len(head.encode("utf-8")) - 1 - len(marker.encode("utf-8"))
        text = sections[0]
        while len(text.encode("utf-8")) > budget:
            text = text[:max(0, len(text) - max(1, len(text) // 8))]
        merged = head + "\n" + text.rstrip() + marker
    return merged
