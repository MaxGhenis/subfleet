# Reports

This folder keeps review and investigation reports as markdown only. On
2026-12-14 the evidence that sat beside them moved out of the tree: JSON,
logs, images, test output, scripts and the `*-data` folders, 7,890
files and 183 MB. Every checkout carried them, including
each Subfleet job worktree, which drops from about 0.25 GB to about 0.04 GB.

The evidence is unchanged at the tag `review-data-2026-12-14`, and the links in these
reports point there. To bring a folder back into a checkout:

    git fetch origin tag review-data-2026-12-14
    git restore --source review-data-2026-12-14 -- docs/reports/<folder>

New evidence belongs in the pull request, or in a branch or tag that the
report links to, not in this folder. `tests/unit/test_reports_markdown_only.py`
checks that only markdown is tracked here.

Some older one-off scripts under `tools/` still read or write evidence paths
here (mutation runs, replays and the tree-thrash fixture patch). Restore the
folder from the tag before running one, and don't commit what it writes here.
