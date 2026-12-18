"""Git plumbing for retention by archive (C-8.4, C-13.4, design d635).

Retention preserves a retired worktree's Git state in a bundle it owns, so that
nothing depends on a repository it does not control:

- every object the worktree's admin directory names (HEAD, the index, ORIG_HEAD,
  MERGE_HEAD, FETCH_HEAD, per-worktree refs, rebase and bisect state, every
  reflog entry) and the job's salvage commits become the parents and trees of one
  synthetic *anchor* commit;
- the anchor, its only head, is written to ``commits.bundle`` with every commit
  not reachable from a network remote's remote-tracking refs (a salvage ref is
  not a head: `git bundle` drops a head a remote already holds);
- a tracked file is left out of the byte archive only when its raw bytes hash to
  the blob at the same path in a commit those remote-tracking refs reach, in a
  repository that is not a scratch clone, and the object reads back and hashes
  whole (review findings: Opus 1, Astra 1 and 2).

The only writes to the source repository are new objects (the anchor's trees and
commits) and create-only refs ``refs/subfleet-archive/<job>/<commit>``; none of
it removes or moves anything. Hooks, fsmonitor, auto-gc and replace refs are off
for every call.
"""
from __future__ import annotations

import bisect
import errno
import hashlib
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .launch_env import build_environment
from .contracts import GIT_LOCATION_ENV, GIT_PATHSPEC_ENV
from . import retention_fs as rfs
from . import retention_qos as rqos

GIT_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
              "-c", "maintenance.auto=false", "-c", "core.untrackedCache=false")
_GIT_CONFIG_KEYS = frozenset(setting.partition("=")[0].lower() for setting in GIT_CONFIG[1::2])
#: The per-command settings a guarded caller may pass, as (lower-case key,
#: exact value). A guard's check never sees `config`, so only a setting that
#: changes how Git walks objects for a pack, not what it reads or runs, is
#: admitted; no key here is one GIT_CONFIG sets (C-8.4).
_GUARDED_CONFIG = frozenset({("pack.usesparse", "false"), ("pack.usebitmaps", "false")})
ANCHOR_IDENTITY = {"GIT_AUTHOR_NAME": "subfleet retention", "GIT_AUTHOR_EMAIL": "retention@subfleet.invalid",
                   "GIT_COMMITTER_NAME": "subfleet retention", "GIT_COMMITTER_EMAIL": "retention@subfleet.invalid",
                   "GIT_AUTHOR_DATE": "@0 +0000", "GIT_COMMITTER_DATE": "@0 +0000"}
ARCHIVE_NAMESPACE = "refs/subfleet-archive"
LOCK_MARKER = "subfleet retention: "
#: Per-worktree namespaces a linked worktree's admin directory can hold.
WORKTREE_REF_PREFIXES = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")
PSEUDO_REFS = ("HEAD", "ORIG_HEAD", "MERGE_HEAD", "FETCH_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
               "REBASE_HEAD", "AUTO_MERGE", "BISECT_HEAD", "BISECT_EXPECTED_REV")
MAX_PARENTS = 64
TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", "/var/folders", "/private/var/folders")


class GitError(Exception):
    pass


class Cancelled(Exception):
    pass


_COMMAND_GUARD: ContextVar[tuple[Callable, dict[str, str], Path | None] | None] = ContextVar(
    "retention_git_command_guard", default=None)


@contextmanager
def command_guard(check: Callable, *, env: dict[str, str] | None = None, cwd: Path | None = None):
    """A caller-local read boundary, checked before Git starts.

    The delete path uses this for its stricter excluded-repository contract.
    Other threads and callers retain their existing environment and behavior.
    """
    token = _COMMAND_GUARD.set((check, dict(env or {}), cwd))
    try:
        yield
    finally:
        _COMMAND_GUARD.reset(token)


def active_command_guard():
    """The calling context's read checker, or None outside a guarded caller."""
    guarded = _COMMAND_GUARD.get()
    return guarded[0] if guarded is not None else None


def check_read(*, git_dir: Path | None = None, cwd: Path | None = None) -> None:
    """Apply the active boundary before a helper reads Git metadata in Python."""
    guarded = _COMMAND_GUARD.get()
    if guarded is not None:
        check, _, default_cwd = guarded
        check(("read-metadata",), git_dir, cwd or default_cwd)


def environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = build_environment()
    for name in GIT_LOCATION_ENV + GIT_PATHSPEC_ENV + ("GIT_INDEX_FILE", "LANGUAGE"):
        env.pop(name, None)
    for name in list(env):
        if name.startswith("GIT_TRACE"):
            env.pop(name)
    env.update(GIT_TRACE2="0", GIT_TRACE2_EVENT="0", GIT_TRACE2_PERF="0", LC_ALL="C")
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_NO_REPLACE_OBJECTS="1", GIT_ASKPASS="/usr/bin/false", SSH_ASKPASS="/usr/bin/false")
    if extra:
        env.update(extra)
    return env


