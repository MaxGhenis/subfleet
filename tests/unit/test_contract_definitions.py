"""Check contract definitions separately from references and the v1 ledger."""

import re
from pathlib import Path
from unittest import TestCase

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "acceptance-contract.md"
# A marker can contain a title (C-8.5), or name a subclause (C-23.16 (h)).
MARKER = re.compile(r"C-[0-9]+\.[0-9]+[a-z]?(?: \([a-z]\))?(?= |$)")
# A subclause is one lowercase letter. These are near misses, not titles like `(d1098)`.
NEAR_SUBCLAUSE = re.compile(r" \((?:[A-Z]|[A-Za-z]{2,3}|[0-9]{1,2})\)")
# A bold list item or a heading that starts with a clause number, in a form the check can't read.
NEAR_DEFINITION = re.compile(r"\s*(?:(?:[-*+]|[0-9]+[.)])\s*(?:\*\*|__)|#+\s*(?:\*\*|__)?)\s*[Cc]-[0-9]")


def definition_lines(text: str) -> dict[str, int]:
    lines = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.startswith("- **C-"):
            if NEAR_DEFINITION.match(line):
                raise ValueError(f"Definition at line {number} must start with `- **C-`")
            continue
        label, close, _ = line[4:].partition("**")
        match = MARKER.match(label)
        if not close or not match or NEAR_SUBCLAUSE.match(label, match.end()):
            raise ValueError(f"Malformed contract heading at line {number}")
        name = match.group()
        if name in lines:
            raise ValueError(f"{name} defined at lines {lines[name]} and {number}")
        lines[name] = number
    return lines


class ContractDefinitionTests(TestCase):
    def test_protected_start_exception_is_consistent(self):
        lines = CONTRACT.read_text(encoding="utf-8").splitlines()
        definitions = definition_lines("\n".join(lines))
        for clause in ("C-4.1", "C-6.8", "C-6.9", "C-6.11"):
            with self.subTest(clause=clause):
                text = lines[definitions[clause] - 1]
                self.assertTrue("`start_lane`" in text, f"{clause} omits the lane-specific exception")
                self.assertIn("C-6.9", text)
                if clause == "C-6.9":
                    self.assertIn("per deferral", text)

    def test_one_definition_per_id(self):
        """C-20.5 clause references must identify a single definition."""
        text = CONTRACT.read_text(encoding="utf-8")
        found = definition_lines(text)      # raises on a duplicate
        self.assertEqual(len(found), len(re.findall(r"^- \*\*C-", text, re.M)))
        self.assertIn("C-20.5", found)

    def test_distinguishes_suffixes_subclauses_and_references(self):
        """C-20.5 match clause headings, including C-6.4a and C-23.16 (h)."""
        sample = ("- C-6.4 in the change list\n"
                  "- **C-6.4** See **C-6.4a**.\n"
                  "- **C-6.4a** Separate rule.\n"
                  "- **C-23.16** Rule.\n"
                  "- **C-23.16 (h)** Amendment.\n")
        self.assertEqual(definition_lines(sample),
                         {"C-6.4": 2, "C-6.4a": 3, "C-23.16": 4, "C-23.16 (h)": 5})

    def test_renaming_a_title_does_not_hide_a_duplicate(self):
        """C-20.5 two definitions of one clause must identify both lines."""
        with self.assertRaisesRegex(ValueError, r"C-8\.5 defined at lines 1 and 3"):
            definition_lines("- **C-8.5 Old title** First\n\n- **C-8.5 New title** Second")

    def test_broken_marker_is_not_silently_skipped(self):
        """C-20.5 a partial definition cannot silently disappear from the check."""
        with self.assertRaisesRegex(ValueError, "line 1"):
            definition_lines("- **C-8.5 Incomplete")

    def test_a_definition_in_another_form_is_an_error(self):
        """C-20.5 a duplicate can't hide by being indented, renumbered or made a heading."""
        for line in ("  - **C-8.5** Nested", "* **C-8.5** Star", "-  **C-8.5** Two spaces",
                     "1. **C-8.5** Numbered", "### C-8.5 Heading", "- **c-8.5** Lower case",
                     "- __C-8.5__ Underscores"):
            with self.subTest(line), self.assertRaisesRegex(ValueError, "line 2 must start"):
                definition_lines(f"- **C-8.5** Rule.\n{line}")

    def test_a_subclause_is_one_lowercase_letter(self):
        """C-20.5 a malformed subclause isn't taken for its parent clause."""
        for mark in ("(aa)", "(H)", "(10)"):
            with self.subTest(mark), self.assertRaisesRegex(ValueError, "Malformed contract heading at line 2"):
                definition_lines(f"- **C-23.16** Rule.\n- **C-23.16 {mark}** Amendment.")
        self.assertEqual(definition_lines("- **C-8.5 (d1098) Title** Rule."), {"C-8.5": 1})
