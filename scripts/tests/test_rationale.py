import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import rationale  # noqa: E402

VALID = {
    "intent": "Drop the bundled libfoo because Arch ships a compatible copy.",
    "decisions": [
        {"change": "removed opt/app/libfoo.so.2",
         "reason": "Arch libfoo 1.4 is ABI compatible",
         "evidence": "elf_evidence.needed lists libfoo.so.2 and bundled_libraries marks it replaceable"},
        {"change": "declared depends=('libfoo')",
         "reason": "the binary needs that soname at runtime",
         "evidence": "elf_evidence.needed"},
    ],
    "rejected": [{"option": "keep the bundled copy", "reason": "duplicates a maintained system library"}],
    "risks": ["libfoo 1.4 must stay in the repositories"],
}


class ValidateTests(unittest.TestCase):
    def test_a_complete_rationale_passes_through(self):
        cleaned = rationale.validate(VALID)
        assert cleaned is not None
        self.assertEqual(cleaned["intent"], VALID["intent"])
        self.assertEqual(len(cleaned["decisions"]), 2)

    def test_a_missing_rationale_is_refused(self):
        with self.assertRaisesRegex(rationale.RationaleError, "no rationale"):
            rationale.validate(None)

    def test_a_missing_rationale_can_be_optional(self):
        self.assertIsNone(rationale.validate(None, require=False))

    def test_whitespace_is_collapsed(self):
        cleaned = rationale.validate({**VALID, "intent": "line one\n\n   line two"})
        assert cleaned is not None
        self.assertEqual(cleaned["intent"], "line one line two")

    def test_over_long_intent_is_refused(self):
        with self.assertRaisesRegex(rationale.RationaleError, "300 characters"):
            rationale.validate({**VALID, "intent": "x" * 301})

    def test_a_decision_without_a_reason_is_refused(self):
        broken = {**VALID, "decisions": [{"change": "removed a file", "reason": "  "}]}
        with self.assertRaisesRegex(rationale.RationaleError, "decisions.reason"):
            rationale.validate(broken)

    def test_too_many_decisions_are_refused(self):
        many = {**VALID, "decisions": [VALID["decisions"][0]] * 7}
        with self.assertRaisesRegex(rationale.RationaleError, "at most 6"):
            rationale.validate(many)

    def test_an_empty_rationale_is_refused_when_something_changed(self):
        with self.assertRaisesRegex(rationale.RationaleError, "at least one decision"):
            rationale.validate({"intent": "did nothing", "decisions": [], "rejected": [], "risks": []})

    def test_an_empty_rationale_is_allowed_when_nothing_was_actionable(self):
        cleaned = rationale.validate({"intent": "no actionable issue", "decisions": [], "rejected": [],
                                      "risks": ["recipe review cannot establish runtime security"]},
                                     require_items=False)
        assert cleaned is not None
        self.assertEqual(cleaned["decisions"], [])


class RenderTests(unittest.TestCase):
    def test_section_records_each_decision_with_its_evidence(self):
        section = rationale.render_section("AI repair", rationale.validate(VALID), when=_fixed())
        self.assertIn("## 2026-12-14 — AI repair", section)
        self.assertIn("**Intent.**", section)
        self.assertIn("removed opt/app/libfoo.so.2 — Arch libfoo 1.4 is ABI compatible", section)
        self.assertIn("_(evidence: elf_evidence.needed)_", section)
        self.assertIn("**Considered and rejected.**", section)
        self.assertIn("keep the bundled copy", section)
        self.assertIn("**Risks.**", section)

    def test_newest_section_comes_first(self):
        first = rationale.render_section("first", rationale.validate(VALID), when=_fixed())
        second = rationale.render_section("second", rationale.validate(VALID), when=_fixed())
        merged = rationale.merge(rationale.merge("", first), second)
        self.assertTrue(merged.startswith(rationale.HEADER))
        self.assertLess(merged.index("— second"), merged.index("— first"))

    def test_the_file_keeps_a_byte_budget(self):
        merged = ""
        for index in range(30):
            merged = rationale.merge(merged, rationale.render_section(f"entry {index}", rationale.validate(VALID), when=_fixed()))
        self.assertLessEqual(len(merged.encode("utf-8")), rationale.MAX_BYTES)
        self.assertIn("— entry 29", merged)
        self.assertNotIn("— entry 0", merged)

    def test_an_edited_history_keeps_one_header(self):
        mangled = "# my own notes\n\n## 2026-01-01 — old\nbody\n"
        merged = rationale.merge(mangled, rationale.render_section("new", rationale.validate(VALID), when=_fixed()))
        self.assertEqual(merged.count("# Why this recipe looks like this"), 1)
        self.assertIn("body", merged)


def _fixed():
    import datetime
    return datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc)



class SanitizeAndBudgetTests(unittest.TestCase):
    def test_markdown_ansi_and_bidi_payloads_are_neutralised(self):
        cleaned = rationale.validate({
            "intent": "x ![pwn](https://evil.example/x.png) [click](y) "
                      "\x1b[31mred\u202espoof <b>bold</b>",
            "decisions": [{"change": "c", "reason": "r"}]})
        intent = cleaned["intent"]
        self.assertNotIn("![", intent)
        self.assertNotIn("[click]", intent)
        self.assertNotIn("\x1b", intent)
        self.assertNotIn("\u202e", intent)
        self.assertNotIn("<b>", intent)

    def test_multibyte_rationale_never_empties_the_file(self):
        big = {"intent": "\u6f22" * 300,
               "decisions": [{"change": "\u6f22" * 200, "reason": "\u6f22" * 200}] * 6,
               "rejected": [{"option": "\u6f22" * 200, "reason": "\u6f22" * 200}] * 6,
               "risks": ["\u6f22" * 200] * 6}
        merged = rationale.merge("", rationale.render_section(
            "big", rationale.validate(big), when=_fixed()))
        self.assertLessEqual(len(merged.encode("utf-8")), rationale.MAX_BYTES)
        self.assertIn("Intent", merged)
        self.assertGreater(len(merged), len(rationale.HEADER) + 100)

    def test_falsy_non_list_fields_are_refused(self):
        for field, value in (("decisions", ""), ("rejected", 0), ("risks", {})):
            with self.assertRaises(rationale.RationaleError, msg=field):
                rationale.validate({"intent": "x", field: value,
                                    "decisions": [{"change": "c", "reason": "r"}]
                                    if field != "decisions" else value})

if __name__ == "__main__":
    unittest.main()
