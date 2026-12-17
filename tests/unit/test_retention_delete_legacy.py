"""Legacy dependency safety over disposable fixtures, without command probes."""
from __future__ import annotations

import os
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings, strategies as st

from subfleet import dependencies, folders, retention_delete as rd, retention_git as rgit
from subfleet.contracts import Credential, Lane, LaneOwner
from subfleet.retention_delete_guard import GitReadGuard
from tests.unit.retention_delete_world import delete_path, nested_job, request, results, run
from tests.unit.retention_world import ListingWorld, World, git
from tests.unit.test_retention_delete_request import touches  # noqa: F401


FIRST, OTHER, EXPORTER = "nonexistent-first", "nonexistent-other", "nonexistent-in-place"
ATTEMPT = EXPORTER + "/a1"


def two_candidates(w, base):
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


def two_candidates_and_an_exporter(w, base, case):
    """Two deletable trees and one in-place job whose `out:` lease is still held: (the
    excluded repository, where the exporter's answer goes). No Git commands run."""
    two_candidates(w, base)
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
    w.store.put_lane(Lane("nonexistent-lane", "codex", "codex:nonexistent",
                          Credential("codex", "/nonexistent-home", "home"), None, LaneOwner.V2, False))
    if case not in ("no-attempt", "preparation", "refused"):
        w.store.add_attempt(attempt_id=ATTEMPT, job_id=EXPORTER, seq=1, lane_id="nonexistent-lane",
                            model_requested="nonexistent-model", state="running" if case == "live" else "cancelled")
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
    ("repository-loops", "exclude-top", "exclude-top"),   # uncertain root refuses even before the census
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
                        ("gone/x", "gone/x"), ("loop", "loop"), ("loop/x", None), ("free-link/x", "free/x"),
                        ("free/none/x", "free/none/x"),
                        ("sub-link/../repo/x", None)]:      # spelled as in `repo`, but it is free/repo/x
        assert excluder.place(str(base / path)) == (where and dependencies.key(str(base / where))), path
    assert excluder.place("relative") is None
    assert touches.under(str(base / "repo")) == []


def dry_run(w, excluded):
    return results(run(delete_path(w), request(FIRST, exclude_repositories=[str(excluded)]), mode="dry-run"))[FIRST]


def hold_checkout(w, folder):
    assert w.store.acquire_lease(folders.exclusive_key(str(folder)), EXPORTER)
    assert w.store.acquire_lease(folders.turn_key(str(folder), EXPORTER, writable=False), EXPORTER)


def test_cancelled_in_place_export_below_exclusion(tmp_path, touches, monkeypatch):
    with closing(ListingWorld(tmp_path)) as w:
        excluded, _ = two_candidates_and_an_exporter(w, tmp_path, "outside")
        answer = excluded / "reports" / "round" / "results" / "answer"
        answer.parent.mkdir(parents=True)
        w.store.release_leases(EXPORTER)
        w.store.update_job(EXPORTER, out_path=str(answer))
        assert w.store.acquire_lease(f"out:{answer}", EXPORTER)
        hold_checkout(w, excluded)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected subprocess"))
        monkeypatch.setattr(rgit, "run", lambda *a, **kw: pytest.fail("unexpected Git call"))
        touches.paths.clear()
        line = dry_run(w, excluded)
        assert [p for p in touches.under(str(excluded)) if p != str(excluded)] == []
        assert line["disposition"] == "would-delete", line


def assert_no_descendant_reads(touches, roots):
    boundaries = {dependencies.key(str(root)) for root in roots}
    for path in set(touches.paths):
        assert not boundaries.intersection(folders.above(dependencies.key(path))), path


