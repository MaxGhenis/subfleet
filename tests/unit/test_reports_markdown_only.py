"""docs/reports tracks markdown only (2026-12-14).

Review evidence (JSON, logs, images, scripts, `*-data` folders) made every
checkout, and so every Subfleet job worktree, about 0.25 GB; without it a
checkout is about 0.04 GB. The evidence that was here is at the tag
`review-data-2026-12-14` (docs/reports/README.md).
"""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def tracked_reports() -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--", "docs/reports"],
                             capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [name for name in out.decode("utf-8", "surrogateescape").split("\0") if name]


def test_reports_folder_tracks_markdown_only():
    names = tracked_reports()
    assert "docs/reports/README.md" in names
    extra = [name for name in names if not name.lower().endswith(".md")]
    assert not extra, (
        "docs/reports keeps markdown only. Put review evidence in the pull request, or in a branch or "
        "tag the report links to (docs/reports/README.md). Tracked non-markdown files: "
        + ", ".join(extra[:10]))
