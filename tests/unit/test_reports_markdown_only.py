"""docs/reports tracks regular markdown files only (2026-12-14).

Review evidence (JSON, logs, images, scripts, `*-data` folders) made every
checkout, and so every Subfleet job worktree, about 0.25 GB; without it a
checkout is about 0.04 GB. The evidence that was here is at the tag
`review-data-2026-12-14` (docs/reports/README.md).
"""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
README = "docs/reports/README.md"
#: Index modes of regular files; a symlink (120000) or submodule (160000) named
#: `*.md` is not a markdown report.
REGULAR = frozenset({"100644", "100755"})


def tracked_reports() -> list[tuple[str, str]]:
    """(mode, path) of each index entry under docs/reports, in any letter case."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout (a source archive)")
    proc = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--stage", "-z", "--", ":(icase)docs/reports"],
                          capture_output=True)
    assert proc.returncode == 0, "git ls-files failed: " + proc.stderr.decode("utf-8", "replace")
    entries = []
    for record in proc.stdout.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            entries.append((meta.split()[0].decode("ascii"), path.decode("utf-8", "surrogateescape")))
    return entries


def offenders(entries: list[tuple[str, str]]) -> list[str]:
    return [path for mode, path in entries if mode not in REGULAR or not path.lower().endswith(".md")]


def test_offenders_flags_links_submodules_and_other_files():
    entries = [("100644", "docs/reports/a.md"), ("100755", "docs/reports/b.MD"),
               ("120000", "docs/reports/link.md"), ("160000", "docs/reports/sub.md"),
               ("100644", "docs/reports/x.json"), ("100644", "docs/Reports/y.png")]
    assert offenders(entries) == ["docs/reports/link.md", "docs/reports/sub.md", "docs/reports/x.json",
                                  "docs/Reports/y.png"]


def test_reports_folder_tracks_regular_markdown_only():
    entries = tracked_reports()
    assert dict((path, mode) for mode, path in entries).get(README) in REGULAR, f"{README} must be a regular file"
    extra = offenders(entries)
    assert not extra, (
        "docs/reports keeps regular markdown files only. Put review evidence in the pull request, or in a "
        "branch or tag the report links to (docs/reports/README.md). Tracked offenders: " + ", ".join(extra[:10]))
