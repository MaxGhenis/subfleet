"""Rescue untracked files from quiescent trees. Use operator-owned inputs
and a private destination outside the trees. Run with the repository on
PYTHONPATH. A plan carries its pinned screen and exclusions into the archive.
Copy failures go to DEST/.failures-*.jsonl. Only 'unchanged' passes verify.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from pathlib import Path

from subfleet import retention_delete as delete, retention_fs as fs, retention_git as git
from subfleet.retention_delete_guard import GitReadGuard, ISOLATED_CONFIG

LIMIT = 2_000_000_000
CITE_LIMIT = 64_000_000
SECRET = re.compile(r"^(?:\.env(?:\.|$)|id_rsa|id_ed25519|(?:\.netrc|\.npmrc|\.pypirc|auth\.json)$)"
                    r"|\.(?:pem|key|p12|pfx)$|\.keychain|token|secret|credential|password|apikey|api_key", re.I)
ENV = dict(ISOLATED_CONFIG, GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", HOME="/dev/null",
           XDG_CONFIG_HOME="/dev/null")


class Leave(Exception):
    pass


class Boundary(delete.Excluder):
    """Also screen the component and metadata checks in layout and GitReadGuard."""
    def __init__(self, screen, exclude):
        super().__init__(exclude)
        self.hit = lambda path: False
        path, digest = screen
        raw = fs.read_regular(GitReadGuard(self).resolve(path))
        if hashlib.sha256(raw).hexdigest() != digest:
            raise Leave("screen-digest")
        namespace = {"__file__": path, "__name__": "leftovers_screen"}
        exec(compile(raw, path, "exec"), namespace)
        self.hit = namespace["_hit"]

    def covers(self, path):
        path = os.fspath(path)
        if super().covers(path):
            raise Leave("excluded")
        if self.hit(path):
            raise Leave("screened")
        return False


def walk(root, boundary=None, caches=None):
    """Check names before stat. Yield leaves, including physically empty dirs.
    Only probe cache markers after screening their containing directories.
    """
    def visit(path, st, parent, depth):
        if not stat.S_ISDIR(st.st_mode):
            yield path, st, parent
            return
        if depth >= fs.MAX_DEPTH or st.st_dev != top.st_dev:
            raise fs.TreeError("depth-or-device")
        fd = fs.open_dir(path.name if depth else path, dir_fd=parent, expect=st)
        try:
            names = os.listdir(fd)
            if boundary:
                for name in names:
                    boundary.covers(path / name)
            for name in sorted(names, key=os.fsencode):
                child = os.stat(name, dir_fd=fd, follow_symlinks=False)
                yield from visit(path / name, child, fd, depth + 1)
            if depth and caches is not None and fs.regenerable(parent, path.name, st):
                caches.add(path)
            if depth and not names:
                yield path, st, parent
        finally:
            os.close(fd)

    if boundary:
        boundary.covers(root)
    top = root.lstat()
    if not stat.S_ISDIR(top.st_mode):
        raise NotADirectoryError
    yield from visit(root, top, None, 0)


def checkout(base, boundary):
    def checked(raw):
        name = os.fsdecode(raw)
        boundary.covers(name)
        boundary.covers(base / name)
        return base / name

    def run(*args):
        result = git.run(args, cwd=base)
        if result.stderr:
            raise Leave("checkout")
        return result.stdout

    with git.command_guard(GitReadGuard(boundary), env=ENV):
        if checked(run("rev-parse", "--show-toplevel").removesuffix(b"\n")) != base:
            raise Leave("checkout")
        tracked, reported = set(), set()
        for record in run("ls-files", "-v", "-z").split(b"\0")[:-1]:
            tracked.add(checked(record[2:]))
            if not record.startswith(b"H "):  # skip-worktree, assume-unchanged, conflicts
                raise Leave("tracked")
        records = iter(run("status", "--porcelain=v2", "-z", "--untracked-files=all",
                           "--ignored=matching", "--ignore-submodules=untracked").split(b"\0")[:-1])
        dirty = False
        for record in records:
            tag = record[:1]
            name = checked(record.split(b" ", {b"1": 8, b"2": 9, b"u": 10}.get(tag, 1))[-1])
            if tag == b"2":
                checked(next(records))
            if tag in (b"?", b"!"):
                reported.add(name)
            else:
                dirty = True
        if dirty:
            raise Leave("tracked")
        return tracked, reported


def inventory(root, boundary):
    if not root.is_absolute() or GitReadGuard(boundary).resolve(root) != root:
        raise Leave("tree-path")
    caches = set()
    leaves = {p: st for p, st, _ in walk(root, boundary, caches) if ".git" not in p.relative_to(root).parts}
    scan = delete.scan_tree(root)
    if any(entry.kind not in {"gitfile", "gitdir"} for entry in scan.roots):
        raise Leave("checkout")
    layout = delete.layout(root, scan, boundary)
    if layout.notes or layout.problems:
        raise Leave("checkout")
    repositories = {}
    for entry in scan.roots:
        path = root / entry.rel
        if path.name.lower() == ".git":
            caches.add(path)
            repositories[path.parent] = checkout(path.parent, boundary)

    selected = {}
    for path, st in leaves.items():
        rel = path.relative_to(root)
        kind = fs.kind(st.st_mode)
        if kind not in "fld":
            raise Leave("special")
        if {".coverage", ".hypothesis"}.intersection(rel.parts) or caches.intersection([path, *path.parents]):
            continue
        repo = next((p for p in path.parents if p in repositories), None)
        if repo:
            tracked, reported = repositories[repo]
            if path in tracked:
                continue
            if kind != "d" and not reported.intersection([path, *path.parents]):
                raise Leave("checkout")
        if any(SECRET.search(part) for part in rel.parts):
            raise Leave("secret")
        selected[path] = st
    total = sum(st.st_size for st in selected.values() if not stat.S_ISDIR(st.st_mode))
    if total > LIMIT or total * 2 > scan.logical:
        raise Leave("size")
    return selected, total


def citations(rows, folders, boundary):
    hits, seen, skipped = set(), set(), 0
    for folder in folders:
        for path, st, _ in walk(GitReadGuard(boundary).resolve(folder), boundary):
            if path.suffix not in {".md", ".json", ".jsonl", ".txt"} or not stat.S_ISREG(st.st_mode):
                continue
            inode = st.st_dev, st.st_ino
            if inode in seen:
                continue
            seen.add(inode)
            if st.st_size > CITE_LIMIT:
                skipped += 1
                continue
            if SECRET.search(path.name):
                if any(delete._inside(str(path), r["tree"]) for r in rows):
                    raise Leave("secret")
                if path.suffix != ".md":  # auth.json and the like are never opened, wherever they are
                    skipped += 1
                    continue
            data = fs.read_regular(path, CITE_LIMIT)
            hits.update(row["job_id"] for row in rows if os.fsencode(row["tree"]) in data
                        or os.fsencode(row["job_id"]) in data)
    return hits, skipped


def private(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def transfer(parent, name, st, dest):
    digest = hashlib.sha256()
    with os.fdopen(os.open(name, fs.O_FILE, dir_fd=parent), "rb") as source:
        if not fs.unchanged(fs.signature(st), os.fstat(source.fileno())):
            raise fs.TreeError("changed")
        with private(dest) if dest else nullcontext() as out:
            while chunk := source.read(fs.CHUNK):
                digest.update(chunk)
                if out:
                    out.write(chunk)
            if out:
                out.flush()
                os.fchmod(out.fileno(), stat.S_IMODE(st.st_mode))
        if not fs.unchanged(fs.signature(st), os.fstat(source.fileno())) or source.tell() != st.st_size:
            raise fs.TreeError("changed")
    return digest.hexdigest()


def records(root, original, boundary, selected=None, dest=None, expected=None):
    result = {}
    for path, st, parent in walk(root, boundary):
        if selected is not None:
            if path not in selected:
                continue
            if fs.signature(st) != fs.signature(selected[path]):
                raise fs.TreeError("changed")
        rel = path.relative_to(root)
        if expected is not None and str(rel) not in expected:
            raise Leave(f"copy added {rel}")
        target = dest / rel if dest else None
        if target:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        kind = fs.kind(st.st_mode)
        row = dict(path=str(rel), kind=kind, mode=stat.S_IMODE(st.st_mode),
                   size=st.st_size, mtime_ns=st.st_mtime_ns)
        if kind == "f":
            row["sha256"] = transfer(parent, path.name, st, target)
        elif kind == "l":
            link = os.readlink(path.name, dir_fd=parent)
            if not fs.unchanged(fs.signature(st), os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
                raise fs.TreeError("changed")
            # Classify the target spelling without looking up even one hop.
            row.update(target=link, outside=not delete._inside(str(original / rel.parent / link), str(original)))
            if target:
                target.symlink_to(link)
                os.chmod(target, row["mode"], follow_symlinks=False)  # macOS applies the umask to links too
        elif kind == "d" and target:
            target.mkdir(mode=0o700)
        if target:
            os.utime(target, ns=(st.st_mtime_ns, st.st_mtime_ns), follow_symlinks=False)
        result[str(rel)] = row
    if selected is not None and len(result) != len(selected):
        raise fs.TreeError("changed")
    return result


def line(row):
    return (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def manifest(job, rows):
    data = b"".join(map(line, rows.values()))
    counts = Counter(r["kind"] for r in rows.values())
    total = sum(r["size"] for r in rows.values() if r["kind"] != "d")
    return data + line(dict(**job, counts=counts, total=total, sha256=hashlib.sha256(data).hexdigest()))


def read_manifest(folder, job):
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise NotADirectoryError
    data = fs.read_regular(folder / "manifest.jsonl")
    *items, footer = map(json.loads, data.splitlines())
    rows = {r["path"]: r for r in items}
    info = dict(job, policy=footer["policy"])
    if data != manifest(info, rows):
        raise Leave("manifest")
    return info, rows


def compare(expected, actual, side):
    for name in sorted(expected.keys() | actual.keys(), key=os.fsencode):
        if name not in expected:
            raise Leave(f"{side} added {name}")
        if name not in actual:
            raise Leave(f"{side} removed {name}")
        row = expected[name]
        if side == "copy" and row["kind"] == "d":
            row = dict(row, mode=0o700)
        for key, value in row.items():
            if actual[name].get(key) != value:
                raise Leave(f"{side} {key} {name}")


def check_copies(folder, root, expected):
    compare(expected, records(folder / "files", root, None, expected=expected), "copy")


def copy(folder, job, boundary, selected):
    if os.path.lexists(folder):
        raise FileExistsError
    partial = folder.with_name(".partial-" + folder.name)
    if os.path.lexists(partial):  # Keep an interrupted attempt private, never reuse its contents.
        if not stat.S_ISDIR(partial.lstat().st_mode):
            raise FileExistsError
        partial.rename(tempfile.mkdtemp(prefix=".interrupted-", dir=folder.parent))
    partial.mkdir(mode=0o700)
    files = partial / "files"
    files.mkdir(mode=0o700)
    root = Path(job["tree"])
    rows = records(root, root, boundary, selected, files)
    with private(partial / "manifest.jsonl") as out:
        out.write(manifest(job, rows))
    _, saved = read_manifest(partial, job)
    if saved != rows:
        raise Leave("manifest")
    check_copies(partial, root, saved)
    if os.path.lexists(folder):
        raise FileExistsError
    partial.rename(folder)


def run(args):
    planning, copying = args.command == "plan", args.command == "copy"
    rows = [json.loads(raw) for raw in fs.read_regular(args.trees).splitlines()]
    counts, results = Counter(), []
    output = args.dest if copying else args.out
    if any(delete._inside(str(output.absolute()), row["tree"]) for row in rows):
        raise ValueError("output inside tree")
    resolved = str(output.resolve())
    for row in rows:
        if delete._inside(resolved, row["tree"]) or (copying and delete._inside(row["tree"], resolved)):
            raise ValueError("output overlaps a tree")
    if planning:
        path, digest = args.screen
        exclude = json.loads(args.exclude if args.exclude.lstrip().startswith("[")
                             else fs.read_regular(Path(args.exclude)))
        if not isinstance(exclude, list) or any(not os.path.isabs(p) for p in exclude):
            raise ValueError("expected absolute exclusions")
        policy = dict(screen=[str(Path(path).absolute()), digest], exclude=exclude,
                      cited=[str(p.absolute()) for p in args.cited])
    elif copying:
        args.dest.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(args.dest.lstat().st_mode):
            raise NotADirectoryError

    policies = {}
    for row in rows:
        job = dict(job_id=row["job_id"], tree=row["tree"])
        try:
            key = delete._job_id(job["job_id"], "job_id")
            root = Path(job["tree"])
            if not planning:
                folder = args.dest / key
                if copying:
                    if row["action"] != "save":
                        continue
                    policy = row["policy"]
                else:
                    job, expected = read_manifest(folder, job)
                    policy = job.pop("policy")
            pin = line(policy)
            if pin not in policies:
                boundary = Boundary(policy["screen"], policy["exclude"])
                cited, skipped = citations(rows, policy["cited"], boundary)
                counts["skipped"] += skipped
                policies[pin] = boundary, cited
            boundary, cited = policies[pin]
            if key in cited:
                raise Leave("cited")
            selected, total = inventory(root, boundary)
            if planning:
                results.append(dict(**job, action="save", reason="eligible", policy=policy,
                                    count=len(selected), bytes=total))
            elif copying:
                copy(folder, dict(job, policy=policy), boundary, selected)
            else:
                compare(expected, records(root, root, boundary, selected), "tree")
                check_copies(folder, root, expected)
                results.append(dict(**job, result="unchanged"))
            counts["passed"] += 1
            counts["bytes"] += total
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Leave) else type(exc).__name__
            results.append(dict(**job, action="leave", reason=reason) if planning or copying
                           else dict(**job, result=reason))
            counts["left"] += 1
    if results or not copying:
        with (tempfile.NamedTemporaryFile(dir=args.dest, prefix=".failures-", suffix=".jsonl", delete=False)
              if copying else private(output)) as out:
            out.writelines(map(line, results))
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("out", type=Path)
    plan.add_argument("--trees", type=Path, required=True)
    plan.add_argument("--screen", nargs=2, required=True)
    plan.add_argument("--exclude", required=True)
    plan.add_argument("--cited", nargs="+", type=Path, action="extend", default=[])
    cp = commands.add_parser("copy")
    cp.add_argument("trees", type=Path, metavar="PLAN")
    cp.add_argument("dest", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("dest", type=Path)
    verify.add_argument("trees", type=Path, metavar="LIST")
    verify.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    mask = os.umask(0o077)
    try:
        with redirect_stdout(None):
            counts = run(args)
    finally:
        os.umask(mask)
    print(json.dumps(counts))
    return int(args.command != "plan" and counts["left"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
