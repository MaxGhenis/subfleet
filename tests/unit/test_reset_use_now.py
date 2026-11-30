"""C-23.16 (g): an operator's deliberate spend, `subfleet reset codex <lane> --use-now`.

Every provider call goes to the `Provider` opener below; nothing leaves the
process. Account keys and credit ids are made up for the test.

The kept guards each have a test: a named lane, a credential that can act for
its account, one consume in flight, no consume of the account in the last six
hours, a fresh usage read of the lane's own account, the listed gifted credit
that expires soonest (never one attempted before, and never a later one in its
place), the level gate, the
no-reset marker, list and consume bound to the lane's account, and the action
recorded as the timer's are. So does each re-check in the
transaction that writes the action. The timer guards `--use-now` leaves out on
purpose (the switch, waiting demand, `limit_reached`, operator holds, (d), the
minimum interval, the shadow rule) are shown not to stop it, beside the timer
refusing on the same store at its own first gate. The last tests show the
timer's path is the one it was: `evaluate` never reaches `use_now`, a
`use_now` spend counts against the timer as any spend does, and a spend on a
limited account overrides, settles and releases exactly as the timer's, while
one on an account that read open overrides nothing and releases nothing when it
settles.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import cli, operations, protocol, refusals
from subfleet.actions import USE_NOW_LAG, USE_NOW_TRIGGER, ResetCredits, credit_expiry
from subfleet.client import DaemonError, RequestTimeout, ResponseLost
from subfleet.adapters.codex import (
    CodexAdapter, WHAM_RESET_CREDITS_CONSUME_URL, WHAM_RESET_CREDITS_URL, WHAM_USAGE_URL,
)
from subfleet.capacity import from_store
from subfleet.contracts import ClockSource, Closure, ClosureReason, Credential, Exit, Lane, LaneOwner
from subfleet.store import Store
from subfleet.timers import Timers

NOW = datetime(2026, 12, 1, 21, 50, tzinfo=timezone.utc)


def at(moment: datetime = NOW, **delta) -> str:
    return (moment + timedelta(**delta)).isoformat().replace("+00:00", "Z")


def credit(credit_id: str, **fields) -> dict:
    return {"id": credit_id, "reset_type": "codex_rate_limits", "status": "available", **fields}


#: Three banked credits as the usage page lists them for one account: the
#: soonest expires 42 minutes after NOW.
DEC1 = credit("gift-dec1", expires_at="2026-12-01T22:32:00Z", granted_at="2026-11-01T22:32:00Z")
DEC12 = credit("gift-dec12", expires_at="2026-12-12T22:28:00Z")
DEC26 = credit("gift-dec26", expires_at="2026-12-26T06:01:00Z")
RESET = {"code": "reset", "windows_reset": 2}


class Clock:
    def __init__(self, moment: datetime = NOW):
        self.at = moment

    def __call__(self) -> datetime:
        return self.at


class Provider:
    """The usage, entitlements and consume endpoints, answered in-process."""

    def __init__(self, *, weekly_used=90, limit_reached=False, credits=None, consume=None, consume_status=200,
                 usage_status=200, list_status=200, available=4, weekly_reset=None, list_body=None):
        self.weekly_used, self.limit_reached, self.available = weekly_used, limit_reached, available
        self.weekly_reset, self.list_body = weekly_reset or at(days=1), list_body
        self.credits = [DEC26, DEC1, DEC12] if credits is None else credits
        self.consume = RESET if consume is None else consume
        self.consume_status, self.usage_status, self.list_status = consume_status, usage_status, list_status
        self.calls, self.posted, self.hooks = [], [], {}

    def __call__(self, request, timeout):
        assert timeout > 0
        url, method = request.full_url, request.get_method()
        self.calls.append((method, url))
        if url in self.hooks:
            self.hooks[url]()
        if url == WHAM_USAGE_URL:
            assert method == "GET"
            return self.usage_status, json.dumps({"rate_limit": {
                "allowed": True, "limit_reached": self.limit_reached,
                "primary_window": {"window_minutes": 300, "used_percent": 20, "reset_at": at(hours=3)},
                "secondary_window": {"window_minutes": 10080, "used_percent": self.weekly_used,
                                     "reset_at": self.weekly_reset}},
                "rate_limit_reset_credits": {"available_count": self.available,
                                             "applicable_available_count": self.available}}).encode()
        if url == WHAM_RESET_CREDITS_URL:
            assert method == "GET"
            body = {"credits": self.credits} if self.list_body is None else self.list_body
            return self.list_status, json.dumps(body).encode()
        assert url == WHAM_RESET_CREDITS_CONSUME_URL and method == "POST"
        self.posted.append(json.loads(request.data))
        if isinstance(self.consume, Exception):
            raise self.consume
        return self.consume_status, json.dumps(self.consume).encode()

    def posts(self) -> int:
        return sum(method == "POST" for method, _ in self.calls)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "state.db") as value:
        yield value


def account_lane(store, tmp_path, number=3, *, home_account=None, enabled=True, owner=LaneOwner.V2,
                 desktop=False) -> Lane:
    """A Codex lane whose home is signed into `codex:acct-<number>` (or `home_account`, to mismatch)."""
    home = tmp_path / f"codex-{number}"
    home.mkdir(exist_ok=True)
    (home / "auth.json").write_text(json.dumps(
        {"tokens": {"access_token": "test-only", "account_id": home_account or f"acct-{number}"}}))
    value = Lane(f"codex-{number}", "codex", f"codex:acct-{number}", Credential("codex", str(home), "home"),
                 str(home), owner, desktop, enabled)
    store.put_lane(value)
    return value


def resets(store, provider, *, policy=None, marker=None, clock=None) -> ResetCredits:
    """The component as the live policy has it: automatic redemption off."""
    policy = {"reset_credits": {"enabled": False, "headroom_floor_pct": 15, "min_interval_min": 30}} \
        if policy is None else policy
    return ResetCredits(store, policy, lambda lane: CodexAdapter(opener=provider, now=clock or (lambda: NOW)),
                        inhibit=marker)


def limit(store, lane_id, until=None):
    store.add_closure(Closure(lane_id, "account", until or at(days=1), ClosureReason.PROVIDER_LIMIT,
                              ClockSource.REPORTED, "wham"))


def hold(store, lane_id, until=None):
    """An operator hold as `lanes hold` records it: its `lane.held` event and its closure."""
    until = until or at(hours=12)
    with store.transaction("lane.held", lane_id=lane_id, data={"until": until}):
        store.add_closure(Closure(lane_id, "account", until, ClosureReason.OPERATOR_HOLD, ClockSource.REPORTED,
                                  "operator"))


def earlier(store, action_id, *, account="codex:acct-3", lane_id="codex-3", credit_id="gift-old", state="unknown",
            minutes=10, prefix="", **request):
    stamp = at(minutes=-minutes)
    body = {"account_key": account, "lane_id": lane_id, **({"credit_id": credit_id} if credit_id else {}), **request}
    store.add_action(action_id=action_id, kind="reset-credit", op_key=f"{prefix}{account}:{credit_id or action_id}",
                     subject=lane_id, state=state, request_json=json.dumps(body), created_at=stamp, updated_at=stamp)


def closures(store, lane_id) -> dict[str, str | None]:
    return {row["reason"]: row["released_at"] for row in store.query(
        "SELECT reason,released_at FROM closures WHERE lane_id=? ORDER BY closure_id", (lane_id,))}


def kinds(store, kind) -> list[dict]:
    """The events of `kind` that carry data: `add_event`'s transaction adds a bare audit row of the same kind."""
    return [data for row in store.query("SELECT data_json FROM events WHERE kind=? ORDER BY event_id", (kind,))
            if (data := json.loads(row["data_json"] or "{}"))]


