"""D-READ-ROOT1: what a read-only Codex lane command may read.

Until this change a read-only Codex attempt ran `codex exec --sandbox read-only`,
whose seatbelt has `(allow file-read*)`: a lane command could read any file the
user can. The lane reach canary of 2026-12-01 (job 20261201-074113-reach-canary-r1,
codex-2, gpt-6.2-sol) read a file beside its root and one at the home folder's top.

A read-only attempt now runs under a Subfleet-owned Codex permission profile
instead. `-c default_permissions="subfleet_job"` selects it, and
`permissions.subfleet_job.filesystem` lists every place a command may read:

- `:minimal`, Codex's platform set (system libraries, /usr, /bin, /etc);
- the job's working folder, and an isolated review's review root (realpath);
- the git storage those checkouts use (`dependencies.git_storage`), so `git`
  works in a linked worktree whose objects live in another repository;
- the toolchain folders in `TOOLCHAIN_READ` that exist (Homebrew's program and
  library folders, not its `var` or `etc`);
- for a publish-denied job (a review), the folders its git/gh wrappers need: the
  wrapper folder, the daemon's interpreter and the subfleet package.

`:slash_tmp` and `:tmpdir` are set to "none": a custom profile otherwise lets a
command read and write /private/tmp (real Codex 0.169.1, verified 2026-12-01),
and other sessions' scratch folders live there. Nothing else is listed, so the
rest of the home folder, other jobs' folders under ~/.subfleet, ~/.claude,
~/.codex, /private/tmp, /var/folders, /Users and /Volumes are refused.

Commands run without a login shell (`allow_login_shell=false`). A login zsh runs
/etc/zprofile, whose `path_helper` moves /usr/bin ahead of the launch's PATH;
today ~/.zprofile (`brew shellenv`) then puts Homebrew first again, but the
profile refuses ~/.zprofile, so a login shell would find Apple's /usr/bin/git and
/usr/bin/python3 instead of the daemon's PATH order. Without the login shell the
launch's PATH stands as given, which also keeps a review's git/gh wrappers first.

`--sandbox` is not passed with the profile: given both, Codex 0.169.1 runs the
built-in `:read-only` policy and ignores the profile (verified 2026-12-01).

Fail closed: if a place cannot be resolved, a job folder is the home folder or
one above it, or a path holds a character the inline TOML table cannot carry
safely, the launch is refused with reason
`codex-read-profile`; it never falls back to `--sandbox read-only`.

Writable (workspace-write) attempts keep `--sandbox workspace-write` in this
change; their read reach is unchanged.
"""

from __future__ import annotations

import json
import os
import pwd
import sys
from pathlib import Path
from typing import Iterable

from .base import AdapterError

PROFILE = "subfleet_job"
#: Folders a lane command may read when they exist: Homebrew's programs (rg, gh, jq,
#: git, python3) and the libraries they load. Not /opt/homebrew itself: its `var`
#: holds local database files and logs, and its `etc` service configuration.
TOOLCHAIN_READ: tuple[str, ...] = tuple(f"/opt/homebrew/{name}" for name in (
    "bin", "sbin", "opt", "Cellar", "Frameworks", "lib", "share", "include"))
#: Environment for a read-only Codex attempt: git reads no ~/.gitconfig (which the
#: profile refuses, and git treats an unreadable config file as fatal) and no
#: system config.
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
#: No login shell: the launch's PATH order stands (see the module docstring).
LOGIN_SHELL = "allow_login_shell=false"
_FIX = ("submit the job from a project folder that exists, is not the home folder or a folder above it, "
        "and whose path has only printable characters")


def _refuse(what: str) -> AdapterError:
    return AdapterError("cannot build the read-only Codex profile", fix=_FIX, reason="codex-read-profile",
                        details={"why": what})


def _real(path: str, *, need_dir: bool) -> str:
    if not path or not os.path.isabs(os.path.expanduser(path)):
        raise _refuse("a place is not an absolute path")
    real = os.path.realpath(os.path.expanduser(path))
    if need_dir and not os.path.isdir(real):
        raise _refuse("a folder it must list does not exist")
    # A lone surrogate is a byte the filesystem name holds that is not UTF-8
    # (Python's surrogateescape); neither TOML nor Codex can carry it.
    if any(ord(c) < 0x20 or ord(c) == 0x7f or 0xd800 <= ord(c) <= 0xdfff for c in real) or real in ("/", ""):
        raise _refuse("a path holds a control character, a byte that is not UTF-8, or is the root")
    return real


