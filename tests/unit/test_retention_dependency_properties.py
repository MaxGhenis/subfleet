"""C-8.4: generated dependency sets with an independent caseless path oracle.

Every selection fixture has an untargeted owner which must actually retire.
The linked-checkout evidence is read from a gitfile; no provider or live store
is used. Conservative pins on case-sensitive volumes are intentional.
"""
from __future__ import annotations

import os
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from hypothesis import HealthCheck, example, given, settings, strategies as st

from subfleet import dependencies, folders, retention
from subfleet.store import Store
from tests.conftest import make_lane
from tests.fake.test_retention_dependency_spelling import alias_waits
from tests.unit.test_retention_folded_pin import ID, respelled
import pytest

# One listing a pass (D-HOLDERS-LSOF1): a retirement finishes in the pass after its
# archive, as the daemon's catch-up runs it; see `catch_up` in tests/conftest.py.
pytestmark = pytest.mark.retention_catch_up

TERMINAL = ("succeeded", "failed", "cancelled", "lost")
STATES = ("queued", "waiting", "running", *TERMINAL)
OWNERS = ("first-desk", "k", "free")
ROLES = ("workdir", "worktree", "review_root", "out_path", "folder", "write_target", "git")
PLACE = st.tuples(st.integers(0, 3), st.sampled_from(("", "/vendor/lib", "/absent/result.md")),
                  st.integers(0, 3))
JOB = st.fixed_dictionaries({"state": st.sampled_from(STATES), "present": st.booleans(),
                            **{role: st.none() | PLACE for role in ROLES}})
OPTIONS = dict(deadline=None, suppress_health_check=[HealthCheck.too_slow])


@st.composite
def job_sets(draw):
    jobs = draw(st.lists(JOB, min_size=4, max_size=8))
    jobs[0]["state"] = draw(st.sampled_from(STATES[:3]))
    jobs[1]["state"] = draw(st.sampled_from(TERMINAL))
    for n, role in enumerate(ROLES):
        target, below, _ = draw(PLACE)
        job = jobs[-1] if role == "git" else jobs[n % len(jobs)]
        job[role] = (target, below, n % 4)
    # A read-only borrower's workdir is its external linked checkout. Keep
    # a separate workdir dependency in every draw, even with many borrowers.
    jobs[0]["git"] = None
    for job in jobs:
        if job["git"]:
            job["workdir"] = None
        job["quarantined"] = job["state"] == "lost" and draw(st.booleans())
    return jobs


SETS = job_sets()


def fold(path):
    # This is the specification, independent of production path helpers.
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", os.path.normpath(path)).casefold())


def inside(path, tree):
    a, b = fold(path), fold(tree)
    return a == b or a.startswith(b.rstrip("/") + "/")


def spell(path, how):
    return (path, path.upper(), path.replace("first", "ﬁrſt").replace("desk", "deſK").replace("/k", "/K"),
            unicodedata.normalize("NFD", path.swapcase()))[how]


def place(root, spec, *, git=False):
    if spec is None:
        return None
    n, below, how = spec
    base = root / "worktrees" / OWNERS[n] if n < 2 else root / (
        "elsewhere" if n == 2 else "worktrees/first-desk2")
    return spell(str(base) + ("/vendor/lib/.git/worktrees/external" if git else below), how)


@dataclass
class Evidence:
    state: str
    quarantined: bool
    places: set[str]
    borrowed: str | None


def add(store, root, job, job_id):
    paths = {role: place(root, job[role], git=role == "git") for role in ROLES}
    checkout = root / "outside" / job_id
    workdir = str(checkout) if paths["git"] else paths["workdir"] or str(root / "neutral")
    store.add_job(job_id=job_id, request_id=job_id, payload_digest="d", kind="dispatch", state=job["state"],
                  prompt_path="/p", sandbox="read-only", workdir=workdir,
                  **{role: paths[role] for role in ("worktree", "review_root", "out_path")})
    if job.get("quarantined"):
        store.add_attempt(attempt_id=f"{job_id}/a1", job_id=job_id, seq=1, lane_id="fake",
                          model_requested="nonexistent", state="quarantined")
    data = {role: paths[role] for role in ("folder", "write_target") if paths[role]}
    depends = {role: paths[role] for role in ("review_root", "out_path") if paths[role]}
    if paths["git"]:
        checkout.mkdir(parents=True)
        (checkout / ".git").write_text("gitdir: " + paths["git"] + "\n")
        depends["git"] = dependencies.git_storage(str(checkout))
        assert depends["git"], "linked-checkout storage must be recorded"
    data["depends"] = depends
    store.add_event("job.submitted", job_id=job_id, data=data)
    if paths["git"] and not job.get("present", True):
        checkout.rename(checkout.with_suffix(".gone"))
    return Evidence(job["state"], job.get("quarantined", False), {path for path in paths.values() if path},
                    paths["git"] if job.get("present", True) else None)


