"""Codex subscription adapter (C-9, C-10, C-12); no store or process ownership."""
from __future__ import annotations

from ..contracts import launch_capability
from ..review_publish import codex_environment_overrides, protect_launch, publishing_denied

import base64
import json
import math
import os
import re
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..launch_env import build_environment, codex_shell_args, foreign_credentials
from .base import Adapter, AdapterError, open_stream, stream_path
from ..guardian import atomic_publish
from ..sessions.transcripts import NotRegularFile, open_regular, read_regular
from ..contracts import (
    Attestation, AttestationResult, ClockSource, Closure, ClosureReason, Credential,
    ExitInfo, GUESSED_CLOSURE_S, JobSpec, Lane, LaneInfo, Launch, Outcome,
    OutcomeClass, Reading, ReadingLabel, Sandbox, WINDOW_KEYS,
)

WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
WHAM_RESET_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
WHAM_RESET_CREDITS_CONSUME_URL = WHAM_RESET_CREDITS_URL + "/consume"
RESET_CREDIT_URLS = frozenset({WHAM_RESET_CREDITS_URL, WHAM_RESET_CREDITS_CONSUME_URL})
USER_AGENT = "subfleet/2 (codex_cli_rs compatible)"
ROLLOUT_THREAD_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.I,
)
ATTESTATION_CANDIDATE_LIMIT = 32
AUTH_RE = re.compile(
    # The lane's credential itself was refused, not a moment's 401: "Incorrect
    # API key provided" after Codex's five reconnects (codex-1, -3 and -6 failed
    # every job this way on 2026-09-25 while classed transient).
    r"incorrect api key provided|\binvalid_api_key\b|"
    r"refresh[ _-]token.{0,60}revoked|"
    r"(?:organi[sz]ation|organization_id).{0,60}(?:blocked|disabled|deactivated)|"
    r"(?:wham/usage|usage endpoint).{0,100}\b401\b|"
    r"\b401\b.{0,100}(?:wham/usage|usage endpoint)", re.I,
)
CREDITS_RE = re.compile(
    r"(?:(?:you have )?(?:insufficient|not enough|no remaining) credits"
    r"|(?:you are )?out of credits|exhausted credits"
    r"|credits? (?:are |were )?(?:exhausted|depleted|insufficient|required|rejection))"
    r"(?:\. usage limit reached)?", re.I,
)
#: Every `codex exec` launch, fresh or resumed, carries this once among its options
#: (C-12.3, D-CODEX-0177).
EXEC_APPROVAL_CONFIG = 'approval_policy="never"'
LIMIT_RE = re.compile(
    r"(?:you(?: have|'ve|’ve) )?hit your usage limit|usage limit reached(?: for (?:model|account) [\w.-]+)?|"
    r"(?:the )?(?:model|account) has reached its (?:quota|usage limit)|"
    r"quota exceeded(?:[.,] (?:please )?check your plan and billing details)?", re.I,
)
# C-9.4, Codex protocol/src/error.rs at rust-v0.177.3: the exact spend messages.
SPEND_MESSAGE_RE = re.compile(
    r"Your API (?P<scope>key|project|organization) has reached its spend limit", re.I,
)
LIMIT_CODE_RE = re.compile(r"(?:(?P<label>error code|code|codexErrorInfo)[ \t]*:[ \t]*)?(?P<code>\w+)", re.I)
RESET_CLAUSE_RE = re.compile(
    r"[.;,]?[^\S\r\n]+(?:please )?(?:try again at|resets?(?: at)?) +(?P<clock>[^\r\n]+)$", re.I,
)
USAGE_UPGRADE_RE = re.compile(
    r"\. Upgrade to [\w ]+ \(https://chatgpt\.com/codex\) or buy credits$", re.I,
)
SPEND_CODES = {
    "api_key_spend_limit_exceeded": "key",
    "project_spend_limit_exceeded": "project",
    "organization_spend_limit_exceeded": "organization",
    "apiKeySpendLimitExceeded": "key",
    "projectSpendLimitExceeded": "project",
    "organizationSpendLimitExceeded": "organization",
}
LIMIT_CODES = {
    **SPEND_CODES, "usage_limit_reached": "usage", "quota_exceeded": "usage",
    "insufficient_quota": "usage", "insufficient_credits": "credits",
}
# The provider's safety refusals. "This content was flagged for possible cybersecurity risk
# ... apply for Daybreak access" is gpt-6.1-sol's wording on 2026-10-09; "trusted access" is
# the older one. The new phrases need their refusal context, so a CLI diagnostic that merely
# names a path like ".../daybreak access/config.toml" is not a refusal.
CONTENT_RE = re.compile(r"content[ _-]filter|trusted access|apply for daybreak access|"
                        r"this (?:content|request) was flagged for possible [\w -]{0,40}risk|"
                        r"can('|’)t (help|assist) with", re.I)
OLD_CLI_RE = re.compile(
    r"cli.{0,45}(?:too old|outdated)|"
    r"(?:upgrade|update)\s+(?:(?:your|the)\s+)?(?:codex|cli)\b|"
    r"(?:unsupported|unrecognized|unexpected|unknown) (?:argument|option|flag)|"
    r"minimum.{0,30}(?:codex|cli|version)|requires? (?:codex )?version", re.I,
)
#: C-9.5, D-CAP1: the provider refusing the model itself for want of capacity: "Selected model is
#: at capacity. Please try a different model." (gpt-6.1-sol, an `error` event and then the
#: `turn.failed` that ended the turn, 84 attempts from 2026-10-01 to 2026-10-13). Still
#: `transient`, never a closure: the account and the lane are fine, and so is the model for most
#: jobs meanwhile. A server's or a gateway's capacity is not the model's.
MODEL_CAPACITY_RE = re.compile(r"\bmodel(?:[ _](?:is|was))?(?:[ _]currently)?[ _]at[ _]capacity\b", re.I)
TRANSIENT_RE = re.compile(
    r"\b5\d\d\b|capacity|disconnect|overloaded|timed? ?out|temporarily|"
    r"rate limit|too many requests|\b429\b|\b401\b|unauthorized|"
    r"\bDNS\b|name (?:or service not known|resolution)|nodename nor servname|"
    r"\bTLS\b|\bSSL\b|certificate verify|connection (?:reset|refused|closed)|"
    r"error sending request|stream.{0,30}(?:closed|ended|failed)", re.I,
)