@pytest.mark.parametrize("in_place,linked,uncertain", [
    pytest.param(False, (), False, id="False"),
    pytest.param(True, (), False, id="True"),
    pytest.param(False, (0, 1, 2), True, id="disjoint-links"),
    pytest.param(False, (0, 25, 50), False, id="sibling-links"),
])
def test_exclusions_across_many_parents(tmp_path, touches, monkeypatch, in_place, linked, uncertain):
    """The #394 request shape, with and without a cancelled in-place exporter."""
    tmp_path = tmp_path.resolve()
    with closing(ListingWorld(tmp_path)) as w:
        parents = [tmp_path / f"nonexistent-parent-{i}" for i in range(25)]
        if in_place:
            first, _ = two_candidates_and_an_exporter(w, parents[0], "outside")
            w.store.release_leases(EXPORTER)
            hold_checkout(w, first)
            answer = first / "reports" / "round" / "results" / "answer"
            answer.parent.mkdir(parents=True)
            w.store.update_job(EXPORTER, out_path=str(answer))
            assert w.store.acquire_lease(f"out:{answer}", EXPORTER)
        else:
            two_candidates(w, tmp_path)
            first = parents[0] / "nonexistent-first"
            first.mkdir(parents=True)
        roots = [first, *(parents[i % 25] / f"nonexistent-repo-{i}" for i in range(1, 120))]
        for root in roots[1:]:
            root.mkdir(parents=True)
        real = roots.copy()
        expected = {}
        for i, target in enumerate(real):
            key = dependencies.key(str(target))
            if i in linked:
                roots[i] = target.with_name(f"nonexistent-alias-{i}")
                roots[i].symlink_to(target.name, target_is_directory=True)
                expected[dependencies.key(str(roots[i]))] = None if uncertain else key
            if i not in linked or not uncertain:
                expected[key] = key
        req = request(FIRST, exclude_repositories=list(map(str, roots)))
        # The Python audit hook sees Linux O_PATH but not Darwin's libc lookups.
        lookups = []
        if hasattr(rd, "_faccessat"):
            faccessat = rd._faccessat

            def lookup(fd, path, mode, flags):
                assert flags == rd._AT_SYMLINK_NOFOLLOW_ANY
                lookups.append(os.fsdecode(path))
                return faccessat(fd, path, mode, flags)

            monkeypatch.setattr(rd, "_faccessat", lookup)
        touches.paths.clear()
        excluder = rd.Excluder(req.exclude_repositories)
        if hasattr(rd, "_faccessat") and not linked:
            assert len(lookups) == len(roots)
        assert excluder.places == expected
        assert excluder.unchanged() is (not uncertain)
        line = results(run(delete_path(w), req, mode="dry-run"))[FIRST]
        if uncertain:
            assert line["disposition"] == "kept" and line["gate"] == "exclude-top", line
        else:
            assert line["disposition"] == "would-delete", line
        touches.paths.extend(lookups)
        assert_no_descendant_reads(touches, [*roots, *real])


@pytest.mark.parametrize("target", ["plain", "missing", "relative", "parent", "loop", "too-many"])
def test_exclusion_link_in_another_folder(tmp_path, touches, target):
    unrelated = tmp_path / "nonexistent-other" / "repo"
    unrelated.mkdir(parents=True)
    alias = tmp_path / "nonexistent-links" / "alias"
    alias.parent.mkdir()
    real = alias.parent / "nonexistent-target"
    root = alias
    if target != "missing":
        real.mkdir()
    if target == "relative":
        alias.symlink_to(real.name)
        root, real = alias / "repo", real / "repo"
        real.mkdir()
    elif target == "parent":
        alias.symlink_to("nonexistent-target/../nonexistent-target")
    elif target == "loop":
        alias.symlink_to(alias)
    elif target == "too-many":
        previous = real
        for i in range(rd.LINK_LIMIT):
            link = tmp_path / f"nonexistent-hop-{i}"
            link.symlink_to(previous)
            previous = link
        alias.symlink_to(previous)
    else:
        alias.symlink_to(real)
    known = target in ("plain", "missing", "relative")
    other_key, root_key, real_key = (dependencies.key(str(p)) for p in (unrelated, root, real))
    for order in ((root, unrelated), (unrelated, root)):
        touches.paths.clear()
        excluder = rd.Excluder(map(str, order))
        assert excluder.places[other_key] == other_key
        assert excluder.places[root_key] == (real_key if known else None)
        assert excluder.unchanged() is known
        for boundary in (root, unrelated, real) if known else (root, unrelated):
            assert excluder.resolve(str(boundary / "private"), "/") == (None, "excluded")
        assert_no_descendant_reads(touches, (root, unrelated, real))
    if target == "missing":
        real.mkdir()
        assert not excluder.unchanged()