# --- the expiry field -------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("2026-12-01T22:32:00Z", datetime(2026, 12, 1, 22, 32, tzinfo=timezone.utc)),
    ("2026-12-01T17:32:00-05:00", datetime(2026, 12, 1, 22, 32, tzinfo=timezone.utc)),
    (1796164320, datetime(2026, 12, 1, 22, 32, tzinfo=timezone.utc)),
    (1796164320000, datetime(2026, 12, 1, 22, 32, tzinfo=timezone.utc)),
    (946684800000, datetime(2000, 1, 1, tzinfo=timezone.utc)),     # milliseconds, however old
    ("2026-12-01T22:32:00", None),              # no offset: unknown, never guessed
    (True, None), (-5, None), (float("nan"), None), ("soon", None), ("", None), (None, None),
    (10 ** 400, None), ("0001-01-01T00:00:00+01:00", None), ("9999-12-31T23:59:59-05:00", None),
])
def test_credit_expiry_reads_iso_and_epoch_and_refuses_guesses(value, expected):
    assert credit_expiry({"id": "x", "expires_at": value}) == expected


# --- a spend and what it records ---------------------------------------------------

def test_spend_at_the_floor_takes_the_soonest_credit_and_records_it_as_the_timer_does(store, tmp_path):
    """Listed Dec 26, Dec 1, Dec 12: the Dec 1 credit goes, and the action, its outcome and C-23.17 follow."""
    target = account_lane(store, tmp_path)
    limit(store, target.lane_id)
    hold(store, target.lane_id)
    provider = Provider(weekly_used=90)
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and result["trigger_reason"] == USE_NOW_TRIGGER
    assert result["gate"] == "weekly-floor" and result["floor_pct"] == 15
    assert result["credit"] == {"id": "gift-dec1", "expires_at": "2026-12-01T22:32:00Z",
                                "granted_at": "2026-11-01T22:32:00Z"}
    assert [item["id"] for item in result["credits"]] == ["gift-dec1", "gift-dec12", "gift-dec26"]
    assert result["usage"]["weekly_left_pct"] == 10.0 and result["usage"]["limit_reached"] is False
    [action] = store.query("SELECT * FROM actions")
    assert action["state"] == "confirmed" and action["kind"] == "reset-credit"
    assert action["updated_at"] == at(seconds=1)       # the first whole second after the consume returned
    assert action["op_key"] == "codex:acct-3:gift-dec1" and action["subject"] == target.lane_id
    request = json.loads(action["request_json"])
    assert request["trigger_reason"] == USE_NOW_TRIGGER and request["credit_id"] == "gift-dec1"
    assert request["credit_expires_at"] == "2026-12-01T22:32:00Z" and request["gate"] == "weekly-floor"
    assert request["usage_before"]["weekly_left_pct"] == 10.0 and "job_id" not in request
    assert uuid.UUID(request["redeem_request_id"]).version == 4
    assert provider.posted == [{"credit_id": "gift-dec1", "redeem_request_id": request["redeem_request_id"]}]
    events = [row["kind"] for row in store.list_events()]
    assert events.index("action.pending") < events.index("action.executing") < events.index("action.result")
    assert kinds(store, "reset-credit.confirmed") == [
        {"action_id": result["action_id"], "confirmed_at": at(seconds=1), "trigger_reason": USE_NOW_TRIGGER}]
    assert kinds(store, "reset-credit.balance") == []
    # C-23.17 releases the account limit; the operator's hold is the operator's to lift.
    assert closures(store, target.lane_id)["provider-limit"] is not None
    assert closures(store, target.lane_id)["operator-hold"] is None


@pytest.mark.parametrize("answer, status, state", [
    ({"error": {"code": "already_redeemed"}}, 409, "failed"),
    ({"error": {"code": "server"}}, 500, "unknown"),
    ({"code": "nothing_to_reset"}, 200, "unknown"),
])
def test_consume_outcomes_follow_the_c_23_16_d_table(store, tmp_path, answer, status, state):
    target = account_lane(store, tmp_path)
    limit(store, target.lane_id)
    provider = Provider(consume=answer, consume_status=status)
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == state
    assert store.one("SELECT state FROM actions")["state"] == state
    assert closures(store, target.lane_id)["provider-limit"] is None      # nothing released without a reset
    assert not kinds(store, "reset-credit.confirmed")


def test_dry_run_reads_usage_and_credits_and_writes_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90, credits=[DEC12, DEC1])
    before = store.list_events()
    result = resets(store, provider).use_now(target.lane_id, now=NOW, dry_run=True)
    assert result["status"] == "would-spend" and result["dry_run"] is True
    assert result["credit"]["id"] == "gift-dec1" and result["credit"]["expires_at"] == "2026-12-01T22:32:00Z"
    assert result["usage"] == {"weekly_used_pct": 90.0, "weekly_left_pct": 10.0, "weekly_resets_at": at(days=1),
                               "observed_at": at(), "limit_reached": False, "credits_available": 4}
    assert provider.calls == [("GET", WHAM_USAGE_URL), ("GET", WHAM_RESET_CREDITS_URL)]
    assert store.query("SELECT * FROM actions") == [] and store.list_events() == before


# --- the level gate and the expiry window ------------------------------------------

@pytest.mark.parametrize("used, credits, max_left, status, gate", [
    (85, [DEC12], None, "confirmed", "weekly-floor"),          # exactly 15% left: at the floor
    (80, [DEC12], None, "above-floor", None),                  # 20% left, nothing expiring
    (50, [DEC12, DEC1], None, "confirmed", "expiring"),        # Dec 1 expires 42 minutes out
    (50, [credit("soon", expires_at=at(minutes=60))], None, "confirmed", "expiring"),
    (50, [credit("later", expires_at=at(minutes=90))], None, "above-floor", None),
    (90, [DEC12], 5, "above-floor", None),                     # --max-left 5: 10% left is above it
    (60, [DEC12], 40, "confirmed", "weekly-floor"),            # --max-left 40
])
def test_level_gate_spends_at_the_floor_or_on_an_expiring_credit(store, tmp_path, used, credits, max_left,
                                                                  status, gate):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=used, credits=credits)
    result = resets(store, provider).use_now(target.lane_id, now=NOW, max_left_pct=max_left)
    assert result["status"] == status and result.get("gate") == gate
    assert provider.posts() == (1 if status == "confirmed" else 0)
    if status == "above-floor":
        assert store.query("SELECT * FROM actions") == []


def test_the_floor_comes_from_the_policy_when_the_operator_names_none(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=82, credits=[DEC12])            # 18% left
    policy = {"reset_credits": {"enabled": False, "min_interval_min": 30, "headroom_floor_pct": 20}}
    assert resets(store, provider, policy=policy).use_now(target.lane_id, now=NOW)["status"] == "confirmed"
    assert resets(store, Provider(), policy={"reset_credits": {}}).use_now_floor() == 15.0


@pytest.mark.parametrize("value", [-1, 101, float("nan"), float("inf"), True, "12"])
def test_an_invalid_max_left_reads_nothing(store, tmp_path, value):
    target = account_lane(store, tmp_path)
    provider = Provider()
    assert resets(store, provider).use_now(target.lane_id, now=NOW, max_left_pct=value)["status"] == "invalid-max-left"
    assert provider.calls == []


# --- which credit -----------------------------------------------------------------

def test_epoch_and_iso_expiries_order_together_and_expired_or_paid_credits_never_go(store, tmp_path):
    target = account_lane(store, tmp_path)
    epoch = (NOW + timedelta(minutes=20)).timestamp()
    provider = Provider(weekly_used=90, credits=[
        DEC1, credit("lapsed", expires_at=at(minutes=-1)), credit("paid", source="purchase", expires_at=at(minutes=5)),
        credit("epoch", expires_at=int(epoch))])
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and result["credit"]["id"] == "epoch"
    assert [item["id"] for item in result["credits"]] == ["epoch", "gift-dec1"]