# Capacity must be the message itself, not a phrase inside captured tool output.
MODEL_CAPACITY_MESSAGE_RE = re.compile(
    r"^\s*(?:ERROR:\s*)?(?:(?:Selected |The )?" + MODEL_CAPACITY_RE.pattern
    + r"|error code:\s*model_at_capacity\b)", re.I,
)
# Inside a multiline tool record, only a timestamped tracing record is treated
# as a new record. Plain headers can be part of the payload.
CODEX_RECORD_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\s+)?"
    r"(?P<level>TRACE|DEBUG|INFO|WARN|ERROR)\s+(?P<target>codex_core::[\w:]+):\s*(?P<message>.*)$",
)
TOOL_OUTPUT_PREFIX_RE = re.compile(r"^\s*(?:ERROR:\s*)?(?:Tool\b|Captured\b|Quoted output\b)", re.I)


def _failure_fields(event: dict) -> tuple[dict, ...]:
    error = event.get("error") if event.get("type") == "turn.failed" else None
    return (event, error) if isinstance(error, dict) else (event,)


def _failure_message(fields: tuple[dict, ...]) -> str | None:
    return next((obj["message"] for obj in fields if isinstance(obj.get("message"), str)), None)


def _stderr_signals(stderr: str) -> Iterator[tuple[str, str | None]]:
    """Keep each raw line and expose the diagnostic message outside tool output."""
    tool_diagnostic = False
    for line in stderr.splitlines():
        if not line.strip():
            continue
        message = line
        record = CODEX_RECORD_RE.match(line)
        if record:
            target, message = record["target"], record["message"]
            if record["timestamp"]:
                tool_diagnostic = False
            if (target == "codex_core::tools" or target.startswith("codex_core::tools::")
                    or TOOL_OUTPUT_PREFIX_RE.match(message)):
                tool_diagnostic = True
            if record["level"] != "ERROR":
                message = None
        elif "codex_core::tools::" in line or TOOL_OUTPUT_PREFIX_RE.match(line):
            tool_diagnostic = True
        yield line, None if tool_diagnostic else message


def _quota_diagnostic(message: object) -> tuple[str | None, str]:
    if not isinstance(message, str):
        return None, ""
    text = re.sub(r"^ERROR:[ \t]*", "", message.strip(), flags=re.I)
    reset = RESET_CLAUSE_RE.search(text)
    head = (text[:reset.start()] if reset else text).removesuffix(".")
    clock = reset["clock"] if reset else ""
    if match := SPEND_MESSAGE_RE.fullmatch(head):
        return match["scope"].lower(), clock
    if (match := LIMIT_CODE_RE.fullmatch(head)) and (match["label"] or match["code"] not in SPEND_CODES):
        if kind := LIMIT_CODES.get(match["code"]):
            return kind, clock
    if CREDITS_RE.fullmatch(head):
        return "credits", clock
    if LIMIT_RE.fullmatch(USAGE_UPGRADE_RE.sub("", head)):
        return "usage", clock
    return None, ""


def _quota_refusal(fields: tuple[dict, ...]) -> tuple[str, dict, str] | None:
    for obj in fields:
        kind, clock = _quota_diagnostic(obj.get("message"))
        info = obj.get("codexErrorInfo")
        if isinstance(info, dict) and len(info) == 1:
            info = next(iter(info))
        for code in (obj.get("code"), info):
            if isinstance(code, str) and (coded_kind := LIMIT_CODES.get(code)):
                return coded_kind, obj, clock if coded_kind == kind else ""
        if kind:
            return kind, obj, clock
    return None


class _NoConsumeRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the consume POST's response; a later request cannot prove refusal."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clock(value: object) -> str | None:
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return _iso(datetime.fromtimestamp(value, timezone.utc))
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return _iso(parsed)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _claims(token: object) -> dict:
    if not isinstance(token, str):
        return {}
    try:
        part = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return value if isinstance(value, dict) else {}
    except (ValueError, IndexError, UnicodeError):
        return {}


