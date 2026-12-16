"""Synthetic rescue tests. Each test names the change it should catch.

The Git fixtures are ordinary loose objects and index v2 files. No setup
command changes a repository, and no fixture uses a real job or a store.
"""
import errno
import hashlib
import json
import os
import stat
import struct
import zlib
from pathlib import Path

import pytest

from tools.leftovers import leftovers as rescue

JOB = "nonexistent-leftovers-01"


def put(path, data=b"work"):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(data)
    return path


def repository(root, tracked=None, *, staged=None, linked=None):
    """Create a real checkout with an independent HEAD, index and worktree."""
    tracked = {"base": b"x" * 1000} if tracked is None else tracked
    root.mkdir(exist_ok=True, parents=True)
    common = (linked or root) / ".git"
    admin = common
    if linked:
        admin = common / "worktrees" / "nonexistent"
        put(root / ".git", b"gitdir: " + os.fsencode(admin) + b"\n")
        put(admin / "gitdir", os.fsencode(root / ".git") + b"\n")
        put(admin / "commondir", b"../..\n")
    put(common / "config", b"[core]\n repositoryformatversion = 0\n filemode = true\n bare = false\n")
    put(common / "HEAD", b"ref: refs/heads/synthetic\n")

    def obj(kind, data):
        raw = kind + b" " + str(len(data)).encode() + b"\0" + data
        oid = hashlib.sha1(raw).digest()
        put(common / "objects" / oid.hex()[:2] / oid.hex()[2:], zlib.compress(raw))
        return oid

    def make_tree(entries):
        children, files = {}, {}
        for name, value in entries.items():
            first, slash, rest = name.partition("/")
            if slash:
                children.setdefault(first, {})[rest] = value
            else:
                files[first] = b"100644 " + os.fsencode(first) + b"\0" + obj(b"blob", value)
        for name, subtree in children.items():
            files[name + "/"] = b"40000 " + os.fsencode(name) + b"\0" + make_tree(subtree)
        return obj(b"tree", b"".join(files[n] for n in sorted(files)))

    identity = b"Nobody <nonexistent@example.invalid> 1700000000 +0000\n"
    commit = obj(b"commit", b"tree " + make_tree(tracked).hex().encode() + b"\nauthor " + identity
                 + b"committer " + identity + b"\nsynthetic\n")
    put(common / "refs/heads/synthetic", commit.hex().encode() + b"\n")
    if linked:
        put(admin / "HEAD", commit.hex().encode() + b"\n")
    index = tracked if staged is None else staged
    raw = struct.pack(">4sII", b"DIRC", 2, len(index))
    for name, data in sorted(index.items()):
        put(root / name, data)
        path = os.fsencode(name)
        entry = struct.pack(">10I20sH", *([0] * 6), 0o100644, 0, 0, len(data), obj(b"blob", data), len(path))
        entry += path + b"\0"
        raw += entry + bytes(-len(entry) % 8)
    put(admin / "index", raw + hashlib.sha1(raw).digest())
    return root


