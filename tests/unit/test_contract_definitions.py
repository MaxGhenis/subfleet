"""Check contract definitions separately from references and the v1 ledger."""

import re
from pathlib import Path
from unittest import TestCase

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "acceptance-contract.md"
# A marker can contain a title (C-8.5), or name a subclause (C-23.16 (h)).
MARKER = re.compile(r"C-[0-9]+\.[0-9]+[a-z]?(?: \([a-z]\))?(?= |$)")


def definition_lines(text: str) -> dict[str, int]:
    lines = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.startswith("- **C-"):
            continue
        label, close, _ = line[4:].partition("**")
        match = MARKER.match(label)
        if not close or not match:
            raise ValueError(f"Malformed contract heading at line {number}")
        name = match.group()
        if name in lines:
            raise ValueError(f"{name} defined at lines {lines[name]} and {number}")
        lines[name] = number
    return lines


class ContractDefinitionTests(TestCase):
    def test_one_definition_per_id(self):
        """C-20.5 clause references must identify a single definition."""
        self.assertIn("C-20.5", definition_lines(CONTRACT.read_text(encoding="utf-8")))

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
