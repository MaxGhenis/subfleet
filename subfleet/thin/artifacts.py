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

from .models import ThinRunResult

DEFAULT_MAX_PATCH_BYTES = 64 * 1024  # 64 KB cap keeps receipt bundles <100 KB
DEFAULT_MAX_SAVED_RUNS = 200         # Auto-prune oldest thin receipts (<20 MB cap forever)


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"sf-{stamp}-{secrets.token_hex(3)}"


def _git(cwd: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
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


def capture_git_patch(
    cwd: Path,
    *,
    base_ref: str | None = None,
    include_untracked: bool = False,
    max_bytes: int = DEFAULT_MAX_PATCH_BYTES,
) -> tuple[str, int, bool]:
    """Capture a bounded unified git diff (`text`, `total_bytes`, `truncated`)."""
    if git_top_level(cwd) is None:
        return "", 0, False

    if include_untracked:
        # Safe inside an ephemeral worktree: mark non-ignored untracked files
        # intent-to-add so `git diff` includes newly created files before cleanup.
        ls_proc = _git(cwd, "ls-files", "--others", "--exclude-standard")
        if ls_proc.returncode == 0 and ls_proc.stdout.strip():
            untracked = [ln for ln in ls_proc.stdout.splitlines() if ln.strip()]
            if untracked:
                _git(cwd, "add", "-N", "--", *untracked)

    diff_args = ["diff", "--binary"]
    if base_ref:
        diff_args.append(base_ref)
    else:
        diff_args.append("HEAD")

    proc = _git(cwd, *diff_args)
    if proc.returncode != 0:
        # Unborn HEAD fallback: diff working tree against index.
        proc = _git(cwd, "diff", "--binary")
        if proc.returncode != 0:
            return "", 0, False

    patch_text = proc.stdout
    raw_bytes = patch_text.encode("utf-8", errors="replace")
    total_bytes = len(raw_bytes)
    if total_bytes <= max_bytes:
        return patch_text, total_bytes, False

    # Include full --stat summary before the truncated body so callers see every touched file.
    stat_args = ["diff", "--stat"]
    if base_ref:
        stat_args.append(base_ref)
    else:
        stat_args.append("HEAD")
    stat_proc = _git(cwd, *stat_args)
    stat_header = stat_proc.stdout.strip()
    banner = (
        f"# Patch truncated to {max_bytes} bytes (full diff was {total_bytes} bytes)\n"
        + (f"# Diff stat:\n# " + "\n# ".join(stat_header.splitlines()) + "\n\n" if stat_header else "\n")
    )
    banner_bytes = banner.encode("utf-8")
    budget = max(0, max_bytes - len(banner_bytes))
    truncated_body = raw_bytes[:budget].decode("utf-8", errors="ignore")
    return banner + truncated_body, total_bytes, True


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

        rel_subdir = self.original_workdir.relative_to(repo_root)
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


def write_run_artifacts(
    runs_dir: Path,
    result: ThinRunResult,
    *,
    patch_text: str = "",
    out_path: Path | None = None,
    max_saved_runs: int = DEFAULT_MAX_SAVED_RUNS,
) -> Path:
    """Write `<100 KB` receipt bundle (`result.md`, optional `changes.patch`, `receipt.json`)."""
    run_dir = Path(runs_dir) / result.run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    result_file = run_dir / "result.md"
    result_body = result.result_text
    if result_body and not result_body.endswith("\n"):
        result_body += "\n"
    result_file.write_text(result_body, encoding="utf-8")
    result.result_path = str(result_file)

    if out_path is not None:
        target = Path(out_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(result_body, encoding="utf-8")

    if patch_text:
        patch_file = run_dir / "changes.patch"
        patch_file.write_text(patch_text, encoding="utf-8")
        result.patch_path = str(patch_file)

    receipt_file = run_dir / "receipt.json"
    result.receipt_path = str(receipt_file)
    receipt_file.write_text(
        json.dumps(result.receipt_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    prune_old_runs(runs_dir, max_keep=max_saved_runs)
    return run_dir


def prune_old_runs(runs_dir: Path, *, max_keep: int = DEFAULT_MAX_SAVED_RUNS) -> int:
    """Keep at most `max_keep` thin run receipt directories; returns count removed."""
    root = Path(runs_dir)
    if not root.is_dir() or max_keep < 0:
        return 0
    entries = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name.startswith("sf-")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for stale in entries[max_keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        removed += 1
    return removed


def list_saved_runs(runs_dir: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    """Read recent `receipt.json` files from `runs_dir`, newest first."""
    root = Path(runs_dir)
    if not root.is_dir():
        return []
    entries = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name.startswith("sf-")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    rows: list[dict[str, Any]] = []
    for entry in entries[:limit]:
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