#: C-19.1's two spellings of a credit's operation key; both fence it.
SPELLINGS = ["", "reset-credit:"]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("prefix", SPELLINGS)
@pytest.mark.parametrize("state", ["failed", "unknown", "confirmed"])
def test_a_credit_attempted_before_is_never_tried_again_nor_passed_over_for_a_later_one(
        store, tmp_path, state, prefix, dry_run):
    """Still listed, so not spent: a later credit in its place would be the wrong one, and it would lapse."""
    target = account_lane(store, tmp_path)
    earlier(store, "tried", credit_id="gift-dec1", state=state, minutes=600, prefix=prefix)
    provider = Provider(weekly_used=90)
    result = resets(store, provider).use_now(target.lane_id, now=NOW, dry_run=dry_run)
    assert result["status"] == "already-attempted" and result["credit"]["id"] == "gift-dec1"
    assert provider.posts() == 0 and len(store.query("SELECT * FROM actions")) == 1


def test_a_rerun_after_a_refused_consume_never_reaches_the_next_credit(store, tmp_path):
    """A 429 spends nothing and fences the soonest credit: the rerun, at once or after six hours, spends nothing."""
    target = account_lane(store, tmp_path)
    clock = Clock(NOW - timedelta(hours=7))
    provider = Provider(weekly_used=90, consume={"error": {"code": "rate_limited"}}, consume_status=429)
    component = resets(store, provider, clock=clock)
    assert component.use_now(target.lane_id, now=clock.at, clock=clock)["status"] == "failed"
    provider.consume, provider.consume_status = RESET, 200
    assert component.use_now(target.lane_id, now=clock.at, clock=clock)["status"] == "recent-attempt"
    clock.at = NOW
    assert component.use_now(target.lane_id, now=clock.at, clock=clock)["status"] == "already-attempted"
    assert provider.posts() == 1


def test_an_attempted_credit_that_left_the_list_or_expires_later_holds_back_no_other(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "gone", credit_id="gift-nov30", state="confirmed", minutes=600)
    earlier(store, "later", credit_id="gift-dec26", state="failed", minutes=600)
    result = resets(store, Provider(weekly_used=90)).use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and result["credit"]["id"] == "gift-dec1"


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_credit_that_lapses_during_the_reads_is_not_passed_over_for_a_later_one(store, tmp_path, dry_run):
    """Live when the operator asked, so it alone was asked for; a run started after it lapsed takes the next."""
    target = account_lane(store, tmp_path)
    clock = Clock()
    provider = Provider(weekly_used=90, credits=[DEC12, credit("lapsing", expires_at=at(seconds=2))])
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: setattr(clock, "at", NOW + timedelta(seconds=3))
    component = resets(store, provider, clock=clock)
    result = component.use_now(target.lane_id, now=NOW, clock=clock, dry_run=dry_run)
    assert result["status"] == "credit-expired" and result["credit"]["id"] == "lapsing"
    assert provider.posts() == 0 and store.query("SELECT * FROM actions") == []
    again = component.use_now(target.lane_id, now=clock.at, clock=clock, dry_run=True)
    assert again["status"] == "would-spend" and again["credit"]["id"] == "gift-dec12"


def test_no_concrete_credit_spends_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(credits=[credit("lapsed", expires_at=at(minutes=-1)), {"id": "other", "status": "available"}])
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "no-concrete-credit"
    assert provider.posts() == 0


def test_an_unreadable_expiry_among_several_credits_refuses_rather_than_guess(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90, credits=[DEC26, credit("mystery")])
    result = resets(store, provider).use_now(target.lane_id, now=NOW, max_left_pct=100)
    assert result["status"] == "expiry-unread" and "expires_at" in result["credit_keys"]
    assert provider.posts() == 0 and store.query("SELECT * FROM actions") == []


def test_a_single_credit_with_no_expiry_can_still_go_at_the_floor(store, tmp_path):
    target = account_lane(store, tmp_path)
    result = resets(store, Provider(weekly_used=90, credits=[credit("only")])).use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and result["credit"] == {"id": "only", "expires_at": None}


# --- the no-reset marker ----------------------------------------------------------

@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("dangling", [False, True])
def test_the_marker_refuses_before_anything_is_read(store, tmp_path, dry_run, dangling):
    target = account_lane(store, tmp_path)
    marker = tmp_path / "no-reset"
    if dangling:
        marker.symlink_to(tmp_path / "gone")
    else:
        marker.write_text("")
    provider = Provider()
    result = resets(store, provider, marker=marker).use_now(target.lane_id, now=NOW, dry_run=dry_run)
    assert result["status"] == "inhibited" and result["inhibited_by"] == str(marker)
    assert result["trigger_reason"] == USE_NOW_TRIGGER
    assert provider.calls == [] and store.query("SELECT * FROM actions") == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_marker_that_lands_during_the_listing_refuses_a_spend_and_a_preview_alike(store, tmp_path, dry_run):
    target = account_lane(store, tmp_path)
    marker = tmp_path / "no-reset"
    provider = Provider(weekly_used=90)
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: marker.write_text("")
    result = resets(store, provider, marker=marker).use_now(target.lane_id, now=NOW, dry_run=dry_run)
    assert result["status"] == "inhibited" and provider.posts() == 0
    assert store.query("SELECT * FROM actions") == []


# --- the lane and its account -----------------------------------------------------

@pytest.mark.parametrize("case", ["disabled", "owner", "desktop", "auth-dead", "latched", "identity-row"])
def test_a_lane_whose_credential_cannot_act_for_its_account_reads_nothing(store, tmp_path, case):
    target = account_lane(store, tmp_path, enabled=case != "disabled",
                          owner=LaneOwner.V1 if case == "owner" else LaneOwner.V2, desktop=case == "desktop")
    if case == "auth-dead":
        store.add_closure(Closure(target.lane_id, "account", at(days=2), ClosureReason.AUTH_DEAD,
                                  ClockSource.GUESSED, "probe"))
    row = {"lane_id": target.lane_id, "enabled": True, "owner": "v2", "closures": [],
           **({"probe_status": "revoked"} if case == "latched" else {}),
           **({"identity_status": "mismatch"} if case == "identity-row" else {})}
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, row=row, now=NOW)
    assert result["status"] == "lane-unusable" and result["reason"] == {
        "disabled": "disabled", "owner": "owner", "desktop": "desktop", "auth-dead": "auth-dead",
        "latched": "latched", "identity-row": "identity-mismatch"}[case]
    assert provider.calls == []


def test_an_unknown_lane_is_refused(store, tmp_path):
    assert resets(store, Provider()).use_now("codex-9", now=NOW)["status"] == "lane-unusable"


def test_a_home_signed_into_another_account_is_refused_before_listing(store, tmp_path):
    target = account_lane(store, tmp_path, home_account="acct-someone-else")
    provider = Provider()
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "identity-mismatch"
    assert provider.calls == [("GET", WHAM_USAGE_URL)]


def test_a_home_whose_login_names_no_account_is_refused_before_listing(store, tmp_path):
    """Enrollment can take an account from the usage answer instead; that proves nothing about this read."""
    target = account_lane(store, tmp_path)
    (Path(target.home) / "auth.json").write_text(json.dumps({"tokens": {"access_token": "test-only"}}))
    provider = Provider()
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "identity-unverified"
    assert provider.calls == [("GET", WHAM_USAGE_URL)]


