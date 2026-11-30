"""C-23.16 (g): an operator's deliberate spend, `subfleet reset codex <lane> --use-now`.

Every provider call goes to the `Provider` opener below; nothing leaves the
process. Account keys and credit ids are made up for the test.

The kept guards (a named lane, a credential that can act for its account, one
unsettled action per account, a usage read of the lane's own account made now,
a concrete gifted credit never attempted before, the soonest to expire first,
the level gate, the no-reset marker, the action recorded as the timer's are)
each have a test, and so does each timer guard `--use-now` leaves out on
purpose (the switch, waiting demand, `limit_reached`, operator holds, (d), the
minimum interval, the shadow rule). The last tests show the timer's path is
the one it was: `evaluate` never reaches `use_now`, and a `use_now` spend
counts against the timer as any spend does.
"""
from __future__ import annotations

import argparse
import json
import math
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import cli, operations, protocol
from subfleet.actions import (
    USE_NOW_TRIGGER, ResetCredits, credit_expiry,
)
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
                 usage_status=200, list_status=200, available=4):
        self.weekly_used, self.limit_reached, self.available = weekly_used, limit_reached, available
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
                                     "reset_at": at(days=1)}},
                "rate_limit_reset_credits": {"available_count": self.available,
                                             "applicable_available_count": self.available}}).encode()
        if url == WHAM_RESET_CREDITS_URL:
            assert method == "GET"
            return self.list_status, json.dumps({"credits": self.credits}).encode()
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
            minutes=10, **request):
    stamp = at(minutes=-minutes)
    body = {"account_key": account, "lane_id": lane_id, **({"credit_id": credit_id} if credit_id else {}), **request}
    store.add_action(action_id=action_id, kind="reset-credit", op_key=f"{account}:{credit_id or action_id}",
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
    ("2026-12-01T22:32:00", None),              # no offset: unknown, never guessed
    (True, None), (-5, None), (float("nan"), None), ("soon", None), ("", None), (None, None),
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
    assert result["credits_remaining"] == 3
    [action] = store.query("SELECT * FROM actions")
    assert action["state"] == "confirmed" and action["kind"] == "reset-credit"
    assert action["op_key"] == "codex:acct-3:gift-dec1" and action["subject"] == target.lane_id
    request = json.loads(action["request_json"])
    assert request["trigger_reason"] == USE_NOW_TRIGGER and request["credit_id"] == "gift-dec1"
    assert request["credit_expires_at"] == "2026-12-01T22:32:00Z" and request["gate"] == "weekly-floor"
    assert request["usage_before"]["weekly_left_pct"] == 10.0 and "job_id" not in request
    assert uuid.UUID(request["redeem_request_id"]).version == 4
    assert provider.posted == [{"credit_id": "gift-dec1", "redeem_request_id": request["redeem_request_id"]}]
    events = [row["kind"] for row in store.list_events()]
    assert events.index("action.pending") < events.index("action.executing") < events.index("action.result")
    [confirmed] = kinds(store, "reset-credit.confirmed")
    assert confirmed["action_id"] == result["action_id"] and confirmed["trigger_reason"] == USE_NOW_TRIGGER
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


def test_a_credit_attempted_before_is_never_tried_again(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "spent", credit_id="gift-dec1", state="failed", minutes=600)
    result = resets(store, Provider(weekly_used=90)).use_now(target.lane_id, now=NOW)
    assert result["status"] == "confirmed" and result["credit"]["id"] == "gift-dec12"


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


def test_a_marker_that_lands_during_the_listing_stops_the_spend(store, tmp_path):
    target = account_lane(store, tmp_path)
    marker = tmp_path / "no-reset"
    provider = Provider(weekly_used=90)
    provider.hooks[WHAM_RESET_CREDITS_URL] = lambda: marker.write_text("")
    result = resets(store, provider, marker=marker).use_now(target.lane_id, now=NOW)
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


def test_an_unread_usage_or_list_spends_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider(usage_status=500)
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "usage-unread"
    assert provider.calls == [("GET", WHAM_USAGE_URL)]
    provider = Provider(list_status=500)
    assert resets(store, provider).use_now(target.lane_id, now=NOW)["status"] == "list-failed"
    assert provider.posts() == 0


def test_a_usage_wait_is_honoured(store, tmp_path):
    target = account_lane(store, tmp_path)
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, now=NOW, usage_wait_until=at(minutes=3))
    assert result["status"] == "usage-wait" and provider.calls == []
    assert resets(store, provider).use_now(target.lane_id, now=NOW,
                                           usage_wait_until=at(minutes=-3))["status"] == "confirmed"


