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
import time
from datetime import datetime, timedelta, timezone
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
UNAVAILABLE = "read-policy-unavailable"
RECOVERED = "reserved-no-launch: read-policy recheck"


class Invalid(ValueError):
    """Safe for display. Never include text from a path or an OS error."""


def check_provider(provider: str | None, kind: str) -> None:
    if provider != "codex":
        raise AdapterError("read-policy-unsupported-provider: Claude lanes cannot apply the read policy",
                           fix="use a Codex job",
                           reason="read-policy-unsupported-provider")
    if kind == "turn":
        raise AdapterError("read-policy-unsupported-turn: Codex conversation turns cannot apply the read policy",
                           fix="use a detached Codex job", reason="read-policy-unsupported-turn")


def unavailable() -> AdapterError:
    # Constant text, as refusals renders it, so test_handler_refusals checks this raise site.
    return AdapterError("read-policy-unavailable: the daemon could not verify the read policy",
                        fix="check the read policy probe in subfleet doctor", reason="read-policy-unavailable")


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

    def filesystem(self, full_access: bool = False) -> str:
        # A literal covers its whole tree. A glob matches individual paths,
        # including the directory whose listing would otherwise stay visible.
        paths = {}
        for path in self.paths:
            while path.endswith("/**/**"):
                path = path.removesuffix("/**")
            paths[path] = None
            if _magic(path):
                paths[path.removesuffix("/**") if path.endswith("/**") else path + "/**"] = None
        entries = ['":root"="write"'] if full_access else []
        if self.patterns:
            entries.append(f"glob_scan_max_depth={self.depth}")
        entries.extend(f'{json.dumps(p, ensure_ascii=False)}="none"' for p in paths)
        return FILESYSTEM + "{" + ",".join(entries) + "}"

    def args(self, sandbox: Sandbox, *, full_access: bool = False,
             network: bool = False, probe: bool = False) -> list[str]:
        prefix = f"permissions.{PROFILE}"
        args = []
        if not full_access:
            parent = ":read-only" if sandbox == Sandbox.READ_ONLY else ":workspace"
            args += ["-c", f'{prefix}.extends="{parent}"']
        args += ["-c", self.filesystem(full_access)]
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
            if path.name == "**":
                # The companion directory must pass the same root checks.
                folder = path.parent
                while folder.name == "**":
                    folder = folder.parent
                _check(folder, root, protected, where)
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
    if report.get("next_try_at"):
        text += f", next try {report['next_try_at']}"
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
                   "-C", str(scratch), "--"]
        control = scratch / "control"
        control.write_bytes(b"control\n")
        for marker in denied:
            marker.parent.mkdir(parents=True)
            marker.write_bytes(b"sealed\n")

        def read(program: str, path: Path):
            return subprocess.run([*command, program, str(path)], env=env, cwd=scratch, timeout=15,
                                  stdin=subprocess.DEVNULL, capture_output=True)

        allowed = read("/bin/cat", control)
        if allowed.returncode != 0 or allowed.stdout != b"control\n":
            return False
        for marker in denied:
            for program, target in (("/bin/cat", marker), ("/bin/ls", marker.parent)):
                blocked = read(program, target)
                if (blocked.returncode <= 0 or blocked.stdout
                        or b"Operation not permitted" not in blocked.stderr
                        or os.fsencode(target) not in blocked.stderr):
                    return False
        return True


def _identity(binary: str) -> tuple:
    executable = shutil.which(binary)
    if not executable:
        raise FileNotFoundError
    path = Path(executable).resolve(strict=True)
    info = path.stat()
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _binary_key(binary: str) -> tuple | None:
    try:
        return _identity(binary)
    except (OSError, RuntimeError):
        return None


class Gate:
    """One successful canary per executable and policy, shared by jobs and timers."""

    def __init__(self, root: Path, policy: ReadPolicy, event: Callable):
        self.root = root
        self.event = event
        self._lock = threading.Lock()
        self._passed = None
        self._failed = None
        self._delay = 0
        self._until = 0.0
        self.report = {**policy.summary(), "probe": "pending"}

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def blocked(self) -> bool:
        return self.busy or self._failed is not None or self.report["probe"] == "error"

    def _invalid(self, exc: Invalid) -> None:
        self._passed = self._failed = None
        self._until = self._delay = 0
        report = {"labels": [], "count": 0, "probe": "error", "detail": str(exc)}
        if report != self.report:
            self.report = report
            self.event("read_policy.probe", data=report)

    def ready(self, config: dict, binary: str, extra: Iterable[Path]) -> bool:
        """Admission hint only. Never wait for a running canary or start one here."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._failed is None and self.report["probe"] != "error":
                return True
            policy = load(config, self.root, extra)
            return time.monotonic() >= self._until or self._failed != (_binary_key(binary), policy)
        except Invalid as exc:
            self._invalid(exc)
            return False
        finally:
            self._lock.release()

    def prepare(self, config: dict, binary: str, extra: Iterable[Path]) -> ReadPolicy:
        with self._lock:
            extra = tuple(extra)
            try:
                policy = load(config, self.root, extra)
            except Invalid as exc:
                self._invalid(exc)
                raise unavailable() from None

            identity = _binary_key(binary)
            key = (identity, policy)
            if self._passed == key:
                return policy
            if self._failed == key and time.monotonic() < self._until:
                raise unavailable()
            self._passed = None
            try:
                passed = (identity is not None and canary(identity[0], self.root, policy)
                          and _identity(binary) == identity and load(config, self.root, extra) == policy)
            except Invalid as exc:
                self._invalid(exc)
                raise unavailable() from None
            except Exception:
                # Even a timeout exception may contain the entire command.
                passed = False
            if passed:
                self._passed = key
                self._failed = None
                self._delay = self._until = 0
                self.report = {**policy.summary(), "probe": "passed"}
            else:
                self._delay = min(900, self._delay * 2) if self._failed == key else 60
                self._failed = key
                self._until = time.monotonic() + self._delay
                retry = datetime.now(timezone.utc) + timedelta(seconds=self._delay)
                self.report = {**policy.summary(), "probe": "failed",
                               "next_try_at": retry.isoformat(timespec="seconds").replace("+00:00", "Z")}
            self.event("read_policy.probe", data=self.report)
            if not passed:
                raise unavailable()
            return policy

    def current(self, config: dict, binary: str, extra: Iterable[Path]) -> tuple[str, ReadPolicy]:
        """Bind each process to the executable used by the successful canary."""
        try:
            policy = load(config, self.root, extra)
        except Invalid:
            raise unavailable() from None
        identity = _binary_key(binary)
        if identity is None or self._passed != (identity, policy):
            raise unavailable()
        return identity[0], policy

    def verify(self, config: dict, extra: Iterable[Path], launch: Launch) -> None:
        """Recheck the actual argv after potentially slow launch preparation."""
        argv = launch.argv
        _, policy = self.current(config, argv[0], extra)
        table = policy.filesystem(bool(launch.notes.get("full_access")))
        overrides = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        if (launch.notes.get("read_policy") != policy.summary()
                or [arg for arg in overrides if arg.startswith(FILESYSTEM)] != [table]
                or [arg for arg in overrides if arg.startswith("default_permissions=")]
                != [f'default_permissions="{PROFILE}"']):
            raise unavailable()