def _read_auth(home: Path) -> dict:
    try:
        # A lane's or the desktop's login, read by the timers and at enrollment: only
        # as a regular file, never waiting in open() (Timers.stop() waits for them).
        raw = json.loads(read_regular(home / "auth.json"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _api_key(raw: dict) -> bool:
    mode = str(raw.get("auth_mode") or "").lower().replace("_", "").replace("-", "")
    return mode == "apikey" or any(raw.get(key) for key in ("OPENAI_API_KEY", "CODEX_API_KEY"))


def api_key_login(home: Path | str) -> bool:
    """v1's API-key detection, including mixed OAuth/API-key homes (C-10.2)."""
    return _api_key(_read_auth(Path(home).expanduser()))


def _identity(raw: dict) -> dict:
    tokens = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else {}
    access = _claims(tokens.get("access_token"))
    identity = _claims(tokens.get("id_token"))
    auth = access.get("https://api.openai.com/auth")
    id_auth = identity.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    if not isinstance(id_auth, dict):
        id_auth = {}
    return {
        "token": tokens.get("access_token"),
        "account_id": (tokens.get("account_id") or auth.get("account_id") or auth.get("chatgpt_account_id")
                       or id_auth.get("account_id") or id_auth.get("chatgpt_account_id")),
        "email": identity.get("email") or access.get("email") or raw.get("email"),
        "plan": auth.get("chatgpt_plan_type") or id_auth.get("chatgpt_plan_type"),
    }


def _identity_key(identity: dict) -> str | None:
    account = identity["account_id"] or identity["email"]
    return "codex:" + str(account) if account else None


def _events(path: Path, *, frozen: bool = False) -> Iterator[dict]:
    """Stream complete JSONL records, tolerating truncated/malformed lines. Only a
    regular file is read: a FIFO where a rollout or a stream belongs is none."""
    try:
        reader = open_stream if frozen else open_regular
        with reader(path, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except (FileNotFoundError, NotRegularFile):
        return


#: C-6.14, C-4.5: the thread items `codex exec --json` writes only for what the
#: model produced: its messages and reasoning, and the commands, edits, tool
#: calls, searches and plans it asked for. An `error` item is Codex's own.
MODEL_ITEMS = frozenset({"agent_message", "reasoning", "command_execution", "file_change",
                         "mcp_tool_call", "web_search", "todo_list"})
#: The `turn.completed` usage counters a served turn fills.
USAGE_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")


def model_answered(event: object) -> bool:
    """C-6.14, C-4.5: whether one `codex exec --json` event shows the model answering:
    an item only the model produces (`MODEL_ITEMS`), started, updated or completed,
    or a `turn.completed` whose usage counts a token. `thread.started`,
    `turn.started`, `turn.failed`, `error` and an `error` item are Codex's own."""
    if not isinstance(event, dict):
        return False
    kind = event.get("type")
    if kind in ("item.started", "item.updated", "item.completed"):
        item = event.get("item")
        return isinstance(item, dict) and item.get("type") in MODEL_ITEMS
    if kind == "turn.completed":
        usage = event.get("usage")
        return isinstance(usage, dict) and any(type(usage.get(key)) is int and usage[key] > 0
                                               for key in USAGE_TOKEN_FIELDS)
    return False


def _stream_path(attempt_dir: Path, launch: Launch) -> Path:
    # An empty or non-regular frozen stream is authoritative evidence of no events.
    # Only an absent artifact permits fallback to legacy stdout.
    return stream_path(attempt_dir, launch)


def completion_evidence(attempt_dir: Path, launch: Launch) -> dict:
    """Completion proof from this attempt's stream, including legacy replays."""
    completed, failed, last_type = False, False, None
    for event in _events(_stream_path(attempt_dir, launch), frozen=True):
        last_type = event.get("type")
        completed = completed or last_type == "turn.completed"
        failed = failed or last_type == "turn.failed"
    return {"turn_completed": completed, "turn_failed": failed, "last_event_type": last_type}


def _limit_scope(obj: dict, kind: str) -> str | None:
    scope = obj.get("scope")
    if isinstance(scope, str) and scope and scope != "model":
        return scope
    # Spend refusals remain account-wide unless the refusal explicitly sets scope.
    if scope == "model" or kind in ("usage", "credits"):
        return next((value for value in (obj.get("model_id"), obj.get("model"))
                     if isinstance(value, str) and value and value not in ("model", "account")), None)
    return None


def _reset(obj: dict, text: str, now: datetime) -> str | None:
    """Read a clock from the refusal object or parse its matched reset clause."""
    for key in ("resets_at", "reset_at", "resetsAt", "reset_time", "reset_timestamp"):
        if result := _clock(obj.get(key)):
            return result
    # CLI rejection messages include either an absolute ISO clock or a local wall clock.
    text = text.strip().removesuffix(".")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
                    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2}| UTC)", text, re.I):
        return _clock(text.upper().replace(" UTC", "+00:00"))
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})\s*([AP])\.?M\.?(?:\s*\(([A-Za-z_]+/[A-Za-z_/]+)\))?"
        r"(?:\s*(?:on\s+(?P<on>\w{3,9}\s+\d{1,2},?\s+\d{4})"
        r"|\((?P<date>\w{3,9}\s+\d{1,2},?\s+\d{4})\)))?", text, re.I,
    )
    if match:
        hour, minute, meridian, zone = match.groups()[:4]
        hour, minute = int(hour), int(minute)
        if not (1 <= hour <= 12 and 0 <= minute < 60):
            return None
        try:
            local = now.astimezone(ZoneInfo(zone)) if zone else now.astimezone()
        except ZoneInfoNotFoundError:
            return None
        result = local.replace(hour=hour % 12 + (12 if meridian.upper() == "P" else 0), minute=minute, second=0, microsecond=0)
        # v1 prints an optional date in the process locale after the clock.
        if date := match["on"] or match["date"]:
            for fmt in ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"):
                try:
                    day = datetime.strptime(date, fmt)
                    return _iso(result.replace(year=day.year, month=day.month, day=day.day))
                except ValueError:
                    pass
            return None
        if result <= local:
            result += timedelta(days=1)
        return _iso(result)
    return None


def _paired_spend_reset(failures: list[dict], kind: str, scope: str,
                        now: datetime) -> tuple[str, dict] | None:
    terminal = next((event for event in failures if event.get("type") == "turn.failed"), None)
    if terminal is None:
        return None
    refusal = _quota_refusal(_failure_fields(terminal))
    if refusal is None or refusal[0] != kind:
        return None
    _, obj, clock = refusal
    if obj.get("scope") and _limit_scope(obj, kind) != scope:
        return None
    if until := _reset(obj, clock, now):
        return until, terminal
    return None