def build(store, root, jobs):
    store.put_lane(make_lane("fake"))
    (root / "neutral").mkdir()
    for n, name in enumerate(OWNERS):
        tree = root / "worktrees" / name
        tree.mkdir(parents=True)
        (tree / "kept.txt").write_text("preserve")
        directory = root / "jobs" / name
        directory.mkdir(parents=True)
        (directory / "stdout").write_text("owner output")
        store.add_job(job_id=name, request_id=name, payload_digest="d", kind="dispatch", state="succeeded",
                      prompt_path="/p", sandbox="workspace-write", workdir=str(root / "neutral"),
                      worktree=str(tree) if n != 1 else None)
    return {f"j{n}": add(store, root, job, f"j{n}") for n, job in enumerate(jobs)}


def reference(evidence, tree):
    """Only jobs with rows are in evidence. The transaction's live census
    and the Git borrowers independently keep a tree, in that order."""
    live = {job_id for job_id, job in evidence.items()
            if (job.state not in TERMINAL or job.quarantined) and any(inside(p, tree) for p in job.places)}
    borrowers = {job_id for job_id, job in evidence.items() if job.borrowed and inside(job.borrowed, tree)}
    return live, borrowers


def pins(store, root):
    borrowed = retention.GitBorrowers(store, store.list_jobs(), root, 0)
    return retention._pin_reasons(store, set(), None, root=root, borrowed=borrowed)


def expected_pin(live, borrowers):
    if live:
        return "worktree-in-use"
    if borrowers:
        return "git-borrow: " + ", ".join(sorted(borrowers)[:3])
    return None


def fresh():
    return tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))


def retire(store, root, evidence):
    return retention.maintenance(store, root, max_jobs=0, max_bytes=0, turn_keep_s=0,
                                 referenced_job_ids=evidence, holders=lambda *a, **k: {}, batch=100)


# A present borrower and a missing checkout target different trees, with
# no other dependency to mask either side of the rule.
BORROWERS = [{**dict.fromkeys(ROLES), "state": "succeeded", "git": (n, "", 0), "present": n == 0}
             for n in range(2)]


@settings(max_examples=100, **OPTIONS)
@example(BORROWERS)
@given(SETS)
def test_selection_never_retires_a_tree_any_live_job_needs(jobs):
    with fresh() as directory:
        root = Path(directory).resolve() / "stäte"
        store = Store(root / "subfleet.db")
        try:
            evidence = build(store, root, jobs)
            result = retire(store, root, evidence)
            selected = set(result["pruned"])
            assert "free" in selected, result  # Every drawn case exercises real retirement.
            for name in OWNERS:
                tree = root / "worktrees" / name
                live, borrowers = reference(evidence, str(tree))
                if live or borrowers:
                    assert name not in selected, result
                    assert (tree / "kept.txt").read_text() == "preserve"
                else:
                    assert name in selected, result
        finally:
            store.close()


@settings(max_examples=100, **OPTIONS)
@example(BORROWERS)
@given(SETS)
def test_python_pins_and_transaction_agree_with_independent_reference(jobs):
    with fresh() as directory:
        root = Path(directory).resolve() / "stäte"
        store = Store(root / "subfleet.db")
        try:
            evidence = build(store, root, jobs)
            reasons = pins(store, root)
            for name in OWNERS:
                tree = str(root / "worktrees" / name)
                live, borrowers = reference(evidence, tree)
                assert reasons.get(name) == expected_pin(live, borrowers)
                with store.transaction() as tx:
                    actual = dependencies.dependents(lambda sql, params: tx.execute(sql, params).fetchall(),
                                                     spell(tree, 2), exclude=name)
                assert set(actual) == live
            assert "free" in retire(store, root, evidence)["pruned"]
        finally:
            store.close()