def test_unread_links_can_hide_each_others_parents(tmp_path, touches):
    left, right = tmp_path / "nonexistent-left", tmp_path / "nonexistent-right"
    left.mkdir()
    right.mkdir()
    a, b = left / "alias", right / "alias"
    a.symlink_to(right)
    b.symlink_to(left)
    other = tmp_path / "nonexistent-other" / "repo"
    other.mkdir(parents=True)
    key = dependencies.key(str(other))
    for order in ([a, b, other], [other, b, a]):
        touches.paths.clear()
        excluder = rd.Excluder(map(str, order))
        assert excluder.places == {dependencies.key(str(a)): None, dependencies.key(str(b)): None, key: key}
        assert not excluder.unchanged()
        assert_no_descendant_reads(touches, [left, right, other])


@pytest.mark.parametrize("fault", ["lookup", "readlink", "nul", "too-long"])
def test_failed_exclusion_lookup_is_local(tmp_path, monkeypatch, fault):
    other = tmp_path / "nonexistent-other" / "repo"
    other.mkdir(parents=True)
    root = str(tmp_path / "nonexistent-alias")
    os.symlink("nonexistent-missing", root)
    if fault == "nul":
        root += "\0tail"
    elif fault == "too-long":
        # Exercise ENAMETOOLONG in the component lookup itself. Only ENOENT
        # permits the missing suffix to be used as spelled.
        root += "x" * 4096
    else:
        def unreadable(*args):
            raise PermissionError

        if fault == "readlink":
            monkeypatch.setattr(os, "readlink", unreadable)
        else:
            lookup = rd._first_root_link
            monkeypatch.setattr(rd, "_first_root_link", lambda p, m: unreadable() if p == root else lookup(p, m))
    excluder = rd.Excluder([root, str(other)])
    key = dependencies.key(str(other))
    assert excluder.places == {dependencies.key(root): None, key: key}
    assert not excluder.unchanged()


@pytest.mark.parametrize("shape", ["inside", "ancestor", "chain", "through-parent", "two-links"])
def test_exclusion_link_overlaps_only_the_other_boundary(tmp_path, touches, shape):
    with closing(ListingWorld(tmp_path)) as w:
        two_candidates(w, tmp_path)
        unrelated = tmp_path / "nonexistent-other" / "repo"
        unrelated.mkdir(parents=True)
        repo = tmp_path / "nonexistent-a" / "repo"
        (repo / "private" / "deep").mkdir(parents=True)
        alias = tmp_path / "nonexistent-z" / "deep" / "alias"
        alias.parent.mkdir(parents=True)
        inner = repo / "private" / "deep"
        first, second = repo, alias
        if shape == "ancestor":
            first = inner
            alias.symlink_to(repo)
        elif shape == "chain":
            hop = tmp_path / "nonexistent-hop"
            hop.symlink_to(inner)
            alias.symlink_to(hop)
        elif shape == "through-parent":
            alias.symlink_to(repo.parent)
            second = alias / "repo" / "private"
        else:
            if shape == "two-links":
                first = alias.parent / "outer"
                first.symlink_to(repo)
            alias.symlink_to(inner)
        roots = [str(first), str(second), str(unrelated)]
        a, b, other = map(dependencies.key, roots)
        for order in (roots, roots[::-1]):
            touches.paths.clear()
            excluder = rd.Excluder(order)
            assert {k for k, v in excluder.places.items() if v is None} == {a, b}
            assert excluder.places[other] == other
            assert excluder.covers(str(repo))
            assert not excluder.unchanged()
            with pytest.raises(OSError, match="excluded"):
                rd.DeletePath._checked_path(tmp_path / "nonexistent-journal", excluder)
            line = results(run(delete_path(w), request(FIRST, exclude_repositories=order), mode="dry-run"))[FIRST]
            assert line["disposition"] == "kept" and line["gate"] == "exclude-top", line
            assert_no_descendant_reads(touches, [*order, repo, inner])


@pytest.mark.parametrize("case", ["quarantined", "earlier", "no-output", "running-attempt", "push", "push-pending",
                                  "no-attempt", "missing-accepted", "unreadable", "preparation", "refused"])
