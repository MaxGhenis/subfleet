"""All repositories and archive contents in this module are synthetic."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from subfleet import retention_archive as rarch
from subfleet import retention_git as rg
from tests.unit.retention_world import git, snapshot
from tests.unit.test_retention_bundle_pack import prerequisite_repo, world  # noqa: F401
from tests.unit.test_retention_bundle_pack import run as run_maintenance
from tools import rebundle_archive as rb

JOB = "job-nonexistent"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(rb, "free_bytes", lambda _: 100_000_000_000)
    for key, value in rb.OFFLINE.items():
        monkeypatch.setenv(key, value)


def write_manifest(folder, info):
    data = json.dumps({"job_id": folder.name, "git": info}).encode()
    (folder / "manifest.json").write_bytes(data)
    (folder / "summary.json").write_text(json.dumps({
        "job_id": folder.name, "created_at": "2000-01-01", "anchor": info["anchor"],
        "bundle_bytes": info["bundle_bytes"], "manifest_sha256": hashlib.sha256(data).hexdigest(),
    }))


def archive(repo, *, sparse=True, extra=False, job=JOB, content=b"unique\n"):
    common = repo / ".git"
    base = git(repo, "rev-parse", "HEAD")
    subtree = git(repo, "rev-parse", "HEAD:pkg/sub")
    shared = git(repo, "rev-parse", "HEAD:pkg/sub/f0")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    prereqs = [base]
    if extra:
        other = git(repo, "commit-tree", tree, "-m", "unrelated parent")
        prereqs.append(other)
    # Two empty commits, with a merge in the two-prerequisite case.
    parents = [arg for parent in prereqs for arg in ("-p", parent)]
    middle = git(repo, "commit-tree", tree, *parents, "-m", "middle")
    tip = git(repo, "commit-tree", tree, "-p", middle, "-m", "tip")
    blob = rg.run(["hash-object", "-w", "--stdin"], git_dir=common, stdin=content).stdout.decode().strip()
    anchor = rg.make_anchor(common, job, {"blob": {shared, blob}, "tree": {subtree}}, [tip])
    ref = rg.anchor_ref(job, anchor)
    rg.create_ref(common, ref, anchor)
    heads = {ref: anchor}
    if extra:
        git(repo, "tag", "-a", "synthetic", "-m", "tag object", tip)
        heads["refs/tags/synthetic"] = git(repo, "rev-parse", "refs/tags/synthetic")
    folder = repo.parent / "state/archive" / job
    folder.mkdir(parents=True)
    bundle = folder / rb.BUNDLE
    git(repo, "-c", f"pack.useSparse={str(sparse).lower()}", "bundle", "create", str(bundle),
        *heads, "--not", *prereqs)
    info = {"common": str(common), "object_format": git(repo, "rev-parse", "--show-object-format"),
            "bundle_heads": heads, "bundle": rb.BUNDLE, "anchor_ref": ref, "anchor": anchor,
            "bundle_bytes": bundle.stat().st_size, "held": prereqs}
    write_manifest(folder, info)
    return folder, info, {"blob": blob, "tree": git(repo, "rev-parse", f"{anchor}:blobs"),
                          "commit": middle}


@pytest.fixture
def case(prerequisite_repo):
    return archive(prerequisite_repo)


@pytest.fixture
def reverted(prerequisite_repo):
    repo = prerequisite_repo
    file = repo / "pkg/sub/f0"
    original = file.read_bytes()
    file.write_bytes(b"replacement\n")
    git(repo, "commit", "-qam", "prerequisite with a parent")
    return archive(repo, content=original)


def examine(folder, **kwargs):
    out = folder.parents[2] / "copies"
    out.mkdir()
    return rb.examine(folder, out, **kwargs)


def pack_count(path):
    with path.open("rb") as stream:
        stream.seek(rg._pack_offset(path) + 8)
        return struct.unpack(">I", stream.read(4))[0]


@pytest.fixture
def keep_copies(monkeypatch):
    """For tests that read the copies after a run; the real run removes them (test_copies_go_when_a_check_fails)."""
    monkeypatch.setattr(rb, "remove_copies", lambda out, result: None)


def archive_revert(w, *, delta=False):
    readme = w.repo / "README.md"
    if delta:
        # A slightly larger, incompressible ancestor makes a good delta base.
        readme.write_bytes(b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(400)))
        git(w.repo, "commit", "-qam", "original content")
        w.push()
    original = readme.read_bytes()
    readme.write_bytes(b"replacement\n")
    git(w.repo, "commit", "-qam", "prerequisite")
    w.push()
    worktree = w.job(JOB)
    (worktree / "README.md").write_bytes(original[:-32] if delta else original)
    git(worktree, "commit", "-qam", "reuse older content")
    expected = snapshot(worktree)
    result = run_maintenance(w)
    assert result["pruned"] == [JOB], result
    folder = w.root / "archive" / JOB
    assert rb.header(folder / rb.BUNDLE, "sha1").prerequisites == {w.head()}
    return folder, expected


def restore_after_bitmap(w, *, delta=False):
    folder, expected = archive_revert(w, delta=delta)
    git(w.repo, "repack", "-adq", "--write-bitmap-index")
    assert list((w.repo / ".git/objects/pack").glob("*.bitmap"))
    result = examine(folder)
    assert result["verdict"] in {"pass", "no-gain"}, result

    # Only the second archive gets the replacement bundle and matching metadata.
    copy_root = w.base / "copy"
    copy = shutil.copytree(folder, copy_root / "archive" / JOB)
    bundle = copy / rb.BUNDLE
    shutil.copyfile(w.base / "copies/new.bundle", bundle)
    manifest = json.loads((copy / "manifest.json").read_bytes())
    manifest["git"]["bundle_bytes"] = bundle.stat().st_size
    data = json.dumps(manifest).encode()
    (copy / "manifest.json").write_bytes(data)
    summary = json.loads((copy / "summary.json").read_bytes())
    summary.update(bundle_bytes=bundle.stat().st_size, manifest_sha256=hashlib.sha256(data).hexdigest())
    (copy / "summary.json").write_text(json.dumps(summary))

    for name, root in (("old", w.root), ("new", copy_root)):
        clone = w.base / f"clone-{name}"
        git(w.base, "clone", "--quiet", "--depth=1", w.remote.as_uri(), str(clone))
        assert git(clone, "rev-list", "HEAD") == w.head()
        dest = w.base / f"restore-{name}"
        report = rarch.restore(root, JOB, to=dest, repository=clone)
        assert report["fetched"] == str(clone / ".git")
        assert snapshot(dest / "worktree") == expected


@pytest.mark.retention_catch_up
def test_shallow_target_after_bitmap(world, keep_copies):
    restore_after_bitmap(world)


@pytest.mark.retention_catch_up
def test_thin_delta_base_only_in_ancestors(world, keep_copies):
    restore_after_bitmap(world, delta=True)


@pytest.mark.parametrize("fixture", ["case", "reverted"])
def test_old_bundle_restores_into_weak_target(request, fixture, tmp_path):
    folder, info, _ = request.getfixturevalue(fixture)
    bundle = folder / rb.BUNDLE
    header = rb.header(bundle, "sha1")
    result = {}
    rb.restore(tmp_path, Path(info["common"]), "sha1", header, bundle, result)
    assert result["commits_compared"] == 3


def test_repack_oversized(case, monkeypatch, keep_copies):
    folder, info, _ = case
    repo = Path(info["common"])
    info["held"] = ["--glob=refs/remotes/nonexistent/*"]
    write_manifest(folder, info)
    state = folder.parents[1]
    before, source = snapshot(state), snapshot(repo)
    commands = []
    real = rg.run

    def record(args, **kwargs):
        if kwargs.get("git_dir") == repo:
            assert args[0] in {"rev-parse", "config", "rev-list", "ls-tree", "bundle"}
        if args[:2] == ("bundle", "create"):
            commands.append(kwargs["config"])
        return real(args, **kwargs)

    monkeypatch.setattr(rg, "run", record)
    result = examine(folder)
    assert result["verdict"] == "pass", result
    assert commands == [("pack.useSparse=false", "pack.useBitmaps=false")]
    assert result["manifest_held_args"] == 1
    assert "held_disagrees" not in result
    assert result["old_private_bytes"] == "unknown" or result["old_private_bytes"] >= 0
    assert result["new_bytes"] < result["old_bytes"]
    assert result["commits_compared"] == 3
    out = state.parent / "copies"
    old, new = out / "old.bundle", out / "new.bundle"
    assert old.read_bytes() == (folder / rb.BUNDLE).read_bytes()
    assert pack_count(old) > pack_count(new) == result["needed"]
    groups = result["old_pack"]
    assert groups["prerequisite"]["count"] >= 5
    assert groups["unexplained"] == {"count": 0, "bytes": 0}
    assert sum(v["bytes"] for v in groups.values()) == old.stat().st_size - rg._pack_offset(old) - 12 - 20
    assert snapshot(state) == before
    assert snapshot(repo) == source
    assert sorted(out.iterdir()) == [new, old]


def test_already_small(prerequisite_repo):
    folder, *_ = archive(prerequisite_repo, sparse=False)
    result = examine(folder)
    assert result["verdict"] == "no-gain", result
    assert result["new_bytes"] == result["old_bytes"]
    assert result["checks"]["restore"] == "pass"


def test_merge_tag_two_prerequisites_and_empty_commit(prerequisite_repo, keep_copies):
    folder, info, _ = archive(prerequisite_repo, extra=True)
    result = examine(folder)
    assert result["verdict"] == "pass", result
    assert result["commits_compared"] == 3
    assert result["manifest_held_args"] == 2
    new = prerequisite_repo.parent / "copies/new.bundle"
    header = rb.header(new, "sha1")
    assert header.heads == info["bundle_heads"]
    assert len(header.prerequisites) == 2
    assert info["bundle_heads"]["refs/tags/synthetic"] in rb.reachable(Path(info["common"]), header.heads.values())


def test_sha256(prerequisite_repo):
    # Use the same nested content under the other Git object format.
    repo = prerequisite_repo.parent / "sha256"
    git(repo.parent, "init", "--quiet", "--object-format=sha256", str(repo))
    (repo / "pkg/sub").mkdir(parents=True)
    for path in (prerequisite_repo / "pkg/sub").iterdir():
        (repo / "pkg/sub" / path.name).write_bytes(path.read_bytes())
    git(repo, "add", "pkg")
    git(repo, "commit", "-qm", "base")
    folder, info, _ = archive(repo)
    assert len(info["anchor"]) == 64
    result = examine(folder)
    assert result["verdict"] == "pass", result


def omit_object(monkeypatch, common, missing):
    def broken(packer, new, old):
        heads = rb.reachable(common, old.heads.values())
        assert missing in heads
        carried = heads - rb.reachable(common, old.prerequisites) - {missing}
        original = new.with_name("old.bundle")
        pack = rb.run(packer, "pack-objects", "--stdout", stdin=rb.lines(sorted(carried)))
        new.write_bytes(original.read_bytes()[:rg._pack_offset(original)] + pack)

    monkeypatch.setattr(rb, "create", broken)


@pytest.mark.parametrize("only", ["complete", "drops", "restore"])
def test_ancestor_only_drop_fails(reverted, only, monkeypatch):
    folder, info, objects = reverted
    common = Path(info["common"])
    assert objects["blob"] == git(common, "rev-parse", "HEAD^:pkg/sub/f0")
    omit_object(monkeypatch, common, objects["blob"])
    for check in ("complete", "drops", "restore"):
        if check != only:
            monkeypatch.setattr(rb, "restore" if check == "restore" else "check_" + check, lambda *_: None)
    result = examine(folder)
    assert result["verdict"] == "keep-old", result
    assert {name for name, value in result["checks"].items() if value != "pass"} == {only}, result
    if only == "drops":
        assert result["reason"] == "ancestor-only-drop"
        assert result["old_pack"]["ancestor-only"]["count"] == 1
        assert result["old_pack"]["ancestor-only"]["bytes"] > 0
    elif only == "complete":
        assert result["reason"] == "missing-needed-objects"
        assert result["missing"] == 1
    else:
        assert result["reason"] in {"restore-fetch-failed", "restore-fsck-failed"}


@pytest.mark.parametrize("kind", ["blob", "tree", "commit"])
@pytest.mark.parametrize("only", ["complete", "restore"])
def test_missing_object_even_when_source_has_it(case, kind, only, monkeypatch):
    folder, info, objects = case
    common = Path(info["common"])
    assert git(common, "cat-file", "-t", objects[kind]) == kind
    omit_object(monkeypatch, common, objects[kind])
    # Isolate each independent line of defence, including the old-pack check.
    monkeypatch.setattr(rb, "check_drops", lambda *_: None)
    monkeypatch.setattr(rb, "restore" if only == "complete" else "check_complete", lambda *_: None)
    result = examine(folder)
    assert result["checks"]["verify"] == "pass", result
    assert {name for name, value in result["checks"].items() if value != "pass"} == {only}, result
    assert result["verdict"] == "keep-old"
    if only == "complete":
        assert result["missing"] == 1


def test_thin_delta_base_is_not_carried(prerequisite_repo, tmp_path):
    repo = prerequisite_repo
    common = repo / ".git"
    content = b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(512))
    (repo / "large").write_bytes(content)
    git(repo, "add", "large")
    git(repo, "commit", "-qm", "delta base")
    base = git(repo, "rev-parse", "HEAD:large")
    (repo / "large").write_bytes(content + b"changed")
    git(repo, "commit", "-qam", "delta")
    path = tmp_path / "thin.bundle"
    git(repo, "bundle", "create", str(path), "HEAD", "^HEAD~")
    with rb.bare(tmp_path, "sha1", common) as probe:
        packed = rb.index_pack(probe, path, "sha1")
        (index,) = (probe / "objects/pack").glob("*.idx")
        rows = rb.run(probe, "show-index", stdin=index.read_bytes()).decode().splitlines()
    assert base in {line.split()[1] for line in rows}
    assert base not in packed
    assert len(rows) > len(packed) == pack_count(path)


@pytest.mark.parametrize("reason", [
    "missing-source", "unreadable-source", "partial-clone", "shallow-source",
    "borrowed-source", "missing-prerequisite", "offloaded", "locked",
    "manifest-hash-mismatch", "manifest-heads-mismatch",
])
def test_refusals(case, reason):
    folder, info, _ = case
    repo = Path(info["common"])
    if reason == "missing-source":
        info["common"] = str(repo.parent / "nonexistent")
    elif reason == "unreadable-source":
        (repo / "config").write_text("[invalid")
    elif reason == "partial-clone":
        git(repo, "config", "remote.origin.promisor", "true")
    elif reason == "shallow-source":
        (repo / "shallow").write_bytes(rb.lines(info["held"]))
    elif reason == "borrowed-source":
        (repo / "objects/info/alternates").touch()
    elif reason == "missing-prerequisite":
        path = folder / rb.BUNDLE
        path.write_bytes(path.read_bytes().replace(info["held"][0].encode(), b"1" * 40, 1))
    elif reason == "offloaded":
        (folder / "offload.json").write_text("{}")
    elif reason == "locked":
        (folder.parent / f".lock.{JOB}").touch()
    elif reason == "manifest-heads-mismatch":
        info["bundle_heads"] = {}
    write_manifest(folder, info)
    if reason == "manifest-hash-mismatch":
        with (folder / "manifest.json").open("ab") as stream:
            stream.write(b" ")
    before = snapshot(folder.parents[1])
    result = examine(folder)
    assert result["verdict"] == "keep-old"
    assert result["reason"] == reason
    assert not list((folder.parents[2] / "copies").iterdir())
    assert snapshot(folder.parents[1]) == before


def test_size_skip_runs_other_checks(case):
    folder, _, _ = case
    result = examine(folder, restore_limit=0)
    assert result["verdict"] == "keep-old"
    assert result["reason"] == "restore-skipped-size"
    assert result["closure_bytes"] > 0
    assert result["peak_bytes"] == 3 * result["old_bytes"]
    assert result["checks"] == {**dict.fromkeys(rb.REQUIRED, "pass"), "restore": "restore-skipped-size"}


def test_verify_raises(case, monkeypatch):
    def error(*args, **kwargs):
        raise RuntimeError("confidential")

    monkeypatch.setattr(rg, "verify_bundle", error)
    result = examine(case[0])
    assert result["verdict"] == "keep-old"
    assert result["reason"] == "verify-error-RuntimeError"
    assert result["checks"]["restore"] == "pass"
    assert "confidential" not in json.dumps(result)


@pytest.mark.parametrize("which", ["heads", "prerequisites"])
def test_header_mismatch(case, monkeypatch, which):
    folder, info, _ = case
    real = rb.create

    def change(repo, new, old):
        real(repo, new, old)
        offset = rg._pack_offset(new)
        data = new.read_bytes()
        header = data[:offset]
        if which == "heads":
            header = header[:-1] + (info["anchor"] + " refs/extra\n\n").encode()
        else:
            header = b"".join(row for row in header.splitlines(True) if not row.startswith(b"-"))
        new.write_bytes(header + data[offset:])

    monkeypatch.setattr(rb, "create", change)
    result = examine(folder)
    assert result["verdict"] == "keep-old"
    assert result["checks"][which] == f"{which}-mismatch"


def test_unexplained_drop(case):
    folder, info, _ = case
    repo = Path(info["common"])
    path = folder / rb.BUNDLE
    orphan = rb.run(repo, "hash-object", "-w", "--stdin", stdin=b"orphan").decode().strip()
    carried = rb.reachable(repo, info["bundle_heads"].values()) | {orphan}
    data = rb.run(repo, "pack-objects", "--stdout", stdin=rb.lines(carried))
    path.write_bytes(path.read_bytes()[:rg._pack_offset(path)] + data)
    info["bundle_bytes"] = path.stat().st_size
    write_manifest(folder, info)
    result = examine(folder)
    assert result["verdict"] == "keep-old"
    assert result["reason"] == "unexplained-drop"
    assert result["old_pack"]["unexplained"]["count"] == 1
    assert result["old_pack"]["unexplained"]["bytes"] > 0
    assert result["checks"]["complete"] == result["checks"]["restore"] == "pass"


@pytest.mark.parametrize("which", ["sha256", "mtime", "size", "manifest", "stub", "lock"])
def test_race_detected(case, monkeypatch, which):
    folder, info, _ = case
    real = rb.audit

    def concurrent_change(*args):
        real(*args)
        path = folder / rb.BUNDLE
        st = path.stat()
        if which == "manifest":
            write_manifest(folder, {**info, "held": []})
        elif which == "stub":
            (folder / "offload.json").write_text("{}")
        elif which == "lock":
            (folder.parent / f".lock.{JOB}").touch()
        elif which == "mtime":
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        else:
            data = path.read_bytes()
            path.write_bytes(b"!" + (data[1:] if which == "sha256" else data))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    monkeypatch.setattr(rb, "audit", concurrent_change)
    result = examine(folder)
    assert result["verdict"] == "keep-old"
    assert result["checks"]["untouched"] == {"stub": "offloaded", "lock": "locked"}.get(which, "archive-changed")


@pytest.mark.parametrize("command", ["ls-tree", "fsck"])
def test_restore_checks_every_commit_and_connectivity(case, monkeypatch, command):
    folder, info, objects = case
    common = Path(info["common"])
    real = rb.run

    def damage(repo, *args, **kwargs):
        data = real(repo, *args, **kwargs)
        if repo != common and args[0] == command:
            if command == "fsck":
                raise rg.GitError("broken connectivity")
            if args[-1] == objects["commit"]:
                return b"unexpected tree"
        return data

    monkeypatch.setattr(rb, "run", damage)
    result = examine(folder)
    assert result["verdict"] == "keep-old"
    assert result["checks"]["restore"] != "pass"
    assert result["checks"]["complete"] == "pass"


def inputs(folder, jobs=(JOB,)):
    root = folder.parents[1]
    listing = root.parent / "jobs"
    listing.write_text("\n".join(jobs))
    return root, listing, root.parent / "out"


def test_result_pins_both_bundles(case, monkeypatch):
    folder, _, _ = case
    root, jobs, out = inputs(folder)
    copies = {}
    remove = rb.remove_copies

    def capture(target, result):
        for name in ("old", "new"):
            copies[name] = (target / f"{name}.bundle").read_bytes()
        remove(target, result)

    monkeypatch.setattr(rb, "remove_copies", capture)
    assert rb.canary(root, jobs, out)["passed"] == 1
    result = json.loads((out / JOB / "result.json").read_bytes())
    assert copies["old"] == (folder / rb.BUNDLE).read_bytes()
    for name, data in copies.items():
        assert result[f"{name}_sha256"] == hashlib.sha256(data).hexdigest()
        assert result[f"{name}_bytes"] == len(data)
        assert not (out / JOB / f"{name}.bundle").exists()


def test_dry_estimate_and_projected_floor(case, monkeypatch):
    folder, info, _ = case
    root, jobs, out = inputs(folder)
    size = rb.closure_size(Path(info["common"]), info["held"])
    old = info["bundle_bytes"]
    expected = 3 * old + size
    assert rb.canary(root, jobs, out, dry=True)["peak_bytes"] == expected
    assert rb.canary(root, jobs, out, dry=True, restore_limit=size - 1)["peak_bytes"] == 3 * old
    skipped = rb.canary(root, jobs, out, dry=True, restore_limit=size - 1)["jobs"][0]
    assert skipped["restore_skipped"] is True and skipped["closure_bytes"] == size
    kept = rb.canary(root, jobs, out, dry=True)["jobs"][0]
    assert kept["restore_skipped"] is False and kept["closure_bytes"] == size
    assert not out.exists()
    monkeypatch.setattr(rb, "free_bytes", lambda _: rb.FLOOR + expected - 1)
    result = rb.canary(root, jobs, out)
    assert result["stopped"]
    assert json.loads((out / JOB / "result.json").read_bytes())["reason"] == "low-space"
    assert not (out / JOB / "old.bundle").exists()


def test_start_and_between_space_checks(case, monkeypatch):
    root, jobs, out = inputs(case[0], (JOB, "nonexistent-second"))
    monkeypatch.setattr(rb, "free_bytes", lambda _: rb.FLOOR - 1)
    with pytest.raises(rb.Refusal, match="low-space"):
        rb.canary(root, jobs, out)
    assert not out.exists()
    monkeypatch.setattr(rb, "free_bytes", lambda _: rb.FLOOR - 1 if (out / JOB / "result.json").exists()
                        else rb.FLOOR + 1_000_000)
    result = rb.canary(root, jobs, out)
    assert result["processed"] == 1 and result["stopped"]
    assert not (out / "nonexistent-second").exists()


@pytest.mark.parametrize("count, verdict", [(2, "inconclusive"), (3, "complete")])
def test_canary_counts_and_cleanup(prerequisite_repo, count, verdict, monkeypatch):
    names = [f"{JOB}-{i}" for i in range(count)]
    for job in names:
        folder, _, _ = archive(prerequisite_repo, job=job)
    root, jobs, out = inputs(folder, names)
    before = snapshot(root)
    real = rb.examine

    def checked(*args, **kwargs):
        assert not list(out.glob("*/*/"))
        return real(*args, **kwargs)

    monkeypatch.setattr(rb, "examine", checked)
    result = rb.canary(root, jobs, out)
    assert result["verdict"] == verdict
    assert result["restored"] == count
    assert result["passed"] == count
    assert snapshot(root) == before
    for job in names:
        # The copies go as each job ends; only the result stays.
        assert {p.name for p in (out / job).iterdir()} == {"result.json"}
        assert json.loads((out / job / "result.json").read_bytes())["verdict"] == "pass"
    with pytest.raises(rb.Refusal, match="output-exists"):
        rb.canary(root, jobs, out)


def test_killed_after_copy(case):
    folder, info, _ = case
    root, jobs, out = inputs(folder)
    before, source = snapshot(root), snapshot(Path(info["common"]))
    code = """