def test_an_unread_usage_or_list_spends_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(usage_status=500)
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "usage-unread"
    assert provider.calls == [("GET", WHAM_USAGE_URL)]
    provider = Provider(list_status=500)
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "list-failed"
    assert provider.posts() == 0


@pytest.mark.parametrize("weekly_reset, observed", [
    (at(), 0),                              # the window the reading is of has already ended
    (at(days=1), -121),                     # read more than the C-6.4 ttl ago
])
def test_a_weekly_reading_that_is_not_fresh_spends_nothing(store, tmp_path, weekly_reset, observed):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90, weekly_reset=weekly_reset)
    component = resets(store, provider, clock=Clock(NOW + timedelta(seconds=observed)))
    assert component.use_now(target.lane_id, now=NOW)["status"] == "usage-unread"
    assert provider.calls == [("GET", WHAM_USAGE_URL)]


def test_a_usage_wait_is_honoured(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, now=NOW, usage_wait_until=at(minutes=3))
    assert result["status"] == "usage-wait" and provider.calls == []
    assert resets(store, provider).use_now(target.lane_id, now=NOW,
                                           usage_wait_until=at(minutes=-3))["status"] == "confirmed"


# --- one consume at a time, and none of an account within six hours of another -----

def test_an_action_in_flight_anywhere_blocks(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "flight", account="codex:acct-1", lane_id="codex-1", state="pending", minutes=1)
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "unsettled-action" and result["action_ids"] == ["flight"]
    assert provider.calls == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_call_still_running_on_any_lane_blocks(store, tmp_path, dry_run):
    """A consume `_bounded` gave up on keeps its slot until the provider answers: nothing starts beside it."""
    target = account_lane(store, tmp_path)
    provider = Provider()
    component = resets(store, provider)
    straggler = component._http_slots.setdefault("codex-1", threading.Lock())
    assert straggler.acquire(blocking=False)
    try:
        result = component.use_now(target.lane_id, now=NOW, dry_run=dry_run)
    finally:
        straggler.release()
    assert result["status"] == "provider-call-running" and result["running_lanes"] == ["codex-1"]
    assert provider.calls == []


def test_a_consume_that_outlives_its_deadline_keeps_every_other_lane_from_starting(store, tmp_path):
    """The real worker: `_bounded` gives up at the deadline, the POST is still out, and its slot says so."""
    target, other = account_lane(store, tmp_path), account_lane(store, tmp_path, number=4)
    answer, provider = threading.Event(), Provider(weekly_used=90)
    provider.hooks[WHAM_RESET_CREDITS_CONSUME_URL] = lambda: answer.wait(30)
    component = resets(store, provider)
    try:
        first = component.use_now(target.lane_id, now=NOW, deadline=time.monotonic() + 6)
        assert first["status"] == "unknown" and first["consume_status"] == "timeout"
        second = component.use_now(other.lane_id, now=NOW)
        assert second["status"] == "provider-call-running" and second["running_lanes"] == [target.lane_id]
        # The account it may have spent on refuses on the record, whether or not the call still runs.
        assert component.use_now(target.lane_id, now=NOW)["status"] == "recent-attempt"
    finally:
        answer.set()
    for _ in range(200):
        if not component._calls_running():
            break
        time.sleep(.05)
    assert component.use_now(other.lane_id, now=NOW)["status"] == "confirmed"
    assert component.use_now(target.lane_id, now=NOW)["status"] == "recent-attempt"


def settled(store, action_id, lane_id="codex-3"):
    """What the probe cycle, this release's or an older one's, leaves once it reads the lane open."""
    store.add_event("action.reconciled", lane_id=lane_id, data={"action_id": action_id, "outcome": "usage-open"})


@pytest.mark.parametrize("reconciled", [False, True])
@pytest.mark.parametrize("state", ["confirmed", "unknown"])
def test_a_reset_of_this_account_within_six_hours_blocks_and_one_elsewhere_does_not(store, tmp_path, state, reconciled):
    """Whatever anything read since: a read can predate the reset, and quota moves without one."""
    target = account_lane(store, tmp_path)
    earlier(store, "mine", state=state, minutes=10)
    if reconciled:
        settled(store, "mine")
    provider = Provider(weekly_used=90)
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "recent-attempt" and result["action_ids"] == ["mine"]
    assert result["actions"] == [{"action_id": "mine", "state": state, "updated_at": at(minutes=-10)}]
    assert result["blocked_until"] == at(hours=6, minutes=-10)
    assert provider.calls == [] and len(store.query("SELECT * FROM actions")) == 1
    other = account_lane(store, tmp_path, number=4)
    assert resets(store, Provider()).use_now(other.lane_id, now=NOW)["status"] == "confirmed"


@pytest.mark.parametrize("state, minutes, status", [
    ("confirmed", 359, "recent-attempt"), ("unknown", 359, "recent-attempt"),
    ("confirmed", 360, "confirmed"), ("unknown", 360, "confirmed"),
    ("failed", 359, "recent-attempt"), ("failed", 360, "confirmed"),     # a 409 says a credit was just spent
])
def test_the_wait_is_six_hours_from_the_result_whatever_the_result(store, tmp_path, state, minutes, status):
    assert USE_NOW_LAG == timedelta(hours=6)
    target = account_lane(store, tmp_path)
    earlier(store, "mine", state=state, minutes=minutes)
    assert resets(store, Provider(weekly_used=90)).use_now(target.lane_id, now=NOW)["status"] == status


def test_the_wait_follows_the_account_to_another_lane_and_a_time_it_cannot_read_blocks(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "retired-lane", lane_id="codex-9", state="confirmed", minutes=10)
    assert resets(store, Provider()).use_now(target.lane_id, now=NOW)["action_ids"] == ["retired-lane"]
    with store.transaction("test.unreadable") as conn:
        conn.execute("UPDATE actions SET updated_at='soon'")
    result = resets(store, Provider()).use_now(target.lane_id, now=NOW)
    assert result["status"] == "recent-attempt" and result["blocked_until"] is None


def test_no_usage_read_ends_the_wait_early_and_after_it_the_fresh_read_decides(store, tmp_path):
    target = account_lane(store, tmp_path)
    clock = Clock()
    provider = Provider(weekly_used=90, credits=[DEC12, DEC26])
    component = resets(store, provider, clock=clock)
    first = component.use_now(target.lane_id, now=clock.at, clock=clock)
    assert first["status"] == "confirmed"
    provider.credits = [DEC26]          # a redeemed credit leaves the list
    for minutes, used in ((1, 90), (2, 0), (300, 0)):
        clock.at = NOW + timedelta(minutes=minutes)
        provider.weekly_used, provider.weekly_reset = used, at(days=7)
        component.settle_by_usage(target.lane_id, usage(target, used, minutes), now=clock.at)
        again = component.use_now(target.lane_id, now=clock.at, clock=clock)
        assert again["status"] == "recent-attempt" and again["action_ids"] == [first["action_id"]]
    assert [event["action_id"] for event in kinds(store, "action.reconciled")] == [first["action_id"]]
    clock.at = NOW + USE_NOW_LAG + timedelta(seconds=1)
    assert component.use_now(target.lane_id, now=clock.at, clock=clock)["status"] == "above-floor"
    provider.weekly_used = 90
    assert component.use_now(target.lane_id, now=clock.at, clock=clock)["status"] == "confirmed"
    assert provider.posts() == 2


def test_a_dry_run_writes_nothing_whatever_it_reports(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "old", credit_id="gift-dec1", state="confirmed")
    before = store.list_events()
    result = resets(store, Provider(weekly_used=90)).use_now(target.lane_id, now=NOW, dry_run=True)
    assert result["status"] == "recent-attempt" and result["dry_run"] is True
    assert store.list_events() == before and len(store.query("SELECT * FROM actions")) == 1