def run(args: Iterable[str], *, git_dir: Path | None = None, cwd: Path | None = None,
        stdin: bytes | None = None, timeout: float = 120, cancel: threading.Event | None = None,
        env: dict[str, str] | None = None, ok: Iterable[int] = (0,), stdin_file=None,
        config: Iterable[str] = ()) -> subprocess.CompletedProcess:
    """One git command with a wall cap; cancellation kills its process group.

    A wrapper or Git child can retain the output pipes after its parent dies.
    Kill the whole session's group and bound the final drain as well.
    Per-command config may add keys absent from GIT_CONFIG; under a guard,
    only the pairs in _GUARDED_CONFIG (`pack.useSparse=false` and
    `pack.useBitmaps=false`).
    """
    args = tuple(args)
    config = tuple(config)
    guarded = _COMMAND_GUARD.get()
    if guarded is not None:
        for setting in config:
            key, sign, value = setting.partition("=")
            if not sign or (key.lower(), value) not in _GUARDED_CONFIG:
                # Name the key only: a refused value is never echoed into a reason.
                raise ValueError(f"per-command Git config for {key.lower()} is not admitted under a command guard")
        check, forced_environment, default_cwd = guarded
        if cwd is None and git_dir is None:
            cwd = default_cwd
        check(args, git_dir, cwd)
        env = {**(env or {}), **forced_environment}
        if args and args[0] == "init" and not any(a == "--template" or a.startswith("--template=") for a in args):
            args = ("init", "--template=", *args[1:])
    argv = ["git", *GIT_CONFIG]
    for setting in config:
        key = setting.partition("=")[0].lower()
        if key in _GIT_CONFIG_KEYS:
            raise ValueError(f"per-command Git config cannot override {key}")
        argv.extend(("-c", setting))
    if git_dir is not None:
        argv.append(f"--git-dir={git_dir}")
    argv.extend(args)
    process = subprocess.Popen(rqos.argv(argv), cwd=cwd, env=environment(env),
                               stdin=stdin_file if stdin_file is not None else (subprocess.PIPE if stdin is not None else subprocess.DEVNULL),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    deadline = time.monotonic() + timeout
    first = True
    while True:
        try:
            out, err = process.communicate(stdin if first else None,
                                           timeout=max(0.05, min(1.0, deadline - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            first = False
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.communicate(timeout=1.0)
                except subprocess.TimeoutExpired:
                    # Even a descendant that escaped the group must not hold
                    # this caller past its deadline by retaining these pipes.
                    for pipe in (process.stdin, process.stdout, process.stderr):
                        if pipe is not None:
                            pipe.close()
                    process.poll()
                command_args = iter(args)
                command = next(command_args, "command")
                while command == "-c":
                    next(command_args, None)
                    command = next(command_args, "command")
                if cancel is not None and cancel.is_set():
                    raise Cancelled(f"git {command} cancelled") from None
                raise GitError(f"git {command} timed out after {timeout:g} s") from None
    result = subprocess.CompletedProcess(argv, process.returncode, out, err)
    if result.returncode not in tuple(ok):
        tail = err.decode("utf-8", "replace").strip()[-400:]
        raise GitError(f"git {' '.join(list(args)[:2])} exited {result.returncode}: {tail}")
    return result


def ambient_plain(*, timeout: float = 60, cancel: threading.Event | None = None) -> bool:
    """Whether the census may discover repositories without reading ambient config.

    Includes can select different config for each checkout, so any include
    leaves every path to Git. A template-free fresh repository with its local
    config emptied catches ambient values that `config --list` prints but
    repository startup rejects, without a template or init's local overrides.
    Git ignores ambient core.repositoryformatversion at startup, so any such
    key is refused rather than independently parsing a value Git has not checked.
    These three processes are a constant cost once per census, under retention's
    selected environment rather than the caller's unfiltered environment.
    """
    deadline = time.monotonic() + timeout

    def probe(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
        if cancel is not None and cancel.is_set():
            raise Cancelled("ambient Git config probe cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitError("ambient Git config probe deadline")
        return run(args, cwd=cwd, timeout=remaining, cancel=cancel)

    try:
        with tempfile.TemporaryDirectory(prefix="subfleet-retention-git-",
                                         dir=environment().get("TMPDIR")) as folder:
            outside = Path(folder)
            config = probe(["config", "--list", "--show-scope"], outside).stdout.decode("utf-8", "surrogateescape")
            for line in config.splitlines():
                _, separator, setting = line.partition("\t")
                if not separator:
                    return False
                key = setting.partition("=")[0].lower()
                if key.startswith(("include.", "includeif.")):
                    return False
                if key == "core.repositoryformatversion":
                    return False
            repository = outside / "repository"
            probe(["init", "--quiet", "--template=", str(repository)], outside)
            (repository / ".git" / "config").write_bytes(b"")
            probe(["rev-parse", "--git-common-dir"], repository)
    except (GitError, OSError):
        return False
    return True


# --- the registration ------------------------------------------------------------

@dataclass(frozen=True)
class Registration:
    """A linked worktree's admin directory and the repository it belongs to."""
    admin: Path
    common: Path
    gitfile: bytes


def _resolve(base: Path, text: str) -> Path:
    path = Path(text)
    return Path(os.path.realpath(path if path.is_absolute() else base / path))


def same_entry(first: str | os.PathLike, second: str | os.PathLike) -> bool:
    """Compare names using the filesystem, without following their final links.

    A missing final name is compared through its existing ancestors. This also
    covers an add whose tree or gitfile has not been written yet. No case or
    Unicode folding is safe on all filesystems (C-6.8, F6).
    """
    first, second = Path(first), Path(second)
    first = first if first.is_absolute() else Path.cwd() / first
    second = second if second.is_absolute() else Path.cwd() / second
    try:
        left = os.lstat(first)
    except (FileNotFoundError, NotADirectoryError):
        left = None
    try:
        right = os.lstat(second)
    except (FileNotFoundError, NotADirectoryError):
        right = None
    if left is not None and right is not None:
        if stat.S_ISLNK(left.st_mode) or stat.S_ISLNK(right.st_mode):
            return os.path.samestat(left, right)
        return os.path.samefile(first, second)
    if (left is None) != (right is None):
        return False
    if first == second:
        return True
    return (first.name == second.name and first.parent != first and second.parent != second
            and same_entry(first.parent, second.parent))


def gitfile_admin(tree: Path, *, strict: bool = False) -> tuple[Path | None, bytes, str | None]:
    """(the admin directory the tree's gitfile names, the gitfile, None), or
    (None, b"", why) when the tree has no gitfile naming one."""
    try:
        gitfile = rfs.read_regular(tree / ".git", limit=65536)
    except (FileNotFoundError, NotADirectoryError):
        return None, b"", "no-gitfile"
    except (IsADirectoryError, OSError) as exc:
        if strict:
            raise
        return None, b"", f"gitfile-unreadable: {exc}"
    text = gitfile.decode("utf-8", "surrogateescape").strip()
    if not text.startswith("gitdir:") or "\0" in text:      # no path holds a NUL: realpath raises on one
        return None, b"", "gitfile-malformed"
    spelling = text[len("gitdir:"):].strip()
    named = Path(spelling)
    named = named if named.is_absolute() else tree / named
    # Keep a final link visible to strict ownership reads.
    admin = Path(os.path.realpath(named.parent, strict=True)) / named.name if strict else _resolve(tree, spelling)
    return admin, gitfile, None


#: What is left of an admin directory whose files a temporary directory's
#: cleaner deleted while it kept the directories: name -> type.
REMNANT = {"index": "f", "logs": "d"}


def is_remnant(admin: Path) -> bool:
    """Whether `admin` is what is left of a registration, not a registration:
    directly under a `worktrees` directory, a real directory holding nothing
    but an `index` file and a `logs` directory (no `gitdir`, `commondir` or
    `HEAD`, so git can neither use it nor say whose it was). Live: the four
    `mstat6-g*` jobs, whose source clones in /tmp lost every file but those
    (final review of e50716e8, N5)."""
    try:
        if not stat.S_ISDIR(os.lstat(admin).st_mode) or admin.parent.name != "worktrees":
            return False
        for name in os.listdir(admin):
            if REMNANT.get(name) != rfs.kind(os.lstat(admin / name).st_mode):
                return False
    except OSError:
        return False
    return True


def registration(tree: Path, read: tuple[Path | None, bytes, str | None] | None = None, *, strict: bool = False
                 ) -> tuple[Registration | None, str | None]:
    """(registration, None), or (None, why) when the tree has none we may use.

    The tree's ``.git`` must be a gitdir file naming an admin directory directly
    under ``<common>/worktrees/``, whose ``gitdir`` backlink names this tree:
    we never act on someone else's registration (design 5.2 step 2). An admin
    directory that is only a remnant (`is_remnant`) answers ``admin-remnant``.
    `read` is the tree's `gitfile_admin`, when the caller already read it: the
    answer is then about those bytes, not a second read of a gitfile that
    another tool may have moved in between.
    """
    admin, gitfile, why = read if read is not None else gitfile_admin(tree, strict=strict)
    if admin is None:
        return None, why
    try:
        if not stat.S_ISDIR(os.lstat(admin).st_mode):
            return None, "admin-missing"
    except FileNotFoundError:
        return None, "admin-missing"
    except OSError:
        if strict:
            raise
        return None, "admin-unreadable"
    try:
        backlink = rfs.read_regular(admin / "gitdir", limit=65536).decode("utf-8", "surrogateescape").strip()
        commondir = rfs.read_regular(admin / "commondir", limit=65536).decode("utf-8", "surrogateescape").strip()
    except OSError as exc:
        if strict:
            raise
        if isinstance(exc, FileNotFoundError) and is_remnant(admin):
            return None, "admin-remnant"
        return None, f"admin-unreadable: {exc}"
    if "\0" in backlink or "\0" in commondir:
        return None, "registration-malformed"
    named = Path(backlink)
    named = named if named.is_absolute() else admin / named
    if not (same_entry(named.parent, tree) and same_entry(named, tree / ".git")):
        return None, "registration-mismatch"
    common = (Path(os.path.realpath(admin / commondir, strict=True)) if strict
              else _resolve(admin, commondir))
    if not same_entry(admin.parent, common / "worktrees"):
        return None, "registration-not-direct"
    return Registration(admin, common, gitfile), None


def backlink(admin: Path) -> Path | None:
    """The tree's ``.git`` an admin directory's ``gitdir`` backlink names
    (resolved), or None when it cannot be read. `git worktree move` rewrites it
    to the tree's new place, and moving the tree back rewrites it again."""
    try:
        text = rfs.read_regular(admin / "gitdir", limit=65536).decode("utf-8", "surrogateescape").strip()
    except OSError:
        return None
    return _resolve(admin, text)


def common_dir(path: Path, timeout: float = 60, cancel: threading.Event | None = None) -> Path | None:
    """The common directory of the repository `path` is in, or None."""
    try:
        out = run(["rev-parse", "--git-common-dir"], cwd=path, timeout=timeout, cancel=cancel).stdout
    except (GitError, OSError):
        return None
    return _resolve(path, out.decode("utf-8", "surrogateescape").strip())


def _git_discovery_overrides() -> bool:
    """An explicit helper policy can admit Git settings the default env drops."""
    ignored = frozenset(GIT_LOCATION_ENV + GIT_PATHSPEC_ENV + (
        "GIT_INDEX_FILE", "GIT_OPTIONAL_LOCKS", "GIT_NO_LAZY_FETCH", "GIT_TERMINAL_PROMPT",
        "GIT_NO_REPLACE_OBJECTS", "GIT_ASKPASS",
    ))
    candidates = {name for name in os.environ
                  if name.startswith("GIT_") and not name.startswith("GIT_TRACE") and name not in ignored}
    # The ordinary census only scans names; construct the selected environment
    # when an ambient variable could actually have been passed through.
    return bool(candidates and candidates.intersection(environment()))


#: `_plain_common_dir`: the walk reached the root and found no repository.
_NO_REPOSITORY = object()
_TRUE = frozenset({"true", "yes", "on", "1"})
_BOOLEANS = _TRUE | {"false", "no", "off", "0"}
#: `rev-parse` itself parses config, and a value it rejects fails the command:
#: core.compression=abc, user.useconfigonly=maybe, index.sparse=maybe and
#: push.default=bogus all do, under Git 2.55. So only names known to be safe
#: pass, each one tried with bad values against real Git; the rest go to Git.
_PLAIN_CORE_BOOLEANS = frozenset({"bare", "filemode", "logallrefupdates", "ignorecase", "precomposeunicode",
                                  "symlinks", "sparsecheckout", "sparsecheckoutcone"})
_PLAIN_CORE_ANY = frozenset({"hookspath", "untrackedcache"})
#: These subsection settings are read lazily by Git, after repository startup.
#: Every admitted section has differential cases with bad values on several
#: keys; an unrecognised section may instead hold a startup-validated setting.
_PLAIN_SUBSECTIONS = frozenset({"remote", "branch", "submodule"})
_PLAIN_SECTION_KEYS = {
    "blame": frozenset({"ignorerevsfile"}),
    "gc": frozenset({"auto", "reflogexpire", "reflogexpireunreachable"}),
    "http": frozenset({"postbuffer", "version"}),
    "pull": frozenset({"ff", "rebase"}),
    "rerere": frozenset({"enabled"}),
    "submodule": frozenset({"active"}),
    "user": frozenset({"name", "email"}),
}
CONFIG_LIMIT = 1 << 20


def _plain_config(path: Path, common: Path, worktree: Path, *, repository: bool = True) -> bool | None:
    """Whether ordinary config turns per-worktree config on; None leaves it to Git.

    Discovery reads config too: a directory with HEAD/objects/refs can still
    be rejected for malformed config or an unsupported repository extension.
    This deliberately accepts less than Git rather than duplicating its parser.
    `repository` is False for a `config.worktree`, where only core settings a
    checkout may keep belong.
    """
    try:
        text = rfs.read_regular(path, limit=CONFIG_LIMIT).decode("utf-8")
    except (OSError, UnicodeError):
        return None
    if not text.isascii() or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
        return None
    section, subsection, per_worktree = "", False, False
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            match = re.fullmatch(r'\[([A-Za-z0-9-]+)( "[^"\\\x00-\x1f]*")?\]', line)
            if match is None:
                return None
            section, subsection = match[1].lower(), match[2] is not None
            if section in {"include", "includeif"}:
                return None
            if subsection and (not repository or section not in _PLAIN_SUBSECTIONS):
                return None
            if not subsection and section not in ({"core", "extensions", *_PLAIN_SECTION_KEYS} if repository
                                                   else {"core"}):
                return None
            continue
        match = re.fullmatch(r'([A-Za-z][A-Za-z0-9-]*)[ \t]*=[ \t]*([^#;"\\\x00-\x08\x0b-\x1f]*|"[^"\\\x00-\x1f]*")', line)
        if not section or match is None:
            return None
        key, value = match[1].lower(), match[2].strip()
        if value.startswith('"') and section in {"core", "extensions"}:
            # Git strips the quotes before reading a value; only values this
            # parser never reads, such as gh's branch notes, may be quoted.
            return None
        if section == "core":
            if key in _PLAIN_CORE_BOOLEANS:
                if value.lower() not in _BOOLEANS or (key == "bare" and not repository and value.lower() in _TRUE):
                    return None
            elif key == "repositoryformatversion":
                if not repository or value not in {"0", "1"}:
                    return None
            elif key == "worktree":
                if not repository or not value or _resolve(common, value) != worktree:
                    return None
            elif key not in _PLAIN_CORE_ANY:
                return None
        elif section == "extensions":
            if key == "worktreeconfig":
                if value.lower() not in _BOOLEANS:
                    return None
                per_worktree = value.lower() in _TRUE
            elif key != "partialclone" or not value:
                return None
        elif not subsection and key not in _PLAIN_SECTION_KEYS[section]:
            return None
    return per_worktree


def _plain_common_dir(path: Path, checkpoint: Callable[[], None]) -> object | None:
    """A certain answer for an ordinary directory: its common directory, or
    `_NO_REPOSITORY` when none is above it. None means ask Git instead."""
    current = Path(os.path.realpath(path))
    if not current.is_dir():
        return None
    device = current.stat().st_dev
    while True:
        checkpoint()
        candidate = current / ".git"
        try:
            candidate_st = os.lstat(candidate)
        except FileNotFoundError:
            # A bare repository can precede a containing checkout during Git
            # discovery, including when cwd is inside its admin directory.
            if os.path.lexists(current / "HEAD"):
                return None
            parent = current.parent
            if parent == current:
                return _NO_REPOSITORY
            if parent.stat().st_dev != device:
                return None
            current = parent
            continue
        if candidate_st.st_uid != os.geteuid():
            return None
        if stat.S_ISDIR(candidate_st.st_mode):
            admin = candidate
        elif stat.S_ISREG(candidate_st.st_mode):
            data = rfs.read_regular(candidate, limit=65536)
            if not data.startswith(b"gitdir: "):
                return None
            pointer = data[len(b"gitdir: "):].removesuffix(b"\n").removesuffix(b"\r")
            if not pointer or pointer != pointer.strip() or any(c in pointer for c in (b"\0", b"\n", b"\r")):
                return None
            admin = _resolve(current, os.fsdecode(pointer))
        else:
            return None
        checkpoint()
        admin_st = os.lstat(admin)
        if not stat.S_ISDIR(admin_st.st_mode) or admin_st.st_uid != os.geteuid() or current.stat().st_uid != os.geteuid():
            return None
        head = rfs.read_regular(admin / "HEAD", limit=4096)
        if re.fullmatch(rb"(?:ref: refs/[^\x00-\x20\x7f]+|[0-9a-fA-F]{40})\n?", head) is None:
            return None
        try:
            pointer = rfs.read_regular(admin / "commondir", limit=65536)
        except FileNotFoundError:
            common = admin
        else:
            pointer = pointer.removesuffix(b"\n").removesuffix(b"\r")
            if not pointer or pointer != pointer.strip() or any(c in pointer for c in (b"\0", b"\n", b"\r")):
                return None
            common = _resolve(admin, os.fsdecode(pointer))
        common_st = os.lstat(common)
        if (not stat.S_ISDIR(common_st.st_mode) or common_st.st_uid != os.geteuid()
                or str(common) != str(common).strip()):
            return None
        if not all((common / name).is_dir() and os.access(common / name, os.X_OK) for name in ("objects", "refs")):
            return None
        per_worktree = _plain_config(common / "config", common, current)
        if per_worktree is None:
            return None
        if per_worktree and os.path.lexists(admin / "config.worktree") and _plain_config(
                admin / "config.worktree", common, current, repository=False) is None:
            return None
        checkpoint()
        return Path(os.path.realpath(common))


def fast_common_dir(path: Path, timeout: float = 60, cancel: threading.Event | None = None, *,
                    checkpoint: Callable[[], None] | None = None,
                    deadline: float | None = None, clock: Callable[[], float] = time.monotonic) -> Path | None:
    """Resolve ordinary checkouts without a process; ask Git for every doubt.

    This is only for retention's repository census. ``common_dir`` remains the
    authority and retains its behavior for every other caller. A caller's
    checkpoint propagates, and even a fallback subprocess gets only the time
    left in this pass; a partial/expired census must never become an answer.
    """
    def check() -> None:
        if checkpoint is not None:
            checkpoint()
        if cancel is not None and cancel.is_set():
            raise Cancelled("repository discovery cancelled")
        if deadline is not None and clock() >= deadline:
            raise GitError("repository discovery deadline")

    check()
    try:
        common = None if _git_discovery_overrides() else _plain_common_dir(path, check)
    except (OSError, ValueError):
        common = None
    check()
    if common is _NO_REPOSITORY:
        return None
    if common is None:
        remaining = timeout if deadline is None else min(timeout, deadline - clock())
        if remaining <= 0:
            raise GitError("repository discovery deadline")
        common = common_dir(path, timeout=remaining, cancel=cancel)
        check()
    return common


#: Larger than any packed-refs a census should read in passing; Git answers it.
PACKED_REFS_LIMIT = 64 << 20

# A deliberately narrow subset of the files backend's packed format. Do not
# reproduce Git's refname parser: a name is any run of printable ASCII after
# `refs/`, so dotted tags count, while spaces, control bytes, non-ASCII,
# unfamiliar headers and other lines need Git.
# Possessive repeats keep validation in the regex engine with no per-line
# Python work or backtracking stack proportional to a large packed-refs file.
# EOF is admitted here so the separate final-LF check remains explicit.
_PACKED_REFS_EOL = rb"(?:\n|\Z)"
_PACKED_REFS_HEADER = rb"(?:# pack-refs with:(?: peeled)?(?: fully-peeled)?(?: sorted)? " + _PACKED_REFS_EOL + rb")?+"
_PACKED_REFS_NAME = rb"refs/[!-~]++"
_PACKED_REFS_SEPARATOR = rb" "
_PACKED_REFS_FORMATS = tuple(
    re.compile(_PACKED_REFS_HEADER
               + rb"(?:" + oid + _PACKED_REFS_SEPARATOR + _PACKED_REFS_NAME + _PACKED_REFS_EOL
               + rb"(?:\^" + oid + _PACKED_REFS_EOL + rb")?+)*+")
    for oid in (rb"[0-9a-f]{40}", rb"[0-9a-f]{64}")
)


def no_refs_under(common: Path, prefix: str) -> bool:
    """True when the files ref store proves no ref starts with `prefix`.

    `prefix` may be a whole ref name. Only ever a negative, and False only means
    ask `refs_under`: a loose folder, a packed line, a reftable store or any
    unreadable file all leave it to Git. So do a common directory redirect,
    prefixes outside `refs/` (which Git may parse as options), non-ASCII
    spelling (Git may normalize it), and Git's pattern characters.
    Packed refs must use a supported exact format, including one ASCII space
    between oid and name and a final LF. A job's salvage search asks this of
    every repository in the census, where a `for-each-ref` for each would take
    most of the pass.
    """
    if not prefix.startswith("refs/"):
        return False
    if not prefix.isascii() or any(character in prefix for character in "*?[\\"):
        return False
    try:
        if (os.path.lexists(common / "commondir") or os.path.lexists(common / "reftable")
                or os.path.lexists(common / prefix.rstrip("/"))):
            return False
        try:
            packed = rfs.read_regular(common / "packed-refs", limit=PACKED_REFS_LIMIT)
        except FileNotFoundError:
            return True
    except (OSError, ValueError):
        return False
    if not packed.endswith(b"\n"):
        return False
    if not any(pattern.fullmatch(packed) is not None for pattern in _PACKED_REFS_FORMATS):
        return False
    return (" " + prefix).encode() not in packed


def find_registration(repository: Path, tree: Path, timeout: float = 60,
                      cancel: threading.Event | None = None) -> Registration | None:
    """The registration whose backlink names `tree` when the tree itself is gone."""
    common = common_dir(repository, timeout, cancel)
    return None if common is None else registration_in(common, tree)


def registration_in(common: Path, tree: Path, *, named: bool = False) -> Registration | None:
    """The admin directory directly under ``<common>/worktrees`` whose ``gitdir``
    backlink names `tree`, or None. With `named`, only those named after the
    tree: git names a registration by its tree's basename (with digits added
    when that is taken), and `git worktree move` keeps the name, so a search of
    many repositories reads only the few that can be the tree's."""
    wanted = os.path.realpath(tree / ".git")
    pattern = re.compile(re.escape(tree.name) + r"[0-9]*")
    try:
        admins = sorted((common / "worktrees").iterdir())
    except OSError:
        return None
    for admin in admins:
        if named and not pattern.fullmatch(admin.name):
            continue
        try:
            backlink = rfs.read_regular(admin / "gitdir", limit=65536).decode("utf-8", "surrogateescape").strip()
        except OSError:
            continue
        if os.path.realpath(_resolve(admin, backlink)) == wanted:
            return Registration(Path(os.path.realpath(admin)), common, b"")
    return None


def moved_tree(common: Path, tree: Path) -> Path | None:
    """A live checkout under the registration id allocated for ``tree``.

    Git keeps that id across ``worktree move``. Confirm both directions of
    the registration before treating an unrelated path as a moved checkout;
    the caller keeps the job and never acts on that checkout or registration.
    """
    pattern = re.compile(re.escape(tree.name) + r"[0-9]*")
    try:
        admins = sorted((common / "worktrees").iterdir())
    except OSError:
        return None
    for admin in admins:
        if not pattern.fullmatch(admin.name) or admin.is_symlink():
            continue
        try:
            backlink = rfs.read_regular(admin / "gitdir", limit=65536).decode("utf-8", "surrogateescape").strip()
            gitfile = _resolve(admin, backlink)
            if gitfile.name != ".git" or gitfile.parent == tree or not os.path.lexists(gitfile.parent):
                continue
            reg, _ = registration(gitfile.parent)
        except OSError:
            continue
        if reg is not None and reg.admin == admin and reg.common == common:
            return gitfile.parent
    return None


def named_admin(common: Path, tree: Path) -> Path | None:
    """A registration id Git could have allocated for `tree`, regardless of
    its current backlink. Moves change the backlink and checkout path, but
    keep this id. A caller that missed the registration and moved checkout
    must keep the job while such an id exists rather than infer their absence
    from two reads that a move can invalidate. An unreadable listing raises:
    it cannot prove that no registration remains.
    """
    pattern = re.compile(re.escape(tree.name) + r"[0-9]*")
    try:
        admins = sorted((common / "worktrees").iterdir())
    except FileNotFoundError:
        return None
    return next((admin for admin in admins if pattern.fullmatch(admin.name)), None)


def repository_near(path: Path, timeout: float = 60, cancel: threading.Event | None = None) -> Path | None:
    """For a directory that is gone: the common directory of the repository its
    nearest existing ancestor is in, or, when git cannot use that (a linked
    checkout whose admin directory was removed), the one whose
    ``worktrees/<id>`` the first ``.git`` file above it names. None when
    neither is there. Only a hint: a caller confirms it (a registration's
    backlink, the job's own salvage refs) before acting on it."""
    ancestor = path
    while not os.path.isdir(ancestor):
        if ancestor.parent == ancestor:
            return None
        ancestor = ancestor.parent
    common = common_dir(ancestor, timeout, cancel)
    if common is not None:
        return common
    for candidate in (ancestor, *ancestor.parents):
        if not os.path.lexists(candidate / ".git"):
            continue
        admin, _, _ = gitfile_admin(candidate)
        if admin is not None and admin.parent.name == "worktrees" and os.path.isdir(admin.parent.parent / "objects"):
            return admin.parent.parent
        return None
    return None


def refs_under(common: Path, prefix: str, *, timeout: float = 120,
               cancel: threading.Event | None = None) -> dict[str, str]:
    """ref -> object id of every ref under `prefix` (one `for-each-ref`)."""
    out = run(["for-each-ref", "--format=%(refname) %(objectname)", prefix], git_dir=common,
              timeout=timeout, cancel=cancel).stdout.decode("utf-8", "surrogateescape")
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


def registration_of(common: str | os.PathLike, tree: str | os.PathLike, *, strict: bool = False) -> Path | None:
    """`tree`'s registration in the repository whose common directory is `common`: the admin
    directory directly under ``<common>/worktrees`` whose ``gitdir`` backlink names ``tree/.git``,
    or None. The repository answers, not the tree: a gitfile can be missing or name somewhere
    else (C-6.20). A backlink that cannot be read, or holds a NUL, names no tree. A ``worktrees``
    folder that cannot be read raises OSError, not None."""
    wanted = Path(tree) / ".git"
    container = Path(common) / "worktrees"
    try:
        if strict and not stat.S_ISDIR(os.lstat(container).st_mode):
            raise OSError(errno.ELOOP, "the registration container is not a real directory")
        admins = sorted(container.iterdir())
    except FileNotFoundError:
        return None
    matches = []
    for admin in admins:
        try:
            is_directory = stat.S_ISDIR(os.lstat(admin).st_mode)
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
            continue
        if not is_directory:
            continue       # never follow a link out of the repository
        try:
            backlink = rfs.read_regular(admin / "gitdir", limit=65536).decode("utf-8", "surrogateescape").strip()
        except FileNotFoundError:
            continue       # another add has not written its backlink, or an admin just went
        except OSError:
            if strict:
                raise
            continue
        if "\0" in backlink:
            continue       # corrupt: no path holds a NUL, and realpath raises ValueError on one
        named = Path(backlink)
        named = named if named.is_absolute() else admin / named
        if same_entry(named.parent, Path(tree)) and same_entry(named, wanted):
            matches.append(admin)
    if strict and len(matches) > 1:
        raise OSError(errno.EINVAL, "more than one registration names the worktree")
    return matches[0] if len(matches) == 1 else None


def discard_registration(repository: str | os.PathLike, tree: str | os.PathLike, *,
                         timeout: float = 60, common: str | os.PathLike | None = None) -> Path | None:
    """Remove `tree`'s own registration from `repository`, and nothing else.

    Only the admin directory directly under ``<common>/worktrees`` whose
    ``gitdir`` backlink names ``tree/.git`` is deleted, and only if it is not
    locked (a lock is someone's claim: retention's, or a person's `git worktree
    lock`). A repository-wide `git worktree prune` would also drop every other
    registration whose tree is missing at that moment, with the commits only
    its HEAD and reflogs hold (d635: never run a repository-wide prune). Best
    effort, for callers about to re-add the tree: returns the directory
    removed, or None.

    `common`, when the caller has it, is the repository's common directory, and
    git does not run. Git cannot always run there: a submodule's enters its
    `core.worktree`, which can have gone with its checkout, and a bare repository
    is refused under `safe.bareRepository=explicit` (C-6.20).
    """
    try:
        if common is None:
            out = run(["rev-parse", "--git-common-dir"], cwd=Path(repository), timeout=timeout).stdout
            common = _resolve(Path(repository), out.decode("utf-8", "surrogateescape").strip())
        admin = registration_of(common, tree)
    except (GitError, OSError):
        return None
    if admin is None or os.path.lexists(admin / "locked"):
        return None
    shutil.rmtree(admin, ignore_errors=True)
    return admin


def object_format(common: Path, cancel: threading.Event | None = None) -> str:
    out = run(["rev-parse", "--show-object-format"], git_dir=common, cancel=cancel).stdout.decode().strip()
    if out not in ("sha1", "sha256"):
        raise GitError(f"unknown object format {out!r}")
    return out


# --- what is held elsewhere --------------------------------------------------------

_SCP = re.compile(r"^[A-Za-z0-9._~-]+@([A-Za-z0-9.-]+):(?!/)")
_URL = re.compile(r"^(?:https?|ssh|git|git\+ssh|ssh\+git)://([^/]+)/", re.IGNORECASE)


def network_url(url: str) -> bool:
    """A remote on another machine: a URL with a host, or scp-like
    ``user@host:path``, whose host is not this one (`localhost`, a loopback
    address, a `.local` name: a clone on the same disk holds nothing
    elsewhere; review of the revision-4 build)."""
    match = _URL.match(url) or _SCP.match(url)
    return match is not None and not rfs.this_machine(match.group(1))


def network_remotes(common: Path, cancel: threading.Event | None = None) -> dict[str, str]:
    out = run(["config", "--get-regexp", r"^remote\..+\.url$"], git_dir=common, ok=(0, 1),
              cancel=cancel).stdout.decode("utf-8", "surrogateescape")
    remotes: dict[str, str] = {}
    for line in out.splitlines():
        key, _, url = line.partition(" ")
        name = key[len("remote."):-len(".url")]
        if name and not any(c in name for c in "*?[\\") and network_url(url.strip()):
            remotes[name] = url.strip()
    return remotes


def baseline_held(common: Path, baseline: str | None, held: list[str], *, timeout: float = 600,
                  cancel: threading.Event | None = None) -> bool:
    """Whether a network remote's refs reach the commit a job started from.
    Then its bundle carries only what the job itself added; otherwise it
    carries the shared history too, paid again by every job of the
    repository (no network remote, a remote never fetched or fetched only
    for `gh-pages`, or refs from long ago: review of the revision-4 build)."""
    if not baseline or not held or not classify(common, [baseline], timeout=timeout, cancel=cancel)["commit"]:
        return False
    return held_commit(common, baseline, held, timeout=timeout, cancel=cancel)


def held_arguments(remotes: dict[str, str]) -> list[str]:
    return [f"--glob=refs/remotes/{name}/*" for name in sorted(remotes)]


def held_state(common: Path, remotes: dict[str, str], cancel: threading.Event | None = None) -> str:
    """A digest of every remote-tracking ref of `remotes`, names and values: a
    bundle made against one state has prerequisites the next may no longer
    hold (a branch deleted on the server, then fetched with --prune)."""
    if not remotes:
        return ""
    out = run(["for-each-ref", "--format=%(objectname) %(refname)",
               *[f"refs/remotes/{name}/" for name in sorted(remotes)]], git_dir=common, cancel=cancel).stdout
    return hashlib.sha256(out).hexdigest()


def is_ancestor(git_dir: Path, ancestor: str, descendant: str, *, cancel: threading.Event | None = None) -> bool:
    return run(["merge-base", "--is-ancestor", ancestor, descendant], git_dir=git_dir, ok=(0, 1),
               timeout=600, cancel=cancel).returncode == 0


def held_commit(git_dir: Path, commit: str, held: list[str], *, timeout: float = 600,
                cancel: threading.Event | None = None) -> bool:
    """Whether the held remote-tracking refs reach `commit` (then so do they
    every commit it reaches, and a bundle of it would be empty)."""
    if not held:
        return False
    out = run(["rev-list", "-n", "1", commit, "--not", *held], git_dir=git_dir, timeout=timeout,
              cancel=cancel).stdout
    return not out.strip()


def history_bytes(git_dir: Path, heads: Iterable[str], held: list[str], *, timeout: float = 600,
                  cancel: threading.Event | None = None) -> int:
    """What a bundle of `heads` against `held` would carry, measured as the
    bytes the objects take on disk here (`rev-list --objects --disk-usage`):
    every object reachable from the heads that the held refs do not reach.
    With no network remote, `held` is empty and this is the whole history
    (final review of e50716e8, N1). Heads that are not commits here are
    skipped. An estimate: `git bundle` packs the objects again."""
    wanted = sorted({h for h in heads if h})
    if not wanted:
        return 0
    commits = sorted(classify(git_dir, wanted, timeout=timeout, cancel=cancel)["commit"])
    if not commits:
        return 0
    args = ["rev-list", "--objects", "--disk-usage", *commits]
    if held:
        args += ["--not", *held]
    out = run(args, git_dir=git_dir, timeout=timeout, cancel=cancel).stdout.decode().strip()
    return int(out or 0)


def temp_roots() -> set[str]:
    """Directories whose contents the system or a person may delete at any time."""
    from .home_paths import checked_override
    return {os.path.realpath(p) for p in (*TEMP_ROOTS, tempfile.gettempdir(),
                                          checked_override("TMPDIR", os.environ.get("TMPDIR")) or "/tmp")}


def partial_clone(git_dir: Path, *, cancel: threading.Event | None = None) -> bool:
    """Check the config markers for an object store with a promisor remote."""
    promisor = run(["config", "--type=bool", "--get-regexp", r"^remote\..+\.promisor$"],
                   git_dir=git_dir, ok=(0, 1), cancel=cancel)
    if any(line.endswith(b" true") for line in promisor.stdout.splitlines()):
        return True
    clone_filter = run(["config", "--get-regexp", r"^remote\..+\.partialclonefilter$"],
                       git_dir=git_dir, ok=(0, 1), cancel=cancel)
    if clone_filter.returncode == 0:
        return True
    partial = run(["config", "--get", "extensions.partialclone"], git_dir=git_dir, ok=(0, 1), cancel=cancel)
    return bool(partial.stdout.strip())


def scratch_reason(common: Path, state_root: Path, remotes: dict[str, str],
                   cancel: threading.Event | None = None) -> str | None:
    """Why a repository cannot be trusted to keep a blob, or None.

    Omission (leaving a tracked file out of the byte archive) is allowed only
    in a repository that is not itself scratch: not under a temporary directory
    or the state root, not named as scratch, with its own complete object store
    (no alternates, not shallow, not a partial clone), and with a network remote.
    When in doubt, the bytes are archived.
    """
    top = common.parent if common.name == ".git" else common
    real = os.path.realpath(top)
    for root in temp_roots():
        if real == root or real.startswith(root.rstrip("/") + "/"):
            return "temporary directory"
    state = os.path.realpath(state_root)
    if real == state or real.startswith(state + "/"):
        return "inside the subfleet state root"
    if any("scratch" in part.lower() or part.lower() in ("tmp", "temp", ".tmp") for part in Path(real).parts):
        return "scratch path"
    if (common / "objects" / "info" / "alternates").exists():
        return "borrows objects (alternates)"
    if (common / "shallow").exists():
        return "shallow clone"
    try:
        if partial_clone(common, cancel=cancel):
            return "partial clone"
    except GitError as exc:
        return f"config unreadable: {exc}"
    if not remotes:
        return "no network remote"
    return None


def omission_map(common: Path, heads: Iterable[str], held: list[str], *, timeout: float = 300,
                 cancel: threading.Event | None = None) -> tuple[dict[str, dict[str, int]], list[str]]:
    """path -> {blob id: size} over commits the held refs reach, near `heads`.

    For each head: itself when held, else the boundary commits of its unheld
    history (held parents of unpushed commits). A blob at the same path in one
    of their trees is reachable from a remote-tracking ref.
    """
    if not held:
        return {}, []
    candidates: list[str] = []
    for head in heads:
        if not head:
            continue
        out = run(["rev-list", "--boundary", head, "--not", *held], git_dir=common, timeout=timeout,
                  cancel=cancel).stdout.decode()
        lines = out.split()
        if not lines:
            candidates.append(head)
        candidates.extend(line[1:] for line in lines if line.startswith("-"))
    seen: list[str] = []
    for commit in candidates:
        if commit not in seen:
            seen.append(commit)
    blobs: dict[str, dict[str, int]] = {}
    for commit in seen[:8]:
        out = run(["ls-tree", "-r", "-z", "-l", "--full-tree", commit], git_dir=common, timeout=timeout,
                  cancel=cancel).stdout
        for record in out.split(b"\0"):
            if not record:
                continue
            meta, _, path = record.partition(b"\t")
            mode, kind, oid, size = meta.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                continue
            blobs.setdefault(os.fsdecode(path), {})[oid.decode()] = int(size)
    return blobs, seen[:8]


def _fold(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


class Ignored:
    """Which directories of a worktree git says hold only ignored, untracked
    files (d635 disk relief).

    Built from one `ls-files --cached --others --exclude-standard` (every
    tracked path, and every untracked file no ignore rule covers; a nested
    repository is listed as its directory). A directory is *clear* when none
    of those paths is it, inside it, or one of its parents.
    """

    def __init__(self, paths: Iterable[str]):
        # Compared folded: git prints the index's case and precomposed (NFC)
        # names, the walk sees the disk's; APFS matches names regardless of
        # case and normalization. Folding only merges names, so it can make a
        # directory less clear, never more (when in doubt, archive the bytes).
        self.paths = sorted({_fold(p.rstrip("/")) for p in paths if p})
        self.members = set(self.paths)

    @classmethod
    def of(cls, admin: Path, tree: Path, *, timeout: float = 600,
           cancel: threading.Event | None = None) -> Ignored:
        out = run([f"--work-tree={tree}", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                  git_dir=admin, cwd=tree, timeout=timeout, cancel=cancel).stdout
        return cls(os.fsdecode(p) for p in out.split(b"\0") if p)

    def clear(self, rel: str) -> bool:
        rel = _fold(rel)
        if not rel or rel in self.members:
            return False
        parts = rel.split("/")
        if any("/".join(parts[:n]) in self.members for n in range(1, len(parts))):
            return False
        prefix = rel + "/"
        at = bisect.bisect_left(self.paths, prefix)
        return not (at < len(self.paths) and self.paths[at].startswith(prefix))


def blob_id(data: bytes, fmt: str) -> str:
    h = hashlib.new(fmt)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


class ObjectReader:
    """``git cat-file --batch``: whole objects, each hashed here (Astra finding 1).

    Git does not check an object's hash when it reads it, so a loose object
    whose zlib stream is intact but whose bytes are wrong would be trusted by
    ``--batch-check`` and by anchoring. Reading the full object and hashing it
    is the only check that counts.
    """

    def __init__(self, common: Path, fmt: str, cancel: threading.Event | None = None):
        self.fmt = fmt
        self.cancel = cancel
        self.common = common
        self.argv = ["git", *GIT_CONFIG, f"--git-dir={common}", "cat-file", "--batch"]
        self.process = self._start()

    def _start(self) -> subprocess.Popen:
        guarded = _COMMAND_GUARD.get()
        extra = None
        if guarded is not None:
            check, extra, _ = guarded
            check(("cat-file", "--batch"), self.common, None)
        return subprocess.Popen(rqos.argv(self.argv), env=environment(extra), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def verify(self, oid: str, expect_type: str = "blob") -> bool:
        """True only if the whole object reads back and hashes to `oid`. A
        damaged object can make git die mid-stream; that answers False, and the
        next object gets a fresh reader."""
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("object verification cancelled")
        try:
            return self._verify(oid, expect_type)
        except (OSError, ValueError, GitError):
            self.close()
            self.process = self._start()
            return False

    def _verify(self, oid: str, expect_type: str) -> bool:
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(oid.encode() + b"\n")
        self.process.stdin.flush()
        header = self.process.stdout.readline()
        parts = header.split()
        if len(parts) != 3 or parts[0].decode() != oid:
            if not header:
                raise GitError("cat-file stopped")
            return False          # "<oid> missing"
        kind, size = parts[1].decode(), int(parts[2])
        h = hashlib.new(self.fmt)
        h.update(kind.encode() + b" %d\0" % size)
        remaining = size
        while remaining:
            chunk = self.process.stdout.read(min(remaining, rfs.CHUNK))
            if not chunk:
                raise GitError("cat-file ended early")
            h.update(chunk)
            remaining -= len(chunk)
        if self.process.stdout.read(1) != b"\n":   # the newline after the object
            raise GitError("cat-file stream out of step")
        return kind == expect_type and h.hexdigest() == oid

    def close(self) -> None:
        try:
            if self.process.stdin:
                self.process.stdin.close()
            self.process.wait(timeout=30)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()

    def __enter__(self) -> ObjectReader:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# --- objects the admin directory names ------------------------------------------

def _token_pattern(fmt: str) -> re.Pattern[bytes]:
    n = 40 if fmt == "sha1" else 64
    return re.compile(rb"(?<![0-9a-f])[0-9a-f]{%d}(?![0-9a-f])" % n)


def admin_objects(admin: Path, fmt: str, *, timeout: float = 300,
                  cancel: threading.Event | None = None) -> dict[str, set[str]]:
    """Every object id the admin directory names, by type (and those missing).

    Three sources, so neither ref backend nor git's internal file names need to
    be enumerated: every hex token in every file of the directory (HEAD, the
    pseudo-refs, reflogs, rebase, sequencer and bisect state), git's own view of
    the per-worktree refs, HEAD and its reflog (for the reftable backend), and
    the index (``ls-files --stage``; a gitlink's commit lives in the submodule).
    """
    check_read(git_dir=admin)
    strict = active_command_guard() is not None
    tokens: set[str] = set()
    pattern = _token_pattern(fmt)
    with rfs._cleanup([None]) as owner:
        owner.resources[0] = os.open(admin, rfs.O_DIR)
        fd = owner.resources[0]
        iterator = rfs.walk(fd)
        with rfs._cleanup((iterator,), close=lambda it: it.close()):
            for rel, st, parent, name in iterator:
                if not rel or rel == "index" or rel.split("/")[0] == "modules" or not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size > 256 * 1024 * 1024:
                    if strict:
                        raise GitError(f"admin metadata exceeds the complete-read bound: {admin / rel}")
                    continue
                try:
                    handle = os.open(name, rfs.O_FILE, dir_fd=parent)
                except OSError as exc:
                    if strict:
                        raise GitError(f"admin metadata could not be read whole: {admin / rel}") from exc
                    continue
                try:
                    data = b"".join(iter(lambda: os.read(handle, rfs.CHUNK), b""))
                finally:
                    os.close(handle)
                tokens.update(m.decode() for m in pattern.findall(data))
    refs = run(["for-each-ref", "--format=%(objectname)", *WORKTREE_REF_PREFIXES], git_dir=admin, ok=(0, 1),
               timeout=timeout, cancel=cancel).stdout.decode().split()
    tokens.update(refs)
    for name in PSEUDO_REFS:
        out = run(["rev-parse", "--verify", "--quiet", name], git_dir=admin, ok=(0, 1), timeout=timeout,
                  cancel=cancel).stdout.decode().strip()
        if out:
            tokens.add(out)
    reflog = run(["reflog", "show", "--format=%H", "HEAD", "--"], git_dir=admin, ok=(0, 1, 128),
                 timeout=timeout, cancel=cancel).stdout.decode().split()
    tokens.update(reflog)
    index_blobs: set[str] = set()
    if (admin / "index").exists():
        out = run(["ls-files", "--stage", "-z"], git_dir=admin, timeout=timeout, cancel=cancel).stdout
        for record in out.split(b"\0"):
            if not record:
                continue
            meta = record.partition(b"\t")[0].split()
            if len(meta) == 3 and meta[0] != b"160000":
                index_blobs.add(meta[1].decode())
    zero = "0" * (40 if fmt == "sha1" else 64)
    tokens.discard(zero)
    typed = classify(admin, tokens | index_blobs, timeout=timeout, cancel=cancel)
    typed["index"] = {oid for oid in index_blobs if oid in typed["blob"]}
    return typed


def no_objects() -> dict[str, set[str]]:
    """What `admin_objects` answers for a job with no registration."""
    return {"commit": set(), "tree": set(), "blob": set(), "tag": set(), "missing": set(), "index": set()}


def classify(git_dir: Path, oids: Iterable[str], *, timeout: float = 300,
             cancel: threading.Event | None = None) -> dict[str, set[str]]:
    typed: dict[str, set[str]] = {"commit": set(), "tree": set(), "blob": set(), "tag": set(), "missing": set()}
    ordered = sorted(set(oids))
    if not ordered:
        return typed
    out = run(["cat-file", "--batch-check=%(objectname) %(objecttype)"], git_dir=git_dir,
              stdin=("\n".join(ordered) + "\n").encode(), timeout=timeout, cancel=cancel).stdout.decode()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] in typed:
            typed[parts[1]].add(parts[0])
        elif parts and parts[-1] == "missing":
            typed["missing"].add(parts[0])
    return typed


def peel_tags(git_dir: Path, tags: Iterable[str], *, cancel: threading.Event | None = None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"commit": set(), "tree": set(), "blob": set()}
    for tag in sorted(tags):
        target = run(["rev-parse", "--verify", "--quiet", f"{tag}^{{}}"], git_dir=git_dir, ok=(0, 1),
                     cancel=cancel).stdout.decode().strip()
        if target:
            kind = run(["cat-file", "-t", target], git_dir=git_dir, cancel=cancel).stdout.decode().strip()
            if kind in out:
                out[kind].add(target)
    return out


# --- the anchor and the bundle --------------------------------------------------------

def _mktree(git_dir: Path, entries: list[tuple[str, str, str, str]], cancel: threading.Event | None) -> str:
    """entries: (mode, type, oid, name)."""
    body = b"".join(f"{mode} {kind} {oid}\t{name}".encode() + b"\0" for mode, kind, oid, name in sorted(entries, key=lambda e: e[3]))
    return run(["mktree", "-z"], git_dir=git_dir, stdin=body, cancel=cancel).stdout.decode().strip()


def _commit(git_dir: Path, tree: str, parents: list[str], message: str, cancel: threading.Event | None) -> str:
    args = ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    args += ["-m", message]
    return run(args, git_dir=git_dir, env=ANCHOR_IDENTITY, cancel=cancel).stdout.decode().strip()


def make_anchor(git_dir: Path, job_id: str, objects: dict[str, set[str]], extra_commits: Iterable[str], *,
                cancel: threading.Event | None = None) -> str:
    """One commit that reaches every object in `objects` and every extra commit.

    Its tree holds ``index/`` (every staged blob, named by id), ``trees/`` and
    ``blobs/`` (trees and blobs the admin directory names). Its parents are the
    named commits, reduced to independent tips, 64 at a time through part
    commits. Author, committer and dates are fixed, so the same inputs give the
    same commit and anchoring is idempotent (Opus finding 2).
    """
    commits = sorted(set(objects.get("commit", ())) | {c for c in extra_commits if c})
    peeled = peel_tags(git_dir, objects.get("tag", ()), cancel=cancel)
    commits = sorted(set(commits) | peeled["commit"])
    if 1 < len(commits) <= 4000:
        reduced = run(["merge-base", "--independent", *commits], git_dir=git_dir, timeout=600,
                      cancel=cancel).stdout.decode().split()
        commits = sorted(set(reduced))
    root: list[tuple[str, str, str, str]] = []
    index = sorted(objects.get("index", ()))
    if index:
        root.append(("040000", "tree", _mktree(git_dir, [("100644", "blob", b, b) for b in index], cancel), "index"))
    trees = sorted(set(objects.get("tree", ())) | peeled["tree"])
    if trees:
        root.append(("040000", "tree", _mktree(git_dir, [("040000", "tree", t, t) for t in trees], cancel), "trees"))
    blobs = sorted((set(objects.get("blob", ())) - set(index)) | peeled["blob"])
    if blobs:
        root.append(("040000", "tree", _mktree(git_dir, [("100644", "blob", b, b) for b in blobs], cancel), "blobs"))
    tree = _mktree(git_dir, root, cancel)
    parents = commits
    if len(parents) > MAX_PARENTS:
        empty = _mktree(git_dir, [], cancel)
        parents = [_commit(git_dir, empty, parents[i:i + MAX_PARENTS], f"subfleet retention anchor part {i // MAX_PARENTS} for {job_id}\n", cancel)
                   for i in range(0, len(parents), MAX_PARENTS)]
    return _commit(git_dir, tree, parents, f"subfleet retention anchor for {job_id}\n", cancel)


def anchor_ref(job_id: str, commit: str) -> str:
    return f"{ARCHIVE_NAMESPACE}/{job_id}/{commit}"


def create_ref(git_dir: Path, ref: str, commit: str, *, cancel: threading.Event | None = None) -> None:
    """Create-only; an existing ref already equal to `commit` is success (Opus finding 2)."""
    try:
        run(["update-ref", "--no-deref", ref, commit, ""], git_dir=git_dir, cancel=cancel)
        return
    except GitError as error:
        current = run(["rev-parse", "--verify", "--quiet", ref], git_dir=git_dir, ok=(0, 1),
                      cancel=cancel).stdout.decode().strip()
        if current != commit:
            raise GitError(f"{ref} exists and names {current or 'nothing'}, not {commit}") from error


def resolve(git_dir: Path, ref: str, *, cancel: threading.Event | None = None) -> str | None:
    out = run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], git_dir=git_dir, ok=(0, 1),
              cancel=cancel).stdout.decode().strip()
    return out or None


def create_bundle(git_dir: Path, path: Path, refs: list[str], held: list[str], *, timeout: float = 3600,
                  cancel: threading.Event | None = None) -> None:
    args = ["bundle", "create", str(path), *refs]
    config: tuple[str, ...] = ()
    if held:
        args += ["--not", *held]
        # The sparse walk can repack blobs the anchor names at different paths.
        # In a partial clone, those blobs may only live at the promisor remote.
        try:
            if not partial_clone(git_dir, cancel=cancel):
                config = ("pack.useSparse=false",)
        except GitError:
            # A failed probe, such as a timeout, leaves the bundle attempt on
            # Git's default walk. Bundle creation can still fail on bad config.
            pass
    run(args, git_dir=git_dir, timeout=timeout, cancel=cancel, config=config)
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        rfs.fullsync(fd)
    finally:
        os.close(fd)


def bundle_heads(path: Path, *, cancel: threading.Event | None = None) -> dict[str, str]:
    out = run(["bundle", "list-heads", str(path)], cwd=path.parent, cancel=cancel).stdout.decode("utf-8", "surrogateescape")
    heads: dict[str, str] = {}
    for line in out.splitlines():
        oid, _, ref = line.partition(" ")
        if ref:
            heads[ref] = oid
    return heads


def _pack_offset(path: Path) -> int:
    with open(path, "rb") as stream:
        first = stream.readline()
        if not first.startswith(b"# v2 git bundle") and not first.startswith(b"# v3 git bundle"):
            raise GitError("not a git bundle")
        while True:
            line = stream.readline()
            if not line:
                raise GitError("bundle header has no end")
            if line == b"\n":
                return stream.tell()


def verify_bundle(git_dir: Path, path: Path, expected: dict[str, str], fmt: str, scratch: Path, *,
                  timeout: float = 3600, cancel: threading.Event | None = None) -> None:
    """Read the bundle back: its header in the source repository (prerequisites
    present), its heads, and every object in its pack, hashed by ``index-pack``
    in a throwaway repository that borrows the source's objects only to resolve
    thin deltas."""
    run(["bundle", "verify", "--quiet", str(path)], git_dir=git_dir, timeout=timeout, cancel=cancel)
    heads = bundle_heads(path, cancel=cancel)
    for ref, oid in expected.items():
        if heads.get(ref) != oid:
            raise GitError(f"bundle lacks {ref} at {oid}")
    rfs.remove_own_tree(scratch)
    run(["init", "--quiet", "--bare", f"--object-format={fmt}", str(scratch)], timeout=120, cancel=cancel)
    try:
        objects = Path(os.path.realpath(git_dir / "objects"))
        common_file = git_dir / "commondir"
        if common_file.exists():
            objects = _resolve(git_dir, common_file.read_text().strip()) / "objects"
        (scratch / "objects" / "info" / "alternates").write_text(str(objects) + "\n")
        offset = _pack_offset(path)
        with open(path, "rb") as stream:
            stream.seek(offset)
            run(["index-pack", "--stdin", "--fix-thin"], git_dir=scratch, stdin_file=stream,
                timeout=timeout, cancel=cancel)
    finally:
        rfs.remove_own_tree(scratch)


def late_anchor(git_dir: Path, job_id: str, data: Iterable[bytes], fmt: str, *,
                cancel: threading.Event | None = None) -> str | None:
    """Anchor the objects named in admin files that changed after the final
    check, so a commit made in the quarantined tree stays reachable."""
    pattern = _token_pattern(fmt)
    tokens: set[str] = set()
    for blob in data:
        tokens.update(m.decode() for m in pattern.findall(blob))
    typed = classify(git_dir, tokens, cancel=cancel)
    if not (typed["commit"] or typed["tree"] or typed["blob"] or typed["tag"]):
        return None
    commit = make_anchor(git_dir, job_id + "-late", typed, (), cancel=cancel)
    create_ref(git_dir, f"{ARCHIVE_NAMESPACE}/{job_id}/late-{commit}", commit, cancel=cancel)
    return commit


def reachable_commits(git_dir: Path, tips: Iterable[str], *, cancel: threading.Event | None = None) -> set[str]:
    tips = sorted({t for t in tips if t})
    if not tips:
        return set()
    out = run(["rev-list", "--stdin"], git_dir=git_dir, stdin=("\n".join(tips) + "\n").encode(),
              timeout=600, cancel=cancel).stdout.decode().split()
    return set(out)


Check = Callable[[], None]