# --- one unsettled action per account ---------------------------------------------

def test_an_action_in_flight_anywhere_blocks(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "flight", account="codex:acct-1", lane_id="codex-1", state="pending", minutes=1)
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "unsettled-action" and result["action_ids"] == ["flight"]
    assert provider.calls == []


def test_a_young_unknown_on_this_account_blocks_and_one_elsewhere_does_not(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "mine", minutes=2)
    provider = Provider()
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "unsettled-action" and result["action_ids"] == ["mine"] and provider.calls == []
    other = account_lane(store, tmp_path, number=4)
    assert resets(store, Provider()).use_now(other.lane_id, now=NOW)["status"] == "confirmed"


def test_an_unknown_consume_then_the_next_run_settles_it_from_the_list(store, tmp_path):
    """A 500 leaves the Dec 1 spend unknown; five minutes on, the list still shows it, so it was not spent."""
    target = account_lane(store, tmp_path)
    clock = Clock()
    provider = Provider(weekly_used=90, credits=[DEC1, DEC12], consume={"error": {}}, consume_status=500)
    component = resets(store, provider, clock=clock)
    first = component.use_now(target.lane_id, now=clock.at)
    assert first["status"] == "unknown"
    assert component.use_now(target.lane_id, now=clock.at)["status"] == "unsettled-action"
    clock.at = NOW + timedelta(minutes=6)
    provider.consume, provider.consume_status = RESET, 200
    second = component.use_now(target.lane_id, now=clock.at)
    assert second["status"] == "confirmed" and second["credit"]["id"] == "gift-dec12"
    assert [item["outcome"] for item in second["settled"]] == ["credit-still-available"]
    [settled] = kinds(store, "action.reconciled")
    assert settled["action_id"] == first["action_id"] and settled["source"] == "credit-list"


@pytest.mark.parametrize("expires, outcome, released", [
    (at(days=3), "credit-gone", True),          # gone before its expiry: spent, so the limit goes
    (at(minutes=-30), "credit-expired", False),  # gone after its expiry: may have lapsed unspent
    (None, "credit-gone", True),                # a timer action records no expiry
])
def test_an_older_unknown_whose_credit_is_gone_settles_by_its_expiry(store, tmp_path, expires, outcome, released):
    target = account_lane(store, tmp_path)
    limit(store, target.lane_id)
    earlier(store, "old", credit_id="gift-old", **({"credit_expires_at": expires} if expires else {}))
    result = resets(store, Provider(weekly_used=50, credits=[DEC12])).use_now(target.lane_id, now=NOW)
    assert result["status"] == "above-floor"         # settled either way, though nothing is spent now
    assert [item["outcome"] for item in result["settled"]] == [outcome]
    assert [event["outcome"] for event in kinds(store, "action.reconciled")] == [outcome]
    assert (closures(store, target.lane_id)["provider-limit"] is not None) is released


def test_a_dry_run_reports_what_it_would_settle_and_writes_nothing(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "old", credit_id="gift-dec1")
    before = store.list_events()
    result = resets(store, Provider(weekly_used=90)).use_now(target.lane_id, now=NOW, dry_run=True)
    assert result["status"] == "would-spend" and result["credit"]["id"] == "gift-dec12"
    assert [item["outcome"] for item in result["would_settle"]] == ["credit-still-available"]
    assert store.list_events() == before