# --- list and consume act for the lane's own account ---------------------------------

def sign_in(home: Path, account: str) -> None:
    (home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "test-only", "account_id": account}}))


def test_a_home_that_switches_account_after_the_usage_read_is_never_listed(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90)
    provider.hooks[WHAM_USAGE_URL] = lambda: sign_in(Path(target.home), "acct-someone-else")
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "identity-mismatch"
    assert provider.calls == [("GET", WHAM_USAGE_URL)] and store.query("SELECT * FROM actions") == []


def test_a_home_that_switches_account_after_the_listing_sends_no_consume(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90)
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: sign_in(Path(target.home), "acct-someone-else")
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "failed" and result["consume_status"] == "identity-mismatch"
    assert provider.posts() == 0
    assert store.one("SELECT state FROM actions")["state"] == "failed"


@pytest.mark.parametrize("body", [{}, {"credits": None}, {"credits": {"id": "x"}}])
def test_an_answer_with_no_credit_list_is_a_failed_listing_not_an_empty_one(store, tmp_path, body):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90, list_body=body)
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "list-failed" and result["list_status"] == "invalid-response"
    assert provider.posts() == 0
    # The timer's listing is unchanged: it binds no account, and reads such an answer as no credits.
    adapter = CodexAdapter(opener=provider, now=lambda: NOW)
    assert adapter.list_reset_credits(target, {}, timeout=1) == {"status": "ok", "credits": []}


# --- what the transaction that writes the action reads again -------------------------

def rebind(store, lane_id, home):
    """A binding `put_lane` will not change, changed underneath the call (the store guards it, not the test)."""
    with store.transaction("test.rebind", lane_id=lane_id) as conn:
        conn.execute("UPDATE lanes SET credential_ref=?,home=? WHERE lane_id=?", (str(home), str(home), lane_id))


def racing(component, monkeypatch, effect):
    """Run `effect` at the last look before the action is written: after the reads, before the transaction."""
    original, calls = component._calls_running, []

    def look():
        calls.append(1)
        if len(calls) == 2:
            effect()
        return original()
    monkeypatch.setattr(component, "_calls_running", look)


@pytest.mark.parametrize("case, status", [
    ("op-key", "already-attempted"),
    ("legacy-op-key", "already-attempted"),
    ("recent", "recent-attempt"),
    ("flight", "unsettled-action"),
    ("expired", "credit-expired"),
    ("rebound", "lane-changed"),
    ("disabled", "lane-unusable"),
    ("latched", "lane-unusable"),
    ("marker", "inhibited"),
    ("stale", "usage-unread"),
    ("stopped", "cancelled"),
    ("deadline", "cancelled"),
])
def test_the_transaction_reads_everything_again(store, tmp_path, monkeypatch, case, status):
    target = account_lane(store, tmp_path)
    clock, marker, latched, cancel = Clock(), tmp_path / "no-reset", {}, threading.Event()
    provider = Provider(weekly_used=90, credits=[DEC1])
    component = resets(store, provider, clock=clock, marker=marker)
    elsewhere = tmp_path / "elsewhere"
    effects = {
        "op-key": lambda: earlier(store, "racer", credit_id="gift-dec1", state="failed", minutes=600),
        "legacy-op-key": lambda: earlier(store, "racer", credit_id="gift-dec1", state="failed", minutes=600,
                                         prefix="reset-credit:"),
        "recent": lambda: earlier(store, "racer", credit_id="gift-other", state="confirmed", minutes=0),
        "flight": lambda: earlier(store, "racer", account="codex:acct-1", lane_id="codex-1", state="executing"),
        "expired": lambda: setattr(clock, "at", NOW + timedelta(minutes=43)),
        "rebound": lambda: rebind(store, target.lane_id, elsewhere),
        "disabled": lambda: store.put_lane(Lane(target.lane_id, "codex", target.account_key, target.credential,
                                                target.home, LaneOwner.V2, False, False)),
        "latched": lambda: latched.update(probe_status="revoked"),
        "marker": lambda: marker.write_text(""),
        "stale": lambda: setattr(clock, "at", NOW + timedelta(seconds=121)),
        "stopped": cancel.set,
        "deadline": lambda: monkeypatch.setattr("subfleet.actions.time", SimpleNamespace(
            monotonic=lambda: time.monotonic() + 61, time=time.time)),
    }
    racing(component, monkeypatch, effects[case])

    def row_now():
        return {"lane_id": target.lane_id, "enabled": True, "owner": "v2", "closures": [], **latched}
    result = component.use_now(target.lane_id, now=NOW, clock=clock, row_now=row_now, cancel=cancel)
    assert result["status"] == status
    assert provider.posts() == 0
    written = store.query("SELECT action_id FROM actions WHERE action_id != 'racer'")
    assert written == []


def test_a_call_that_starts_before_the_action_is_written_stops_it(store, tmp_path, monkeypatch):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90)
    component = resets(store, provider)
    straggler = component._http_slots.setdefault("codex-1", threading.Lock())
    racing(component, monkeypatch, straggler.acquire)
    try:
        assert component.use_now(target.lane_id, now=NOW)["status"] == "provider-call-running"
    finally:
        straggler.release()
    assert provider.posts() == 0 and store.query("SELECT * FROM actions") == []


@pytest.mark.parametrize("case, status", [("claim", "claim-lost"), ("publish", "result-discarded")])
def test_a_lost_claim_or_a_discarded_result_is_reported(store, tmp_path, monkeypatch, case, status):
    target = account_lane(store, tmp_path)
    provider = Provider(weekly_used=90)
    component = resets(store, provider)
    monkeypatch.setattr(component.actions, case, lambda *args, **kwargs: False)
    assert component.use_now(target.lane_id, now=NOW)["status"] == status
    assert provider.posts() == (0 if case == "claim" else 1)


def test_a_credit_that_lapses_while_the_claim_waits_is_never_sent(store, tmp_path, monkeypatch):
    """Half a second left when the action is written, gone by the time another writer lets the claim through."""
    target = account_lane(store, tmp_path)
    clock = Clock(datetime(2026, 12, 1, 22, 31, 59, tzinfo=timezone.utc))
    provider = Provider(weekly_used=90, credits=[DEC1])
    component = resets(store, provider, clock=clock)
    claim = component.actions.claim

    def slow(*args, **kwargs):
        taken = claim(*args, **kwargs)
        clock.at = datetime(2026, 12, 1, 22, 32, tzinfo=timezone.utc)
        return taken
    monkeypatch.setattr(component.actions, "claim", slow)
    result = component.use_now(target.lane_id, now=clock.at, clock=clock)
    assert result["status"] == "failed" and result["consume_status"] == "credit-expired"
    assert provider.posts() == 0 and store.one("SELECT state FROM actions")["state"] == "failed"


def test_a_cancel_during_the_listing_spends_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    cancel = threading.Event()
    provider = Provider(weekly_used=90)
    provider.hooks[WHAM_RESET_CREDITS_URL] = cancel.set
    result = resets(store, provider).use_now(target.lane_id, now=NOW, cancel=cancel)
    # `_bounded` can see the cancel before or after the listing's answer; either way nothing is spent.
    assert result["status"] in ("cancelled", "list-failed")
    assert provider.posts() == 0 and store.query("SELECT * FROM actions") == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_running_evaluation_holds_the_component(store, tmp_path, dry_run):
    """A preview takes the component lock as a spend does, so it never holds a slot a spend is about to use."""
    target = account_lane(store, tmp_path)
    provider = Provider()
    component = resets(store, provider)
    assert component._lock.acquire(blocking=False)
    try:
        assert component.use_now(target.lane_id, now=NOW, dry_run=dry_run)["status"] == "evaluation-running"
    finally:
        component._lock.release()
    assert provider.calls == []