def test_finished_checkout_still_needed(tmp_path, touches, monkeypatch, case):
    with closing(ListingWorld(tmp_path)) as w:
        excluded, _ = two_candidates_and_an_exporter(w, tmp_path, case)
        alternate = excluded / ".git" / "objects" / "info" / "alternates"
        alternate.parent.mkdir(parents=True)
        alternate.write_text(str(w.root / "worktrees" / FIRST / "objects") + "\n")
        if case in ("no-output", "preparation", "refused"):
            w.store.release_leases(EXPORTER)
            w.store.update_job(EXPORTER, out_path=None)
        if case not in ("preparation", "refused"):
            hold_checkout(w, excluded)
        if case in ("quarantined", "earlier", "no-output"):
            w.store.update_job(EXPORTER, state="lost")
            w.store.update_attempt(ATTEMPT, state="quarantined")
            if case == "earlier":
                w.store.add_attempt(attempt_id=EXPORTER + "/a2", job_id=EXPORTER, seq=2, lane_id="nonexistent-lane",
                                    model_requested="nonexistent-model", state="lost")
        if case == "running-attempt":
            w.store.update_attempt(ATTEMPT, state="running")
        if case.startswith("push"):
            w.store.update_attempt(ATTEMPT, state="succeeded")
            w.store.update_job(EXPORTER, state="succeeded", accepted_attempt_id=ATTEMPT, push_branch="nonexistent")
            assert w.store.acquire_lease(f"push:{EXPORTER}", EXPORTER)
            if case == "push-pending":
                with w.store.transaction() as tx:
                    tx.execute("INSERT INTO job_pushes(job_id,branch,remote,started_at,result) VALUES(?,?,?,?,?)",
                               (EXPORTER, "nonexistent", "nonexistent", "2026-01-01", "pending"))
        if case in ("preparation", "refused"):
            w.store.update_job(EXPORTER, in_place=0, push_branch="nonexistent" if case == "preparation" else None)
        if case == "missing-accepted":
            w.store.update_job(EXPORTER, state="succeeded", accepted_attempt_id="nonexistent-missing")
        if case == "unreadable":
            query = w.store.query

            def read(sql, params=()):
                if "attempts" in sql and ("workdir" in sql or EXPORTER in params):
                    raise OSError("unreadable attempts")
                return query(sql, params)

            monkeypatch.setattr(w.store, "query", read)
        touches.paths.clear()
        line = dry_run(w, excluded)
        assert [p for p in touches.under(str(excluded)) if p != str(excluded)] == []
        assert line["gate"] == "pins" and "dependency-incomplete" in line["reason"], line


@pytest.fixture
def exporter(tmp_path, monkeypatch):
    # The fixture can itself be inside a Git checkout. Keep ancestry synthetic.
    above = folders.above
    monkeypatch.setattr(folders, "above", lambda path: [p for p in above(path) if Path(p).is_relative_to(tmp_path)])
    with closing(ListingWorld(tmp_path)) as w:
        excluded, _ = two_candidates_and_an_exporter(w, tmp_path, "outside")
        yield w, excluded, w.root / "worktrees" / FIRST


@pytest.mark.parametrize("allocated", [False, True])
def test_quarantined_storage_is_counted_even_without_an_export(exporter, allocated):
    w, checkout, tree = exporter
    if allocated:
        checkout = w.root / "worktrees" / EXPORTER
        w.store.update_job(EXPORTER, in_place=0, worktree=str(checkout))
    w.store.release_leases(EXPORTER)
    hold_checkout(w, checkout)
    w.store.update_job(EXPORTER, state="lost", out_path=None)
    w.store.update_attempt(ATTEMPT, state="quarantined")
    alternate = checkout / ".git" / "objects" / "info" / "alternates"
    alternate.parent.mkdir(parents=True)
    alternate.write_text(str(tree / "objects") + "\n")
    with rgit.command_guard(GitReadGuard(rd.Excluder([]))):
        assert delete_path(w)._pinned(FIRST, str(tree), {}) == "worktree-in-use"


@pytest.mark.parametrize("escape", ["parent", "second-link"])
def test_export_crosses_tree_on_the_way_out(exporter, tmp_path, escape):
    w, excluded, tree = exporter
    alias = tmp_path / "nonexistent-alias"
    if escape == "parent":
        alias.symlink_to(tree / ".." / ".." / "jobs")
        excluder = rd.Excluder([])
        assert excluder.resolve(str(alias), "/") == (str(w.root / "jobs"), None)
        assert excluder.place(str(alias / "answer")) is None
    else:
        (tree / "exit").symlink_to(w.root / "jobs")
        alias.symlink_to(tree / "exit")
    w.store.update_job(EXPORTER, out_path=str(alias / "answer"))
    assert dry_run(w, excluded)["gate"] == "pins"