def test_an_unknown_that_names_no_credit_cannot_be_settled(store, tmp_path):
    target = account_lane(store, tmp_path)
    earlier(store, "bare", credit_id=None)
    provider = Provider(weekly_used=90)
    result = resets(store, provider).use_now(target.lane_id, now=NOW)
    assert result["status"] == "unsettled-action" and result["action_ids"] == ["bare"] and provider.posts() == 0


def test_a_running_evaluation_holds_the_component(store, tmp_path):
    target = account_lane(store, tmp_path)
    component, provider = None, Provider()
    component = resets(store, provider)
    assert component._lock.acquire(blocking=False)
    try:
        assert component.use_now(target.lane_id, now=NOW)["status"] == "evaluation-running"
    finally:
        component._lock.release()
    assert provider.calls == []


# --- the timer guards --use-now leaves out ----------------------------------------

def test_dropped_guards_switch_demand_limit_hold_shadow_d_and_interval(store, tmp_path):
    """Switch off, no job waiting, `limit_reached` false, an operator hold, an app-shadowed lane, another
    lane reset a minute ago that still has room: the timer would refuse every one; `--use-now` spends."""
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
    preview = operations.dispatch(service, protocol.OperationsArgs("reset", target="3", dry_run=True, use_now=True))
    assert preview["status"] == "would-spend" and service.store.list_events() == before
    result = operations.dispatch(service, protocol.OperationsArgs("reset", target=target.lane_id, use_now=True))
    assert result["status"] == "confirmed" and reads == [target.lane_id, target.lane_id]
    [recorded] = kinds(service.store, "reset-credit.use-now")
    assert recorded["action_id"] == result["action_id"]
    assert kinds(service.store, "reset-credit.balance") == [{"action_id": result["action_id"], "remaining": 3}]


def test_the_daemon_honours_the_lanes_usage_backoff(daemon, tmp_path):
    service, provider = daemon
    target = account_lane(service.store, tmp_path)
    service.timers.start()
    service.timers.metadata[target.lane_id] = {"retry_after_until": at(minutes=5)}
    assert service.timers.use_now(target.lane_id)["status"] == "usage-wait"
    assert provider.calls == []


@pytest.mark.parametrize("args, reason", [
    (protocol.OperationsArgs("reset", target="all", use_now=True), "use-now-target"),
    (protocol.OperationsArgs("reset", target=None, use_now=True), "use-now-target"),
    (protocol.OperationsArgs("reset", target="codex-3", max_left=10), "use-now-max-left"),
    (protocol.OperationsArgs("reset", target="codex-3", use_now=True, max_left=101), "operations-max-left"),
    (protocol.OperationsArgs("reset", target="codex-3", use_now="yes"), "operations-use-now"),
    (protocol.OperationsArgs("watch", use_now=True), "operations-use-now-command"),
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
        return self.answer


def run(monkeypatch, argv, answer):
    seen = []
    monkeypatch.setattr(cli, "_client", lambda args, timeout=None: FakeClient(answer, seen, timeout))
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
    ({"status": "unknown", "trigger_reason": USE_NOW_TRIGGER}, Exit.OPERATIONAL),
    ({"status": "scheduled", "timer": "reset_credits"}, Exit.OPERATIONAL),     # a daemon from before (g)
])
def test_the_cli_sends_use_now_with_a_long_deadline_and_exits_by_outcome(monkeypatch, capsys, answer, code):
    result, seen = run(monkeypatch, ["reset", "codex", "codex-3", "--use-now", "--max-left", "12.5", "--json"],
                       answer)
    assert result == code
    assert seen[0] == ("timeout", operations.USE_NOW_TIMEOUT_S)
    op, payload = seen[1]
    assert op == "operations" and payload["use_now"] is True and payload["max_left"] == 12.5
    assert payload["target"] == "codex-3" and payload["dry_run"] is False


def test_the_cli_without_use_now_is_unchanged(monkeypatch):
    result, seen = run(monkeypatch, ["reset", "codex", "codex-3", "--json"], {"status": "scheduled"})
    assert result == Exit.OK
    assert seen[0] == ("timeout", None) and "use_now" not in seen[1][1] and "max_left" not in seen[1][1]
