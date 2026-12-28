"""Antigravity reading jobs. Only the stream and the gate together can prove a read."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
import time

from ..contracts import (
    Attestation, AttestationResult, LaneInfo, Launch, Outcome, OutcomeClass,
    Reading, ReadingLabel, Sandbox,
)
from . import agy_gate, agy_stream
from .base import Adapter, AdapterError, open_stream, stream_path

WINDOWS = {"gemini-5h": "five_hour", "gemini-weekly": "seven_day"}
CONFIG = ("antigravity-cli/settings.json", "config/hooks.json", "config/mcp_config.json")
MAX_BYTES = 4_000_000
PART = 40_000
# Each call starts a 315 MB program. On a busy Mac one took 18 s, and a reading needs up to three.
READING_S = 60
_verified = set()  # (fingerprint, version) pairs that this process has seen answer


def _env(home):
    return {"HOME": str(home), "USER": os.getenv("USER", ""), "PATH": "/usr/bin:/bin",
            "LANG": os.getenv("LANG", "C"), "TMPDIR": os.getenv("TMPDIR", "/tmp"),
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def _digest(path):
    with open_stream(path) as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@lru_cache(maxsize=16)
def _binary_digest(path, device, inode, size, changed):
    return _digest(path)


def _fingerprint(path):
    info = path.lstat()
    return _binary_digest(path, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)


def _settings(home):
    result = {}
    for name in CONFIG:
        path = Path(home) / ".gemini" / name
        try:
            result[name] = _digest(path)
        except FileNotFoundError:
            result[name] = None
    return result


def _salt(home):
    folder = home / ".subfleet-agy"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or stat.S_IMODE(folder.stat().st_mode) != 0o700:
        raise AdapterError("The folder for agy's secret mark must be private.", reason="agy-salt",
                               fix="check .subfleet-agy in Subfleet's state folder")
    path = folder / "salt"
    if not os.path.lexists(path):
        with tempfile.NamedTemporaryFile(dir=folder) as temp:
            temp.write(secrets.token_bytes(32))
            temp.flush()
            os.fsync(temp.fileno())
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass  # Another reader published its complete mark first.
    if os.path.lexists(path):
        with open_stream(path) as f:
            info = os.fstat(f.fileno())
            if info.st_nlink == 2:
                for other in folder.iterdir():
                    if re.fullmatch(r"tmp[a-z0-9_]{8}", other.name) and os.path.samestat(other.lstat(), info):
                        other.unlink(missing_ok=True)
                        break
                info = os.fstat(f.fileno())
            salt = f.read(33)
            if info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or len(salt) != 32:
                raise AdapterError("The file with agy's secret mark isn't valid.", reason="agy-salt-file",
                               fix="check .subfleet-agy/salt in Subfleet's state folder")
            return salt
    raise AdapterError("Missing agy secret mark", reason="agy-salt-file")


def _error_text(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, (str, int, float)):
            yield str(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _usage(text, lane_id, now):
    found, full = {}, []
    for group in agy_stream.strict(text)["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            key = bucket["id"]
            if key not in WINDOWS:
                continue
            fraction, reset = bucket["remaining_fraction"], bucket["reset_time"]
            if (key in found or type(fraction) not in (int, float) or not 0 <= fraction <= 1
                    or not reset.endswith("Z") or datetime.fromisoformat(reset).tzinfo is None):
                raise ValueError
            if fraction < .03:
                full.append(reset)
            found[key] = Reading(lane_id, "account", WINDOWS[key], 1 - fraction, reset,
                                 ReadingLabel.PROVIDER, "probe", now)
    return tuple(found[k] for k in WINDOWS), full


def _measure(data):
    lengths = tuple(map(len, re.findall(rb"[^\n]*\n|[^\n]+", data)))
    return len(data), len(lengths), lengths


def _parts(data):
    size, lines, lengths = _measure(data)
    if size <= PART and lines <= agy_stream.CAP_LINES:
        return ""
    start, used, spans = 1, 0, []
    for i, length in enumerate(lengths, 1):
        if length > PART:
            raise AdapterError("A line exceeds 40,000 bytes", reason="agy-long-line",
                               fix="wrap the long line, or hand the file over in another form")
        if used + length > PART or i - start >= agy_stream.CAP_LINES:
            spans.append(f"lines {start} to {i - 1}")
            start, used = i, 0
        used += length
    return " read " + ", then ".join([*spans, f"lines {start} to {lines}"])


def _copy(source, folder, prompt, *, validate_only=False):
    if not stat.S_ISDIR(source.lstat().st_mode) or source.resolve() in folder.parents:
        raise AdapterError("agy reads a job folder of its own, not a link to one.", reason="agy-folder",
                               fix="give a folder that holds only the files to read")
    pending, files, total = [source], {}, 0
    while pending:
        parent = pending.pop()
        seen = {"brief.md"} if parent == source else set()
        for path in sorted(parent.iterdir()):
            if path.name.startswith(".") or not path.name.isprintable():
                raise AdapterError("Hidden or non-printable name", reason="agy-file-name",
                               fix="give a folder without hidden files, .git included")
            if path.name.casefold() in seen:
                raise AdapterError("Conflicting file names", reason="agy-file-names",
                               fix="rename files that differ only in case, and any brief.md")
            seen.add(path.name.casefold())
            name = str(path.relative_to(source))
            dest = folder / name
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                if not validate_only:
                    dest.mkdir()
                pending.append(path)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AdapterError("Links and special files are forbidden", reason="agy-file-kind",
                               fix="put copies of the files into the folder")
            if len(files) >= 200:
                raise AdapterError("More than 200 files", reason="agy-file-count",
                               fix="give a folder with only the files to read")
            with open_stream(path) as f:
                data = f.read(MAX_BYTES - total + 1)
            total += len(data)
            if total > MAX_BYTES:
                raise AdapterError("More than 4 MB", reason="agy-file-size",
                               fix="give a folder with only the files to read")
            files[name] = data
            if not validate_only:
                dest.write_bytes(data)
    if not files:
        raise AdapterError("Empty job folder", reason="agy-empty",
                               fix="put the files to read into the job folder")
    listing = "\n".join(f"- {folder / name}{_parts(data)}" for name, data in files.items())
    brief = (prompt + b"\n\nOne read gives at most 45,000 bytes and 800 lines, "
             b"and then the program stops without a word.\nRead every file and every listed range:\n"
             + listing.encode())
    if len(brief) > agy_stream.CAP or _measure(brief)[1] > agy_stream.CAP_LINES:
        raise AdapterError("The brief with its list of files is too long for one read.", reason="agy-brief",
                               fix="shorten the brief, or give fewer files")
    if validate_only:
        return
    files["BRIEF.md"] = brief
    (folder / "BRIEF.md").write_bytes(brief)
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


AGENT = ".agents/agents/subfleet-reader.md"
READER = """---
name: subfleet-reader
description: Reads the files of one job and answers.
mainAgent: true
subagent: false
inheritCustomizations: false
inheritMcp: false
hooks:
  - ../hooks.json
