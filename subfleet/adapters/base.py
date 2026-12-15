"""Provider adapter interface (C-12).

Adapters translate between subfleet's vocabulary and one provider CLI. They
return data and never touch the store, spawn processes, or log secrets. The
daemon owns processes (through the guardian) and persistence; adapters own
argument construction, classification, attestation, and deliverable capture.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import errno
import os
from pathlib import Path
import stat

from ..contracts import (
    AttestationResult, Credential, ExitInfo, JobSpec, Lane, LaneInfo, Launch, Outcome, Reading,
)
from ..sessions.transcripts import NotRegularFile, open_regular

STDOUT_NAME = "stdout"
RAW_STREAM_NAME = "stream.jsonl"
FROZEN_STREAM_NAME = "stream.frozen-{}.jsonl"


def stream_path(attempt_dir: Path, launch: Launch | None = None) -> Path:
    """C-4.3: the first existing stream candidate, even empty or non-regular.

    Only an absent object permits fallback. Inspect the directory entry so a
    dangling symlink is authoritative too; never follow a frozen-path link.
    """
    candidates = [launch.raw_stream_path if launch else None, attempt_dir / RAW_STREAM_NAME,
                  launch.stdout_path if launch else None, attempt_dir / STDOUT_NAME]
    for candidate in candidates:
        if candidate and os.path.lexists(candidate):
            return Path(candidate)
    return attempt_dir / STDOUT_NAME


def open_stream(path: Path, mode: str = "rb", **kwargs):
    """Read only a regular stream entry, without opening a FIFO or following a link.

    lstat rejects non-regular entries before open (directories can give EINVAL).
    O_NOFOLLOW and open_regular's descriptor check also protect the actual open
    if the entry changes after that inspection; O_NONBLOCK bounds a FIFO race.
    """
    if not stat.S_ISREG(path.lstat().st_mode):
        raise NotRegularFile(errno.EINVAL, "not a regular stream", str(path))
    try:
        return open_regular(path, mode, follow_symlinks=False, **kwargs)
    except OSError as exc:
        # A replacement socket can fail before a descriptor exists (Darwin's
        # EOPNOTSUPP is 102); no events is the same result as the lstat rejection.
        if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP, errno.ENOTSUP,
                         errno.ELOOP, errno.EINVAL, errno.EISDIR):
            raise NotRegularFile(exc.errno, "not a regular stream", str(path)) from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            # Darwin can deny opening a mode-000 replacement directory. Only
            # proof of a non-regular entry distinguishes it from a real denial.
            try:
                replaced = not stat.S_ISREG(path.lstat().st_mode)
            except OSError:
                raise exc
            if replaced:
                raise NotRegularFile(exc.errno, "not a regular stream", str(path)) from exc
        raise


class AdapterError(Exception):
    """A refusal or precondition failure the daemon maps to an exit code."""

    def __init__(self, message: str, code: int = 7, fix: str | None = None,
                 *, reason: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.fix = fix
        self.reason = reason
        self.details = details


class Adapter(ABC):
    provider: str

    @abstractmethod
    def enroll(self, credential: Credential) -> LaneInfo:
        """Validate a credential and read the account identity (C-10.2).

        Codex: read auth.json, refuse API-key logins and free plans, probe usage.
        Claude: one Haiku turn under the token, read the rate_limit_event.
        May run a short subprocess; must not write anywhere but a temp dir.
        """

    @abstractmethod
    def probe(self, lane: Lane, credential_env: dict[str, str]) -> tuple[Reading, ...]:
        """Return fresh readings for the lane, or an empty tuple with no exception
        when the provider offers no sensor (C-9.1)."""

    @abstractmethod
    def build_launch(self, job: JobSpec, attempt_id: str, attempt_dir: Path, lane: Lane,
                     credential_env: dict[str, str], model_id: str, effort: str | None,
                     prompt_path: Path, guard_override: str | None) -> Launch:
        """Argv, environment additions and removals, cwd, and file paths for one
        attempt (C-12.2, C-12.3, C-12.4). `credential_env` already holds the
        resolved secret under the provider's variable name; pass it through
        `env_add` and never anywhere else."""

    @abstractmethod
    def classify(self, attempt_dir: Path, launch: Launch, exit_info: ExitInfo) -> Outcome:
        """Authentication, then admission, then quota (C-9.2). Read stdout,
        stderr, and the raw stream from `attempt_dir`; return readings and a
        closure when the evidence supports them."""

    @abstractmethod
    def attest(self, attempt_dir: Path, launch: Launch, outcome: Outcome,
               model_id: str) -> AttestationResult:
        """Served-model attestation (C-12.5). Never a false positive."""

    @abstractmethod
    def deliverable(self, attempt_dir: Path, launch: Launch, outcome: Outcome) -> bytes | None:
        """The final assistant text for this attempt only (C-12.6), or None."""

    @abstractmethod
    def resume_launch(self, job: JobSpec, attempt_id: str, attempt_dir: Path, lane: Lane,
                      credential_env: dict[str, str], native_session_id: str,
                      prompt_path: Path, guard_override: str | None,
                      model_id: str | None = None,
                      effort: str | None = None) -> Launch | None:
        """A native continuation on the same lane, or None when unsupported.

        `model_id` is the attempt's resolved model id. An attempt never changes
        model (C-4.6), so an adapter whose native thread already carries its own
        model may ignore it; the Claude adapter needs it because `--resume`
        takes the model as a flag. `effort` is the effort the attempt's model
        entry names, as `build_launch` receives it; the Claude adapter pins it
        (C-12.4, D-EFFORT-ENV1).
        """

    def model_answered(self, event: object) -> bool:
        """C-6.14, C-4.5: does this one decoded stream event show the provider's
        model answering on the lane's credential, not the CLI speaking for it?

        The daemon reads a running attempt's stream line by line and stops at the
        first event this says yes to: that is the lane proven (C-6.14). Its
        classification records the same over the whole stream as the outcome's
        `model_answered` (C-4.5: an `auth-dead` attempt the model never answered
        ran nothing, so its job may move on). An adapter whose stream it cannot
        read says no, and its lanes are proven only by an attempt that ends `ok`.
        """
        return False

    # --- helpers adapters may share -----------------------------------------

    @staticmethod
    def read_text(path: Path, limit: int = 4_000_000) -> str:
        """At most `limit` bytes of `path`, only as a regular file: a FIFO there
        reads as nothing, at once (finalization runs on a pool Daemon.close() waits for)."""
        try:
            with open_regular(path) as fh:
                return fh.read(limit).decode("utf-8", "replace")
        except (FileNotFoundError, NotRegularFile):
            return ""