class CodexAdapter(Adapter):
    provider = "codex"

    def __init__(self, codex_bin: str = "codex", *, opener: Callable | None = None,
                 now: Callable[[], datetime] = _utcnow, timeout: float = 15.0):
        self.codex_bin = str(codex_bin)
        self._opener = opener
        self._now = now
        self.timeout = timeout

    def model_answered(self, event: object) -> bool:
        """C-6.14, C-4.5: `codex.model_answered`."""
        return model_answered(event)

    def _payload(self, raw: dict) -> dict:
        identity = _identity(raw)
        if _api_key(raw) or not identity["token"]:
            return {}
        request = urllib.request.Request(WHAM_USAGE_URL, headers={
            "Authorization": f"Bearer {identity['token']}",
            "chatgpt-account-id": identity["account_id"] or "",
            "User-Agent": USER_AGENT, "Accept": "application/json",
        })
        try:
            if self._opener:
                status, body = self._opener(request, self.timeout)
            else:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    status, body = response.status, response.read()
            if status != 200:
                return {}
            payload = json.loads(body)
            return payload if isinstance(payload, dict) else {}
        except (OSError, ValueError, urllib.error.URLError):
            return {}

    def _readings(self, payload: dict, lane_id: str) -> tuple[Reading, ...]:
        limits = payload.get("rate_limit")
        if not isinstance(limits, dict):
            return ()
        readings = []
        observed_at = _iso(self._now())
        for slot in ("primary_window", "secondary_window"):
            window = limits.get(slot)
            if not isinstance(window, dict):
                continue
            minutes = window.get("window_minutes")
            seconds = window.get("limit_window_seconds")
            if minutes is None and isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                minutes = seconds / 60
            used = window.get("used_percent")
            if (isinstance(minutes, bool) or not isinstance(minutes, (int, float))
                    or not math.isfinite(minutes) or minutes <= 0 or int(minutes) != minutes
                    or isinstance(used, bool) or not isinstance(used, (int, float))
                    or not math.isfinite(used) or not 0 <= used <= 100):
                continue
            readings.append(Reading(
                lane_id=lane_id, scope="account", window=WINDOW_KEYS.get(int(minutes), str(int(minutes))),
                utilization=used / 100, resets_at=_clock(window.get("reset_at")),
                label=ReadingLabel.PROVIDER, source="wham", observed_at=observed_at,
            ))
        return tuple(readings)

    def enroll(self, credential: Credential) -> LaneInfo:
        if credential.provider != self.provider or credential.kind != "home":
            raise AdapterError("Codex enrollment requires a subscription home", fix="Use a Codex home signed into a paid ChatGPT subscription.", reason="codex-enroll-home")
        home = Path(credential.ref).expanduser().resolve()
        raw = _read_auth(home)
        fix = f"Sign into a paid ChatGPT subscription in CODEX_HOME={home} and enroll again."
        if _api_key(raw):
            raise AdapterError("API-key Codex homes are refused", code=7, fix=fix, reason="codex-api-key")
        identity = _identity(raw)
        if not identity["token"]:
            raise AdapterError("Codex home has no readable subscription token", fix=fix, reason="codex-token-missing")
        if str(identity["plan"]).strip().lower() == "free":
            raise AdapterError("Free ChatGPT plans are refused", code=7, fix=fix, reason="codex-free-plan")
        payload = self._payload(raw)
        plan = payload.get("plan_type") or identity["plan"]
        if str(plan).strip().lower() == "free":
            raise AdapterError("Free ChatGPT plans are refused", code=7, fix=fix, reason="codex-free-plan")
        account = identity["account_id"] or identity["email"] or payload.get("email")
        if not account:
            raise AdapterError("Codex home has no account id or email", fix=fix, reason="codex-account-missing")
        # Enrollment precedes lane allocation; the daemon rebinds these readings to its lane id.
        return LaneInfo(f"codex:{account}", plan, str(home), self._readings(payload, ""))

    def probe(self, lane: Lane, credential_env: dict[str, str]) -> tuple[Reading, ...]:
        return self.probe_status(lane, credential_env)["readings"]

    def probe_status(self, lane: Lane, credential_env: dict[str, str]) -> dict:
        """C-9.3, C-23.47: retain one usage verdict without refreshing auth."""
        home = Path(lane.home or credential_env.get("CODEX_HOME") or lane.credential.ref).expanduser()
        raw = _read_auth(home)
        identity = _identity(raw)
        base = {"readings": (), "checked_at": _iso(self._now()),
                "credential_epoch": raw.get("last_refresh"),
                "account_key": _identity_key(identity),
                "email": identity["email"], "plan_type": identity["plan"]}
        if _api_key(raw) or not identity["token"]:
            return {**base, "status": "no-auth"}
        result = self._request(raw, WHAM_USAGE_URL)
        if result["status"] != "ok":
            status = "network-error" if result["status"] == "timeout" else result["status"]
            error = str(result.get("error_code", "")).lower()
            message = str(result.get("detail", "")).lower()
            if "revok" in error or "refresh token was revoked" in message:
                status = "revoked"
            elif re.search(r"(?:organi[sz]ation|organization_id).{0,60}(?:blocked|disabled|deactivated)",
                           error + " " + message, re.I):
                status = "auth-dead"
            elif result.get("http_status") == 401:
                expires = _claims(identity["token"]).get("exp")
                if "expir" in error or "expir" in message or (
                    isinstance(expires, (int, float)) and not isinstance(expires, bool)
                    and expires <= self._now().timestamp()
                ):
                    status = "expired-token"
                else:
                    status = "auth-dead"
            return {**base, **result, "status": status}
        payload = result["payload"]
        limits = payload.get("rate_limit")
        limits = limits if isinstance(limits, dict) else {}
        counts = payload.get("rate_limit_reset_credits")
        counts = counts if isinstance(counts, dict) else {}
        def count(key):
            value = counts.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        return {**base, "status": "limited" if limits.get("limit_reached") is True else "ok",
                "allowed": limits.get("allowed"), "limit_reached": limits.get("limit_reached"),
                "readings": self._readings(payload, lane.lane_id),
                "reset_credits": {"available": count("available_count"),
                                  "applicable": count("applicable_available_count")}}

    def _request(self, raw: dict, url: str, *, payload: dict | None = None,
                 timeout: float | None = None) -> dict:
        """Subscription-only GET or a persisted reset intent; never refresh auth."""
        if url not in RESET_CREDIT_URLS and url != WHAM_USAGE_URL:
            raise ValueError("endpoint is not allowlisted")
        identity = _identity(raw)
        if _api_key(raw) or not identity["token"]:
            return {"status": "no-auth"}
        headers = {"Authorization": f"Bearer {identity['token']}",
                   "chatgpt-account-id": identity["account_id"] or "",
                   "User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None if payload is None else json.dumps(payload).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers)
        timeout = self.timeout if timeout is None else timeout
        try:
            if self._opener:
                status, body = self._opener(request, timeout)
            else:
                opener = urllib.request.urlopen
                if url == WHAM_RESET_CREDITS_CONSUME_URL:
                    opener = urllib.request.build_opener(_NoConsumeRedirect()).open
                with opener(request, timeout=timeout) as response:
                    status, body = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            return {"status": "timeout" if timed_out else "network-error", "error_type": type(exc).__name__}
        try:
            decoded = json.loads(body)
            if not isinstance(decoded, dict):
                raise ValueError("expected object")
        except (UnicodeError, ValueError):
            decoded = {}
            if 200 <= status < 300:
                return {"status": "invalid-response", "error_type": "ValueError"}
        if not 200 <= status < 300:
            error = decoded.get("error")
            error = error if isinstance(error, dict) else {}
            outcome = "network-error" if status >= 500 else "http-error"
            if url == WHAM_RESET_CREDITS_CONSUME_URL:
                # C-23.16 (d): an HTTP error alone does not prove this POST
                # spent nothing. Only these explicit refusals do; redirects,
                # unfamiliar 4xx and server errors may follow a spent credit.
                refused = ((status == 409 and error.get("code") in ("already_redeemed", "already_consumed"))
                           or (status == 429 and error.get("code") == "rate_limited"))
                refused = (refused and set(decoded) == {"error"} and set(error) <= {"code", "message"}
                           and ("message" not in error or isinstance(error["message"], str)))
                outcome = "refused" if refused else "unknown"
            return {"status": outcome,
                    "http_status": status, "error_code": error.get("code"),
                    "detail": error.get("message", f"HTTP {status}")}
        return {"status": "ok", "payload": decoded}

    def reset_credit_account_key(self, lane: Lane) -> str | None:
        """Read the subscription home's current account key, never its credential."""
        return _identity_key(_identity(_read_auth(Path(lane.home or lane.credential.ref).expanduser())))

    def list_reset_credits(self, lane: Lane, credential_env: dict[str, str] | None = None,
                           *, timeout: float | None = None, require_identity: bool = False) -> dict:
        """C-23.7: this entitlement endpoint lists gifted credits only."""
        raw = _read_auth(Path(lane.home or lane.credential.ref).expanduser())
        if require_identity and _identity_key(_identity(raw)) != lane.account_key:
            return {"status": "identity-mismatch"}
        result = self._request(raw, WHAM_RESET_CREDITS_URL, timeout=timeout)
        if result["status"] != "ok":
            return result
        credits = result["payload"].get("credits")
        if not isinstance(credits, list):
            return {"status": "invalid-response"}
        keys: set[str] = set()
        ambiguous = 0
        gifts, credit_observations = [], []
        for credit in credits:
            if not isinstance(credit, dict):
                return {"status": "invalid-response"}
            reset_type = credit.get("reset_type")
            status = credit.get("status")
            credit_id = credit.get("id")
            is_codex = reset_type == "codex_rate_limits"
            valid_id = isinstance(credit_id, str) and bool(credit_id.strip())
            blank_status = isinstance(status, str) and not status.strip()
            if is_codex and not valid_id and (status in (None, "available") or blank_status):
                return {"status": "invalid-response"}
            if (not isinstance(reset_type, str) or not reset_type.strip()
                    or (is_codex and (not isinstance(status, str) or blank_status))
                    or (credit_id is not None and not valid_id)):
                ambiguous += 1
            keys.update(credit)
            if not valid_id:
                continue
            is_gift = (is_codex and status == "available"
                       and credit.get("source") not in ("purchase", "purchased", "paid")
                       and credit.get("gifted") is not False)
            if is_gift:
                gifts.append(credit)
            credit_observations.append((credit_id, "available-gift" if is_gift else "other"))
        return {"status": "ok", "keys": sorted(keys), "ambiguous_entries": ambiguous,
                "credits": gifts, "credit_observations": credit_observations}

    def consume_reset_credit(self, lane: Lane, credit: dict, redeem_request_id: str,
                             credential_env: dict[str, str] | None = None,
                             *, timeout: float | None = None, require_identity: bool = False) -> dict:
        """C-23.7, C-23.16: consume one concrete gift using the durable UUID4."""
        request_id = uuid.UUID(redeem_request_id)
        if request_id.version != 4 or str(request_id) != redeem_request_id:
            raise ValueError("redeem_request_id must be a UUID4")
        if (credit.get("reset_type") != "codex_rate_limits" or credit.get("status") != "available"
                or not isinstance(credit.get("id"), str) or not credit["id"]
                or credit.get("source") in ("purchase", "purchased", "paid") or credit.get("gifted") is False):
            raise ValueError("a concrete available gifted entitlement is required")
        raw = _read_auth(Path(lane.home or lane.credential.ref).expanduser())
        if require_identity and _identity_key(_identity(raw)) != lane.account_key:
            return {"status": "identity-mismatch"}
        result = self._request(raw, WHAM_RESET_CREDITS_CONSUME_URL, timeout=timeout,
                               payload={"credit_id": credit["id"], "redeem_request_id": redeem_request_id})
        if result["status"] != "ok":
            return result
        return {**result["payload"], "status": "ok", "redeem_request_id": redeem_request_id}

    def _launch(self, job: JobSpec, attempt_id: str, attempt_dir: Path, lane: Lane,
                credential_env: dict[str, str], prompt_path: Path, guard_override: str | None,
                model_id: str | None, effort: str | None, session_id: str | None) -> Launch:
        sandbox = Sandbox(job.sandbox)
        if job.full_access and (sandbox != Sandbox.WORKSPACE_WRITE or job.isolated_review or publishing_denied(job)):
            # C-12.12: submit refuses these; a launch never widens one that got past it.
            raise AdapterError("full access is only for a writable job that is not a review",
                               fix="submit it with -s workspace-write", reason="codex-full-access-refused")
        full_access = job.full_access
        if sandbox == Sandbox.WORKSPACE_WRITE and not guard_override:
            raise AdapterError("Writable Codex jobs require the never-rules guard", fix="Run the guard trust preflight and supply its hooks override.", reason="codex-guard-required")
        from ..guard.preflight import PUBLISH_HOOK_KEY
        if (sandbox == Sandbox.WORKSPACE_WRITE and publishing_denied(job) and not job.isolated_review
                and PUBLISH_HOOK_KEY not in guard_override):
            # C-12.3: zsh startup puts Homebrew ahead of the PATH wrappers, so the
            # hook is the layer that refuses a writable review's gh writes.
            raise AdapterError("Writable Codex reviews require the review publish hook",
                               fix="Run the guard trust preflight with the publish hook and supply its hooks override.",
                               reason="codex-publish-hook-required")
        home = lane.home or lane.credential.ref
        if not home or (credential_env.get("CODEX_HOME") and Path(credential_env["CODEX_HOME"]).expanduser().resolve() != Path(home).expanduser().resolve()):
            raise AdapterError("Codex credential home does not match the lane", fix="Resolve CODEX_HOME from this lane's original home.", reason="codex-home-mismatch")
        argv = [self.codex_bin, "exec", "--json"]
        if job.isolated_review:
            from .isolation import codex_args, validate_isolated_review
            # D-ENV2 (review r2 of #248, P3-2): the inspection withholds what the launch
            # does, in or out of a helper scope; `inspect_codex` selects from this env.
            environment = getattr(self, "provider_environment", None)
            env = build_environment(credential_env,
                                    withheld=environment.withheld() if environment is not None else ())
            # D-ENV3 (review r1 of #270, P2-2): the inspection is a Codex process too.
            for name in foreign_credentials("codex", tuple(env)):
                del env[name]
            validate_isolated_review(sandbox, job.review_root, os.environ.keys() | credential_env.keys(),
                                     workdir=job.workdir)
            argv += ["--skip-git-repo-check"]  # The gate's required neutral cwd is not a repository.
            argv += codex_args(self.codex_bin, home=home, workdir=job.workdir, env=env,
                               inspector=getattr(self, "isolation_inspector", None), pass_names=tuple(credential_env))
        elif sandbox == Sandbox.READ_ONLY:
            # A read-only job may read a directory that is not a repository (a
            # folder of repositories, a review folder). Without this, `codex exec`
            # exits at once (12 jobs on 2026-09-24: "Not inside a trusted
            # directory"). The sandbox is unchanged; writable jobs keep C-13.2's
            # repository requirement.
            argv += ["--skip-git-repo-check"]
        if model_id:
            argv += ["-m", model_id]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        # C-12.12, D-FULL-ACCESS1: no sandbox, so the shell writes anywhere this
        # user can and reaches the network and every local socket; the never-rules
        # guard (required above, as for any writer) is the one layer left.
        argv += ["--sandbox", "danger-full-access" if full_access else sandbox.value]
        # D-CODEX-0177: codex-cli 0.174.0 (openai/codex #63515) stopped forcing
        # `approval_policy=never` on exec, and 0.175.0 (#65236) sends an eligible
        # OpenAI session's approval requests to the automatic reviewer, which can
        # approve sandbox escalation and network access. Set here, before `resume`,
        # so a fresh launch and a resume both keep the `never` that every observed
        # 0.169.1 exec turn recorded.
        argv += ["-c", EXEC_APPROVAL_CONFIG]
        network = job.network and sandbox == Sandbox.WORKSPACE_WRITE and not job.isolated_review and not full_access
        if network:
            # d260: gh, curl and git push reach the network, as in a writable
            # Claude job (verified live 2026-09-25: HTTP 200 with this key, "Could
            # not resolve host" without). The never-rules guard still judges
            # every command; its preflight refuses a launch without jq.
            argv += ["-c", "sandbox_workspace_write.network_access=true"]
        if network or full_access or os.environ.get("SUBFLEET_CODEX_UNIFIED_EXEC") == "off":
            # C-23.6: unified exec's write_stdin feeds a running shell text the
            # never-rules guard never sees; with the network open (always, under
            # full access) that hole matters, so `shell_command` is the only shell
            # tool (network still verified live with this switch: HTTP 200).
            argv += ["-c", "features.unified_exec=false"]
        if guard_override and not job.isolated_review:
            argv += ["-c", guard_override if guard_override.startswith("hooks=") else f"hooks={guard_override}"]
        if publishing_denied(job):
            # C-12.4, #221 review r2 P3-3: the git denial and the marker, pinned in
            # Codex's own shell environment so a lane's policy cannot drop them.
            argv += codex_environment_overrides()
        if not job.isolated_review:
            # D-ENV3: no shell snapshot or login profile replays ~/.zshrc's exports
            # into a command; an isolated review's `codex_args` carries the same keys.
            argv += codex_shell_args()
        argv += ["--output-last-message", str(attempt_dir / "last.md")]
        if session_id:
            argv += ["resume", session_id, "-"]
        env = dict(credential_env)
        env["CODEX_HOME"] = str(Path(home).expanduser())
        env["SUBFLEET_ATTEMPT"] = attempt_id
        env["SUBFLEET_JOB"] = attempt_id.rsplit("/", 1)[0]
        attempt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        sent_path = attempt_dir / "prompt.sent.md"
        atomic_publish(sent_path, read_regular(prompt_path))
        return protect_launch(job, Launch(tuple(argv), env, ("CODEX_API_KEY", "OPENAI_API_KEY"), job.workdir,
                      str(sent_path), str(attempt_dir / "stdout"), str(attempt_dir / "stderr"),
                      str(attempt_dir / "stream.jsonl"), session_id, lane.lane_id, notes={"capability": launch_capability("codex", sandbox).value, "sandbox": sandbox.value,
                             **({"full_access": True} if full_access else {})}), attempt_dir)

    def build_launch(self, job: JobSpec, attempt_id: str, attempt_dir: Path, lane: Lane,
                     credential_env: dict[str, str], model_id: str, effort: str | None,
                     prompt_path: Path, guard_override: str | None) -> Launch:
        return self._launch(job, attempt_id, attempt_dir, lane, credential_env, prompt_path,
                            guard_override, model_id, effort, None)

    def resume_launch(self, job: JobSpec, attempt_id: str, attempt_dir: Path, lane: Lane,
                      credential_env: dict[str, str], native_session_id: str,
                      prompt_path: Path, guard_override: str | None,
                      model_id: str | None = None, effort: str | None = None) -> Launch | None:
        # `model_id` and `effort` are accepted for the base signature and ignored:
        # a Codex thread already holds its resolved model (see below), and a Codex
        # resume launch is unchanged by D-EFFORT-ENV1.
        if job.isolated_review:
            raise AdapterError("isolated review cannot resume a contextual Codex thread",
                               fix="submit a fresh isolated review job", reason="isolation-resume-codex")
        if not native_session_id or native_session_id.startswith("-"):
            raise AdapterError("Codex resume requires a thread id", fix="Use the original attempt's native_session_id and lane.", reason="codex-thread-id")
        # Job pins are policy aliases; the native thread already holds its resolved model.
        return self._launch(job, attempt_id, attempt_dir, lane, credential_env, prompt_path,
                            guard_override, None, None, native_session_id)

    def deliverable(self, attempt_dir: Path, launch: Launch, outcome: Outcome) -> bytes | None:
        try:
            data = read_regular(attempt_dir / "last.md")
            if data.strip():
                return data
        except (FileNotFoundError, NotRegularFile):
            pass
        last = None
        for event in _events(_stream_path(attempt_dir, launch), frozen=True):
            item = event.get("item")
            if (event.get("type") == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "agent_message" and isinstance(item.get("text"), str)):
                last = item["text"].encode()
        return last if last and last.strip() else None

    def classify(self, attempt_dir: Path, launch: Launch, exit_info: ExitInfo) -> Outcome:
        session_id = launch.native_session_id
        failures = []
        answered, read = False, 0
        turn_completed, last_event_type = False, None
        for event in _events(_stream_path(attempt_dir, launch), frozen=True):
            read += 1
            last_event_type = event.get("type")
            turn_completed = turn_completed or last_event_type == "turn.completed"
            if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
                session_id = event["thread_id"]
            if event.get("type") in ("turn.failed", "error"):
                failures.append(event)
            answered = answered or model_answered(event)
        stderr = self.read_text(Path(launch.stderr_path))
        signals = [(event, json.dumps(event, ensure_ascii=False), _failure_message(_failure_fields(event)))
                   for event in failures]
        signals.extend(({}, line, message) for line, message in _stderr_signals(stderr))
        # C-4.5, C-6.14: whether the model answered at all, whatever the class;
        # None when no event was read, so nobody can say (C-4.5 then takes a
        # writable attempt to have answered).
        evidence = {"rc": exit_info.rc, "signal": exit_info.signal,
                    "authentication": None, "admission": None, "quota": None,
                    "model_answered": answered if read else None,
                    "turn_completed": turn_completed, "last_event_type": last_event_type}
        if exit_info.spawn_error:
            evidence["spawn_error"] = exit_info.spawn_error
        def result(cls: OutcomeClass, detail: str, closure: Closure | None = None) -> Outcome:
            return Outcome(cls, detail, evidence=dict(evidence), closure=closure, native_session_id=session_id)
        # A completed admission can recover a nonterminal stream error. A terminal
        # turn.failed always wins over a leftover last.md or earlier assistant text.
        terminal = any(event.get("type") == "turn.failed" for event in failures)
        if exit_info.rc == 0 and turn_completed and not terminal and not exit_info.spawn_error:
            if self.deliverable(attempt_dir, launch, result(OutcomeClass.UNKNOWN, "")):
                evidence["admission"] = "deliverable with exit 0"
                return result(OutcomeClass.OK, "Codex completed with a deliverable")
        # Agent messages and last.md never enter these patterns. A verified
        # success also supersedes recovered CLI authentication diagnostics.
        for event, text, _ in signals:
            if AUTH_RE.search(text):
                evidence["authentication"] = event or text
                return result(OutcomeClass.AUTH_DEAD, "Subscription authentication rejected")
        for regex, cls, detail in ((OLD_CLI_RE, OutcomeClass.CLI_TOO_OLD, "Codex CLI must be upgraded"),
                                   (CONTENT_RE, OutcomeClass.CONTENT_FILTER,
                                    "The provider's content filter refused the prompt; reword it and resubmit (not retried)")):
            for event, text, _ in signals:
                if regex.search(text):
                    evidence["admission"] = event or text
                    return result(cls, detail)
        for index, (event, text, message) in enumerate(signals):
            fields = _failure_fields(event) if event else ({"message": message},)
            refusal = _quota_refusal(fields)
            if refusal is None:
                continue
            kind, obj, clock = refusal
            evidence["admission"] = event or text
            evidence["quota"] = event or text
            scope = _limit_scope(obj, kind) or "account"
            now = self._now()
            until = _reset(obj, clock, now)
            source_event = text
            if until is None and kind in SPEND_CODES.values() and event.get("type") == "error":
                if paired := _paired_spend_reset(failures[index + 1:], kind, scope, now):
                    until, terminal_event = paired
                    source_event = json.dumps(terminal_event, ensure_ascii=False)
            source = ClockSource.REPORTED if until else ClockSource.GUESSED
            until = until or _iso(now + timedelta(seconds=GUESSED_CLOSURE_S))
            lane_id = launch.lane_id or launch.env_add.get("SUBFLEET_LANE_ID", "")
            if not lane_id:
                try:
                    lane_id = json.loads(read_regular(attempt_dir / "start.json")).get("lane_id", "")
                except (OSError, ValueError, AttributeError):
                    pass
            reason = ClosureReason.CREDITS if kind == "credits" else ClosureReason.PROVIDER_LIMIT
            closure = Closure(lane_id, scope, until, reason, source, source_event)
            evidence.update(scope=scope, clock_source=source.value, resets_at=until)
            return result(OutcomeClass.LIMITED, "Codex subscription limit reached", closure)
        # C-9.5, D-CAP1: the model's capacity refusal before any other transient text, so the
        # failure that ended the turn answers admission, not a reconnect it recovered from first.
        for event, text, message in signals:
            if message is not None and MODEL_CAPACITY_MESSAGE_RE.match(message):
                evidence["admission"] = event or text
                evidence["model_capacity"] = True
                return result(OutcomeClass.TRANSIENT, "Codex model at capacity: the provider asked for a different model")
        # Exit 0 and even last.md can survive a cut-off turn (C-9.2, D-SHUT1).
        # Keep terminal failures and the signal classes above as before.
        if exit_info.rc == 0 and not turn_completed and not terminal and not exit_info.spawn_error:
            evidence["admission"] = failures[-1] if failures else "exit 0 without turn.completed"
            return result(OutcomeClass.TRANSIENT, "Codex exited before its turn completed")
        for event, text, _ in signals:
            if TRANSIENT_RE.search(text):
                evidence["admission"] = event or text
                return result(OutcomeClass.TRANSIENT, "Temporary Codex transport or capacity failure")
        evidence["admission"] = failures[-1] if failures else "no successful deliverable"
        return result(OutcomeClass.UNKNOWN, "Provider could not spawn" if exit_info.spawn_error else "Codex exited without a verified deliverable")

    def attest(self, attempt_dir: Path, launch: Launch, outcome: Outcome,
               model_id: str) -> AttestationResult:
        session_id = outcome.native_session_id or launch.native_session_id
        home = launch.env_add.get("CODEX_HOME")
        if outcome.evidence.get("spawn_error"):
            return AttestationResult(Attestation.UNATTESTED, None, "Provider did not spawn")
        if not session_id or not home:
            return AttestationResult(Attestation.UNATTESTED, None, "No thread id or CODEX_HOME")
        interval = None
        if launch.native_session_id:
            # Resumes share a persistent rollout. The guardian's existing receipts
            # bound this invocation without adding another shared interface field.
            try:
                start = json.loads(read_regular(attempt_dir / "start.json"))
                end = json.loads(read_regular(attempt_dir / "exit.json"))
                started = _clock(start.get("started_at"))
                finished = _clock(end.get("finished_at"))
                if started and finished and started < finished:
                    interval = (started, finished)
            except (OSError, ValueError, AttributeError):
                pass
            if interval is None:
                return AttestationResult(Attestation.UNATTESTED, None,
                                         "Native resume needs valid start/exit receipt clocks")
        # Codex names rollouts with the native thread UUID. Enumerate paths,
        # but do not open thousands of unrelated historical transcripts merely
        # to rediscover their IDs. Filename matches still need session_meta and
        # model evidence below; the filename never supplies an attestation.
        candidates = []
        for path in (Path(home).expanduser() / "sessions").rglob("*.jsonl"):
            named = ROLLOUT_THREAD_RE.fullmatch(path.name)
            if named and named[1].casefold() != session_id.casefold():
                continue
            candidates.append(path)
            # Keep opaque legacy filenames usable, but never assert uniqueness
            # from a truncated search of a large or ambiguous candidate set.
            if len(candidates) > ATTESTATION_CANDIDATE_LIMIT:
                return AttestationResult(Attestation.UNATTESTED, None,
                                         "Rollout candidate limit exceeded; thread evidence is ambiguous")
        matches = []
        for path in sorted(candidates):
            records = _events(path)
            first = next(records, {})
            payload = first.get("payload", {})
            if first.get("type") != "session_meta" or not isinstance(payload, dict) or payload.get("id") != session_id:
                continue
            models = []
            if interval is None and isinstance(payload.get("model"), str):
                models.append(payload["model"])
            for event in records:
                if interval is not None:
                    observed = _clock(event.get("timestamp"))
                    # Receipt timestamps have second precision (C-1.7). Boundary
                    # seconds are ambiguous; prefer unattested to borrowing a turn.
                    if observed is None or not interval[0] < observed < interval[1]:
                        continue
                payload = event.get("payload", {})
                if event.get("type") == "turn_context" and isinstance(payload, dict) and isinstance(payload.get("model"), str):
                    models.append(payload["model"])
            matches.append((path, models))
        if len(matches) != 1 or not matches[0][1]:
            evidence = "Expected exactly one matching rollout with model evidence"
            if "--ephemeral" in launch.argv:
                evidence = ("Isolated --ephemeral Codex produced no unique persisted served-model evidence; "
                            "requested model and startup header cannot attest a peer verdict")
            return AttestationResult(Attestation.UNATTESTED, None, evidence)
        path, models = matches[0]
        served = next((model for model in models if model != model_id), models[-1])
        return AttestationResult(Attestation.ATTESTED if served == model_id else Attestation.MISMATCH,
                                 served, str(path))