# --- what a spend leaves behind: override, settlement, release -----------------------

def usage(lane, used=4, minutes=2, **fields) -> dict:
    """A probe's read of `lane`, open, `minutes` after NOW."""
    return {"status": "ok", "limit_reached": False, "allowed": True, "account_key": lane.account_key,
            "checked_at": at(minutes=minutes),
            "readings": [{"scope": "account", "window": "seven_day", "utilization": used / 100,
                          "observed_at": at(minutes=minutes), "resets_at": at(days=7), "label": "provider"}], **fields}


@pytest.mark.parametrize("state", ["confirmed", "unknown"])
def test_a_spend_on_a_limited_account_is_judged_exactly_as_the_timers(store, tmp_path, state):
    """The same rows on two accounts, one spent on by the timer and one by an operator: the same answers."""
    lanes = [account_lane(store, tmp_path, number=number) for number in (3, 4)]
    for lane, trigger in zip(lanes, ("waiting-demand", USE_NOW_TRIGGER)):
        limit(store, lane.lane_id)
        earlier(store, trigger, account=lane.account_key, lane_id=lane.lane_id, state=state, minutes=5,
                trigger_reason=trigger, usage_before={"limit_reached": True})
    component = resets(store, Provider())
    overrides = [component.confirmed_override(lane.lane_id, now=NOW) for lane in lanes]
    assert [override is not None for override in overrides] == [state == "confirmed"] * 2
    if state == "confirmed":
        assert all({**override, "action_id": None} == {**overrides[0], "action_id": None} for override in overrides)
    results = [component.settle_by_usage(lane.lane_id, usage(lane), now=at(minutes=2)) for lane in lanes]
    assert [result["action_id"] for result in results] == ["waiting-demand", USE_NOW_TRIGGER]
    assert {**results[0], "action_id": None} == {**results[1], "action_id": None}
    assert all(closures(store, lane.lane_id)["provider-limit"] is not None for lane in lanes)
    assert [component.confirmed_override(lane.lane_id, now=at(minutes=3)) for lane in lanes] == [None, None]


@pytest.mark.parametrize("before", [{"limit_reached": False}, {"limit_reached": None}, {}, None, "90"])
@pytest.mark.parametrize("state", ["confirmed", "unknown"])
def test_a_spend_on_an_open_account_has_no_override_and_settles_without_releasing(store, tmp_path, state, before):
    target = account_lane(store, tmp_path)
    limit(store, target.lane_id)
    earlier(store, "mine", state=state, minutes=5, trigger_reason=USE_NOW_TRIGGER, usage_before=before)
    component = resets(store, Provider())
    assert component.confirmed_override(target.lane_id, now=NOW) is None
    assert component.settle_by_usage(target.lane_id, usage(target), now=at(minutes=2))["action_id"] == "mine"
    assert [event["action_id"] for event in kinds(store, "action.reconciled")] == ["mine"]
    assert closures(store, target.lane_id)["provider-limit"] is None


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("account, reconciled", [(None, ["timer"]), ("codex:acct-someone-else", [])])
def test_a_read_that_does_not_prove_the_account_settles_no_operator_spend(store, tmp_path, account, reconciled, limited):
    target = account_lane(store, tmp_path)
    earlier(store, "mine", minutes=5, trigger_reason=USE_NOW_TRIGGER, usage_before={"limit_reached": limited})
    earlier(store, "timer", credit_id="gift-timer", minutes=5, usage_before={"limit_reached": True})
    resets(store, Provider()).settle_by_usage(target.lane_id, usage(target, account_key=account), now=at(minutes=2))
    # The timer's own spend settles as it always has.
    assert [event["action_id"] for event in kinds(store, "action.reconciled")] == reconciled


def test_a_read_made_before_the_consume_returned_never_settles_it(store, tmp_path):
    """The result is stamped at the next whole second, so a read of that same second predates it."""
    target = account_lane(store, tmp_path)
    component = resets(store, Provider(weekly_used=100, limit_reached=True, credits=[DEC12]))
    result = component.use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and component.confirmed_override(target.lane_id, now=NOW) is not None
    assert component.settle_by_usage(target.lane_id, usage(target, minutes=0), now=at(seconds=1)) is None
    read = usage(target, minutes=0, checked_at=at(seconds=1))
    assert component.settle_by_usage(target.lane_id, read, now=at(seconds=1))["action_id"] == result["action_id"]


# --- the timer guards --use-now leaves out ----------------------------------------

def test_dropped_guards_switch_demand_limit_hold_shadow_d_and_interval(store, tmp_path):
    """Switch off, no job waiting, `limit_reached` false, an operator hold, an app-shadowed lane, another
    account reset a minute ago (inside the interval and (d)'s week): `--use-now` spends through all of them.
    The timer, on the same store, refuses at its first gate; its other gates have their own suites."""
    other = account_lane(store, tmp_path, number=1)
    target = account_lane(store, tmp_path)
    hold(store, target.lane_id)
    earlier(store, "elsewhere", account=other.account_key, lane_id=other.lane_id, credit_id="gift-one",
            state="confirmed", minutes=1)
    assert store.query("SELECT * FROM jobs") == []
    row = {"lane_id": target.lane_id, "enabled": True, "owner": "v2", "app_shadowed": True,
           "closures": [{"lane_id": target.lane_id, "scope": "account", "reason": "operator-hold",
                         "until_at": at(hours=12), "released_at": None}]}
    provider = Provider(weekly_used=90, limit_reached=False)
    component = resets(store, provider)
    result = component.use_now(target.lane_id, row=row, now=NOW)
    assert result["status"] == "confirmed"
    assert [url for _, url in provider.calls].count(WHAM_RESET_CREDITS_URL) == 1     # only this lane listed
    # The same store refuses the timer's path at its first gate.
    timer = ResetCredits(store, {"reset_credits": {"enabled": True, "min_interval_min": 30}},
                         lambda lane: CodexAdapter(opener=Provider(), now=lambda: NOW))
    assert timer.evaluate({"lanes": [], "now": at()}, now=NOW, demand=[])["status"] == "interval-blocked"


# --- the timer's path is the one it was -------------------------------------------

def view(store) -> dict:
    snapshot = from_store(store, now=NOW)
    for row in snapshot["lanes"]:
        row["probe"] = {"status": "limited" if row["closures"] else "ok", "limit_reached": bool(row["closures"]),
                        "checked_at": at(), "reset_credits": {"available": 4, "applicable": 4}}
    return snapshot


@pytest.mark.parametrize("enabled", [False, True])
def test_the_timer_never_reaches_use_now(store, tmp_path, monkeypatch, enabled):
    target = account_lane(store, tmp_path)
    limit(store, target.lane_id)

    def forbidden(*args, **kwargs):
        raise AssertionError("the timer reached use_now")
    monkeypatch.setattr(ResetCredits, "use_now", forbidden)
    component = resets(store, Provider(), policy={"reset_credits": {"enabled": enabled, "min_interval_min": 30}})
    result = component.evaluate(view(store), now=NOW, demand=[])
    assert result["status"] == ("no-demand" if enabled else "disabled")
    assert store.query("SELECT * FROM actions") == []


def test_a_use_now_spend_counts_against_the_timer_as_any_spend(store, tmp_path):
    target = account_lane(store, tmp_path)
    second = account_lane(store, tmp_path, number=4)
    limit(store, second.lane_id)
    assert resets(store, Provider()).use_now(target.lane_id, now=NOW)["status"] == "confirmed"
    timer = resets(store, Provider(), policy={"reset_credits": {"enabled": True, "min_interval_min": 30}})
    assert timer.evaluate(view(store), now=NOW + timedelta(minutes=5), demand=[])["status"] == "interval-blocked"


