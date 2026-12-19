"""Audit archive bundles on copies only. Run with python -m tools.rebundle_archive.

plan writes a JSON candidate list, largest first. canary accepts that list
(limit it to ten), a JSON array of job ids, or one id per line. Use --dry
for a space estimate. Each non-dry job gets its own new output directory.

plan needs --exclude: job ids it must not read (a JSON array or one per line;
the file may be empty). canary refuses any job on an --exclude list. Both
always exclude a job id containing "d4315" (an evidence hold). The disk floor
is --floor-gb decimal GB (default 57.0; at least 35.0, the emergency stop floor)
plus each job's projected peak.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import stat
import struct
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from subfleet import retention_fs as rfs
from subfleet import retention_git as git
from subfleet.retention_delete_guard import ISOLATED_CONFIG

FLOOR = 57_000_000_000
MIN_FLOOR = 35_000_000_000
HELD = ("d4315",)
RESTORE_LIMIT = 200_000_000
TIMEOUT = 600
BUNDLE = "commits.bundle"
# retention_git.run also disables hooks, fsmonitor, prompts, lazy fetches,
# optional locks, replace refs, gc and maintenance, and clears Git locations.
OFFLINE = {**ISOLATED_CONFIG, "GIT_ALLOW_PROTOCOL": "file"}
# The only config forms the guard lets reach a source repository: reads.
READ_CONFIG = {"--get", "--get-all", "--get-regexp", "--list", "-l"}


class Refusal(Exception):
    """A fixed diagnostic safe to put into a result."""


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def run(repo, *args, **kwargs):
    return git.run(args, git_dir=repo, cwd=repo, timeout=TIMEOUT, **kwargs).stdout


@contextmanager
def bare(parent, fmt, borrow=None):
    with tempfile.TemporaryDirectory(dir=parent) as name:
        repo = Path(name)
        run(None, "init", "--bare", "--quiet", f"--object-format={fmt}", name)
        if borrow:
            (repo / "objects/info/alternates").write_text(str(borrow / "objects") + "\n")
        yield repo


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def available(folder):
    require(not present(folder.parent / (".lock." + folder.name)), "locked")
    require(stat.S_ISDIR(folder.lstat().st_mode), "invalid-archive")
    require(not present(folder / "offload.json"), "offloaded")


def private_bytes(path):
    # retention_fs.private_bytes falls back to allocated blocks, which can
    # include storage shared with another file. Only accept the kernel value.
    if rfs._getattrlistat is not None:
        request = rfs._AttrList(rfs._ATTR_BIT_MAP_COUNT, 0, 0, 0, 0, 0, rfs._ATTR_CMNEXT_PRIVATESIZE)
        buf = ctypes.create_string_buffer(32)
        flags = rfs._FSOPT_NOFOLLOW | rfs._FSOPT_ATTR_CMN_EXTENDED
        try:
            fd = os.open(path.parent, rfs.O_DIR)
            try:
                status = rfs._getattrlistat(fd, os.fsencode(path.name), ctypes.byref(request),
                                            buf, len(buf), flags)
            finally:
                os.close(fd)
            length, value = struct.unpack_from("=Iq", buf)
            if status == 0 and length >= 12 and value >= 0:
                return value
        except OSError:
            pass
    return "unknown"


@dataclass(frozen=True)
class Snapshot:
    summary: str
    manifest: str
    sha256: str
    size: int
    mtime_ns: int


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(folder):
    available(folder)
    summary = rfs.read_regular(folder / "summary.json", limit=1 << 20)
    data = rfs.read_regular(folder / "manifest.json")
    manifest_hash = hashlib.sha256(data).hexdigest()
    require(json.loads(summary).get("manifest_sha256") == manifest_hash, "manifest-hash-mismatch")
    bundle = folder / BUNDLE
    st = bundle.lstat()
    require(stat.S_ISREG(st.st_mode), "invalid-bundle")
    snap = Snapshot(hashlib.sha256(summary).hexdigest(), manifest_hash, digest(bundle),
                    st.st_size, st.st_mtime_ns)
    return snap, json.loads(data)["git"]


def check_unchanged(folder, before):
    after, _ = snapshot(folder)
    require(after == before, "archive-changed")
    available(folder)


def source(info):
    common = info.get("common")
    require(common and Path(common).is_absolute(), "missing-source")
    repo = Path(common)
    try:
        require(present(repo), "missing-source")
        require((repo / "objects").is_dir() and not present(repo / "commondir"), "unreadable-source")
        require("\n" not in common and "\r" not in common, "unreadable-source")
        require(not present(repo / "shallow"), "shallow-source")
        require(not present(repo / "objects/info/alternates"), "borrowed-source")
        require(not present(repo / "info/grafts"), "grafted-source")
        fmt = git.object_format(repo)
        packs = repo / "objects/pack"
        require(not git.partial_clone(repo) and
                not (present(packs) and any(p.suffix == ".promisor" for p in packs.iterdir())),
                "partial-clone")
    except (OSError, git.GitError) as exc:
        raise Refusal("unreadable-source") from exc
    require(fmt == info.get("object_format", fmt), "object-format-mismatch")
    return repo, fmt


@dataclass(frozen=True)
class Header:
    heads: dict[str, str]
    prerequisites: set[str]


def header(path, fmt):
    heads, prerequisites = {}, set()
    width = hashlib.new(fmt).digest_size * 2
    with path.open("rb") as stream:
        require(stream.readline() in (b"# v2 git bundle\n", b"# v3 git bundle\n"), "invalid-header")
        while (line := stream.readline()) != b"\n":
            if line == f"@object-format={fmt}\n".encode():
                continue
            token, space, name = line.rstrip(b"\n").partition(b" ")
            oid = token.removeprefix(b"-").decode("ascii")
            require(len(oid) == width and re.fullmatch("[0-9a-f]+", oid), "invalid-header")
            if token.startswith(b"-"):
                prerequisites.add(oid)
            else:
                ref = os.fsdecode(name)
                require(space and ref.startswith("refs/") and ref not in heads, "invalid-head")
                heads[ref] = oid
    require(heads, "missing-heads")
    return Header(heads, prerequisites)


def lines(items):
    return b"".join(os.fsencode(item) + b"\n" for item in items)


def remove_copies(out, result):
    """The copies are only for the checks; give the space back as each job ends."""
    for name in ("old.bundle", "new.bundle"):
        try:
            (out / name).unlink(missing_ok=True)
        except OSError:
            result["copies_left"] = True


def heads_missing(repo, heads):
    """Count heads the source no longer has. Every walk of the heads runs in the source."""
    missing = 0
    for oid in heads:
        try:
            run(repo, "rev-parse", "--verify", "--quiet", f"{oid}^{{object}}")
        except git.GitError:
            missing += 1
    return missing


def closure_size(repo, prerequisites):
    if not prerequisites:
        return 0
    try:
        size = int(run(repo, "rev-list", "--objects", "--disk-usage", "--stdin",
                       stdin=lines(prerequisites)))
        require(size > 0, "missing-prerequisite")
        return size
    except git.GitError as exc:
        raise Refusal("missing-prerequisite") from exc


def reachable(repo, tips, *, walk=True):
    if not tips:
        return set()
    options = () if walk else ("--no-walk",)
    data = run(repo, "rev-list", "--objects", "--no-object-names", *options, "--stdin", stdin=lines(tips))
    objects = set(data.decode("ascii").splitlines())
    require(set(tips) <= objects, "incomplete-walk")
    return objects


def added_commits(repo, old):
    revisions = [*old.heads.values(), *("^" + oid for oid in old.prerequisites)]
    return run(repo, "rev-list", "--stdin", stdin=lines(revisions)).decode("ascii").splitlines()


def index_pack(repo, bundle, fmt):
    """Return oid -> encoded bytes in the original pack, excluding appended bases."""
    offset = git._pack_offset(bundle)
    end = bundle.stat().st_size - offset - hashlib.new(fmt).digest_size
    # Git inherits the descriptor, so a buffered seek after reading the
    # header could leave the kernel file position beyond the pack start.
    with bundle.open("rb", buffering=0) as stream:
        stream.seek(offset)
        magic, version, count = struct.unpack(">4sII", stream.read(12))
        require(magic == b"PACK" and version in (2, 3), "invalid-pack")
        stream.seek(offset)
        run(repo, "index-pack", "--stdin", "--fix-thin", stdin_file=stream)
    (index,) = (repo / "objects/pack").glob("*.idx")
    with index.open("rb") as stream:
        rows = run(repo, "show-index", f"--object-format={fmt}", stdin_file=stream)
    # --fix-thin rewrites the count and trailer. Its first added base starts
    # exactly where the original checksum began.
    entries = sorted((int(start), oid) for start, oid, *_ in
                     (row.split() for row in rows.decode("ascii").splitlines()) if int(start) < end)
    sizes = {}
    for start, oid in reversed(entries):
        require(12 <= start < end, "invalid-pack-offset")
        sizes[oid] = end - start
        end = start
    require(end == 12 and len(sizes) == count, "pack-count-mismatch")
    return sizes


def create(repo, new, old):
    for ref, oid in old.heads.items():
        run(repo, "update-ref", ref, oid)
    exclude = ["--not", *sorted(old.prerequisites)] if old.prerequisites else []
    # A borrowed bitmap can omit objects or use delta bases that only an
    # ancestor of a prerequisite holds. A shallow receiver lacks that history.
    run(repo, "bundle", "create", str(new), *old.heads, *exclude,
        config=("pack.useSparse=false", "pack.useBitmaps=false"))


def check_complete(repo, old, held, held_tips, packed, result):
    # Include each added commit's entire snapshot and any annotated heads.
    # A depth-one receiver can supply only the prerequisite snapshots.
    tips = set(added_commits(repo, old)) | set(old.heads.values())
    need = reachable(repo, tips, walk=False) - held_tips
    # A negative revision walk can omit shared subtrees at different paths.
    # Walk both closures independently, then take the exact set difference.
    need |= reachable(repo, old.heads.values()) - held
    missing = need - packed.keys()
    result.update(needed=len(need), missing=len(missing))
    require(not missing, "missing-needed-objects")


def check_drops(original, packed, held, held_tips, result):
    dropped = original.keys() - packed.keys()
    groups = {"retained": original.keys() & packed.keys(),
              "prerequisite": dropped & held_tips,
              "ancestor-only": (dropped & held) - held_tips,
              "unexplained": dropped - held}
    result["old_pack"] = {
        name: {"count": len(ids), "bytes": sum(original[oid] for oid in ids)}
        for name, ids in groups.items()
    }
    require(not groups["ancestor-only"], "ancestor-only-drop")
    require(not groups["unexplained"], "unexplained-drop")


def restore(parent, repo, fmt, old, new, result):
    with bare(parent, fmt) as fresh:
        if old.prerequisites:
            # Give the receiver only the objects in the prerequisite snapshots.
            # Passing explicit object IDs keeps pack-objects from walking parents.
            held_tips = reachable(repo, old.prerequisites, walk=False)
            with bare(parent, fmt, repo) as sender:
                run(sender, "pack-objects", str(fresh / "objects/pack/pack"), stdin=lines(held_tips))
            (fresh / "shallow").write_bytes(lines(sorted(old.prerequisites)))
            for i, oid in enumerate(sorted(old.prerequisites)):
                run(fresh, "update-ref", f"refs/base/{i}", oid)
        targets = {f"refs/restored/{i}": oid for i, oid in enumerate(old.heads.values())}
        specs = [f"{ref}:{dest}" for ref, dest in zip(old.heads, targets)]
        try:
            run(fresh, "fetch", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
                "--no-write-fetch-head", str(new), *specs)
        except git.GitError as exc:
            raise Refusal("restore-fetch-failed") from exc
        refs = run(fresh, "for-each-ref", "--format=%(refname) %(objectname)", "refs/restored")
        require(dict(line.split() for line in refs.decode().splitlines()) == targets, "restore-heads")
        try:
            run(fresh, "fsck", "--connectivity-only", "--no-dangling")
        except git.GitError as exc:
            raise Refusal("restore-fsck-failed") from exc
        commits = added_commits(repo, old)
        require(commits, "missing-anchor")
        for commit in commits:
            args = ("ls-tree", "-r", "-t", "--full-tree", "-z", commit)
            require(run(repo, *args) == run(fresh, *args), "restore-tree-mismatch")
        result["commits_compared"] = len(commits)


def check(result, name, function, *args):
    try:
        function(*args)
    except Refusal as exc:
        status = str(exc)
    except Exception as exc:
        # A failed Git command may include confidential paths or subjects.
        status = f"{name}-error-{type(exc).__name__}"
    else:
        status = "pass"
    result["checks"][name] = status


def audit(parent, repo, fmt, old, original, new, result, restore_limit):
    checks = result["checks"]
    actual = header(new, fmt)
    checks["heads"] = "pass" if actual.heads == old.heads else "heads-mismatch"
    checks["prerequisites"] = ("pass" if actual.prerequisites == old.prerequisites
                               else "prerequisites-mismatch")
    checks["smaller"] = "pass" if result["new_bytes"] < result["old_bytes"] else "no-gain"

    def inventory():
        with bare(parent, fmt, repo) as probe:
            packed = index_pack(probe, new, fmt)
        held = reachable(repo, old.prerequisites)
        held_tips = reachable(repo, old.prerequisites, walk=False)
        check(result, "complete", check_complete, repo, old, held, held_tips, packed, result)
        check(result, "drops", check_drops, original, packed, held, held_tips, result)

    check(result, "inventory", inventory)
    check(result, "verify", git.verify_bundle, repo, new, old.heads, fmt, parent / "verify.git")
    if result["closure_bytes"] > restore_limit:
        checks["restore"] = "restore-skipped-size"
    else:
        check(result, "restore", restore, parent, repo, fmt, old, new, result)


def inspect(folder, out, result, restore_limit, dry):
    before, info = snapshot(folder)
    result.update(old_bytes=before.size, old_private_bytes=private_bytes(folder / BUNDLE))
    require(info.get("bundle", BUNDLE) == BUNDLE and info.get("bundle_bytes", before.size) == before.size,
            "manifest-bundle-mismatch")
    repo, fmt = source(info)
    old = header(folder / BUNDLE, fmt)
    require(old.heads == info["bundle_heads"], "manifest-heads-mismatch")
    if info.get("anchor_ref"):
        require(old.heads.get(info["anchor_ref"]) == info["anchor"], "manifest-anchor-mismatch")
    result["manifest_held_args"] = len(info.get("held", []))
    size = closure_size(repo, old.prerequisites)
    result["closure_bytes"] = size
    result["peak_bytes"] = 3 * before.size + (size if size <= restore_limit else 0)
    result["heads_missing"] = heads_missing(repo, old.heads.values())
    require(not result["heads_missing"], "heads-not-in-source")
    if dry:
        return
    require(free_bytes(out) >= FLOOR + result["peak_bytes"], "low-space")
    try:
        copy = out / "old.bundle"
        with (folder / BUNDLE).open("rb") as src, copy.open("xb") as dest:
            shutil.copyfileobj(src, dest)
        old_sha256 = digest(copy)
        require(old_sha256 == before.sha256, "copy-mismatch")
        result.update(old_sha256=old_sha256, old_bytes=copy.stat().st_size)
        new = out / "new.bundle"
        with bare(out, fmt, repo) as packer:
            original = index_pack(packer, copy, fmt)
            create(packer, new, old)
        result.update(new_sha256=digest(new), new_bytes=new.stat().st_size)
        audit(out, repo, fmt, old, original, new, result, restore_limit)
    finally:
        check(result, "untouched", check_unchanged, folder, before)
        remove_copies(out, result)


REQUIRED = {"heads", "prerequisites", "complete", "drops", "verify", "restore", "smaller",
            "inventory", "untouched"}


def examine(folder, out, *, restore_limit=RESTORE_LIMIT, dry=False):
    result = {"job_id": folder.name, "verdict": "keep-old", "checks": {}}

    def guard(args, git_dir, cwd):
        # Outside a freshly created scratch repo, allow only the source
        # queries used here and by retention_git.verify_bundle.
        if args[0] == "init":
            require(Path(args[-1]).parent == out, "unsafe-init")
        elif git_dir is None:
            require(args[:2] == ("bundle", "list-heads") and cwd == out, "unsafe-git")
        elif git_dir.parent != out:
            require(args[0] in {"rev-parse", "rev-list", "ls-tree"}
                    or (args[0] == "config" and READ_CONFIG & set(args[1:]))
                    or args[:2] == ("bundle", "verify"), "unsafe-source-command")

    try:
        # The guard also disables templates for the init inside verify_bundle.
        env = {**OFFLINE, "GIT_CEILING_DIRECTORIES": str(out.parent)}
        with git.command_guard(guard, env=env, cwd=out):
            inspect(folder, out, result, restore_limit, dry)
    except Refusal as exc:
        result["reason"] = str(exc)
    except Exception as exc:
        result["reason"] = f"inspection-error-{type(exc).__name__}"
    else:
        checks = result["checks"]
        if dry:
            result["verdict"] = "dry"
        elif not REQUIRED <= checks.keys():
            result["reason"] = "incomplete-checks"
        else:
            failures = [value for value in checks.values() if value != "pass"]
            if not failures:
                result["verdict"] = "pass"
            elif failures == ["no-gain"]:
                result["verdict"] = "no-gain"
            else:
                result["reason"] = next(value for value in failures if value != "no-gain")
    return result


def free_bytes(path):
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def destination(root, out):
    root = root.resolve(strict=True)
    require(stat.S_ISDIR((root / "archive").lstat().st_mode), "invalid-archive-root")
    out = out.resolve()
    # samefile also covers case-insensitive and Unicode-normalizing volumes.
    for part in (out, *out.parents):
        if present(part):
            require(not part.samefile(root), "output-in-state")
            require(part.name != ".git" and not ((part / "HEAD").is_file() and (part / "objects").is_dir()),
                    "output-in-git-dir")
    return out


def valid_job(job):
    return isinstance(job, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", job)


def id_set(path):
    data = rfs.read_regular(path, limit=4 << 20).decode()
    values = (json.loads(data) if data.lstrip().startswith("[")
              else [line.strip() for line in data.splitlines() if line.strip()])
    ids = {item.get("job_id") if isinstance(item, dict) else item for item in values}
    require(all(map(valid_job, ids)), "invalid-exclude")
    return {job.casefold() for job in ids}


def excluded(job, exclude):
    folded = job.casefold()
    return folded in exclude or any(mark in folded for mark in HELD)


def job_ids(path):
    data = rfs.read_regular(path, limit=1 << 20).decode()
    values = (json.loads(data) if data.lstrip().startswith("[")
              else [line.strip() for line in data.splitlines() if line.strip()])
    jobs = [item.get("job_id") if isinstance(item, dict) else item for item in values]
    require(1 <= len(jobs) <= 10 and all(map(valid_job, jobs)), "invalid-jobs")
    require(len({job.casefold() for job in jobs}) == len(jobs), "duplicate-job")
    return jobs


def write_json(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True, indent=2)
        stream.write("\n")


def canary(root, jobs, out, *, restore_limit=RESTORE_LIMIT, dry=False, exclude=frozenset()):
    out = destination(root, out)
    require(free_bytes(out) >= FLOOR, "low-space")
    selected = job_ids(jobs)
    require(not any(excluded(job, exclude) for job in selected), "excluded-job")
    if not dry:
        require(not any(present(out / job) for job in selected), "output-exists")
    peak = restored = processed = passed = 0
    stopped = False
    rows = []
    for job in selected:
        if free_bytes(out) < FLOOR:
            stopped = True
            break
        target = out / job
        if not dry:
            target.mkdir(mode=0o700, parents=True)
        result = examine(root / "archive" / job, target, restore_limit=restore_limit, dry=dry)
        peak = max(peak, result.get("peak_bytes", 0))
        # One row per job, dry runs included, so a refusal can't drop out of the estimate unseen,
        # and a restore the history limit would skip shows before the run.
        closure = result.get("closure_bytes")
        rows.append({"job_id": job, "verdict": result["verdict"], "reason": result.get("reason"),
                     "peak_bytes": result.get("peak_bytes"), "closure_bytes": closure,
                     "restore_skipped": None if closure is None else closure > restore_limit})
        if not dry:
            write_json(target / "result.json", result)
        processed += 1
        passed += result["verdict"] == "pass"
        restored += result["checks"].get("restore") == "pass"
        if result.get("reason") == "low-space":
            stopped = True
            break
    return {"processed": processed, "restored": restored, "passed": passed, "peak_bytes": peak,
            "stopped": stopped, "jobs": rows,
            "verdict": "dry" if dry else "inconclusive" if restored < 3 or stopped else "complete"}


def plan(root, out, limit=None, *, exclude):
    out = destination(root, out)
    require(limit is None or limit >= 0, "invalid-limit")
    candidates = []
    skipped = left_out = 0
    for folder in (root / "archive").iterdir():
        if not valid_job(folder.name):
            continue
        if excluded(folder.name, exclude):
            left_out += 1
            continue
        try:
            available(folder)
            summary = json.loads(rfs.read_regular(folder / "summary.json", limit=1 << 20))
            size = summary["bundle_bytes"]
            require(type(size) is int and size > 0 and summary["anchor"], "no-bundle")
            candidates.append({"job_id": folder.name, "bundle_bytes": size,
                               "created_at": summary["created_at"]})
        except (OSError, ValueError, KeyError, TypeError, Refusal):
            skipped += 1
    candidates.sort(key=lambda row: (-row["bundle_bytes"], row["job_id"]))
    selected = candidates[:limit]
    write_json(out, selected)
    return {"candidates": len(candidates), "bundle_bytes": sum(row["bundle_bytes"] for row in candidates),
            "selected": len(selected), "selected_bytes": sum(row["bundle_bytes"] for row in selected),
            "skipped": skipped, "excluded": left_out}


def main(argv=None):
    global FLOOR
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("plan")
    trial = commands.add_parser("canary")
    for command in (listing, trial):
        command.add_argument("--root", type=Path, required=True)
        command.add_argument("--out", type=Path, required=True)
    listing.add_argument("--limit", type=int)
    listing.add_argument("--exclude", type=Path, required=True, help="job ids not to read")
    trial.add_argument("--exclude", type=Path, help="job ids to refuse")
    for command in (listing, trial):
        command.add_argument("--floor-gb", type=float, default=FLOOR / 1e9,
                             help="decimal GB that must stay free (default 57; at least 35)")
    trial.add_argument("--jobs", type=Path, required=True)
    trial.add_argument("--dry", action="store_true")
    trial.add_argument("--restore-limit-mb", type=int, default=200, help="decimal MB (default 200)")
    args = parser.parse_args(argv)
    try:
        require(math.isfinite(args.floor_gb) and args.floor_gb * 1e9 >= MIN_FLOOR, "invalid-floor")
        FLOOR = int(args.floor_gb * 1e9)
        exclude = id_set(args.exclude) if args.exclude else frozenset()
        if args.command == "plan":
            result = plan(args.root, args.out, args.limit, exclude=exclude)
        else:
            require(args.restore_limit_mb >= 0, "invalid-restore-limit")
            result = canary(args.root, args.jobs, args.out, dry=args.dry,
                            restore_limit=args.restore_limit_mb * 1_000_000, exclude=exclude)
    except Refusal as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result.get("stopped", False))


if __name__ == "__main__":
    raise SystemExit(main())