tools:
  - read_file
---
# Task

Read the files that you are told to read, with read_file only, and answer.
"""


def _hooks(folder, log):
    agent = folder / AGENT
    agent.parent.mkdir(parents=True)
    agent.write_text(READER)
    command = shlex.join(["/usr/bin/python3", "-I", str(Path(agy_gate.__file__).resolve()),
                          str(folder), str(log)])
    hook = {"type": "command", "command": command, "timeout": 60}
    path = folder / ".agents/hooks.json"
    path.write_text(json.dumps({"reading-job": {
        "PreToolUse": [{"matcher": ".*", "hooks": [hook]}]}}))
    return {name: _digest(folder / name) for name in (AGENT, '.agents/hooks.json')}


class AgyAdapter(Adapter):
    provider = "agy"

    def __init__(self, agy_bin, *, expected_version=None, expected_sha256=None, run=subprocess.run,
                 now=lambda: datetime.now(timezone.utc), diagnostics=None, state_dir):
        self.binary = Path(agy_bin).absolute() if agy_bin else None
        self.state_dir = state_dir
        self.version = expected_version
        self.sha256 = expected_sha256
        self.run = run
        self.now = now
        # Optional exact error strings verified against recordings of the pinned build.
        self.diagnostics = diagnostics or {}

    def _check(self, env, deadline):
        if not self.binary or not self.version or not self.sha256:
            raise AdapterError("Missing agy settings", reason="agy-settings")
        if _fingerprint(self.binary) != self.sha256:
            raise AdapterError(f"Expected agy {self.version}, actual version unverified (SHA-256 mismatch)", reason="agy-version")
        if (self.sha256, self.version) in _verified:
            return  # The same bytes have named this version already.
        result = self._run(["--version"], env, deadline)
        match = re.fullmatch(r"(?:agy\s+)?v?(\d+\.\d+\.\d+)", result.stdout.strip())
        actual = match[1] if match and not result.returncode else "unknown"
        if actual != self.version or not match:
            raise AdapterError(f"Expected agy {self.version}, got {actual}", reason="agy-version")
        if _fingerprint(self.binary) != self.sha256:
            raise AdapterError(f"Expected agy {self.version}, got {actual} with changed SHA-256", reason="agy-version")
        _verified.add((self.sha256, self.version))

    def _run(self, args, env, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AdapterError("agy timed out", reason="agy-slow")
        try:
            return self.run([str(self.binary), *args], env=env, timeout=remaining,
                            capture_output=True, text=True, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise AdapterError("agy timed out", reason="agy-slow") from None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise AdapterError("agy command unavailable", reason="agy-command") from None

    def _command(self, home, deadline, *args):
        env = _env(home)
        if os.path.lexists(Path(home) / ".gemini" / CONFIG[1]):
            raise AdapterError("Existing user hooks are forbidden", reason="agy-hooks")
        self._check(env, deadline)
        return self._run(args, env, deadline)

    def enroll(self, credential):
        if credential.kind != "home":
            raise AdapterError("agy is enrolled with its own sign-in on this Mac.", reason="agy-credential")
        deadline = time.monotonic() + READING_S
        key = self._account(deadline)
        readings = self._probe("", deadline, key)["readings"]
        if not readings:
            raise AdapterError("Unknown agy usage", reason="agy-usage")
        return LaneInfo(key, None, None, readings)

    def _account(self, deadline):
        status = self._command(Path.home(), deadline, "login", "--status")
        addresses = re.findall(r"[\w.+%-]+@[\w.-]+\.\w+", status.stdout)
        if status.returncode or not addresses:
            raise AdapterError("agy is not signed in", reason="agy-signed-out",
                               fix="run agy login")
        if len(addresses) != 1 or status.stdout.count("@") != 1:
            raise AdapterError("More than one agy account", reason="agy-accounts")
        return hmac.digest(_salt(self.state_dir), addresses[0].lower().encode(), "sha256").hex()

    def _probe(self, lane_id, deadline, key=None):
        now = self.now().isoformat(timespec="seconds")
        reason = "agy-usage"
        try:
            key = key or self._account(deadline)
            result = self._command(Path.home(), deadline, "usage", "--json")
            if result.returncode:
                raise ValueError
            readings, full = _usage(result.stdout, lane_id, now)
        except AdapterError as exc:
            reason, readings = exc.reason, ()
        except OSError:
            reason, readings = "agy-command", ()
        except (ValueError, TypeError, KeyError, AttributeError,
                ArithmeticError, RecursionError, agy_stream.Unclear):
            readings = ()
        if not readings:
            return dict(account_key=key, status="unknown", readings=(), checked_at=now,
                        reason=reason, limit_reached=None)
        return dict(account_key=key, status="limited" if full else "ok", readings=readings, checked_at=now,
                    allowed=not full, limit_reached=bool(full),
                    resets_at=max(full, key=datetime.fromisoformat, default=None))

    def probe_status(self, lane, credential_env):
        return self._probe(lane.lane_id, time.monotonic() + READING_S)

    def probe(self, lane, credential_env):
        return self.probe_status(lane, credential_env)["readings"]

    def build_launch(self, job, attempt_id, attempt_dir, lane, credential_env, model_id,
                     effort, prompt_path, guard_override):
        if (job.kind != "dispatch" or job.sandbox != Sandbox.READ_ONLY or job.network
                or job.full_access or job.in_place or job.isolated_review or job.review_root
                or job.review_subject or job.review_round is not None or job.round_lease
                or job.task in ("review", "gate", "shell") or getattr(job, "needs_shell", False)
                or job.mcp_servers or job.mcp_config or guard_override):
            raise AdapterError("agy only accepts standalone reading jobs", reason="agy-job")
        model = re.fullmatch(r"gemini-4-(?:neon|carbon)-(low|medium|high|xhigh)", model_id)
        if not model or effort is not None and effort != model[1]:
            raise AdapterError("Unsupported agy model or conflicting effort", reason="agy-model")
        env = _env(Path.home())
        try:
            before = _settings(env["HOME"])
            if before[CONFIG[1]] is not None:
                raise AdapterError("Existing user hooks are forbidden", reason="agy-hooks")
            folder = Path(tempfile.mkdtemp(dir=attempt_dir, prefix="reading-")).resolve()
            gate = folder.parent / (folder.name + ".gate.jsonl")
            hashes = _copy(Path(job.workdir), folder, prompt_path.read_bytes())
            hooks = _hooks(folder, gate)
            try:
                digest = _fingerprint(self.binary)
                verified = digest == self.sha256 and (digest, self.version) in _verified
            except OSError:
                verified = False
            if not verified:
                raise AdapterError("agy needs verification", reason="agy-version")
            if _settings(env["HOME"]) != before:
                raise AdapterError("agy settings changed during preparation", reason="agy-changed")
        except OSError:
            raise AdapterError("Cannot verify agy or prepare the reading folder", reason="agy-prepare") from None
        settings = {"useG1Credits": False, "allowNonWorkspaceAccess": False, "permissions": {
            "allow": [f"read_file({folder})"],
            "deny": ["write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]}}
        argv = (str(self.binary), "-p", f"Read {folder}/BRIEF.md and do what it says. "
                "Your only tool is read_file: run no command and list no folder.",
                "--agent", "subfleet-reader", "--model", model_id, "--mode", "accept-edits", "--sandbox",
                "--output-format", "stream-json", "--settings", json.dumps(settings),
                "--log-file", "/dev/null", "--print-timeout",
                f"{job.max_wall_s}s", "--no-server")
        notes = dict(model=model_id, hashes=hashes, settings=before, gate=str(gate), hooks=hooks)
        return Launch(argv, env, tuple(sorted((os.environ.keys() | credential_env.keys()) - env.keys())),
                      str(folder), None, str(attempt_dir / "stdout"), str(attempt_dir / "stderr"),
                      None, None, lane.lane_id, notes)

    def model_answered(self, event):
        if not isinstance(event, dict) or event.get("event") != "step_update":
            return False
        step = event.get("step_update")
        if not isinstance(step, dict):
            return False
        if step.get("step_type") == "tool":
            return bool(step.get("tool_name"))
        return step.get("step_type") == "agent_response" and any(
            isinstance(step.get(k), str) and step[k].strip() for k in ("text", "response"))

    def _inspect(self, attempt_dir, launch, rc):
        notes, folder = launch.notes, Path(launch.cwd)
        files = {}
        reasons = []
        if _settings(launch.env_add["HOME"]) != notes["settings"]:
            reasons.append("user settings changed")
        if any(_digest(folder / name) != digest for name, digest in notes["hooks"].items()):
            reasons.append("gate configuration changed")
        for name, expected in notes["hashes"].items():
            with open_stream(folder / name) as f:
                data = f.read(MAX_BYTES + 1)
            if hashlib.sha256(data).hexdigest() != expected:
                reasons.append("reading material changed")
                continue
            files[name] = _measure(data)
        with open_stream(stream_path(attempt_dir, launch), "r", encoding="utf-8") as f:
            stream = f.read()
        try:
            with open_stream(Path(notes["gate"]), "r", encoding="utf-8") as f:
                raw = f.read()
                gate = [agy_stream.strict(line) for line in raw.removesuffix("\n").split("\n")] if raw else []
        except FileNotFoundError:
            gate = []
        verdict = agy_stream.judge(stream, gate, folder, files, notes["model"], rc)
        for reason in verdict["reasons"]:
            reasons.append(_safe_reason(reason))
        if not reasons:
            verdict["answer"] = verdict["answer"].encode()
        return reasons, verdict["answer"], verdict.get("memory_shortened", 0)

    def _notices(self, attempt_dir, launch):
        try:
            with open_stream(stream_path(attempt_dir, launch)) as f:
                stream = f.read().decode("utf-8", errors="replace")
        except OSError:
            return False, set()
        answered, errors = False, set()
        # Notices survive damaged records. Only judge() can validate the answer.
        for line in stream.split("\n"):
            if not line.strip():
                continue
            try:
                event = agy_stream.strict(line)
            except (ValueError, ArithmeticError, RecursionError, agy_stream.Unclear):
                continue
            answered |= self.model_answered(event)
            if isinstance(event, dict):
                errors.update(_error_text(event.get("error")))
                for key in ("result", "step_update"):
                    body = event.get(key)
                    if isinstance(body, dict):
                        errors.update(_error_text(body.get("error")))
                        info = body.get("tool_info")
                        if isinstance(info, dict):
                            errors.update(_error_text(info.get("error")))
        return answered, errors

    def classify(self, attempt_dir, launch, exit_info):
        if exit_info.spawn_error:
            return Outcome(OutcomeClass.UNKNOWN, "agy could not start", {"model_answered": False})
        answered, errors = self._notices(attempt_dir, launch)
        try:
            reasons, answer, shortened = self._inspect(attempt_dir, launch, exit_info.rc)
        except (OSError, ValueError, ArithmeticError, RecursionError, agy_stream.Unclear):
            shortened = 0
            reasons = ["unverifiable reading job"]
        evidence = {"model_answered": answered}
        if shortened:
            evidence["memory_shortened"] = shortened
        proven = not reasons and exit_info.rc == 0 and exit_info.signal is None
        stderr = self.read_text(Path(launch.stderr_path)).strip()
        errors.update(stderr.split("\n"))
        diagnostic = "\n".join(
            re.sub(r"\bdisabled\b", "", line, flags=re.I) if re.search(r"\bupdates?\b", line, re.I) else line
            for error in errors for line in error.replace("_", " ").split("\n")
            if "SUBFLEET-GATE:" not in line and "that headless mode cannot prompt for" not in line)
        if re.search(r"suspen|(?:\b(?:account|access|user)\b.*\bdisabled\b|\bdisabled\b.*\b(?:account|access|user)\b)"
                     r"|restrict|violat|terms of service|unusual|abus|forbidden|permission denied|(?<!\d)403(?!\d)",
                     diagnostic, re.I):
            evidence["agy_notice"], notice = "hold", "Google account restriction"
        elif re.search(r"quota|exhausted|rate limit|too many requests|(?<!\d)429(?!\d)", diagnostic, re.I):
            evidence["agy_notice"], notice = "quota", "Google usage limit"
        else:
            notice = None
        if notice and not proven:
            return Outcome(OutcomeClass.UNKNOWN, notice, evidence)
        if proven:  # A notice closes the lane all the same; the proven answer isn't thrown away.
            evidence["answer_sha256"] = hashlib.sha256(answer).hexdigest()
            detail = "Verified reading. The program shortened its memory." if shortened else "Verified reading"
            return Outcome(OutcomeClass.OK, detail, evidence)
        if stderr:
            errors.add(stderr)
        errors.discard("")
        detail = ", ".join(dict.fromkeys(reasons)) or "interrupted"
        # Only exact provider diagnostics belong here. No guesses from free text.
        for cls in (OutcomeClass.AUTH_DEAD, OutcomeClass.CLI_TOO_OLD, OutcomeClass.CONTENT_FILTER,
                    OutcomeClass.LIMITED, OutcomeClass.TRANSIENT):
            if errors.intersection(self.diagnostics.get(cls, ())):
                return Outcome(cls, detail, evidence)
        return Outcome(OutcomeClass.UNKNOWN, detail, evidence)

    def deliverable(self, attempt_dir, launch, outcome):
        if outcome.cls != OutcomeClass.OK:
            return None
        try:
            reasons, answer, _ = self._inspect(attempt_dir, launch, 0)
            if not reasons and hashlib.sha256(answer).hexdigest() == outcome.evidence.get("answer_sha256"):
                return answer
        except (OSError, ValueError, ArithmeticError, RecursionError, agy_stream.Unclear):
            pass
        return None

    def attest(self, attempt_dir, launch, outcome, model_id):
        return AttestationResult(Attestation.UNATTESTED, None, "Only the requested model is known")

    def resume_launch(self, job, attempt_id, attempt_dir, lane, credential_env, native_session_id,
                      prompt_path, guard_override, model_id=None, effort=None):
        return None


def _safe_reason(reason):
    # Judge diagnostics can include arbitrary step names, paths and result text.
    if reason.startswith("exit code "):
        return "nonzero exit"
    if re.match(r"\d+ refused actions", reason):
        return "action refused"
    if re.match(r"\d+ files were never read", reason):
        return "missing read"
    if re.match(r"\d+ files weren't provably", reason):
        return "incomplete read"
    if reason.startswith("the check"):
        return "gate disagreement"
    if reason.startswith("it names another mode"):
        return "unexpected mode"
    if reason.startswith("the program names another model"):
        return "unexpected model"
    if reason.startswith("it ran in another folder"):
        return "unexpected folder"
    if reason in ("no answer", "no answer after the last read", "the result names an error",
                  "a step is missing in the output", "a turn ended with an error"):
        return reason
    return "unverified stream"