@settings(max_examples=100, **OPTIONS)
@example(BORROWERS, "git", 0, "succeeded")
@given(SETS, st.sampled_from(ROLES), st.integers(0, 3), st.sampled_from(TERMINAL))
def test_live_dependents_are_monotone_and_the_last_ending_allows_retirement(jobs, role, how, ended):
    with fresh() as directory:
        root = Path(directory).resolve() / "stäte"
        store = Store(root / "subfleet.db")
        try:
            evidence = build(store, root, jobs)
            before = pins(store, root)
            extra = {**dict.fromkeys(ROLES), "state": "queued", role: (0, "/vendor/lib", how)}
            evidence["extra"] = add(store, root, extra, "extra")
            after = pins(store, root)
            assert set(before).intersection(OWNERS) <= set(after)
            assert {n for n in OWNERS if before.get(n) == "worktree-in-use"} <= {
                n for n in OWNERS if after.get(n) == "worktree-in-use"}
            assert after["first-desk"] == "worktree-in-use"
            store.update_job("extra", state=ended)
            evidence["extra"].state = ended
            assert pins(store, root).get("first-desk") == expected_pin(
                *reference(evidence, str(root / "worktrees/first-desk")))
            for job_id, job in evidence.items():
                if job.state not in TERMINAL:
                    store.update_job(job_id, state=ended)
                    job.state = ended
                if job.quarantined:
                    store.update_attempt(f"{job_id}/a1", state="lost")
                    job.quarantined = False
            final = pins(store, root)
            result = retire(store, root, evidence)
            for name in OWNERS:
                live, borrowers = reference(evidence, str(root / "worktrees" / name))
                assert not live
                assert final.get(name) == expected_pin(live, borrowers)
                assert (name in result["pruned"]) == (not borrowers), result
        finally:
            store.close()


def check_generated_fences(store, root, jobs):
    """The same folded reference checks all generated dependency places in one query."""
    trees = [str(root / "worktrees" / name) for name in OWNERS[:2]]
    trees.append(trees[0] + "/vendor")
    for n, tree in enumerate(trees):
        assert store.acquire_lease(folders.exclusive_key(tree), f"retention:{n}")
    # An ordinary writer above every place must not become a retention fence.
    assert store.acquire_lease(folders.exclusive_key(str(root)), "ordinary-writer")
    roles = {"review_root": "review-root", "out_path": "output", "git": "git-storage"}
    places = [(role, path) for job in jobs for field, role in roles.items()
              if (path := place(root, job[field], git=field == "git"))]
    assert places  # job_sets always populates every dependency role.
    expected = []
    for role, path in places:
        keys = [folders.exclusive_key(tree) for tree in trees if inside(path, tree)]
        if keys:
            expected.append((role, path, sorted(keys, key=lambda key: (-key.count("/"), key))))
    statements = []

    def read(sql, params):
        statements.append((sql, params))
        return store.query(sql, params)

    assert dependencies.fences(read, places) == expected
    assert len(statements) == 1
    sql, params = statements[0]
    plan = " | ".join(row["detail"] for row in store.query("EXPLAIN QUERY PLAN " + sql, params))
    assert "SEARCH leases" in plan and "SCAN leases" not in plan, plan
    for n in range(len(trees)):
        store.release_leases(f"retention:{n}")
    store.release_leases("ordinary-writer")


# All seven states and evidence roles are also exercised in an explicit case.
EXPLICIT_JOBS = [{**dict.fromkeys(ROLES), "state": state, role: (n % 2, "/vendor/lib", n % 4)}
                 for n, (state, role) in enumerate(zip(STATES, ROLES))]

@settings(max_examples=24, **OPTIONS)
@example(EXPLICIT_JOBS, "20261005-120000-ﬁrſt-deſK", "output", True)
@given(SETS, respelled(ID), st.sampled_from(("output", "review-root", "linked")), st.booleans())
def test_submitted_dependencies_wait_in_any_spelling_then_are_admitted(jobs, alias, kind, late):
    with fresh() as directory:
        base = Path(directory).resolve()
        root = base / "generated-stäte"
        store = Store(root / "subfleet.db")
        try:
            evidence = build(store, root, jobs)
            check_generated_fences(store, root, jobs)
            assert "free" in retire(store, root, evidence)["pruned"]
        finally:
            store.close()
        # Actual submit, early look, reservation, wait, fence lift and admission;
        # includes linked-checkout storage and a tail absent during quarantine.
        alias_waits(base / "admission", alias, kind, late)