@pytest.mark.parametrize("change", ["redirect", "appear", "disappear", "uncertain"])
@pytest.mark.parametrize("repeat", [0, 1, 2])
def test_each_pin_census_rechecks_excluded_roots(exporter, tmp_path, touches, change, repeat):
    w, excluded, tree = exporter
    root = tmp_path / "nonexistent-root"
    if change == "redirect":
        root.symlink_to(excluded)
    elif change != "appear":
        root.mkdir()
    path = delete_path(w)
    with rgit.command_guard(GitReadGuard(rd.Excluder([str(root)]))):
        for _ in range(repeat):
            assert path._pinned(FIRST, str(tree), {}) is None
        if change == "redirect":
            root.unlink()
            root.symlink_to(tree)
        elif change == "appear":
            root.mkdir()
        else:
            root.rmdir()
            if change == "uncertain":
                root.symlink_to(root)
        touches.paths.clear()
        assert path._pinned(FIRST, str(tree), {}) is not None
        assert [p for p in touches.under(str(tree)) if p != str(tree)] == []


def test_equal_keys_do_not_erase_an_unknown_output(exporter, tmp_path):
    w, excluded, tree = exporter
    (tree / "child").mkdir()
    (tree / "output").mkdir()
    (tmp_path / "hop").symlink_to(tree / "child")
    name = tmp_path / "hop" / ".." / "output" / "answer"
    assert name.parent.samefile(tree / "output")
    w.store.update_job(EXPORTER, out_path=str(name))
    assert w.store.acquire_lease(f"out:{tmp_path}/output/answer", EXPORTER)
    assert dry_run(w, excluded)["gate"] == "pins"


@pytest.mark.parametrize("inside", [True, False])
def test_export_replaces_the_last_link(exporter, tmp_path, inside):
    w, excluded, tree = exporter
    parent, target = (tree, w.root / "jobs") if inside else (w.root / "jobs", tree)
    alias = tmp_path / "nonexistent-parent"
    alias.symlink_to(parent)
    (parent / "answer").symlink_to(target / "answer")
    assert rd.Excluder([]).place(str(alias / "answer")) == dependencies.key(str(parent / "answer"))
    w.store.update_job(EXPORTER, out_path=str(alias / "answer"))
    line = dry_run(w, excluded)
    assert line["disposition"] == ("kept" if inside else "would-delete"), line


def test_nested_and_overlapping_exclusions_never_read_descendants(tmp_path, touches):
    excluded = tmp_path / "nonexistent-repo"
    excluded.mkdir()
    child = excluded / "sub"
    child.symlink_to(tmp_path)
    external = tmp_path / "alias"
    external.symlink_to(child / "deep")
    for roots in ([excluded, child], [excluded, child / "deep", external]):
        for order in (roots, roots[::-1]):
            touches.paths.clear()
            excluder = rd.Excluder(map(str, order))
            assert excluder.place(str(child / "answer")) == dependencies.key(str(child / "answer"))
            if external in roots:
                assert excluder.place(str(external / "answer")) is None
            assert [p for p in touches.under(str(excluded)) if p != str(excluded)] == []


@pytest.mark.parametrize("shape", ["siblings", "direct", "chain"])
def test_two_exclusion_links_do_not_walk_the_others_target(tmp_path, touches, shape):
    repository = tmp_path / "nonexistent-repo"
    (repository / "sub").mkdir(parents=True)
    outer, inner = tmp_path / "z", repository / "sub"
    if shape == "chain":
        (tmp_path / "hop").symlink_to(repository)
        outer.symlink_to(tmp_path / "hop")
    else:
        outer.symlink_to(repository)
    if shape != "direct":
        inner = tmp_path / "a"
        inner.symlink_to(repository / "sub")
    for order in ((inner, outer), (outer, inner)):
        touches.paths.clear()
        excluder = rd.Excluder(map(str, order))
        assert excluder.covers(str(repository))
        assert [p for p in touches.under(str(repository)) if p != str(repository)] == []


def test_exclusions_in_separate_branches_can_hide_an_outer_root(tmp_path, touches):
    repository = tmp_path / "nonexistent-repo"
    child = repository / "sub"
    child.mkdir(parents=True)
    alias = tmp_path / "other" / "deep" / "alias"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(repository)
    touches.paths.clear()
    excluder = rd.Excluder([str(child), str(alias)])
    assert [p for p in touches.under(str(repository)) if p != str(repository)] == []
    assert not excluder.unchanged()


