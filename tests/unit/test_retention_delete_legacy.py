"""Legacy dependency safety over disposable fixtures, without command probes."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from subfleet import dependencies, retention_delete as rd, retention_git as rgit
from subfleet.retention_delete_guard import GitReadGuard
from tests.unit.retention_delete_world import delete_path, nested_job, request, results, run
from tests.unit.retention_world import ListingWorld, World, git
from tests.unit.test_retention_delete_request import touches  # noqa: F401


FIRST, OTHER, EXPORTER = "nonexistent-first", "nonexistent-other", "nonexistent-in-place"


def two_candidates_and_an_exporter(w, base, case):
    """Two deletable trees and one in-place job whose `out:` lease is still held: (the
    excluded repository, where the exporter's answer goes). No Git commands run."""
    # A nested gitfile with a dropped registration gives the survey its
    # nested-linked-worktree class without requiring any commits.
    common = base / "nonexistent-common"
    (common / "objects").mkdir(parents=True)
    (common / "refs").mkdir()
    (common / "HEAD").write_text("ref: refs/heads/nonexistent\n")
    for candidate in (FIRST, OTHER):
        w.job(candidate)
        nested = w.root / "worktrees" / candidate / "nested"
        nested.mkdir()
        (nested / ".git").write_text(f"gitdir: {common}/worktrees/{candidate}\n")
    tree = w.root / "worktrees" / FIRST
    excluded = (tree if case == "repository-in-tree" else base) / "Excluded"
    if case == "repository-links-to-tree":
        (tree / "target").mkdir()
        excluded.symlink_to(tree / "target", target_is_directory=True)
    elif case == "repository-loops":
        excluded.symlink_to(excluded)
    elif case != "repository-gone":
        (excluded / ".git" / "worktrees" / "linked").mkdir(parents=True)
    workdir, out = excluded, excluded / "answer"
    if case == "linked-checkout":       # outside the excluded repository, but its Git storage is in it
        workdir = base / "linked"
        workdir.mkdir()
        (workdir / ".git").write_text(f"gitdir: {excluded}/.git/worktrees/linked\n")
    destination = out
    if case == "lease-in-tree":
        destination = tree / "pending"
    elif case in ("lease-links-to-tree", "lease-links-to-excluded"):
        alias = base / "nonexistent-alias"
        alias.symlink_to(tree if case == "lease-links-to-tree" else excluded, target_is_directory=True)
        destination = alias / "answer"
    w.job(EXPORTER, worktree=False)
    w.store.update_job(EXPORTER, sandbox="workspace-write", in_place=1, workdir=str(workdir),
                       state="running" if case == "live" else "cancelled", out_path=str(out))
    assert w.store.acquire_lease(f"out:{destination}", EXPORTER)
    return excluded, destination


@pytest.mark.parametrize("case,first,other", [
    ("outside", "would-delete", "would-delete"),
    ("linked-checkout", "would-delete", "would-delete"),
    ("repository-gone", "would-delete", "would-delete"),
    ("lease-in-tree", "pending-export", "would-delete"),
    ("lease-links-to-tree", "pending-export", "would-delete"),
    # Nothing but an excluded read could say where these go, so every tree stays.
    ("lease-links-to-excluded", "pending-export", "pending-export"),
    ("repository-loops", "pending-export", "pending-export"),
    # As before #394: an exclusion in the state root, and a job that has not ended.
    ("repository-in-tree", "exclude-top", "exclude-top"),
    ("repository-links-to-tree", "exclude-top", "exclude-top"),
    ("live", "dependency-incomplete", "dependency-incomplete"),
])
def test_a_finished_jobs_pending_export_is_judged_by_path(tmp_path, monkeypatch, touches, case, first, other):
    """#394: a finished legacy job in an excluded repository that still holds its
    `out:` lease kept every tree in the request, since the census read its checkout."""
    w = ListingWorld(tmp_path)
    try:
        excluded, destination = two_candidates_and_an_exporter(w, tmp_path, case)
        refusals = []
        refuse = GitReadGuard.refuse
        monkeypatch.setattr(GitReadGuard, "refuse", lambda guard, why: (refusals.append(why), refuse(guard, why)))
        touches.paths.clear()
        lines = results(run(delete_path(w), request(FIRST, OTHER, exclude_repositories=[str(excluded)]), mode="dry-run"))
        inside = [path for path in touches.under(str(excluded)) if path != str(excluded)]
        assert inside == []                             # its own entry alone, to resolve its spelling
        assert bool(refusals) is (case == "live")       # refused nothing because it asked nothing
        for job, expected in ((FIRST, first), (OTHER, other)):
            line = lines[job]
            if expected == "would-delete":
                assert line["disposition"] == expected, line
            else:
                assert line["disposition"] == "kept" and expected in (line["gate"], line["reason"].split(":")[0]), line
            if expected == "pending-export":
                assert dependencies.key(str(destination)) in line["reason"], line
    finally:
        w.close()


def test_a_tree_holding_a_pending_answer_stays_when_only_the_jobs_row_names_it(tmp_path):
    """The lease and `jobs.out_path` are both read: either can name the place."""
    w = ListingWorld(tmp_path)
    try:
        excluded, _ = two_candidates_and_an_exporter(w, tmp_path, "outside")
        alias = tmp_path / "nonexistent-alias"
        alias.symlink_to(w.root / "worktrees" / OTHER, target_is_directory=True)
        w.store.update_job(EXPORTER, out_path=str(alias / "answer"))
        lines = results(run(delete_path(w), request(FIRST, OTHER, exclude_repositories=[str(excluded)]), mode="dry-run"))
        assert lines[FIRST]["disposition"] == "would-delete", lines
        assert lines[OTHER]["reason"].startswith("pending-export"), lines
    finally:
        w.close()


def test_where_an_excluded_place_is(tmp_path, touches):
    base = Path(os.path.realpath(tmp_path))
    (base / "repo" / "sub").mkdir(parents=True)
    (base / "repo-link").symlink_to(base / "repo")
    (base / "loop").symlink_to(base / "loop")
    (base / "gone-link").symlink_to(base / "gone")
    (base / "free" / "sub").mkdir(parents=True)
    (base / "free-link").symlink_to(base / "free")
    (base / "sub-link").symlink_to(base / "free" / "sub")
    excluder = rd.Excluder([str(base / name) for name in ("repo-link", "loop", "gone-link")])
    touches.paths.clear()
    for path, where in [("repo-link/sub/x", "repo/sub/x"), ("REPO/sub", "repo/sub"), ("gone-link/x", "gone/x"),
                        ("gone/x", "gone/x"), ("loop", None), ("loop/x", None), ("free-link/x", "free/x"),
                        ("free/none/x", "free/none/x"),
                        ("sub-link/../repo/x", None)]:      # spelled as in `repo`, but it is free/repo/x
        assert excluder.place(str(base / path)) == (where and dependencies.key(str(base / where))), path
    assert excluder.place("relative") is None
    assert touches.under(str(base / "repo")) == []


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(rgit, "temp_roots", lambda: {"/nonexistent-d2660-legacy-temp"})
    w = World(tmp_path)
    yield w
    w.close()


def test_an_unrelated_ordinary_legacy_job_does_not_block_cleanup(world):
    w = world
    jid = "nonexistent-legacy-candidate"
    tree = nested_job(w, jid)
    w.job("nonexistent-unrelated-legacy", worktree=False, state="running")
    line = results(run(delete_path(w), request(jid)))[jid]
    assert line["disposition"] == "deleted", line
    assert not tree.exists()


@pytest.mark.parametrize("field", ["workdir", "review_root", "out_path"])
def test_legacy_dependencies_inside_the_candidate_still_pin_it(world, field):
    w = world
    jid = "nonexistent-needed-legacy-candidate"
    tree = nested_job(w, jid)
    w.job("nonexistent-dependent-legacy", worktree=False, state="running")
    w.store.update_job("nonexistent-dependent-legacy", **{field: str(tree / "needed")})
    line = results(run(delete_path(w), request(jid), mode="dry-run"))[jid]
    assert line["gate"] == "pins" and tree.is_dir(), line


def test_legacy_discovery_checks_an_ancestor_checkout_and_preserves_its_storage(world):
    w = world
    jid = "nonexistent-ancestor-storage-candidate"
    tree = nested_job(w, jid)
    inner = tree / "inside"
    git(w.base, "init", "--quiet", "-b", "main", str(inner))
    outside = w.base / "legacy-checkout"
    outside.mkdir()
    (outside / ".git").write_text(f"gitdir: {inner / '.git'}\n")
    deep = outside / "nested" / "folder"
    deep.mkdir(parents=True)
    w.job("nonexistent-ancestor-legacy", worktree=False, state="running")
    w.store.update_job("nonexistent-ancestor-legacy", workdir=str(deep))
    line = results(run(delete_path(w), request(jid), mode="dry-run"))[jid]
    assert line["gate"] == "pins" and tree.is_dir(), line


def test_legacy_inferred_parent_objects_are_checked_before_discovery(world, monkeypatch):
    w = world
    excluded = w.base / "excluded-repository"
    excluded.mkdir()
    common = w.base / "inferred"
    admin = common / "worktrees" / "nonexistent-old-registration"
    admin.mkdir(parents=True)
    (common / "objects").symlink_to(excluded, target_is_directory=True)
    checkout = w.base / "legacy-checkout"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {admin}\n")
    row = {"job_id": "nonexistent-legacy-inferred", "submitted": "{}", "workdir": str(checkout),
           "review_root": None, "out_path": None}
    guard = GitReadGuard(rd.Excluder([str(excluded)]))

    def forbidden(*args):
        raise AssertionError("unproved legacy traversal ran")

    monkeypatch.setattr(dependencies, "legacy", forbidden)
    with pytest.raises(rgit.GitError):
        guard.legacy(lambda sql, params: [row])


def test_legacy_nonabsolute_paths_fail_closed_before_discovery(world, monkeypatch):
    row = {"job_id": "nonexistent-relative-legacy", "submitted": "{}", "workdir": "relative-checkout",
           "review_root": None, "out_path": None}
    guard = GitReadGuard(rd.Excluder([]))
    monkeypatch.setattr(dependencies, "legacy", lambda read: pytest.fail("unproved discovery ran"))
    with pytest.raises(rgit.GitError, match="nonabsolute"):
        guard.legacy(lambda sql, params: [row])