import os, signal, sys
from pathlib import Path
from tools import rebundle_archive as rb
def kill(*args):
    os.kill(os.getpid(), signal.SIGKILL)
rb.create = kill
rb.free_bytes = lambda _: 100_000_000_000
rb.canary(*map(Path, sys.argv[1:]))
"""
    proc = subprocess.run([sys.executable, "-B", "-c", code, root, jobs, out],
                          cwd=Path(__file__).resolve().parents[2], timeout=120)
    assert proc.returncode == -signal.SIGKILL
    assert (out / JOB / "old.bundle").read_bytes() == (folder / rb.BUNDLE).read_bytes()
    assert snapshot(root) == before
    assert snapshot(Path(info["common"])) == source


def test_unsafe_inputs(case):
    folder = case[0]
    root, jobs, out = inputs(folder)
    link = root.parent / "link"
    link.symlink_to(root)
    with pytest.raises(rb.Refusal, match="output-in-state"):
        rb.canary(root, jobs, link / "out")
    for ids in (["../bad"], [JOB, JOB], [], [str(i) for i in range(11)]):
        jobs.write_text(json.dumps(ids))
        with pytest.raises(rb.Refusal):
            rb.canary(root, jobs, out)
    assert not out.exists()
    assert not (root / "out").exists()


def test_plan_summary_only_and_cli(case, monkeypatch, capsys):
    folder, info, _ = case
    root, jobs, out = inputs(folder)
    jobs.unlink()
    summary = json.loads((folder / "summary.json").read_bytes())
    for name, size in [("nonexistent-small", 1), ("nonexistent-empty", 0)]:
        other = folder.parent / name
        other.mkdir()
        (other / "summary.json").write_text(json.dumps({**summary, "bundle_bytes": size}))
    none = root.parent / "exclude-none.txt"
    none.write_text("")
    before = snapshot(root)

    def only_summary(path, *args, **kwargs):
        assert path.name == "summary.json" or path == none
        return read(path, *args, **kwargs)

    read = rb.rfs.read_regular
    with monkeypatch.context() as guard:
        guard.setattr(rb.rfs, "read_regular", only_summary)
        original = Path.open
        guard.setattr(Path, "open", lambda *_a, **_kw: pytest.fail("unexpected open")
                      if _a[0] != jobs else original(*_a, **_kw))
        assert rb.main(["plan", "--root", str(root), "--limit", "1", "--out", str(jobs),
                        "--exclude", str(none)]) == 0
    totals = json.loads(capsys.readouterr().out)
    assert totals == {"candidates": 2, "bundle_bytes": info["bundle_bytes"] + 1,
                      "selected": 1, "selected_bytes": info["bundle_bytes"], "skipped": 1, "excluded": 0}
    assert json.loads(jobs.read_bytes()) == [{"job_id": JOB, "bundle_bytes": info["bundle_bytes"],
                                            "created_at": summary["created_at"]}]
    args = ["canary", "--root", str(root), "--jobs", str(jobs), "--out", str(out)]
    assert rb.main([*args, "--dry"]) == 0
    assert json.loads(capsys.readouterr().out)["peak_bytes"] > 3 * info["bundle_bytes"]
    assert not out.exists()
    assert rb.main([*args, "--restore-limit-mb", "0"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == "inconclusive"
    assert result["restored"] == 0
    assert json.loads((out / JOB / "result.json").read_bytes())["reason"] == "restore-skipped-size"
    assert snapshot(root) == before


def test_plan_needs_an_exclude_list(case, capsys):
    root, jobs, out = inputs(case[0])
    with pytest.raises(SystemExit):
        rb.main(["plan", "--root", str(root), "--out", str(jobs)])
    capsys.readouterr()


def test_plan_reads_nothing_of_excluded_or_held_jobs(case, monkeypatch, capsys):
    folder, info, _ = case
    root, jobs, out = inputs(folder)
    jobs.unlink()
    for name in ("nonexistent-listed", "nonexistent-D4315-card"):
        other = folder.parent / name
        other.mkdir()
        (other / "summary.json").write_text("{}")
    exclude = root.parent / "exclude.json"
    exclude.write_text(json.dumps(["NONEXISTENT-LISTED"]))
    read = rb.rfs.read_regular

    def guarded(path, *args, **kwargs):
        assert "listed" not in str(path) and "d4315" not in str(path).casefold(), path
        return read(path, *args, **kwargs)

    monkeypatch.setattr(rb.rfs, "read_regular", guarded)
    assert rb.main(["plan", "--root", str(root), "--out", str(jobs), "--exclude", str(exclude)]) == 0
    totals = json.loads(capsys.readouterr().out)
    assert totals["excluded"] == 2 and totals["candidates"] == 1 and totals["skipped"] == 0
    assert [row["job_id"] for row in json.loads(jobs.read_bytes())] == [JOB]


@pytest.mark.parametrize("listed, held", [(True, False), (False, True)])
def test_canary_refuses_excluded_and_held_jobs(case, monkeypatch, listed, held):
    folder, _, _ = case
    root, jobs, out = inputs(folder)
    job = "job-nonexistent-d4315" if held else JOB
    jobs.write_text(json.dumps([job]))
    exclude = {JOB.casefold()} if listed else frozenset()
    monkeypatch.setattr(rb, "examine", lambda *_a, **_kw: pytest.fail("examined an excluded job"))
    with pytest.raises(rb.Refusal, match="excluded-job"):
        rb.canary(root, jobs, out, exclude=exclude)
    assert not (out / job).exists()


def test_floor_default_and_option(case, monkeypatch, capsys):
    assert rb.FLOOR == 57_000_000_000
    assert rb.MIN_FLOOR == 35_000_000_000
    monkeypatch.setattr(rb, "FLOOR", rb.FLOOR)   # main() sets the global; restore it after this test
    root, jobs, out = inputs(case[0])
    monkeypatch.setattr(rb, "free_bytes", lambda _: 60_000_000_000)
    args = ["canary", "--root", str(root), "--jobs", str(jobs), "--out", str(out), "--dry"]
    assert rb.main([*args, "--floor-gb", "61"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "low-space"}
    for bad in ("34.9", "nan", "inf", "-inf"):
        assert rb.main([*args, f"--floor-gb={bad}"]) == 1
        assert json.loads(capsys.readouterr().out) == {"error": "invalid-floor"}
    monkeypatch.setattr(rb, "free_bytes", lambda _: 38_000_000_000)
    assert rb.main([*args, "--floor-gb", "35"]) == 0       # the lowest floor allowed: emergency stop floor
    capsys.readouterr()
    monkeypatch.setattr(rb, "free_bytes", lambda _: 37_900_000_000)
    assert rb.main([*args, "--floor-gb", "38"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "low-space"}
    monkeypatch.setattr(rb, "free_bytes", lambda _: 42_000_000_000)
    assert rb.main([*args, "--floor-gb", "38"]) == 0       # runtime canary floor at 38.0 GB
    capsys.readouterr()
    rb.FLOOR = 57_000_000_000
    monkeypatch.setattr(rb, "free_bytes", lambda _: 56_900_000_000)
    assert rb.main(args) == 1                               # the default floor, 57.0, refuses 56.9 free
    assert json.loads(capsys.readouterr().out) == {"error": "low-space"}
    rb.FLOOR = 57_000_000_000
    monkeypatch.setattr(rb, "free_bytes", lambda _: 60_000_000_000)
    assert rb.main(args) == 0
    capsys.readouterr()
    assert rb.FLOOR == 57_000_000_000


# Written out, not read from rb.REQUIRED: a shrunken set must not shrink this test with it.
EVERY_CHECK = ["heads", "prerequisites", "complete", "drops", "verify", "restore", "smaller", "inventory", "untouched"]


def test_required_checks_are_the_full_set():
    assert rb.REQUIRED == set(EVERY_CHECK)


@pytest.mark.parametrize("name", EVERY_CHECK)
def test_a_check_that_never_ran_keeps_the_old_bundle(case, name, monkeypatch):
    """No current path skips a check silently; REQUIRED is the guard against a future one that does."""
    folder, _, _ = case
    real = rb.inspect

    def without(folder, out, result, restore_limit, dry):
        try:
            real(folder, out, result, restore_limit, dry)
        finally:
            result["checks"].pop(name, None)

    monkeypatch.setattr(rb, "inspect", without)
    result = examine(folder)
    assert name not in result["checks"], result
    assert result["verdict"] == "keep-old", result
    assert result["reason"] == "incomplete-checks", result


def test_restored_heads_must_match_the_old_heads(case, monkeypatch):
    """The fetch writes the bundle's heads into fresh refs; a mismatch there must refuse, even when every other check passes."""
    folder, _, _ = case
    real = rb.run
    lied = []

    def lying(repo, *args, **kwargs):
        out = real(repo, *args, **kwargs)
        if args[:1] == ("for-each-ref",) and "refs/restored" in args and out.strip():
            ref, oid = out.decode().splitlines()[0].split()
            out = out.replace(oid.encode(), ("0" * len(oid)).encode(), 1)
            lied.append(ref)
        return out

    monkeypatch.setattr(rb, "run", lying)
    result = examine(folder)
    assert lied, "the restore's ref listing never ran"
    assert result["checks"]["restore"] == "restore-heads", result
    assert result["verdict"] == "keep-old", result