def read(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


class Case:
    def __init__(self, tmp):
        self.tmp = tmp
        self.root = tmp / "synthetic"
        self.root.mkdir()
        self.dest = tmp / "private"
        self.folder = self.dest / JOB
        self.files = self.folder / "files"
        self.list = tmp / "list"
        self.plan = tmp / "plan"
        self.report = tmp / "report"
        self.screen = put(tmp / "screen.py", b"def _hit(path): return 'screen-me' in path\n")
        self.jobs(self.root)

    def jobs(self, *roots):
        self.list.write_bytes(b"".join(rescue.line(dict(job_id=f"nonexistent-leftovers-{i:02}", tree=str(root)))
                                       for i, root in enumerate(roots, 1)))

    def decide(self, *args, exclude=(), digest=None):
        path = put(self.tmp / "exclude", json.dumps(list(map(str, exclude))).encode())
        digest = digest or hashlib.sha256(self.screen.read_bytes()).hexdigest()
        assert rescue.main(["plan", str(self.plan), "--trees", str(self.list), "--screen", str(self.screen),
                            digest, "--exclude", str(path), *map(str, args)]) == 0
        return read(self.plan)[0]

    def copy(self, code=0):
        assert rescue.main(["copy", str(self.plan), str(self.dest)]) == code

    def save(self):
        decision = self.decide()
        assert decision["action"] == "save", decision
        assert not self.dest.exists()
        self.copy()

    def verify(self, code=0):
        assert rescue.main(["verify", str(self.dest), str(self.list), str(self.report)]) == code
        return read(self.report)[0]["result"]


@pytest.fixture
def case(tmp_path):
    mask = os.umask(0o022)  # an ordinary tree's modes, whatever the shell running the tests has set
    try:
        yield Case(tmp_path.resolve())
    finally:
        os.umask(mask)


def snapshot(root):
    result = {}
    for path in [root, *root.rglob("*")]:
        st = path.lstat()
        value = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        result[path] = rescue.fs.signature(st), value
    return result


def test_all_checkouts_ignored_tracked_and_non_git_round_trip(case, capsys):
    root = case.root
    outer = repository(root / "outer", {"tracked": b"a" * 2000, ".gitignore": b"ignored/\n",
                                        "ignored/kept": b"index"})
    nested = repository(outer / "nested")
    linked = repository(outer / "linked", linked=case.tmp / "external")
    for path in (root / "outside repo", outer / "ignored" / "extra", outer / "line\nbreak",
                 nested / "new", linked / "also new"):
        put(path)
    source = put(outer / "executable", b"abc")
    source.chmod(0o751)
    os.utime(source, ns=(1700000000123456789,) * 2)
    os.link(source, root / "hard")
    put(root / "zero", b"")
    (outer / "empty").mkdir()
    (outer / "dangling").symlink_to("missing")
    (root / "loop").symlink_to("loop")
    (linked / "outward").symlink_to("../../../off-site")
    before = snapshot(root)
    external = snapshot(case.tmp / "external")
    case.save()
    assert case.verify() == "unchanged"
    assert snapshot(root) == before
    assert snapshot(case.tmp / "external") == external
    manifest = case.folder / "manifest.jsonl"
    *rows, footer = read(manifest)
    names = {r["path"]: r for r in rows}
    assert set(names) == {"outside repo", "outer/ignored/extra", "outer/line\nbreak",
                          "outer/nested/new", "outer/linked/also new",
                          "outer/executable", "hard", "zero", "outer/empty", "outer/dangling",
                          "loop", "outer/linked/outward"}
    assert names["outer/linked/outward"]["outside"]
    assert not names["loop"]["outside"] and not names["outer/dangling"]["outside"]
    for name, row in names.items():
        src, dst = root / name, case.files / name
        st = src.lstat()
        assert (row["size"], row["mode"], row["mtime_ns"]) == (st.st_size, stat.S_IMODE(st.st_mode), st.st_mtime_ns)
        if src.is_symlink():
            assert dst.is_symlink() and os.readlink(dst) == row["target"] == os.readlink(src)
            assert dst.lstat().st_mode == st.st_mode
        elif src.is_dir():
            assert dst.is_dir() and not list(dst.iterdir())
        else:
            assert not dst.samefile(src) and src.read_bytes() == dst.read_bytes()
            assert row["sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
            assert (dst.stat().st_mode, dst.stat().st_mtime_ns) == (st.st_mode, st.st_mtime_ns)
    assert footer["counts"] == {"f": 8, "l": 3, "d": 1}
    assert footer["total"] == sum(r["size"] for r in rows if r["kind"] != "d")
    assert footer["sha256"] == hashlib.sha256(b"".join(manifest.read_bytes().splitlines(True)[:-1])).hexdigest()
    for path in [manifest, case.plan, case.report]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for path in [case.dest, case.folder, case.files, case.files / "outer", case.files / "outer/empty"]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    summaries = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert len(summaries) == 3
    assert all(set(s) <= {"passed", "left", "bytes", "skipped"} and s["passed"] == 1
               and s["bytes"] == footer["total"] for s in summaries)


def test_non_utf8_filename(case, monkeypatch):
    raw = os.fsdecode(b"raw-\xff")
    put(case.root / ".coverage", bytes(100))
    physical = raw
    try:
        put(case.root / raw)
    except OSError as exc:
        # APFS refuses this spelling. Present the same directory entry to the
        # walker as surrogateescape, translating only at the system call.
        assert exc.errno in {errno.EPERM, errno.EINVAL, errno.EILSEQ}
        physical = "raw-placeholder"
        put(case.root / physical)
        listing = os.listdir
        monkeypatch.setattr(os, "listdir", lambda fd: [raw if n == physical else n for n in listing(fd)])

        def translate(call):
            def wrapped(path, *args, **kwargs):
                if not isinstance(path, int) and os.fsdecode(path).endswith(raw):
                    path = os.fsdecode(path).replace(raw, physical)
                return call(path, *args, **kwargs)
            return wrapped

        for name in ("open", "stat", "utime"):
            monkeypatch.setattr(os, name, translate(getattr(os, name)))
    case.save()
    assert case.verify() == "unchanged"
    assert os.fsencode(read(case.folder / "manifest.jsonl")[0]["path"]) == b"raw-\xff"
    assert (case.files / physical).read_bytes() == b"work"


def test_cache_markers_not_build_outputs(case):
    root = repository(case.root)
    for name in ("__pycache__/x", "venv/lib/work", ".hypothesis/examples/x", ".coverage", ".ruff_cache/other"):
        put(root / name)
    put(root / "venv/pyvenv.cfg", b"home = nowhere\n")
    put(root / ".ruff_cache/CACHEDIR.TAG", rescue.fs.CACHEDIR_SIGNATURE)
    kept = {"logs/x", "out/x", "dist/x", "build/x", "target/x", "other/venv/x", ".pytest_cache/data"}
    for name in kept:
        put(root / name)
    case.save()
    assert {r["path"] for r in read(case.folder / "manifest.jsonl")[:-1]} == kept


@pytest.mark.parametrize("name", [".ENV", ".env.prod", "a.pem", "a.kEy", "a.p12", "a.pfx", "a.keychain-db",
                                  "id_RSA.pub", "id_ed25519", ".netrc", ".npmrc", ".pypirc", "AUTH.JSON",
                                  "MyToken.py", "secrets.txt", "credentialS", "Password", "apiKey", "api_key.py"])
def test_secret_patterns(case, name):
    put(repository(case.root) / name)
    assert case.decide()["reason"] == "secret"
    case.copy()
    assert not case.folder.exists()


@pytest.mark.parametrize("change", ["modified", "deleted", "staged", "renamed", "bad-index", "removed", "wrong"])
def test_dirty_unreadable_and_forgotten_checkout(case, change):
    base = {"a": b"clean"}
    staged = {"a": b"stage"} if change == "staged" else {"b": b"clean"} if change == "renamed" else None
    folder = repository(case.root / "child", base, staged=staged, linked=case.tmp / "external")
    admin = case.tmp / "external/.git/worktrees/nonexistent"
    if change == "modified":
        put(folder / "a", b"dirty")
    if change == "deleted":
        (folder / "a").unlink()
    if change == "bad-index":
        put(admin / "index", b"broken")
    if change == "removed":
        admin.rename(admin.with_name("gone"))
    if change == "wrong":
        put(admin / "gitdir", b"/nonexistent/elsewhere/.git")
    row = case.decide()
    assert row["action"] == "leave"
    if change in ("modified", "deleted", "staged", "renamed"):
        assert row["reason"] == "tracked"
    case.copy()
    assert not case.folder.exists()


def observe(monkeypatch):
    """Map descriptor-relative reads to paths, including listdir on an fd."""
    import builtins
    import io

    paths, calls, descriptors = [], [], {}

    def watch(module, name):
        real = getattr(module, name)

        def observed(path, *args, **kwargs):
            if isinstance(path, int) and name == "open":
                return real(path, *args, **kwargs)  # fdopen wraps the existing open
            if isinstance(path, int):
                where = descriptors.get(path)
            else:
                where = os.path.join(descriptors.get(kwargs.get("dir_fd"), ""), os.fsdecode(path))
            if where:
                paths.append((name, where))
            result = real(path, *args, **kwargs)
            if module is os and name == "open":
                descriptors[result] = where
            return result

        monkeypatch.setattr(module, name, observed)

    watch(builtins, "open")
    watch(io, "open")
    for name in ("open", "listdir", "scandir", "stat", "lstat"):
        watch(os, name)
    real = rescue.git.run

    def git(args, **kwargs):
        calls.append((args, kwargs["cwd"], rescue.git.active_command_guard()))
        return real(args, **kwargs)

    monkeypatch.setattr(rescue.git, "run", git)
    return paths, calls


@pytest.mark.parametrize("blocked", ["tree", "tracked", "cache", "metadata", "secret", "excluded", "alternate"])
def test_no_reads_of_rejected_names(case, monkeypatch, blocked):
    root = case.root
    if blocked == "tree":
        root = root.rename(root.with_name("screen-me"))
        case.jobs(root)
        bad = root
    elif blocked == "tracked":
        bad = repository(root, {"screen-me": b"x"}) / "screen-me"
    elif blocked == "cache":
        bad = put(repository(root) / "__pycache__/screen-me/x").parent
    elif blocked == "metadata":
        repository(root, linked=case.tmp / "external")
        bad = put(case.tmp / "external/.git/refs/screen-me")
    elif blocked == "secret":
        bad = put(repository(root) / "token_source.py")
    elif blocked == "excluded":
        bad = put(repository(root) / "excluded/child").parent
    else:
        common = repository(root) / ".git"
        bad = case.tmp / "forbidden"
        bad.mkdir()
        put(common / "objects/info/alternates", os.fsencode(bad))
    paths, calls = observe(monkeypatch)
    exclude = [bad] if blocked in ("excluded", "alternate") else []
    row = case.decide(exclude=exclude)
    assert row["reason"] == ("excluded" if exclude else "secret" if blocked == "secret" else "screened")
    case.copy()
    assert not case.folder.exists()
    forbidden = [(action, path) for action, path in paths if bad == Path(path) or bad in Path(path).parents]
    if blocked == "secret":
        forbidden = [(op, p) for op, p in forbidden if op not in {"stat", "lstat"}]
    if exclude:  # Excluder canonicalises the root's own entry once at construction.
        forbidden = [(op, p) for op, p in forbidden if (op, p) != ("lstat", str(bad))]
    assert forbidden == []
    assert all(bad.name not in str((args, cwd)) for args, cwd, _ in calls)
    if blocked == "secret":
        assert any("status" in args for args, _, _ in calls)
        assert all(isinstance(guard, rescue.GitReadGuard) for _, _, guard in calls)
    else:
        assert not calls


def test_git_environment_status_and_no_ambient_config(case, monkeypatch):
    put(repository(case.root) / "work")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(put(case.tmp / "bad-config", b"invalid!")))
    monkeypatch.setenv("GIT_INDEX_FILE", str(case.tmp / "absent"))
    seen = []
    real = rescue.git.subprocess.Popen

    def check(args, **kwargs):
        env = kwargs["env"]
        assert {k: env[k] for k in rescue.ENV} == rescue.ENV
        assert env["GIT_OPTIONAL_LOCKS"] == "0"
        assert env["GIT_NO_LAZY_FETCH"] == "1" and "GIT_INDEX_FILE" not in env
        assert "core.hooksPath=/dev/null" in args and "core.fsmonitor=false" in args
        seen.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(rescue.git.subprocess, "Popen", check)
    assert case.decide()["action"] == "save"
    assert any({"status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignored=matching"} <= set(args)
               for args in seen)


def test_config_include_refused_before_git(case, monkeypatch):
    put(repository(case.root) / ".git/config", b"[include]\n path = nowhere\n")
    _, calls = observe(monkeypatch)
    assert case.decide()["action"] == "leave"
    assert not calls


@pytest.mark.parametrize("record", [b"? screen-me\0", b"! screen-me/\0", b"1 .D N... a b c d e screen-me\0",
                                    b"2 R. N... a b c d e R100 other\0screen-me\0"])
def test_screen_every_git_path_even_absent(case, monkeypatch, record):
    repository(case.root)
    run = rescue.git.run

    def status(args, **kwargs):
        result = run(args, **kwargs)
        if "status" in args:
            result.stdout = record
        return result

    monkeypatch.setattr(rescue.git, "run", status)
    assert case.decide()["reason"] == "screened"


def test_pin_before_exec_and_at_copy(case):
    case.screen.write_text("raise AssertionError()")
    assert case.decide(digest="0" * 64)["reason"] == "screen-digest"
    case.plan.unlink()
    case.screen.write_text("def _hit(path): return False")
    assert case.decide()["action"] == "save"
    case.screen.write_text("raise AssertionError()")
    case.copy(1)
    assert not case.folder.exists()
    assert read(next(case.dest.glob(".failures-*")))[0]["reason"] == "screen-digest"


@pytest.mark.parametrize("suffix", [".md", ".json", ".jsonl", ".txt"])
def test_literal_citations_one_pass_and_skip_count(case, monkeypatch, capsys, suffix):
    docs = case.tmp / "cited"
    second, third = case.tmp / "two", case.tmp / "three"
    second.mkdir()
    third.mkdir()
    case.jobs(case.root, second, third)
    cited = put(docs / "nested" / ("review" + suffix), os.fsencode(case.root) + b" nonexistent-leftovers-02")
    put(docs / "excluded.csv", b"nonexistent-leftovers-03")
    monkeypatch.setattr(rescue, "CITE_LIMIT", 1024)
    big = put(docs / "large.md", b"nonexistent-leftovers-03" + bytes(1024))
    paths, _ = observe(monkeypatch)
    case.decide("--cited", docs, docs / "nested")
    assert [r["reason"] for r in read(case.plan)] == ["cited", "cited", "eligible"]
    assert json.loads(capsys.readouterr().out)["skipped"] == 1
    assert paths.count(("open", str(cited))) == 1 and ("open", str(big)) not in paths


def test_citations_never_open_a_credential(case, monkeypatch, capsys):
    docs = case.tmp / "cited"
    sealed = [put(docs / name, b"nonexistent-leftovers-01") for name in ("auth.json", "api_tokens.txt")]
    paths, _ = observe(monkeypatch)
    assert case.decide("--cited", docs)["reason"] == "eligible"
    assert json.loads(capsys.readouterr().out)["skipped"] == 2
    assert not any(("open", str(path)) in paths for path in sealed)
    put(docs / "token-notes.md", b"nonexistent-leftovers-01")
    case.plan.unlink()
    assert case.decide("--cited", docs)["reason"] == "cited"


@pytest.mark.parametrize("leftovers,limit,reason", [(101, 500, "size"), (100, 100, "eligible"), (60, 59, "size")])
def test_size_gates_and_exact_boundaries(case, monkeypatch, leftovers, limit, reason):
    assert rescue.LIMIT == 2_000_000_000
    monkeypatch.setattr(rescue, "LIMIT", limit)
    put(case.root / ".coverage", bytes(100))
    put(case.root / "work", bytes(leftovers))
    assert case.decide()["reason"] == reason


def test_special_file_and_per_tree_exception_do_not_stop_plan(case):
    os.mkfifo(case.root / "pipe")
    clean = case.tmp / "clean"
    clean.mkdir()
    case.jobs(case.root, case.tmp / "absent", clean)
    case.decide()
    assert [r["reason"] for r in read(case.plan)] == ["special", "FileNotFoundError", "eligible"]
    case.copy()
    assert {p.name for p in case.dest.iterdir()} == {"nonexistent-leftovers-03"}


@pytest.mark.parametrize("step", ["tree", "file", "manifest", "readback", "compare", "rename"])
def test_interrupted_publication_can_retry(case, step, monkeypatch):
    put(repository(case.root) / "important")
    assert case.decide()["action"] == "save"

    class Crash(BaseException):
        pass

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        if step == "tree":
            patch.setattr(rescue, "records", crash)
        elif step == "file":
            patch.setattr(rescue, "transfer", crash)
        elif step == "manifest":
            patch.setattr(rescue, "manifest", crash)
        elif step == "readback":
            patch.setattr(rescue, "read_manifest", crash)
        elif step == "compare":
            patch.setattr(rescue, "compare", crash)
        else:
            patch.setattr(Path, "rename", crash)
        with pytest.raises(Crash):
            case.copy()
    assert not case.folder.exists()
    assert (case.dest / (".partial-" + JOB)).is_dir()
    case.copy()
    assert case.verify() == "unchanged"


def test_preexisting_destination_even_empty(case):
    repository(case.root)
    case.decide()
    case.folder.mkdir(parents=True)
    case.copy(1)
    assert not list(case.folder.iterdir())


def test_corruption_before_publication(case, monkeypatch):
    put(repository(case.root) / "work")
    case.decide()
    original = rescue.read_manifest

    def damage(folder, job):
        put(folder / "files/work", b"oops")
        return original(folder, job)

    monkeypatch.setattr(rescue, "read_manifest", damage)
    case.copy(1)
    assert not case.folder.exists()


@pytest.mark.parametrize("change", ["added", "removed", "sha256", "mode", "kind", "copy", "extra", "manifest"])
def test_verify_first_difference(case, change):
    src = put(repository(case.root) / "item")
    case.save()
    if change == "added":
        put(case.root / "new")
    elif change == "removed":
        src.unlink()
    elif change in ("sha256", "copy"):
        path = src if change == "sha256" else case.files / "item"
        mtime = path.stat().st_mtime_ns
        put(path, b"same")
        os.utime(path, ns=(mtime, mtime))
    elif change == "mode":
        src.chmod(0o700)
    elif change == "kind":
        src.unlink()
        src.symlink_to("work")
    elif change == "extra":
        put(case.files / "extra")
    else:
        manifest = case.folder / "manifest.jsonl"
        put(manifest, manifest.read_bytes().replace(b'"total":4', b'"total":0'))
    result = case.verify(1)
    assert result == {"added": "tree added new", "removed": "tree removed item", "sha256": "tree sha256 item",
                      "mode": "tree mode item", "kind": "tree kind item", "copy": "copy sha256 item",
                      "extra": "copy added extra", "manifest": "manifest"}[change]


@pytest.mark.parametrize("when", ["before", "after"])
def test_source_read_once_and_fstat_guard(case, monkeypatch, when):
    item = put(repository(case.root) / "item")
    case.decide()
    original, changed = os.fstat, []
    inode = item.stat().st_ino

    def fstat(fd):
        st = original(fd)
        if st.st_ino == inode:
            changed.append(os.lseek(fd, 0, os.SEEK_CUR))
            if len(changed) == (1 if when == "before" else 2):
                item.chmod(0o700)
        return original(fd)

    monkeypatch.setattr(os, "fstat", fstat)
    paths, _ = observe(monkeypatch)
    case.copy(1)
    assert not case.folder.exists()
    assert paths.count(("open", str(item))) == 1
    assert changed == ([0] if when == "before" else [0, item.stat().st_size])


@pytest.mark.parametrize("stage", ["copy", "verify"])
@pytest.mark.parametrize("change", ["screened", "secret", "cited", "tracked", "excluded"])
def test_repeat_checks_after_plan(case, stage, change, monkeypatch):
    root = repository(case.root)
    docs = case.tmp / "notes"
    docs.mkdir()
    put(root / "file")
    assert case.decide("--cited", docs, exclude=[root / "forbidden"])["action"] == "save"
    if stage == "verify":
        case.copy()
    bad = {"screened": root / "screen-me", "secret": root / "private.key", "cited": docs / "note.md",
           "tracked": root / "base", "excluded": root / "forbidden"}[change]
    put(bad, JOB.encode())
    paths, _ = observe(monkeypatch)
    if stage == "copy":
        case.copy(1)
        assert not case.folder.exists()
        report = next(case.dest.glob(".failures-*"))
        assert stat.S_IMODE(report.stat().st_mode) == 0o600
        assert read(report)[0]["reason"] == change
    else:
        assert case.verify(1) == change
    if change not in {"cited", "tracked"}:
        assert ("open", str(bad)) not in paths


def test_excluded_gitfile_component_and_root(case, monkeypatch):
    root = repository(case.root, linked=case.tmp / "excluded")
    alias = case.tmp / "alias"
    alias.symlink_to(case.tmp / "excluded")
    put(root / ".git", b"gitdir: " + os.fsencode(alias / ".git/worktrees/nonexistent") + b"\n")
    other = case.tmp / "other"
    other.mkdir()
    case.jobs(root, other)
    paths, calls = observe(monkeypatch)
    case.decide(exclude=[case.tmp / "excluded", other])
    assert [row["reason"] for row in read(case.plan)] == ["excluded", "excluded"]
    assert not calls
    assert not any(case.tmp / "excluded" in Path(p).parents or other in Path(p).parents
                   for _, p in paths)


def test_traversal_rejected_and_outputs_cannot_overlap(case):
    put(repository(case.root) / "work")
    before = snapshot(case.root)
    case.decide()
    with pytest.raises(ValueError):
        rescue.main(["copy", str(case.plan), str(case.root / "dest")])
    with pytest.raises(ValueError):
        rescue.main(["verify", str(case.dest), str(case.list), str(case.root / "out")])
    tampered = read(case.plan)[0]
    put(case.plan, rescue.line(dict(tampered, job_id="../synthetic")))
    case.copy(1)
    assert snapshot(case.root) == before


def test_partial_symlink_is_never_followed(case):
    put(repository(case.root) / "work")
    case.decide()
    case.dest.mkdir()
    (case.dest / (".partial-" + JOB)).symlink_to(case.root)
    before = snapshot(case.root)
    case.copy(1)
    assert snapshot(case.root) == before and not case.folder.exists()


def test_copy_reads_source_once_and_validates_all_saved_bytes(case, monkeypatch):
    root = repository(case.root)
    source = put(root / "item", b"many chunks")
    monkeypatch.setattr(rescue.fs, "CHUNK", 3)
    paths, _ = observe(monkeypatch)
    case.save()
    partial = case.dest / (".partial-" + JOB)
    assert paths.count(("open", str(source))) == 1
    assert paths.count(("open", str(partial / "files/item"))) == 2  # creation, then read-back
    assert paths.count(("open", str(partial / "manifest.jsonl"))) == 2


def test_unexpected_copy_never_opened(case, monkeypatch):
    put(repository(case.root) / "work")
    case.save()
    extra = put(case.files / ".env")
    paths, _ = observe(monkeypatch)
    assert case.verify(1) == "copy added .env"
    assert ("open", str(extra)) not in paths