def test_unresolved_exclusion_does_not_authorize_a_journal_read(tmp_path):
    root = tmp_path / "nonexistent-loop"
    root.symlink_to(root)
    with pytest.raises(OSError, match="excluded"):
        rd.DeletePath._checked_path(tmp_path / "nonexistent-journal", rd.Excluder([str(root)]))


def test_exclusion_rechecked_before_hosted_registrations(exporter, tmp_path, monkeypatch, touches):
    w, excluded, _ = exporter
    root = tmp_path / "nonexistent-root"
    root.symlink_to(tmp_path / "nonexistent-previous")
    w.store.update_job(EXPORTER, workdir=str(excluded / "sub"))
    survey = rd.rsurvey.job_info

    def redirect(*args, **kwargs):
        result = survey(*args, **kwargs)
        root.unlink()
        root.symlink_to(excluded)
        touches.paths.clear()
        return result

    monkeypatch.setattr(rd.rsurvey, "job_info", redirect)
    assert dry_run(w, root)["gate"] == "pins"
    assert [p for p in touches.under(str(excluded)) if p != str(excluded)] == []


def test_live_legacy_holder_does_not_resolve_an_old_output_lease(exporter, tmp_path):
    w, excluded, _ = exporter
    alias = tmp_path / "nonexistent-old-lease"
    alias.symlink_to(excluded)
    w.store.release_leases(EXPORTER)
    w.store.update_job(EXPORTER, state="running", workdir=str(tmp_path), out_path=str(tmp_path / "answer"))
    w.store.update_attempt(ATTEMPT, state="running")
    assert w.store.acquire_lease(f"out:{alias}/answer", EXPORTER)
    assert dry_run(w, excluded)["disposition"] == "would-delete"


def test_lease_without_a_job_keeps_every_tree(exporter, tmp_path):
    w, excluded, _ = exporter
    assert w.store.acquire_lease(f"out:{tmp_path}/answer", "nonexistent-orphan")
    assert dry_run(w, excluded)["gate"] == "pins"


@pytest.mark.parametrize("recorded", [False, True])
def test_accepted_export_uses_dependencies_when_recorded(exporter, tmp_path, recorded):
    w, excluded, tree = exporter
    alias = tmp_path / "nonexistent-output"
    alias.symlink_to(tree)
    w.store.update_attempt(ATTEMPT, state="succeeded")
    w.store.update_job(EXPORTER, state="succeeded", accepted_attempt_id=ATTEMPT, out_path=str(alias / "answer"))
    if recorded:
        w.store.add_event("job.submitted", job_id=EXPORTER, data={"depends": {"out_path": str(tmp_path / "answer")}})
    line = dry_run(w, excluded)
    assert line["disposition"] == ("would-delete" if recorded else "kept"), line


@pytest.mark.parametrize("use,expected", [
    ("answer", "pending-export"),
    ("exit-link", "worktree-in-use"),
    ("dependent", "worktree-in-use"),
    ("turn", "turn-folder"),
    ("lease", "worktree-lease"),
    ("root-lease", "worktree-lease"),
    ("own-fence", None),
])
def test_pins_through_a_symlinked_state_parent(tmp_path, use, expected):
    base = tmp_path.resolve()
    alias = base / "nonexistent-state-parent"
    alias.symlink_to(base, target_is_directory=True)
    with closing(ListingWorld(alias)) as w:
        excluded, _ = two_candidates_and_an_exporter(w, base, "outside")
        tree = w.root / "worktrees" / FIRST
        nested = tree.resolve() / "nested"
        if use in ("answer", "exit-link"):
            # The output spelling is outside the tree. Its parent either
            # lands in the tree or needs a link in it on the way out.
            (tree / "exit").symlink_to(w.root / "jobs")
            outside = base / "nonexistent-output"
            outside.symlink_to(tree if use == "answer" else tree / "exit")
            w.store.update_job(EXPORTER, out_path=str(outside / "answer"))
        elif use == "dependent":
            w.store.update_job(OTHER, state="running")
            w.store.add_event("job.submitted", job_id=OTHER, data={"depends": {"git": [str(nested)]}})
        elif use == "turn":
            assert w.store.acquire_lease(folders.turn_key(str(nested), EXPORTER, writable=False), EXPORTER)
        elif use == "lease":
            assert w.store.acquire_lease(folders.exclusive_key(str(nested)), EXPORTER)
        else:
            holder = EXPORTER if use == "root-lease" else f"retention:{FIRST}"
            assert w.store.acquire_lease(folders.exclusive_key(str(tree.resolve())), holder)
        with rgit.command_guard(GitReadGuard(rd.Excluder([str(excluded)]))):
            reason = delete_path(w)._pinned(FIRST, str(tree), {})
        assert (reason and reason.split(":")[0]) == expected