def test_dry_run_reports_every_job(prerequisite_repo):
    good, _, _ = archive(prerequisite_repo, job=f"{JOB}-a")
    bad, info, _ = archive(prerequisite_repo, job=f"{JOB}-b")
    write_manifest(bad, {**info, "common": str(prerequisite_repo.parent / "gone" / ".git")})
    root, jobs, out = inputs(good, [f"{JOB}-a", f"{JOB}-b"])
    result = rb.canary(root, jobs, out, dry=True)
    rows = {row["job_id"]: row for row in result["jobs"]}
    assert rows[f"{JOB}-a"]["verdict"] == "dry" and rows[f"{JOB}-a"]["peak_bytes"] == result["peak_bytes"] > 0
    assert rows[f"{JOB}-b"] == {"job_id": f"{JOB}-b", "verdict": "keep-old", "reason": "missing-source",
                                "peak_bytes": None, "closure_bytes": None, "restore_skipped": None}
    assert rows[f"{JOB}-a"]["restore_skipped"] is False and rows[f"{JOB}-a"]["closure_bytes"] >= 0
    assert result["processed"] == 2 and not out.exists()


def test_heads_gone_from_the_source_refuse_before_any_copy(case):
    folder, info, _ = case
    common = Path(info["common"])
    anchor, ref = info["anchor"], info["anchor_ref"]
    rg.run(["update-ref", "-d", ref], git_dir=common)
    git(common.parent, "reflog", "expire", "--expire=now", "--all")
    git(common.parent, "gc", "--prune=now", "--quiet")
    with pytest.raises(Exception):
        rg.run(["cat-file", "-e", anchor], git_dir=common)
    out = folder.parents[2] / "copies"
    out.mkdir()
    dry = rb.examine(folder, out, dry=True)
    assert dry["reason"] == "heads-not-in-source" and dry["heads_missing"] == 1 and dry["peak_bytes"] > 0
    result = rb.examine(folder, out)
    assert result["verdict"] == "keep-old" and result["reason"] == "heads-not-in-source"
    assert result["checks"] == {} and list(out.iterdir()) == []


