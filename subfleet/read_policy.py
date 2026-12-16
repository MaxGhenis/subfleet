"""Daemon-owned read restrictions. Only summary() may cross a reporting boundary."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from .adapters.base import AdapterError
from .contracts import Launch, Sandbox
from .sessions.transcripts import open_regular

PROFILE = "subfleet-read"
FILESYSTEM = f"permissions.{PROFILE}.filesystem="
LABEL = re.compile(r"K[0-9]+")
DEFAULT_DEPTH = 8


class Invalid(ValueError):
    """Safe for display. Never include text from a path or an OS error."""


def check_provider(provider: str, kind: str) -> None:
    if provider != "codex":
        raise AdapterError("Claude lanes cannot apply the read policy", reason="read-policy-unsupported-provider")
    if kind == "turn":
        raise AdapterError("Codex conversation turns cannot apply the read policy", reason="read-policy-unsupported-turn")


def unavailable() -> AdapterError:
    return AdapterError("read-policy-unavailable", reason="read-policy-unavailable")


def _magic(part: str) -> bool:
    return any(c in part for c in "*?[")


def _matches(pattern: Path, target: Path) -> bool:
    """Match whole components, including zero levels for **. No tree walk."""
    states = {0}
    parts = target.parts
    for part in pattern.parts:
        if not states:
            return False
        if part == "**":
            states = set(range(min(states), len(parts) + 1))
        else:
            states = {i + 1 for i in states if i < len(parts)
                      and fnmatchcase(parts[i].casefold(), part.casefold())}
    return len(parts) in states


def _canonical(path: Path) -> Path:
    parts = path.parts
    first = next((i for i, part in enumerate(parts) if _magic(part)), len(parts))
    return Path(*parts[:first]).resolve().joinpath(*parts[first:])


def _protected(root: Path, extra: Iterable[Path]) -> set[Path]:
    home = Path.home()
    roots = [home, root / "worktrees", root / "lanes", root / "lane-venv",
             home / "subfleet-v2-lanes" / "lane-venv", home / ".cache" / "uv",
             home / "subfleet-v2-lanes" / "lane-venv-217" / ".venv",
             home / "Library" / "Caches" / "uv", Path(sys.prefix), *extra]
    for name in ("UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV"):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]).expanduser())
    if os.environ.get("XDG_CACHE_HOME"):
        roots.append(Path(os.environ["XDG_CACHE_HOME"]) / "uv")
    # A deny of a parent is a deny of the protected directory too.
    return {p for path in roots for base in (path, path.resolve()) for p in (base, *base.parents)}


def _check(path: Path, root: Path, protected: set[Path], where: str) -> None:
    if any(_matches(path, item) for item in protected):
        raise Invalid(f"{where} covers a protected root")
    # A single child of worktrees is a job root, including one not created yet.
    # The same applies to lane homes. Deeper entries (e.g. **/pkg/storage)
    # must still be usable within worktrees.
    for parent in (root / "worktrees", root / "lanes"):
        if _matches(path.parent, parent):
            raise Invalid(f"{where} covers a protected root")
    if re.fullmatch(r"lane-venv(?:-[0-9]+)?", path.name, re.I):
        raise Invalid(f"{where} covers a lane environment")


@dataclass(frozen=True)
class ReadPolicy:
    paths: tuple[str, ...] = field(repr=False)
    labels: tuple[str, ...]
    depth: int = DEFAULT_DEPTH
    digest: bytes = field(default=b"", repr=False)

    @property
    def patterns(self) -> bool:
        return any(_magic(path) for path in self.paths)

    def summary(self) -> dict:
        return {"count": len(self.labels), "labels": list(self.labels)}

    def args(self, sandbox: Sandbox, *, full_access: bool = False,
             network: bool = False, probe: bool = False) -> list[str]:
        prefix = f"permissions.{PROFILE}"
        args = []
        entries = []
        if full_access:
            entries.append('":root"="write"')
        else:
            parent = ":read-only" if sandbox == Sandbox.READ_ONLY else ":workspace"
            args += ["-c", f'{prefix}.extends="{parent}"']
        if self.patterns:
            entries.append(f"glob_scan_max_depth={self.depth}")
        entries.extend(f'{json.dumps(p, ensure_ascii=False)}="none"' for p in self.paths)
        args += ["-c", FILESYSTEM + "{" + ",".join(entries) + "}"]
        if full_access or network:
            args += ["-c", f"{prefix}.network={{enabled=true}}"]
        args += ["-P", PROFILE] if probe else ["-c", f'default_permissions="{PROFILE}"']
        return args


def load(config: dict, root: Path, extra: Iterable[Path] = ()) -> ReadPolicy:
    """Validate a complete snapshot. A failed refresh must never reuse an old list."""
    if not isinstance(config, dict) or config.keys() - {"deny_file", "glob_depth"}:
        raise Invalid("expected an object with deny_file and optional glob_depth")
    depth = config.get("glob_depth", DEFAULT_DEPTH)
    if type(depth) is not int or not 1 <= depth <= 12:
        raise Invalid("glob_depth must be an integer from 1 through 12")
    name = config.get("deny_file")
    if (not isinstance(name, str) or not name.startswith("/") or _magic(name)
            or any(c in name for c in "\0\r\n")):
        raise Invalid("deny_file must be an absolute file name")
    source = Path(name)
    try:
        if not stat.S_ISREG(source.lstat().st_mode):
            raise Invalid("deny_file must be a regular file, never a symlink")
        with open_regular(source, follow_symlinks=False) as stream:
            raw = stream.read()
        root = root.resolve()
        protected = _protected(root, extra)
        parent = source.parent.resolve(strict=True)
        _check(parent, root, protected, "deny_file parent")
        paths = [str(parent)]
        labels = []
        for number, data in enumerate(raw.split(b"\n"), 1):
            line = data.partition(b"#")[0].rstrip(b" ")
            if not line.strip():
                continue
            key, tab, value = line.partition(b"\t")
            label = key.decode("ascii", errors="replace")
            if not LABEL.fullmatch(label):
                token = label.partition(" ")[0]
                if LABEL.fullmatch(token):
                    raise Invalid(f"{token} line {number} expected a tab")
                raise Invalid(f"invalid K-label on line {number}")
            where = f"{label} line {number}"
            if label in labels:
                raise Invalid(f"{where} duplicate label")
            try:
                text = value.decode("utf-8")
            except UnicodeDecodeError:
                raise Invalid(f"{where} invalid encoding") from None
            if (not tab or not text.startswith("/") or text.startswith("//")
                    or any(ord(c) < 32 or c in "\x7f\x85\u2028\u2029" for c in text)
                    or ".." in Path(text).parts):
                raise Invalid(f"{where} expected one absolute path")
            if any(("**" in part and part != "**") or part.count("[") != part.count("]")
                   for part in Path(text).parts):
                raise Invalid(f"{where} invalid pattern")
            path = _canonical(Path(text))
            _check(path, root, protected, where)
            if str(path) in paths:
                raise Invalid(f"{where} duplicate entry")
            labels.append(label)
            paths.append(str(path))
        digest = hashlib.sha256(os.fsencode(source) + b"\0" + raw).digest()
        return ReadPolicy(tuple(paths), tuple(labels), depth, digest)
    except (OSError, UnicodeError, RuntimeError):
        raise Invalid("cannot read deny_file or validate its roots") from None


def launch_record(launch: Launch) -> dict:
    """A restart needs the launch metadata, never the actual deny table."""
    record = dataclasses.asdict(launch)
    record.pop("env_add")
    if "read_policy" in launch.notes:
        record["argv"] = tuple(FILESYSTEM + "<redacted>" if arg.startswith(FILESYSTEM) else arg
                               for arg in launch.argv)
    return record


def describe(report: dict) -> str:
    labels = report["labels"]
    text = f"read_policy: {len(labels)} trees ({','.join(labels)}), probe {report['probe']}"
    return text + (f" ({report['detail']})" if report.get("detail") else "")


def canary(binary: str, root: Path, policy: ReadPolicy) -> bool:
    """Use only synthetic files, a fresh home and the sandbox CLI. Discard all output."""
    with tempfile.TemporaryDirectory(dir=root, prefix="read-canary-") as directory:
        scratch = Path(directory).resolve()
        home = scratch / "home"
        home.mkdir(mode=0o700)
        env = {"CODEX_HOME": str(home), "HOME": str(home), "TMPDIR": str(scratch),
               "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}
        paths = [str(scratch / "sealed")]
        denied = [scratch / "sealed" / "marker"]
        if policy.patterns:
            tree = scratch / "tree"
            suffix = Path("pkg/sealed") if policy.depth >= 3 else Path("sealed")
            paths.append(str(tree / "**" / suffix))
            if policy.depth > 1:
                tree /= "nested"
            denied.append(tree / suffix / "marker")
        synthetic = ReadPolicy(tuple(paths), (), policy.depth)
        command = [binary, "sandbox", *synthetic.args(Sandbox.READ_ONLY, probe=True),
                   "-C", str(scratch), "--", "/bin/cat"]
        control = scratch / "control"
        control.write_bytes(b"control\n")
        for marker in denied:
            marker.parent.mkdir(parents=True)
            marker.write_bytes(b"sealed\n")

        def read(path: Path):
            return subprocess.run([*command, str(path)], env=env, cwd=scratch, timeout=15,
                                  stdin=subprocess.DEVNULL, capture_output=True)

        allowed = read(control)
        if allowed.returncode != 0 or allowed.stdout != b"control\n":
            return False
        for marker in denied:
            blocked = read(marker)
            if (blocked.returncode <= 0 or blocked.stdout
                    or b"Operation not permitted" not in blocked.stderr
                    or os.fsencode(marker) not in blocked.stderr):
                return False
        return True


def _identity(binary: str) -> tuple:
    executable = shutil.which(binary)
    if not executable:
        raise FileNotFoundError
    path = Path(executable).resolve(strict=True)
    info = path.stat()
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class Gate:
    """One successful canary per executable and policy, shared by jobs and timers."""

    def __init__(self, root: Path, policy: ReadPolicy, event: Callable):
        self.root = root
        self.event = event
        self._lock = threading.Lock()
        self._passed = None
        self.report = {**policy.summary(), "probe": "pending"}

    def prepare(self, config: dict, binary: str, extra: Iterable[Path]) -> ReadPolicy:
        with self._lock:
            summary = {"labels": [], "count": 0}
            result = "error"
            try:
                policy = load(config, self.root, extra)
                summary = policy.summary()
                identity = _identity(binary)
                if self._passed == (identity, policy):
                    return policy
                self._passed = None
                if canary(identity[0], self.root, policy) and _identity(binary) == identity:
                    self._passed = (identity, policy)
                    result = "passed"
                else:
                    result = "failed"
            except Invalid as exc:
                summary["detail"] = str(exc)
            except Exception:
                # Even a timeout exception may contain the entire command.
                pass
            self.report = {**summary, "probe": result}
            self.event("read_policy.probe", data=self.report)
            if result != "passed":
                self._passed = None
                raise unavailable()
            return policy
