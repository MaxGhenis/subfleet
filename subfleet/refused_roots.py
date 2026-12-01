"""D-READ-ROOT1 (part 2): folders no non-Claude lane may work in or list.

Policy `read_root.refused_roots` names them, each an absolute path or one starting
`~/`; the list is empty by default. A Codex attempt is refused before anything is
written when one of its job's places is at, under, or holds a refused root:

- the folder the job was submitted from (`workdir`), its worktree, the folder the
  attempt starts in, an isolated review's review root, and the repository common
  folder submit recorded (the daemon checks these at launch, for every lane whose
  provider is not Claude);
- for a read-only attempt, every place its permission profile would list
  (`codex_profile.filesystem`), git storage reached through a `.git` pointer or
  alternates line included.

"Holds" matters: a job submitted from the folder above a refused root would list it,
or (writable) could write into it. Paths are compared three ways, so a spelling that
differs in case, goes through a link, or goes through the /System/Volumes/Data
firmlink still matches: by the text as given (home expanded), by the real path, and
by file identity (device and inode) up each path's ancestors.

The refusal carries reason `refused-root`; the job ends with code 7 and the fix,
without another attempt, as every launch refusal does. It comes before the attempt's
launch is built (no `prompt.sent.md`, no provider process); a writable job's worktree,
which admission cuts before a lane is chosen, may already exist, as for any job that
fails at launch. A writable Codex attempt's
commands can still read the rest of the machine until the writable read profile
lands (part 3); this part keeps every Codex job's own places out of the refused roots.
"""

from __future__ import annotations

import os
import pwd
from typing import TYPE_CHECKING, Any, Iterable, Mapping

if TYPE_CHECKING:
    from .adapters.base import AdapterError

_FIRMLINK = "/system/volumes/data/"


def valid(root: Any) -> bool:
    """A refused root as policy may give it: an absolute path or one starting `~/`, naming a folder below
    the root or the home folder, printable, with no `..` part."""
    if not isinstance(root, str) or not (root.startswith("/") or root.startswith("~/")):
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in root):
        return False
    parts = [part for part in root.split("/") if part not in ("", "~")]
    return bool(parts) and ".." not in parts


def roots(policy: Mapping[str, Any]) -> tuple[str, ...]:
    """The policy's refused roots, as written (the loader has validated them)."""
    return tuple((policy.get("read_root") or {}).get("refused_roots") or ())


def _homes() -> list[str]:
    homes = []
    try:
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    env = os.environ.get("HOME", "")
    if os.path.isabs(env):
        homes.append(env)
    return list(dict.fromkeys(homes))


def _spellings(path: str, homes: list[str]) -> list[str]:
    """A path as given, home expanded with each home, and each one's real path."""
    if path.startswith("~/"):
        given = [os.path.join(home, path[2:]) for home in homes]
    else:
        given = [path]
    out = []
    for item in given:
        if not os.path.isabs(item):
            continue
        out.append(os.path.normpath(item))
        out.append(os.path.realpath(item))
    return list(dict.fromkeys(out))


def _norm(path: str) -> str:
    """Case folded, without the /System/Volumes/Data firmlink prefix (this volume ignores case)."""
    folded = path.casefold().rstrip("/") or "/"
    if (folded + "/").startswith(_FIRMLINK):
        folded = folded[len(_FIRMLINK) - 1:] or "/"
    return folded


def _within(inner: str, outer: str) -> bool:
    return inner == outer or outer == "/" or inner.startswith(outer + "/")


def _identities(path: str) -> list[tuple[int, int]]:
    """(device, inode) of a real path and each folder above it that can be read."""
    out = []
    current = os.path.realpath(path)
    while True:
        try:
            st = os.stat(current)
            out.append((st.st_dev, st.st_ino))
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            return out
        current = parent


def _identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def touches(place: str, refused: Iterable[str]) -> bool:
    """True when `place` is at, under, or holds a refused root, by text, real path or identity."""
    homes = _homes()
    places = _spellings(place, homes)
    if not places:
        return False
    place_ids = {i for p in places for i in _identities(p)}       # the place and its ancestors
    own_ids = {i for p in places if (i := _identity(p)) is not None}
    for root in refused:
        root_paths = _spellings(root, homes)
        if not root_paths:
            return True                 # a `~/` root with no home known: fail closed
        for p in places:
            for r in root_paths:
                if _within(_norm(p), _norm(r)) or _within(_norm(r), _norm(p)):
                    return True
        root_ids = {i for r in root_paths if (i := _identity(r)) is not None}
        if root_ids & place_ids:                                   # at or under the root
            return True
        if own_ids & {i for r in root_paths for i in _identities(r)}:  # the place holds the root
            return True
    return False


def refusal(why: str) -> "AdapterError":
    """The `refused-root` refusal, in the words `refusals.HANDLER_MESSAGES` gives it."""
    from .adapters.base import AdapterError     # lazily: the policy loader imports this module
    from .refusals import HANDLER_MESSAGES
    message, fix = HANDLER_MESSAGES["refused-root"]
    return AdapterError(message, fix=fix, reason="refused-root", details={"why": why})


def refuse_places(places: Iterable[str | None], refused: Iterable[str]) -> None:
    """Raise the `refused-root` refusal when any given place touches a refused root."""
    refused = tuple(refused)
    if not refused:
        return
    for place in places:
        if place and touches(place, refused):
            raise refusal("a job place is at, under, or holds a refused root")