def test_copies_go_when_a_check_fails(case, monkeypatch):
    def refuse(*args):
        raise rb.Refusal("unexplained-drop")
    monkeypatch.setattr(rb, "check_drops", refuse)
    folder = case[0]
    out = folder.parents[2] / "copies"
    out.mkdir()
    result = rb.examine(folder, out)
    assert result["verdict"] == "keep-old" and result["checks"]["drops"] == "unexplained-drop"
    assert result["checks"]["untouched"] == "pass" and list(out.iterdir()) == []
    assert "copies_left" not in result


@pytest.mark.parametrize("command", [
    ("config", "rebundle.test", "written"),
    ("update-ref", "refs/heads/rebundle-guard-test", "HEAD"),
    ("gc", "--auto"),
    ("repack", "-d"),
])
def test_guard_allows_only_config_reads_on_the_source(case, monkeypatch, command):
    folder, info, _ = case
    common = Path(info["common"])
    real = rb.git.partial_clone

    def writes(repo, *args, **kwargs):
        rb.run(repo, *command)
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(rb.git, "partial_clone", writes)
    result = examine(folder)
    assert result["verdict"] == "keep-old" and result["reason"] == "unsafe-source-command"
    if command[0] == "config":
        with pytest.raises(Exception):
            rg.run(["config", "--get", "rebundle.test"], git_dir=common)
    if command[0] == "update-ref":
        with pytest.raises(Exception):
            rg.run(["rev-parse", "--verify", "--quiet", "refs/heads/rebundle-guard-test"], git_dir=common)


def test_a_copy_that_differs_from_the_bundle_is_refused(case, monkeypatch):
    folder, _, _ = case
    real = rb.shutil.copyfileobj

    def altered(src, dest, *args, **kwargs):
        real(src, dest, *args, **kwargs)
        dest.write(b"x")

    monkeypatch.setattr(rb.shutil, "copyfileobj", altered)
    result = examine(folder)
    assert result["verdict"] == "keep-old" and result["reason"] == "copy-mismatch"
    assert result["checks"]["untouched"] == "pass"