# --- the daemon's entry points ----------------------------------------------------

POLICY = {"models": {"haiku": {"id": "claude-haiku-4-5-20251001"}},
          "timers": {"probe_interval_s": 300, "keepalive_interval_s": 18300},
          "reset_credits": {"enabled": False, "headroom_floor_pct": 15, "min_interval_min": 30},
          "alerts": {}, "caps": {}}


@pytest.fixture
def daemon(tmp_path, monkeypatch, store):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    clock, provider = Clock(), Provider()
    timer = Timers(store, tmp_path, json.loads(json.dumps(POLICY)),
                   adapter_factory=lambda _: CodexAdapter(opener=provider, now=clock), now=clock)
    service = SimpleNamespace(store=store, timers=timer, _cached_desktop_identity=lambda: None,
                              _capacity_view=lambda desktop: timer.snapshot())
    yield service, provider
    timer.stop()


def test_the_daemon_refuses_before_recovery_and_while_stopping(daemon, tmp_path):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    assert service.timers.use_now(target.lane_id)["status"] == "recovering"
    service.timers.start()
    service.timers.cancel.set()
    assert service.timers.use_now(target.lane_id)["status"] == "stopping"
    assert provider.calls == []


def test_the_operations_dispatch_spends_through_the_fenced_reader_and_records_it(daemon, tmp_path, monkeypatch):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    reads = []
    original = service.timers._read_probe
    monkeypatch.setattr(service.timers, "_read_probe",
                        lambda adapter, lane, env: reads.append(lane.lane_id) or original(adapter, lane, env))
    before = service.store.list_events()
    preview = operations.dispatch(service, protocol.OperationsArgs("reset-use-now", target="3", dry_run=True))
    assert preview["status"] == "would-spend" and service.store.list_events() == before
    result = operations.dispatch(service, protocol.OperationsArgs("reset-use-now", target=target.lane_id))
    assert result["status"] == "confirmed" and reads == [target.lane_id, target.lane_id]
    [recorded] = kinds(service.store, "reset-credit.use-now")
    assert recorded["action_id"] == result["action_id"]
    assert service.timers.balances == {} and kinds(service.store, "reset-credit.balance") == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_request_that_reaches_its_turn_too_late_does_nothing(daemon, tmp_path, dry_run):
    """A request queued behind others must not spend after its client gave up on it."""
    service, provider = daemon
    account_lane(service.store, tmp_path)
    service.timers.start()
    before = service.store.list_events()
    late = protocol.OperationsArgs("reset-use-now", target="3", dry_run=dry_run, start_by=NOW.timestamp() - 1)
    assert operations.dispatch(service, late)["status"] == "request-expired"
    assert provider.calls == [] and service.store.list_events() == before
    in_time = protocol.OperationsArgs("reset-use-now", target="3", dry_run=dry_run, start_by=NOW.timestamp() + 30)
    assert operations.dispatch(service, in_time)["status"] == ("would-spend" if dry_run else "confirmed")


def test_a_limited_probe_after_a_spend_on_an_open_account_still_closes_the_lane(daemon, tmp_path):
    """The probe cycle's own publication (`_persist`): no override hides the limit, and an open read lifts it."""
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    assert service.timers.use_now(target.lane_id)["status"] == "confirmed"
    adapter, clock = service.timers.adapter_factory("codex"), service.timers.now
    clock.at = NOW + timedelta(minutes=1)
    provider.limit_reached, provider.weekly_used = True, 100
    service.timers._persist(target, adapter.probe_status(target, {}))
    assert closures(service.store, target.lane_id) == {"provider-limit": None}
    assert service.timers.actions.confirmed_override(target.lane_id, now=clock.at) is None
    clock.at = NOW + timedelta(minutes=2)
    provider.limit_reached, provider.weekly_used = False, 2
    service.timers._persist(target, adapter.probe_status(target, {}))
    assert closures(service.store, target.lane_id)["provider-limit"] is not None
    assert len(kinds(service.store, "action.reconciled")) == 1


def test_the_daemon_judges_the_lane_again_on_its_row_as_it_stands(daemon, tmp_path):
    """A verdict latched while the credits are listed (a revoked credential) stops the spend in the transaction."""
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: service.timers.metadata.setdefault(
        target.lane_id, {}).update(probe_status="revoked")
    result = service.timers.use_now(target.lane_id)
    assert result["status"] == "lane-unusable" and result["reason"] == "latched"
    assert provider.posts() == 0 and service.store.query("SELECT * FROM actions") == []


def test_the_daemon_reads_a_verdict_committed_but_not_yet_in_memory(daemon, tmp_path):
    """A probe commits its verdict, then replaces `metadata`'s: a spend between the two still sees it."""
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: service.store.add_event(
        "timer.verdict", lane_id=target.lane_id, data={"probe_status": "revoked", "verdict": "auth-revoked"})
    result = service.timers.use_now(target.lane_id)
    assert service.timers.metadata.get(target.lane_id, {}).get("probe_status") is None
    assert result["status"] == "lane-unusable" and result["reason"] == "latched"
    assert provider.posts() == 0 and service.store.query("SELECT * FROM actions") == []


def test_the_daemon_takes_another_lanes_verdict_for_no_other_lane(daemon, tmp_path):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    other = account_lane(service.store, tmp_path, number=4)
    service.timers.start()
    service.store.add_event("timer.verdict", lane_id=target.lane_id, data={"probe_status": "revoked"})
    service.store.add_event("timer.verdict", lane_id=target.lane_id, data={"probe_status": "ok"})   # the newest counts
    service.store.add_event("timer.verdict", lane_id=other.lane_id, data={"probe_status": "revoked"})
    assert service.timers.use_now_row(target.lane_id)["probe_status"] == "ok"
    assert service.timers.use_now_row(other.lane_id)["probe_status"] == "revoked"
    assert service.timers.use_now_row("codex-9") is None
    assert service.timers.use_now(target.lane_id)["status"] == "confirmed"


def test_the_daemon_honours_the_lanes_usage_backoff(daemon, tmp_path):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    service.timers.metadata[target.lane_id] = {"retry_after_until": at(minutes=5)}
    assert service.timers.use_now(target.lane_id)["status"] == "usage-wait"
    assert provider.calls == []


@pytest.mark.parametrize("error", [ValueError("x"), TypeError("x"), KeyError("x")],
                         ids=lambda item: type(item).__name__)
def test_the_daemon_never_answers_an_exception_in_the_command_as_bad_input(daemon, tmp_path, monkeypatch, error):
    """The daemon answers these three as exit 2, and the CLI then says nothing of the credit that may have gone."""
    service, _ = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()

    def failing(*args, **kwargs):
        raise error
    monkeypatch.setattr(service.timers.actions, "use_now", failing)
    with pytest.raises(RuntimeError) as raised:
        service.timers.use_now(target.lane_id)
    assert raised.value.__cause__ is error


def test_the_daemon_never_answers_an_exception_after_the_consume_as_bad_input(daemon, tmp_path, monkeypatch):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    original = service.store.add_event

    def failing(kind, *args, **kwargs):
        if kind == "reset-credit.use-now":
            raise TypeError("x")
        return original(kind, *args, **kwargs)
    monkeypatch.setattr(service.store, "add_event", failing)
    with pytest.raises(RuntimeError):
        service.timers.use_now(target.lane_id)
    assert provider.posts() == 1
    assert [row["state"] for row in service.store.query("SELECT state FROM actions")] == ["confirmed"]


