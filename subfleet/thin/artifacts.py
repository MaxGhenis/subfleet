"""In-place workspace reuse, opt-in auto-cleaned git worktrees, and <100 KB artifacts.

Matches native subagents by default:
- `worktree=False` (default): runs directly in `workdir` (zero worktree creation,
  zero archive snapshots, reuses `.venv`, `node_modules`, and git index).
- `worktree=True` (opt-in): creates a temporary detached git worktree, extracts
  `changes.patch` + `head_after` on exit, and removes the worktree automatically
  unless `keep_worktree=True`.
- Artifacts are strictly bounded: `result.md`, `changes.patch` (capped at 64 KB
  with full `git diff --stat` header), and `receipt.json` (<4 KB).
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..contracts import GIT_LOCATION_ENV, GIT_PATHSPEC_ENV
from .models import ThinRunResult

DEFAULT_MAX_PATCH_BYTES = 64 * 1024         # 64 KB cap keeps receipt bundles <=100 KB
DEFAULT_MAX_RESULT_CACHE_BYTES = 32 * 1024  # 32 KB cap for cached result.md preview
DEFAULT_MAX_DETACHED_STDERR_BYTES = 16 * 1024  # 16 KB cap for detached.stderr log
DEFAULT_MAX_SAVED_RUNS = 200                # Auto-prune oldest thin receipts (<20 MB cap forever)
_SCRUBBED_GIT_ENV: frozenset[str] = frozenset({
    *GIT_LOCATION_ENV,
    *GIT_PATHSPEC_ENV,
    "GIT_INDEX_FILE",
})


@dataclass(frozen=True)
class PatchCapture:
    """Lossless raw-byte git diff capture with explicit success/truncation status."""

    data: bytes
    total_bytes: int
    truncated: bool
    ok: bool = True
    error: str | None = None


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"sf-{stamp}-{secrets.token_hex(3)}"


def _git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_GIT_ENV}
    if extra:
        env.update(extra)
    return env


def _git(
    cwd: Path,
    *args: str,
    timeout: int = 30,
    env_extra: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(env_extra),
        timeout=timeout,
        check=False,
    )


def _git_bytes(
    cwd: Path,
    *args: str,
    timeout: int = 30,
    env_extra: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=False,
        env=_git_env(env_extra),
        timeout=timeout,
        check=False,
    )


def git_top_level(path: Path) -> Path | None:
    proc = _git(path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def git_head(path: Path) -> str | None:
    proc = _git(path, "rev-parse", "HEAD")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout.strip()


def git_status_porcelain(path: Path) -> str | None:
    """Return `git status --porcelain=v1` output, or None if not a git repo."""
    top = git_top_level(path)
    if top is None:
        return None
    proc = _git(top, "status", "--porcelain=v1", "--untracked-files=normal")
    if proc.returncode != 0:
        return None
    return proc.stdout


def reset_worktree(wt_root: Path, head_ref: str) -> bool:
    """Detach and reset an ephemeral opt-in worktree cleanly back to `head_ref`.

    Verifies `wt_root` identity and detaches HEAD before resetting so a provider
    that checked out a shared branch cannot have that branch ref moved.
    """
    resolved = wt_root.resolve()
    top = git_top_level(resolved)
    if top is None or top != resolved:
        return False
    detach = _git(resolved, "checkout", "--detach", "--force", head_ref)
    if detach.returncode != 0:
        return False
    reset = _git(resolved, "reset", "--hard", head_ref)
    if reset.returncode != 0:
        return False
    clean = _git(resolved, "clean", "-fdx")
    if clean.returncode != 0:
        return False
    return git_head(resolved) == head_ref and git_status_porcelain(resolved) == ""


def reserve_run_dir(runs_dir: Path, run_id: str | None = None) -> tuple[str, Path]:
    """Exclusively reserve a new run directory so stale receipts can never be reused."""
    root = Path(runs_dir)
    root.mkdir(parents=True, exist_ok=True)
    if run_id is not None:
        candidate = root / run_id
        candidate.mkdir(parents=False, exist_ok=False)
        return run_id, candidate
    for _ in range(16):
        rid = new_run_id()
        candidate = root / rid
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return rid, candidate
        except FileExistsError:
            continue
    raise RuntimeError("failed to reserve a unique thin run directory")


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def capture_git_patch_bytes(
    cwd: Path,
    *,
    base_ref: str | None = None,
    include_untracked: bool = False,
    preserve_index: bool = False,
    max_bytes: int = DEFAULT_MAX_PATCH_BYTES,
) -> PatchCapture:
    """Capture a bounded, lossless raw-byte unified git diff with explicit error status."""
    top = git_top_level(cwd)
    if top is None:
        return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error="not a git repository")

    temp_index_dir: tempfile.TemporaryDirectory[str] | None = None
    env_extra: dict[str, str] | None = None
    try:
        if include_untracked:
            ls_proc = _git_bytes(top, "ls-files", "-z", "--others", "--exclude-standard")
            if ls_proc.returncode != 0:
                err = ls_proc.stderr.decode("utf-8", errors="replace").strip() or "git ls-files failed"
                return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error=err)
            untracked = [
                os.fsdecode(p) for p in ls_proc.stdout.split(b"\x00") if p
            ]
            if untracked:
                if preserve_index:
                    idx_proc = _git(top, "rev-parse", "--git-path", "index")
                    if idx_proc.returncode != 0:
                        return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error="git rev-parse --git-path index failed")
                    idx_rel = idx_proc.stdout.strip()
                    idx_src = (top / idx_rel) if idx_rel and not Path(idx_rel).is_absolute() else Path(idx_rel)
                    temp_index_dir = tempfile.TemporaryDirectory(prefix="sf-idx-")
                    tmp_idx = Path(temp_index_dir.name) / "index"
                    if idx_rel and idx_src.is_file():
                        shutil.copy2(idx_src, tmp_idx)
                    env_extra = {"GIT_INDEX_FILE": str(tmp_idx)}
                for i in range(0, len(untracked), 200):
                    add_proc = _git(top, "add", "-N", "--", *untracked[i : i + 200], env_extra=env_extra)
                    if add_proc.returncode != 0:
                        err = add_proc.stderr.strip() or add_proc.stdout.strip() or "git add -N failed"
                        return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error=err)

        diff_args = ["diff", "--binary", base_ref or "HEAD"]
        proc = _git_bytes(top, *diff_args, env_extra=env_extra)
        if proc.returncode != 0:
            if base_ref is not None:
                err = proc.stderr.decode("utf-8", errors="replace").strip() or "git diff failed"
                return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error=err)
            # Unborn HEAD fallback when no explicit base_ref was given: diff working tree against index.
            proc = _git_bytes(top, "diff", "--binary", env_extra=env_extra)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip() or "git diff failed"
                return PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error=err)

        raw_bytes = proc.stdout
        total_bytes = len(raw_bytes)
        if total_bytes <= max_bytes:
            return PatchCapture(data=raw_bytes, total_bytes=total_bytes, truncated=False, ok=True)

        stat_proc = _git(top, "diff", "--stat", base_ref or "HEAD", env_extra=env_extra)
        stat_header = stat_proc.stdout.strip() if stat_proc.returncode == 0 else ""
        banner = (
            f"# Patch truncated to {max_bytes} bytes (full diff was {total_bytes} bytes)\n"
            + (f"# Diff stat:\n# " + "\n# ".join(stat_header.splitlines()) + "\n\n" if stat_header else "\n")
        )
        banner_bytes = banner.encode("utf-8", errors="replace")
        if len(banner_bytes) >= max_bytes:
            return PatchCapture(data=banner_bytes[:max_bytes], total_bytes=total_bytes, truncated=True, ok=True)
        budget = max_bytes - len(banner_bytes)
        return PatchCapture(data=banner_bytes + raw_bytes[:budget], total_bytes=total_bytes, truncated=True, ok=True)
    finally:
        if temp_index_dir is not None:
            temp_index_dir.cleanup()


def capture_git_patch(
    cwd: Path,
    *,
    base_ref: str | None = None,
    include_untracked: bool = False,
    preserve_index: bool = False,
    max_bytes: int = DEFAULT_MAX_PATCH_BYTES,
) -> tuple[str, int, bool]:
    """Text-convenience wrapper around `capture_git_patch_bytes` (`text`, `total_bytes`, `truncated`)."""
    cap = capture_git_patch_bytes(
        cwd,
        base_ref=base_ref,
        include_untracked=include_untracked,
        preserve_index=preserve_index,
        max_bytes=max_bytes,
    )
    if not cap.ok:
        return "", 0, False
    return cap.data.decode("utf-8", errors="replace"), cap.total_bytes, cap.truncated


@dataclass
class WorkspaceInfo:
    """Resolved execution workspace for a thin run."""

    exec_dir: Path
    original_workdir: Path
    repo_root: Path | None
    head_before: str | None
    worktree_used: bool
    worktree_root: Path | None = None


class WorkspaceSession:
    """Context manager providing in-place execution (default) or opt-in auto-cleaned `--worktree`."""

    def __init__(
        self,
        workdir: Path,
        *,
        worktree: bool = False,
        keep_worktree: bool = False,
        worktree_base: Path | None = None,
    ) -> None:
        self.original_workdir = Path(workdir).expanduser().resolve()
        self.worktree = worktree
        self.keep_worktree = keep_worktree
        self.worktree_base = worktree_base
        self.info: WorkspaceInfo | None = None
        self.worktree_cleaned: bool = False
        self._temp_parent: Path | None = None

    def __enter__(self) -> WorkspaceInfo:
        if not self.original_workdir.is_dir():
            raise FileNotFoundError(f"workdir does not exist: {self.original_workdir}")

        repo_root = git_top_level(self.original_workdir)
        head_before = git_head(self.original_workdir) if repo_root is not None else None

        if not self.worktree:
            self.info = WorkspaceInfo(
                exec_dir=self.original_workdir,
                original_workdir=self.original_workdir,
                repo_root=repo_root,
                head_before=head_before,
                worktree_used=False,
                worktree_root=None,
            )
            return self.info

        if repo_root is None or head_before is None:
            raise ValueError(f"--worktree requires a git repository with a commit: {self.original_workdir}")

        try:
            rel_subdir = self.original_workdir.relative_to(repo_root)
        except ValueError:
            rel_subdir = Path(".")
        parent = (
            Path(self.worktree_base)
            if self.worktree_base is not None
            else Path(tempfile.mkdtemp(prefix="sf-wt-"))
        )
        parent.mkdir(parents=True, exist_ok=True)
        if self.worktree_base is None:
            self._temp_parent = parent
        wt_root = parent / f"tree-{secrets.token_hex(4)}"

        proc = _git(repo_root, "worktree", "add", "--detach", str(wt_root), head_before)
        if proc.returncode != 0:
            if self._temp_parent is not None:
                shutil.rmtree(self._temp_parent, ignore_errors=True)
                self._temp_parent = None
            raise RuntimeError(f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")

        exec_dir = wt_root / rel_subdir if str(rel_subdir) != "." else wt_root
        if not exec_dir.is_dir():
            exec_dir = wt_root

        self.info = WorkspaceInfo(
            exec_dir=exec_dir,
            original_workdir=self.original_workdir,
            repo_root=repo_root,
            head_before=head_before,
            worktree_used=True,
            worktree_root=wt_root,
        )
        return self.info

    def cleanup(self) -> bool:
        """Remove opt-in worktree if created and `keep_worktree` is False."""
        if self.info is None or not self.info.worktree_used or self.info.worktree_root is None:
            return False
        if self.keep_worktree:
            return False

        wt_root = self.info.worktree_root
        repo_root = self.info.repo_root
        removed = False
        if repo_root is not None:
            proc = _git(repo_root, "worktree", "remove", "--force", str(wt_root))
            removed = proc.returncode == 0
        if wt_root.exists():
            shutil.rmtree(wt_root, ignore_errors=True)
            if repo_root is not None:
                _git(repo_root, "worktree", "prune")
            removed = not wt_root.exists()
        if self._temp_parent is not None and self._temp_parent.exists():
            shutil.rmtree(self._temp_parent, ignore_errors=True)
        self.worktree_cleaned = removed
        return removed

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()


def _bounded_result_bytes(text: str, max_bytes: int = DEFAULT_MAX_RESULT_CACHE_BYTES) -> bytes:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return raw
    notice = f"\n\n[cached result.md truncated to {max_bytes} bytes; full deliverable was {len(raw)} bytes]\n".encode("utf-8")
    if len(notice) >= max_bytes:
        return raw[:max_bytes]
    budget = max_bytes - len(notice)
    clipped = raw[:budget].decode("utf-8", errors="ignore").encode("utf-8")
    return clipped + notice


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def trim_detached_stderr(run_dir: Path, *, max_bytes: int = DEFAULT_MAX_DETACHED_STDERR_BYTES) -> None:
    """Cap `detached.stderr` in place so detached failure logs cannot grow unbounded."""
    stderr_path = run_dir / "detached.stderr"
    try:
        if not stderr_path.is_file():
            return
        size = stderr_path.stat().st_size
        if size <= max_bytes:
            return
        raw = stderr_path.read_bytes()
        tail = raw[-max_bytes:]
        _atomic_write_bytes(stderr_path, tail)
    except OSError:
        pass


def stage_run_files(
    runs_dir: Path,
    result: ThinRunResult,
    *,
    patch_text: str = "",
    patch_bytes: bytes | None = None,
    out_path: Path | None = None,
    preserve_full_result: bool = False,
    max_result_cache_bytes: int = DEFAULT_MAX_RESULT_CACHE_BYTES,
) -> tuple[Path, str | None]:
    """Write `result.md`, optional `deliverable.md`/`--out`, and `changes.patch` BEFORE publishing `receipt.json`.

    Returns `(run_dir, out_write_error)`. Writing `out_path` is isolated so an unwritable
    user `--out` path never prevents recording `result.md`, `changes.patch`, and `receipt.json`.
    When `preserve_full_result=True` (detached mode without `--out`) and the deliverable
    exceeds `max_result_cache_bytes`, the full untruncated deliverable is stored in
    `deliverable.md` so detached output is never lost.
    """
    run_dir = Path(runs_dir) / result.run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    result_body = result.result_text
    if result_body and not result_body.endswith("\n"):
        result_body += "\n"

    out_error: str | None = None
    if out_path is not None:
        try:
            target = Path(out_path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(target, result_body)
            result.deliverable_path = str(target)
        except OSError as exc:
            out_error = f"failed to write --out {out_path}: {exc}"

    raw_result = result_body.encode("utf-8", errors="replace")
    result_file = run_dir / "result.md"
    _atomic_write_bytes(result_file, _bounded_result_bytes(result_body, max_bytes=max_result_cache_bytes))
    result.result_path = str(result_file)

    # Preserve full untruncated deliverable when detached without --out (or if --out failed).
    if len(raw_result) > max_result_cache_bytes and (preserve_full_result or out_error is not None):
        full_file = run_dir / "deliverable.md"
        _atomic_write_bytes(full_file, raw_result)
        result.deliverable_path = str(full_file)

    raw_patch = patch_bytes if patch_bytes is not None else patch_text.encode("utf-8", errors="replace")
    if raw_patch:
        patch_file = run_dir / "changes.patch"
        _atomic_write_bytes(patch_file, raw_patch)
        result.patch_path = str(patch_file)

    trim_detached_stderr(run_dir)
    return run_dir, out_error


def publish_run_receipt(
    runs_dir: Path,
    result: ThinRunResult,
    *,
    max_saved_runs: int = DEFAULT_MAX_SAVED_RUNS,
) -> Path:
    """Atomically publish the single immutable terminal `receipt.json`, then best-effort prune."""
    run_dir = Path(runs_dir) / result.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    receipt_file = run_dir / "receipt.json"
    result.receipt_path = str(receipt_file)
    _atomic_write_text(
        receipt_file,
        json.dumps(result.receipt_dict(), indent=2, sort_keys=True) + "\n",
    )
    try:
        prune_old_runs(runs_dir, max_keep=max_saved_runs)
    except OSError:
        # Pruning is best-effort maintenance and must never invalidate a published terminal receipt.
        pass
    return run_dir


def write_run_artifacts(
    runs_dir: Path,
    result: ThinRunResult,
    *,
    patch_text: str = "",
    patch_bytes: bytes | None = None,
    out_path: Path | None = None,
    preserve_full_result: bool = False,
    max_saved_runs: int = DEFAULT_MAX_SAVED_RUNS,
    max_result_cache_bytes: int = DEFAULT_MAX_RESULT_CACHE_BYTES,
) -> Path:
    """Stage run files and atomically publish `receipt.json`."""
    run_dir, out_error = stage_run_files(
        runs_dir,
        result,
        patch_text=patch_text,
        patch_bytes=patch_bytes,
        out_path=out_path,
        preserve_full_result=preserve_full_result,
        max_result_cache_bytes=max_result_cache_bytes,
    )
    if out_error is not None:
        result.error = f"{result.error}; {out_error}" if result.error else out_error
        if result.status == "ok":
            result.status = "failed"
            result.exit_code = 1
    publish_run_receipt(runs_dir, result, max_saved_runs=max_saved_runs)
    return run_dir


def prune_old_runs(runs_dir: Path, *, max_keep: int = DEFAULT_MAX_SAVED_RUNS) -> int:
    """Keep at most `max_keep` completed thin run receipt directories; tolerates concurrent pruners."""
    root = Path(runs_dir)
    if not root.is_dir() or max_keep < 0:
        return 0
    stamped: list[tuple[float, Path]] = []
    try:
        candidates = list(root.iterdir())
    except OSError:
        return 0
    for p in candidates:
        try:
            if p.is_dir() and p.name.startswith("sf-") and (p / "receipt.json").is_file():
                stamped.append((p.stat().st_mtime, p))
        except OSError:
            continue
    stamped.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    for _, stale in stamped[max_keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        removed += 1
    return removed


def list_saved_runs(runs_dir: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    """Read recent `receipt.json` files from `runs_dir`, newest first."""
    root = Path(runs_dir)
    if not root.is_dir():
        return []
    stamped: list[tuple[float, Path]] = []
    try:
        candidates = list(root.iterdir())
    except OSError:
        return []
    for p in candidates:
        try:
            if p.is_dir() and p.name.startswith("sf-"):
                stamped.append((p.stat().st_mtime, p))
        except OSError:
            continue
    stamped.sort(key=lambda item: item[0], reverse=True)
    rows: list[dict[str, Any]] = []
    for _, entry in stamped[:limit]:
        receipt = entry / "receipt.json"
        if not receipt.is_file():
            continue
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                rows.append(dict(data))
        except (OSError, ValueError):
            continue
    return rows
