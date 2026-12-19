# Reports

This folder keeps review and investigation reports as markdown only. On
2026-12-14 the evidence that sat beside them left this folder: JSON, logs,
images, test output, scripts and the non-markdown contents of the `*-data`
folders, 7,890 files and 183 MB. Two of them, retention fixtures that tests
read, moved to `tests/fixtures/retention`; the other 7,888 left the tree.
Every checkout carried them, including each Subfleet job worktree, which
drops from about 0.25 GB to about 0.04 GB.

The evidence is unchanged at the tag `review-data-2026-12-14`, and the links
in these reports point there. The tag names release/217 commit
`1a3c05d3a16cd47025fabbe180482d807bf7dd13`, which stays in release/217's
history, so the files can be read from that commit even if the tag moves.

On 2026-12-19, 22 more evidence files (376 KB) that reached this folder after
that tag left it too: the store-compaction measurements, mutants and
`2026-11-07-store-compact-data/`, the `2026-11-11-fable52-data/` folder, and the
worker-failure handler data, mutants and validation from 2026-11-12. They are at
the tag `review-data-2026-12-19`, which names integrate/release-217-1216 commit
`47fe1c42fbbd81f282a1e5f3eb1f601c9ead5f26`; read them the same way, with that
tag's name.

To read a folder's evidence, extract it outside the checkout:

    git fetch origin tag review-data-2026-12-14
    mkdir -p ../evidence
    git archive review-data-2026-12-14 docs/reports/<folder> | tar -x -C ../evidence

To put it back beside the reports instead, restore everything but the
markdown, whose links have changed since the tag:

    git restore --source review-data-2026-12-14 -- docs/reports/<folder> ':(exclude,icase,glob)docs/reports/**/*.md'

The restored files are untracked; don't commit them.

New evidence belongs in the pull request, or in a branch or tag that the
report links to, not in this folder. `tests/unit/test_reports_markdown_only.py`
checks that only regular markdown files are tracked here.

Some older one-off scripts under `tools/` still read or write evidence paths
here (mutation runs and replays). Restore the folder as above before running
one, and don't commit what it writes. `tools/tree_thrash_mutations.py` runs
only in a git archive copy, so take its fixture patch from the source
checkout and apply it inside that copy:

    git show review-data-2026-12-14:docs/reports/2026-11-06-tree-thrash-fixture-template.patch > ../tree-thrash-fixture-template.patch