@pytest.mark.parametrize("args, reason", [
    (protocol.OperationsArgs("reset-use-now", target="all"), "use-now-target"),
    (protocol.OperationsArgs("reset-use-now", target=None), "use-now-target"),
    (protocol.OperationsArgs("reset", target="codex-3", max_left=10), "operations-max-left-command"),
    (protocol.OperationsArgs("watch", max_left=5), "operations-max-left-command"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", max_left=101), "operations-max-left"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", max_left=10 ** 400), "operations-max-left"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", max_left=True), "operations-max-left"),
    (protocol.OperationsArgs("reset", target="codex-3", start_by=1.0), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", start_by=True), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", start_by="soon"), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", start_by=float("nan")), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", start_by=10 ** 400), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-now", target="codex-3", start_by=1.8e12), "operations-start-by"),
    (protocol.OperationsArgs("reset-use-later", target="codex-3"), "operations-command"),
])
def test_operations_refuse_use_now_without_one_named_lane(daemon, tmp_path, args, reason):
    service, provider = daemon
    account_lane(service.store, tmp_path)
    service.timers.start()
    with pytest.raises(protocol.ProtocolError) as raised:
        operations.dispatch(service, args)
    assert raised.value.reason == reason
    assert provider.calls == [] and service.store.query("SELECT * FROM actions") == []


# --- the CLI ------------------------------------------------------------------------

def parse(argv):
    parser = argparse.ArgumentParser()
    operations.add_verbs(parser.add_subparsers(dest="command"))
    return parser.parse_args(argv)


class FakeClient:
    def __init__(self, answer, seen, timeout):
        self.answer, self.seen = answer, seen
        seen.append(("timeout", timeout))

    def call(self, op, payload):
        self.seen.append((op, payload))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def run(monkeypatch, argv, answer):
    seen = []
    monkeypatch.setattr(cli, "_client", lambda args, timeout=None: FakeClient(answer, seen, timeout))
    monkeypatch.setattr(operations, "time", SimpleNamespace(time=lambda: 1000.0))
    return operations.cmd(parse(argv)), seen


@pytest.mark.parametrize("argv", [
    ["reset", "codex", "--use-now"], ["reset", "codex", "all", "--use-now"],
    ["reset", "codex", "--policy", "--use-now"], ["reset", "codex", "codex-3", "--max-left", "10"],
    ["reset", "codex", "codex-3", "--use-now", "--max-left", "101"],
    ["reset", "codex", "codex-3", "--use-now", "--max-left", "nan"],
])
def test_the_cli_refuses_use_now_without_one_lane_or_with_a_bad_floor(monkeypatch, argv):
    code, seen = run(monkeypatch, argv, {})
    assert code == Exit.INVALID_INPUT and seen == []


@pytest.mark.parametrize("answer, code", [
    ({"status": "confirmed", "trigger_reason": USE_NOW_TRIGGER}, Exit.OK),
    ({"status": "would-spend", "trigger_reason": USE_NOW_TRIGGER}, Exit.OK),
    ({"status": "above-floor", "trigger_reason": USE_NOW_TRIGGER}, Exit.REFUSED),
    ({"status": "inhibited", "trigger_reason": USE_NOW_TRIGGER}, Exit.REFUSED),
    ({"status": "recent-attempt", "trigger_reason": USE_NOW_TRIGGER}, Exit.REFUSED),
    ({"status": "identity-unverified", "trigger_reason": USE_NOW_TRIGGER}, Exit.REFUSED),
    ({"status": "request-expired", "trigger_reason": USE_NOW_TRIGGER}, Exit.OPERATIONAL),
    ({"status": "unknown", "trigger_reason": USE_NOW_TRIGGER}, Exit.OPERATIONAL),
    ({"status": "provider-call-running", "trigger_reason": USE_NOW_TRIGGER}, Exit.OPERATIONAL),
])
def test_the_cli_sends_its_own_command_with_a_long_deadline_and_exits_by_outcome(monkeypatch, capsys, answer, code):
    result, seen = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now", "--max-left", "12.5", "--json"],
                       answer)
    assert result == code
    assert seen[0] == ("timeout", operations.USE_NOW_TIMEOUT_S)
    op, payload = seen[1]
    assert op == "operations" and payload == {"command": "reset-use-now", "dry_run": False, "target": "codex-3",
                                              "max_left": 12.5, "start_by": 1030.0}


def test_a_daemon_from_before_use_now_refuses_the_command_having_done_nothing(monkeypatch, capsys):
    """An older daemon refuses `reset-use-now` with `operations-command` before it reads or queues anything."""
    assert refusals.HANDLER_MESSAGES["operations-command"][0] == operations.UNKNOWN_COMMAND
    result, _ = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now"],
                    DaemonError(int(Exit.INVALID_INPUT), operations.UNKNOWN_COMMAND))
    assert result == Exit.OPERATIONAL
    assert "predates --use-now; nothing was read or spent" in capsys.readouterr().err


UNKNOWN_OUTCOMES = [
    ResponseLost("lost"), KeyboardInterrupt(),
    DaemonError(int(Exit.OPERATIONAL), "operation failed; inspect daemon status"),
    {"status": "unknown", "trigger_reason": USE_NOW_TRIGGER},
    {"status": "result-discarded", "trigger_reason": USE_NOW_TRIGGER},
]


@pytest.mark.parametrize("answer", UNKNOWN_OUTCOMES, ids=lambda item: item["status"] if isinstance(item, dict)
                         else type(item).__name__)
def test_an_outcome_nobody_knows_says_not_to_run_it_again_and_who_looks(monkeypatch, capsys, answer):
    """No preview settles it, so none is offered."""
    result, _ = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now"], answer)
    err = capsys.readouterr().err
    assert result == Exit.OPERATIONAL
    assert operations.USE_NOW_LOST in err and "Max looks" in err and "/usage" in err and "--dry-run" not in err
    assert "the outcome is unknown: " in err and "failed" not in err


def test_a_clients_own_fix_stays_apart_from_the_advice(monkeypatch, capsys):
    run(monkeypatch, ["reset", "codex", "codex-3", "--use-now"], ResponseLost("lost", fix="subfleet daemon start"))
    lines = capsys.readouterr().err.splitlines()
    assert "  fix: subfleet daemon start" in lines and operations.USE_NOW_LOST in lines


@pytest.mark.parametrize("answer", [
    ResponseLost("lost"), DaemonError(int(Exit.OPERATIONAL), "operation failed; inspect daemon status")])
def test_a_lost_preview_spent_nothing_and_says_nothing_about_a_credit(monkeypatch, capsys, answer):
    result, _ = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now", "--dry-run"], answer)
    assert result == Exit.OPERATIONAL and operations.USE_NOW_LOST not in capsys.readouterr().err


def test_an_interrupted_preview_is_an_interrupt(monkeypatch):
    with pytest.raises(KeyboardInterrupt):
        run(monkeypatch, ["reset", "codex", "codex-3", "--use-now", "--dry-run"], KeyboardInterrupt())


@pytest.mark.parametrize("answer, code", [
    (DaemonError(int(Exit.INVALID_INPUT), "unknown lane"), Exit.INVALID_INPUT), (RequestTimeout(), Exit.OPERATIONAL)])
def test_a_command_refused_or_never_sent_says_nothing_about_a_credit(monkeypatch, capsys, answer, code):
    result, _ = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now"], answer)
    assert result == code and operations.USE_NOW_LOST not in capsys.readouterr().err


def test_the_cli_without_use_now_is_unchanged(monkeypatch):
    result, seen = run(monkeypatch, ["reset", "codex", "codex-3", "--json"], {"status": "scheduled"})
    assert result == Exit.OK
    assert seen[0] == ("timeout", None) and seen[1][1]["command"] == "reset" and "max_left" not in seen[1][1]
    assert "start_by" not in seen[1][1]