def _homes() -> set[str]:
    """The account's home folder from its passwd entry, and HOME when it is an absolute path.
    A relative HOME names no folder (it would resolve against the daemon's working folder)."""
    homes = set()
    try:
        homes.add(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
    except KeyError:
        pass
    env = os.environ.get("HOME", "")
    if os.path.isabs(env):
        homes.add(os.path.realpath(env))
    if not homes:
        raise _refuse("the home folder is not known")
    return homes


def _holds_home(place: str, homes: set[str]) -> bool:
    return any(place == home or home.startswith(place.rstrip("/") + "/") for home in homes)


def _job_root(path: str) -> str:
    """A job's own folder: listing the home folder, or one above it, would list everything."""
    real = _real(path, need_dir=True)
    if _holds_home(real, _homes()):
        raise _refuse("a job folder is the home folder or holds it")
    return real


def wrapper_places(attempt_dir: Path) -> list[str]:
    """The folders a publish-denied job's git/gh wrappers read (`review_publish.protect_launch`):
    the wrapper folder, the daemon's interpreter and its standard library, and the subfleet package."""
    from ..review_publish import _package
    places = [str(Path(attempt_dir) / "publish-bin"), sys.prefix, sys.base_prefix,
              os.path.dirname(os.path.realpath(sys.executable)), _package()]
    return list(dict.fromkeys(places))


def filesystem(workdir: str, *, review_root: str | None = None, extra_read: Iterable[str] = (),
               toolchains: Iterable[str] | None = None, refused: Iterable[str] = ()) -> dict[str, str]:
    """The profile's filesystem table, ordered; every value is "read" or "none".

    `refused` (policy `read_root.refused_roots`): no place the job's folders lead to (its
    working folder, review root, their git storage reached through a pointer, and the
    toolchains) may be at, under or hold one of them; such a table is refused with reason
    `refused-root`. The places in `extra_read` are the daemon's own (a review's wrapper
    folder inside its attempt folder, the daemon's interpreter and package), not the
    job's, so they are not checked: a review's attempt folder lies under the state root's
    jobs folder, which an operator may refuse for every other job's records."""
    from ..dependencies import git_storage
    toolchains = TOOLCHAIN_READ if toolchains is None else toolchains
    table: dict[str, str] = {":minimal": "read", ":slash_tmp": "none", ":tmpdir": "none"}
    roots = [_job_root(workdir)]
    if review_root:
        roots.append(_job_root(review_root))
    for root in roots:
        table[root] = "read"
    for root in roots:
        incomplete: list[dict[str, str]] = []
        for place in git_storage(root, incomplete=incomplete):
            table.setdefault(_real(place, need_dir=False), "read")
    for place in toolchains:
        if os.path.isdir(place):
            table.setdefault(_real(place, need_dir=True), "read")
    derived = [place for place in table if not place.startswith(":")]   # the job's places, before the daemon's own
    for place in extra_read:
        table.setdefault(_real(place, need_dir=False), "read")
    # Git storage and the other places come from pointers a job's folder holds
    # (`gitdir:`, `commondir`, alternates, links): none may open the home folder.
    homes = _homes()
    for place in table:
        if not place.startswith(":") and _holds_home(place, homes):
            raise _refuse("a place to list is the home folder or holds it")
    refused = tuple(refused)
    if refused:
        from ..refused_roots import refusal, touches
        if any(touches(place, refused) for place in derived):
            raise refusal("a place to list is at, under, or holds a refused root")
    return table


def toml_table(table: dict[str, str]) -> str:
    """An inline TOML table; each key a basic string. Keys hold no quote, backslash or
    control character (`_real` refuses the last), so `json.dumps` writes them unescaped;
    `ensure_ascii=False` keeps a character outside the BMP as itself, since TOML
    refuses JSON's surrogate-pair escape for it."""
    for key in table:
        if '"' in key or "\\" in key:
            raise _refuse("a path holds a quote or a backslash")
    return "{" + ", ".join(f"{json.dumps(key, ensure_ascii=False)}={json.dumps(value)}"
                           for key, value in table.items()) + "}"


def profile_args(workdir: str, *, review_root: str | None = None, extra_read: Iterable[str] = (),
                 refused: Iterable[str] = ()) -> list[str]:
    """The `-c` pairs that put one read-only Codex attempt under the Subfleet profile."""
    table = filesystem(workdir, review_root=review_root, extra_read=extra_read, refused=refused)
    return ["-c", f'default_permissions="{PROFILE}"', "-c", f"permissions.{PROFILE}.filesystem={toml_table(table)}",
            "-c", LOGIN_SHELL]