def test_pin_check_cannot_follow_the_tree_into_an_exclusion(tmp_path, touches):
    with closing(ListingWorld(tmp_path)) as w:
        two_candidates(w, tmp_path)
        tree = w.root / "worktrees" / FIRST
        alias = tmp_path / "nonexistent-alias"
        alias.symlink_to(tree)
        path = delete_path(w)
        with rgit.command_guard(GitReadGuard(rd.Excluder([str(tree)]))):
            touches.paths.clear()
            reason = path._pinned(FIRST, str(alias / "nested"), {})
            assert touches.under(str(tree)) == []
            assert reason and "excluded" in reason


@settings(max_examples=80, deadline=None)
@given(targets=st.lists(st.integers(0, 9), min_size=1, max_size=4), output=st.integers(0, 9),
       exclusions=st.sets(st.integers(0, 9), max_size=3), final_link=st.booleans())
def test_export_walk_keeps_every_tree_it_needs(targets, output, exclusions, final_link):
    """The OS walks the parent twice. Moving the tree also detects traversal
    dependencies when even the parent's real path ends up outside the tree."""
    with TemporaryDirectory() as directory, closing(ListingWorld(Path(directory))) as w:
        base = Path(directory).resolve()
        excluded, _ = two_candidates_and_an_exporter(w, base, "outside")
        tree = w.root / "worktrees" / FIRST
        (tree / "exit").symlink_to(w.root / "jobs")
        paths = [tree, tree / "nested", tree / "exit", tree / ".." / ".." / "jobs", w.root / "jobs", excluded]
        for i, target in enumerate(targets):
            link = base / f"nonexistent-link-{i}"
            link.symlink_to(paths[target % len(paths)])
            paths.append(link)
        parent = paths[output % len(paths)]
        answer = parent / "answer"
        if final_link:
            answer.symlink_to(base / "nonexistent-file")
        w.store.update_job(EXPORTER, out_path=str(answer))
        # Exclude directories outside the tree. No link below one leads into
        # the tree (the documented blind spot). An exclusion itself can be a link.
        roots = [str(paths[i]) for i in sorted(exclusions) if i < len(paths) and i >= 4]
        with rgit.command_guard(GitReadGuard(rd.Excluder(roots))):
            reason = delete_path(w)._pinned(FIRST, str(tree), {})
        actual = parent.resolve(strict=True)
        tree.rename(base / "moved")
        if actual.is_relative_to(tree) or not parent.is_dir():
            assert reason is not None, (parent, roots, actual)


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


def test_legacy_inferred_parent_objects_are_checked_before_discovery(tmp_path, monkeypatch):
    excluded = tmp_path / "excluded-repository"
    excluded.mkdir()
    common = tmp_path / "inferred"
    admin = common / "worktrees" / "nonexistent-old-registration"
    admin.mkdir(parents=True)
    (common / "objects").symlink_to(excluded, target_is_directory=True)
    checkout = tmp_path / "legacy-checkout"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {admin}\n")
    row = {"job_id": "nonexistent-legacy-inferred", "submitted": "{}", "workdir": str(checkout),
           "review_root": None, "out_path": None}
    guard = GitReadGuard(rd.Excluder([str(excluded)]))

    def forbidden(*args):
        raise AssertionError("unproved legacy traversal ran")

    monkeypatch.setattr(dependencies, "legacy", forbidden)
    with pytest.raises(rgit.GitError):
        guard.legacy(lambda sql, params: [row] if sql == dependencies._LIVE else [])


def test_legacy_nonabsolute_paths_fail_closed_before_discovery(monkeypatch):
    row = {"job_id": "nonexistent-relative-legacy", "submitted": "{}", "workdir": "relative-checkout",
           "review_root": None, "out_path": None}
    guard = GitReadGuard(rd.Excluder([]))
    monkeypatch.setattr(dependencies, "legacy", lambda read: pytest.fail("unproved discovery ran"))
    with pytest.raises(rgit.GitError, match="nonabsolute"):
        guard.legacy(lambda sql, params: [row] if sql == dependencies._LIVE else [])
