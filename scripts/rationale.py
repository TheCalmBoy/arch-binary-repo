#!/usr/bin/env python3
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


def _text(value, limit, field):
    if not isinstance(value, str) or not value.strip():
        raise RationaleError(f"rationale field {field} must be a non-empty string")
    value = " ".join(value.split())
    if len(value) > limit:
        raise RationaleError(f"rationale field {field} exceeds {limit} characters")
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

    decisions = rationale.get("decisions") or []
    if not isinstance(decisions, list) or len(decisions) > MAX_ITEMS:
        raise RationaleError(f"rationale.decisions must be a list of at most {MAX_ITEMS}")
    clean_decisions = []
    for item in decisions:
        if not isinstance(item, dict):
            raise RationaleError("each decision must be an object")
        entry = {key: _text(item.get(key), FIELD_LIMITS[key], f"decisions.{key}")
                 for key in ("change", "reason")}
        if item.get("evidence"):
            entry["evidence"] = _text(item["evidence"], FIELD_LIMITS["evidence"], "decisions.evidence")
        clean_decisions.append(entry)

    rejected = rationale.get("rejected") or []
    if not isinstance(rejected, list) or len(rejected) > MAX_ITEMS:
        raise RationaleError(f"rationale.rejected must be a list of at most {MAX_ITEMS}")
    clean_rejected = []
    for item in rejected:
        if not isinstance(item, dict):
            raise RationaleError("each rejected option must be an object")
        clean_rejected.append({key: _text(item.get(key), FIELD_LIMITS[key], f"rejected.{key}")
                               for key in ("option", "reason")})

    risks = rationale.get("risks") or []
    if not isinstance(risks, list) or len(risks) > MAX_ITEMS:
        raise RationaleError(f"rationale.risks must be a list of at most {MAX_ITEMS}")
    clean_risks = [_text(item, FIELD_LIMITS["reason"], "risks") for item in risks]

    if require_items and not clean_decisions and not clean_rejected:
        raise RationaleError("rationale must record at least one decision or rejected option")
    return {"intent": intent, "decisions": clean_decisions,
            "rejected": clean_rejected, "risks": clean_risks}


def render_section(title, rationale, when=None):
    """Render one rationale entry as a markdown section."""
    day = (when or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d")
    title = " ".join(str(title).split())[:120]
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
    """Put the newest section first and keep the file inside its byte budget."""
    body = existing or HEADER
    if body.startswith(HEADER):
        head, rest = HEADER, body[len(HEADER):]
    else:
        head, rest = HEADER, body
    sections = [part for part in re.split(r"(?m)^(?=## )", rest) if part.strip()]
    sections.insert(0, section)
    while True:
        merged = head + "\n" + "\n".join(sections)
        if len(merged.encode("utf-8")) <= MAX_BYTES and len(sections) <= MAX_SECTIONS:
            return merged
        if not sections:
            return head
        sections = sections[:-1]
