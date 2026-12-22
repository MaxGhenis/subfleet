"""C-9.10: Claude limit-reset cards and promotional credits, read and never redeemed.

Payload fixtures are live reads from 2026-10-05 with identifying values replaced:
an account holding an unused card at its weekly limit, one whose card is used,
the same endpoint refusing a caller that was not Claude Code (`surface`, the
answer to User-Agent `claude-code/2.1.286`), the cloud-credit claim status, and
an active and a lapsed profile.
"""

from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from subfleet import __version__ as SUBFLEET_VERSION, claude_cards as cc

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "claude_cards"
NOW = datetime(2026, 10, 5, 15, 30, tzinfo=timezone.utc)
CARD = "opus55-launch-promax-20260921"
GOOD_URLS = {cc.PROFILE_URL, cc.CARDS_USAGE_URL, cc.CLOUD_CREDIT_STATUS_URL}


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


# --- parsing ------------------------------------------------------------------


def test_unused_card_parsed_from_live_shape():
    """C-9.10: an unused card's id, count, window, what it clears and whether it can be used now."""
    cards = cc.parse_cards(fixture("usage_unused_card_at_limit")["cedar_ember"])
    assert cards["eligible"] is True and cards["at_limit"] is True
    assert cards["next_grant_id"] == CARD
    [grant] = cards["grants"]
    assert grant["id"] == CARD and grant["resets_left"] == 1 and grant["resets_total"] == 1
    assert grant["ends_at"] == "2026-10-22T16:00:00Z" and grant["starts_at"] == "2026-09-22T16:00:00Z"
    assert grant["clears"] == ["five_hour", "seven_day", "seven_day_overage_included"]
    assert grant["usable_now"] is True and grant["paused"] is False and grant["use_requires_limit"] is False


def test_used_card_and_surface_refusal():
    """C-9.10: a used card has nothing left; a `surface` refusal (the server's answer to a caller it
    did not take for Claude Code, 2026-10-05) lists no grant."""
    [grant] = cc.parse_cards(fixture("usage_used_card")["cedar_ember"])["grants"]
    assert grant["resets_left"] == 0 and grant["usable_now"] is False
    refused = cc.parse_cards(fixture("usage_surface_ineligible")["cedar_ember"])
    assert refused == {**refused, "eligible": False, "ineligible_reason": "surface", "grants": []}


def test_cloud_credit_found_and_windows_ignored():
    """C-9.10: `iguana_necktie` is the cloud-session credit; usage windows are never credits."""
    [credit] = cc.parse_credits(fixture("usage_used_card"))
    assert credit == {"key": "iguana_necktie", "label": "cloud-session credit", "limit_dollars": 250.0,
                      "used_dollars": 0.0, "remaining_dollars": 250.0,
                      "expires_at": "2026-11-05T07:59:00Z", "locked_reason": None}


def test_unknown_dollar_block_kept_under_its_name():
    """C-9.10: a new promotion is shown before anyone has named it; a dollar window with no limit is not one."""
    payload = {"brass_thimble": {"limit_dollars": 40, "remaining_dollars": 12.5, "used_dollars": 27.5,
                                 "resets_at": "2026-12-01T00:00:00Z"},
               "five_hour": {"limit_dollars": 10, "remaining_dollars": 3},
               "seven_day_cowork": {"limit_dollars": 10, "remaining_dollars": 3},
               "tangelo": {"limit_dollars": None, "remaining_dollars": None}, "nimbus_quill": None}
    assert [credit["key"] for credit in cc.parse_credits(payload)] == ["brass_thimble"]
    assert cc.parse_credits(payload)[0]["label"] == "brass_thimble"


def test_claim_status_and_plan():
    """C-9.10: the claim status as `/claim-credit` reads it; the plan, and what a lapse looks like."""
    assert cc.parse_claim(fixture("promo_cloud_credit_active")) == {
        "eligible": False, "claimed": True, "state": "active",
        "claimed_at": "2026-09-30T19:19:39Z", "expires_at": "2026-11-05T07:59:00Z"}
    assert cc.parse_claim({"error": "nope"}) is None
    assert cc.parse_claim({"eligible": True, "state": "PROMO_STATE_NOT_CLAIMED"})["state"] == "not_claimed"
    assert cc.parse_claim({"eligible": True, "state": "something_new"})["state"] is None
    active, gone = cc.parse_plan(fixture("profile_active")), cc.parse_plan(fixture("profile_lapsed"))
    assert active["identity"] == "00000000-0000-4000-8000-000000000001:00000000-0000-4000-8000-0000000000aa"
    assert active["subscription_status"] == "active" and not cc.lapsed(active)
    assert gone["organization_type"] == "claude_free" and gone["subscription_status"] == "canceled"
    assert cc.lapsed(gone)
    assert cc.parse_plan({"account": {"uuid": "a"}}) is None


JSON = st.recursive(st.none() | st.booleans() | st.integers() | st.floats(allow_nan=True) | st.text(max_size=8),
                    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=12), inner, max_size=5),
                    max_leaves=25)


@given(JSON)
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_parsers_are_total(value):
    """C-9.10 invariant: no payload, however malformed, makes a parser raise or invent a card."""
    cards = cc.parse_cards(value)
    if cards is not None:
        assert all(isinstance(g["resets_left"], int) and g["resets_left"] >= 0 for g in cards["grants"])
    if isinstance(value, dict):
        for credit in cc.parse_credits(value):
            assert credit["limit_dollars"] > 0 and credit["remaining_dollars"] >= 0
        cc.parse_claim(value)
        cc.parse_plan(value)
        cc.parse_grant(value)


# --- what is about to be lost ---------------------------------------------------


def account(*, left=1, ends="2026-10-22T16:00:00Z", status="active", org="claude_max", credits=(),
            claim=None, login="max@example.org", lanes=("claude-1",)):
    return {"login": login, "lanes": list(lanes), "status": "ok",
            "plan": {"organization_type": org, "subscription_status": status},
            "cards": {"eligible": True, "grants": [{"id": CARD, "resets_left": left, "resets_total": 1,
                                                     "ends_at": ends, "usable_now": True}]},
            "credits": list(credits), "cloud_credit_claim": claim}


def kinds(rows):
    return sorted(row["kind"] for row in rows)


def test_card_expiring_only_inside_the_horizon():
    """C-9.10: an unused card warns within `warn_days` of its end, not before and not once used or ended."""
    near = account(ends=(NOW + timedelta(days=4)).isoformat())
    assert kinds(cc.warnings([near], NOW, warn_days=5)) == ["card-expiring"]
    assert cc.warnings([account()], NOW, warn_days=5) == []                     # 17 days out
    assert cc.warnings([account(left=0, ends=(NOW + timedelta(days=1)).isoformat())], NOW, warn_days=5) == []
    assert cc.warnings([account(ends=(NOW - timedelta(hours=1)).isoformat())], NOW, warn_days=5) == []


def test_lapse_risk_from_status_and_declared_end():
    """C-9.10: a card on a plan that is lapsing warns; a declared end after the card's own end does not."""
    assert kinds(cc.warnings([account(status="past_due")], NOW, warn_days=5)) == ["card-lapse-risk"]
    [row] = cc.warnings([account(status="canceled")], NOW, warn_days=5)
    assert row["reasons"] == ["plan lapsed"]
    soon = {"max@example.org": NOW + timedelta(days=2)}
    [row] = cc.warnings([account()], NOW, warn_days=5, plan_ends=soon)
    assert row["kind"] == "card-lapse-risk" and row["at"] == "2026-10-07T15:30:00Z"
    by_lane = {"claude-1": NOW + timedelta(days=2)}
    assert kinds(cc.warnings([account()], NOW, warn_days=5, plan_ends=by_lane)) == ["card-lapse-risk"]
    late = {"max@example.org": datetime(2026, 10, 30, tzinfo=timezone.utc)}
    # The card ends first, so only card-expiring speaks: the plan's end cannot take it.
    assert kinds(cc.warnings([account()], NOW, warn_days=60, plan_ends=late)) == ["card-expiring"]
    assert cc.warnings([account(left=0, status="canceled")], NOW, warn_days=5) == []


def test_credit_warnings():
    """C-9.10: money left on an expiring credit warns; an unclaimed eligible credit warns; spent or claimed do not."""
    credit = {"key": "iguana_necktie", "label": "cloud-session credit", "remaining_dollars": 250.0,
              "expires_at": (NOW + timedelta(days=3)).isoformat()}
    assert kinds(cc.warnings([account(left=0, credits=[credit])], NOW, warn_days=5)) == ["credit-expiring"]
    assert cc.warnings([account(left=0, credits=[{**credit, "remaining_dollars": 0.0}])], NOW, warn_days=5) == []
    lapsing = account(left=0, status="canceled", credits=[{**credit, "expires_at": "2026-11-05T07:59:00Z"}])
    [row] = cc.warnings([lapsing], NOW, warn_days=5)
    assert row["kind"] == "credit-lapse-risk" and row["reasons"] == ["plan lapsed"]
    ending = {"max@example.org": NOW + timedelta(days=2)}
    assert kinds(cc.warnings([account(left=0, credits=[{**credit, "expires_at": "2026-11-05T07:59:00Z"}])],
                             NOW, warn_days=5, plan_ends=ending)) == ["credit-lapse-risk"]
    claimable = {"eligible": True, "claimed": False, "state": "not_claimed"}
    assert kinds(cc.warnings([account(left=0, claim=claimable)], NOW, warn_days=5)) == ["credit-claimable"]
    # Claude Code's own test is eligible and not claimed; an unknown state does not hide it.
    assert kinds(cc.warnings([account(left=0, claim={**claimable, "state": None})], NOW, warn_days=5)) == ["credit-claimable"]
    over = {**claimable, "expires_at": (NOW - timedelta(days=1)).isoformat()}
    assert cc.warnings([account(left=0, claim=over)], NOW, warn_days=5) == []
    assert cc.warnings([account(left=0, claim={**claimable, "claimed": True, "state": "active"})], NOW, warn_days=5) == []


def test_plan_ends_file_is_lenient(tmp_path):
    """C-9.10: a bare date is that whole day; a typo is ignored, not fatal."""
    path = tmp_path / cc.PLAN_ENDS_FILE
    path.write_text(json.dumps({"max@example.org": "2026-10-09", "claude-3": "2026-10-09T12:00:00Z",
                                "bad": "Oct 9", "worse": 7}))
    ends = cc.load_plan_ends(path)
    assert ends == {"max@example.org": datetime(2026, 10, 10, tzinfo=timezone.utc),
                    "claude-3": datetime(2026, 10, 9, 12, tzinfo=timezone.utc)}
    path.write_text("{not json")
    assert cc.load_plan_ends(path) == {}


ACCOUNTS = st.builds(
    lambda left, days, status, remaining, credit_days, claimed: account(
        left=left, ends=(NOW + timedelta(days=days)).isoformat(), status=status,
        credits=[{"key": "iguana_necktie", "label": "c", "remaining_dollars": remaining,
                  "expires_at": (NOW + timedelta(days=credit_days)).isoformat()}],
        claim={"eligible": True, "claimed": claimed, "state": None}),
    st.integers(0, 2), st.floats(-3, 40), st.sampled_from(["active", "past_due", "canceled", None]),
    st.floats(0, 300), st.floats(-3, 40), st.booleans())


@given(st.lists(ACCOUNTS, max_size=4), st.floats(0, 30), st.floats(0, 30))
@settings(max_examples=200, deadline=None)
def test_warnings_monotone_in_horizon(rows, a, b):
    """C-9.10 invariant: a longer warning horizon never drops a warning a shorter one raised."""
    for index, row in enumerate(rows):
        row["login"] = f"login-{index}"
    short, long = sorted((a, b))
    keys = lambda days: {w["key"] for w in cc.warnings(rows, NOW, warn_days=days)}
    assert keys(short) <= keys(long)


@given(ACCOUNTS, st.floats(0, 10), st.floats(0, 20))
@settings(max_examples=200, deadline=None)
def test_expiring_card_keeps_warning_until_it_ends(row, warn, step):
    """C-9.10 invariant: once an unused card warns, it warns at every later instant before its end."""
    later = NOW + timedelta(days=step)
    ends = cc.parse_time(row["cards"]["grants"][0]["ends_at"])
    first = {w["key"] for w in cc.warnings([row], NOW, warn_days=warn) if w["kind"] == "card-expiring"}
    second = {w["key"] for w in cc.warnings([row], later, warn_days=warn) if w["kind"] == "card-expiring"}
    if later < ends:
        assert first <= second


# --- the sensor --------------------------------------------------------------------


class Wire:
    """A fake opener: one queue of answers per URL; every request kept for inspection."""

    def __init__(self, answers=None):
        self.answers = {url: list(rows) for url, rows in (answers or {}).items()}
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        queue = self.answers.get(request.full_url) or [(200, {}, None)]
        status, body, retry = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(status, Exception):
            raise status
        return status, json.dumps(body).encode(), retry


def healthy():
    return {cc.PROFILE_URL: [(200, fixture("profile_active"), None)],
            cc.CARDS_USAGE_URL: [(200, fixture("usage_unused_card_at_limit"), None)],
            cc.CLOUD_CREDIT_STATUS_URL: [(200, fixture("promo_cloud_credit_active"), None)]}


class Login:
    """The CLI's credential store for one folder: a heal renews it when `renews`."""

    def __init__(self, *, expires_in_s=3600, renews=True, present=True, clock=lambda: NOW):
        self.expires_ms = (clock().timestamp() + expires_in_s) * 1000
        self.renews, self.present, self.heals, self.clock = renews, present, [], clock

    def read(self, home):
        if not self.present:
            return None
        return {"accessToken": "tok-secret", "expiresAt": self.expires_ms}

    def heal(self, home):
        self.heals.append(home.name)
        if self.renews:
            self.expires_ms = (self.clock().timestamp() + 8 * 3600) * 1000
        # The CLI's own words when a login's refresh token is dead (observed 2026-10-05).
        return (0, "", "") if self.renews else (
            1, "", "Failed to authenticate: OAuth session expired and could not be refreshed")


def sensor(wire, login, *, now=lambda: NOW):
    return cc.Sensor(login_reader=login.read, heal=login.heal, opener=wire, now=now)


def test_read_ok_sends_three_gets_with_subfleets_own_agent(tmp_path):
    """C-9.10 (D-CARDS-UA1): profile, cards and claim, each a GET with Subfleet's own User-Agent,
    exactly; nothing else."""
    wire, login = Wire(healthy()), Login()
    row = sensor(wire, login).read(tmp_path / "max@example.org", allow_heal=True)
    assert row["status"] == "ok" and row["identity"].endswith("0000000000aa")
    assert [r.full_url for r in wire.requests] == [cc.PROFILE_URL, cc.CARDS_USAGE_URL, cc.CLOUD_CREDIT_STATUS_URL]
    assert all(r.get_method() == "GET" for r in wire.requests)
    assert [r.get_header("User-agent") for r in wire.requests] == [cc.USER_AGENT] * 3
    assert cc.USER_AGENT == f"subfleet/{SUBFLEET_VERSION} (claude-cards sensor)"
    assert wire.requests[2].get_header("X-organization-uuid") == "00000000-0000-4000-8000-0000000000aa"
    assert row["cards"]["grants"][0]["resets_left"] == 1
    assert row["credits"][0]["remaining_dollars"] == 250.0 and row["cloud_credit_claim"]["state"] == "active"
    assert login.heals == [] and "tok-secret" not in json.dumps(row)


def test_expired_login_heals_once_then_reads(tmp_path):
    """C-9.10, C-23.47: one turn renews an expired login; the read follows; the heal is recorded."""
    wire, login = Wire(healthy()), Login(expires_in_s=-60)
    row = sensor(wire, login).read(tmp_path / "a", allow_heal=True)
    assert login.heals == ["a"] and row["status"] == "ok" and row["healed"] is True
    assert row["heal"]["refreshed"] is True and row["login_expires_ms"] == login.expires_ms


def test_dead_login_is_not_healed_again_until_it_changes(tmp_path):
    """C-9.10: a login the CLI says it cannot renew costs one turn, not one per cycle or per day;
    a new sign-in (a changed expiresAt) reopens it."""
    wire, login = Wire(healthy()), Login(expires_in_s=-60, renews=False)
    first = sensor(wire, login).read(tmp_path / "a", allow_heal=True)
    assert first["status"] == "login-dead" and wire.requests == [] and first["heal"]["transient"] is False
    again = sensor(wire, login, now=lambda: NOW + timedelta(days=3)).read(tmp_path / "a", allow_heal=True, previous=first)
    assert again["status"] == "login-dead" and login.heals == ["a"]
    login.expires_ms -= 1000          # signed in again: the stored login changed
    sensor(wire, login, now=lambda: NOW + timedelta(days=3, hours=1)).read(tmp_path / "a", allow_heal=True, previous=again)
    assert login.heals == ["a", "a"]


@pytest.mark.parametrize("rc,out", [(124, ""), (127, ""), (130, ""), (1, "network unreachable")])
def test_heal_that_never_reached_the_login_is_retried(tmp_path, rc, out):
    """C-9.10: a timeout, a missing CLI, a stop or an unexplained failure is not a dead login:
    it is `unavailable`, says no "sign in again", and is tried again after the heal interval."""
    login = Login(expires_in_s=-60, renews=False)
    login.heal = lambda home: (login.heals.append(home.name), (rc, out, ""))[1]
    wire = Wire(healthy())
    first = sensor(wire, login).read(tmp_path / "a", allow_heal=True, heal_after_s=3600)
    assert first["status"] == "unavailable" and first["heal"]["transient"] is True
    soon = sensor(wire, login, now=lambda: NOW + timedelta(minutes=30)).read(
        tmp_path / "a", allow_heal=True, previous=first, heal_after_s=3600)
    assert soon["status"] == "unavailable" and "next heal after 2026-10-05T16:30:00Z" in soon["detail"]
    later = sensor(wire, login, now=lambda: NOW + timedelta(minutes=61)).read(
        tmp_path / "a", allow_heal=True, previous=soon, heal_after_s=3600)
    assert len(login.heals) == 2 and later["status"] == "unavailable"


def test_renewed_login_that_expires_again_is_healed_again(tmp_path):
    """C-9.10: after a heal that worked, the next expiry is healed again once the interval has
    passed; inside it the detail says so instead of claiming the heal failed."""
    clock = {"now": NOW}
    login = Login(expires_in_s=-60, clock=lambda: clock["now"])
    wire = Wire(healthy())
    read = lambda prev: sensor(wire, login, now=lambda: clock["now"]).read(
        tmp_path / "a", allow_heal=True, previous=prev, heal_after_s=3600)
    first = read(None)
    assert first["status"] == "ok" and login.heals == ["a"]
    clock["now"] = NOW + timedelta(hours=9)                       # the renewed token has expired
    second = read(first)
    assert second["status"] == "ok" and login.heals == ["a", "a"]
    login.expires_ms = (clock["now"].timestamp() - 60) * 1000    # expires again at once
    clock["now"] += timedelta(minutes=10)
    third = read(second)
    assert third["status"] == "login-expired" and "did not renew" not in third["detail"]
    assert "expired again since the heal" in third["detail"] and login.heals == ["a", "a"]


def test_clock_stepping_back_withholds_a_heal(tmp_path):
    """C-9.10: a clock that steps back before the last heal opens no guard."""
    login = Login(expires_in_s=-60, renews=False)
    login.heal = lambda home: (login.heals.append(home.name), (124, "", ""))[1]
    first = sensor(Wire(healthy()), login).read(tmp_path / "a", allow_heal=True, heal_after_s=3600)
    login.expires_ms = (NOW - timedelta(hours=3)).timestamp() * 1000     # expired on the stepped-back clock too
    back = sensor(Wire(healthy()), login, now=lambda: NOW - timedelta(hours=2)).read(
        tmp_path / "a", allow_heal=True, previous=first, heal_after_s=3600)
    assert back["status"] == "unavailable" and login.heals == ["a"]


def test_no_turn_when_heal_not_allowed(tmp_path):
    """C-9.10: an expired login on an account that may not be spent on is reported, not healed, not read."""
    wire, login = Wire(healthy()), Login(expires_in_s=-60)
    row = sensor(wire, login).read(tmp_path / "a", allow_heal=False)
    assert row["status"] == "login-expired" and login.heals == [] and wire.requests == []


def test_rate_limit_waits_out_retry_after(tmp_path):
    """C-9.9, C-9.10: a 429 is waited out (at least an hour) before that login is asked again."""
    answers = healthy()
    answers[cc.CARDS_USAGE_URL] = [(urllib.error.HTTPError(cc.CARDS_USAGE_URL, 429, "busy", {"Retry-After": "120"}, None), None, None)]
    wire, login = Wire(answers), Login()
    first = sensor(wire, login).read(tmp_path / "a", allow_heal=True)
    assert first["status"] == "rate-limited" and first["retry_after_until"] == "2026-10-05T16:30:00Z"
    count = len(wire.requests)
    second = sensor(wire, login, now=lambda: NOW + timedelta(minutes=30)).read(tmp_path / "a", allow_heal=True, previous=first)
    assert second["status"] == "rate-limited" and len(wire.requests) == count


def test_lapsed_account_reads_no_usage(tmp_path):
    """C-9.10: a free, canceled account has no cards to read; the profile says so and nothing more is asked."""
    wire, login = Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}), Login()
    row = sensor(wire, login).read(tmp_path / "a", allow_heal=True)
    assert row["status"] == "lapsed" and row["cards"] is None
    assert [r.full_url for r in wire.requests] == [cc.PROFILE_URL]


def test_failed_read_keeps_last_good_cards(tmp_path):
    """C-9.10: a usage read that fails keeps what the last good read saw, with its time, and says why."""
    good = sensor(Wire(healthy()), Login()).read(tmp_path / "a", allow_heal=True)
    answers = healthy()
    answers[cc.CARDS_USAGE_URL] = [(OSError("down"), None, None)]
    later = sensor(Wire(answers), Login(), now=lambda: NOW + timedelta(hours=6)).read(tmp_path / "a", allow_heal=True, previous=good)
    assert later["status"] == "unavailable" and later["cards"] == good["cards"] and later["read_at"] == good["read_at"]


def test_failed_claim_read_keeps_last_claim(tmp_path):
    """C-9.10: a claim-status read that fails keeps the claim status the last read saw."""
    good = sensor(Wire(healthy()), Login()).read(tmp_path / "a", allow_heal=True)
    answers = healthy()
    answers[cc.CLOUD_CREDIT_STATUS_URL] = [(urllib.error.HTTPError(cc.CLOUD_CREDIT_STATUS_URL, 503, "x", {}, None), None, None)]
    later = sensor(Wire(answers), Login(), now=lambda: NOW + timedelta(hours=6)).read(tmp_path / "a", allow_heal=True, previous=good)
    assert later["status"] == "ok" and later["cloud_credit_claim"] == good["cloud_credit_claim"]


def test_http_client_errors_are_a_failed_read(tmp_path):
    """C-9.10: a truncated or garbled response (`http.client` errors are not OSError) is a failed
    read that keeps the last good snapshot, never an exception that loses a heal record."""
    import http.client
    good = sensor(Wire(healthy()), Login()).read(tmp_path / "a", allow_heal=True)
    answers = healthy()
    answers[cc.CARDS_USAGE_URL] = [(http.client.IncompleteRead(b"{"), None, None)]
    login = Login(expires_in_s=-60)
    later = sensor(Wire(answers), login, now=lambda: NOW + timedelta(hours=6)).read(tmp_path / "a", allow_heal=True, previous=good)
    assert later["status"] == "unavailable" and later["cards"] == good["cards"] and later["healed"] is True


def test_no_login_and_no_scope(tmp_path):
    """C-9.10: a folder with no login, and a token the profile refuses, each say so."""
    wire = Wire(healthy())
    assert sensor(wire, Login(present=False)).read(tmp_path / "a", allow_heal=True)["status"] == "no-login"
    wire = Wire({cc.PROFILE_URL: [(urllib.error.HTTPError(cc.PROFILE_URL, 403, "no", {}, None), None, None)]})
    assert sensor(wire, Login()).read(tmp_path / "a", allow_heal=True)["status"] == "no-scope"


STATUSES = st.sampled_from([200, 401, 403, 404, 429, 500, "neterr"])


@given(codes=st.tuples(STATUSES, STATUSES, STATUSES), allow_heal=st.booleans(),
       expires_in_s=st.integers(-7200, 7200), renews=st.booleans(), slow_s=st.just(0.))
@example(codes=(200, 200, 200), allow_heal=True, expires_in_s=-60, renews=True, slow_s=.3)   # a loaded runner
@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_sensor_is_read_only(tmp_path, codes, allow_heal, expires_in_s, renews, slow_s):
    """C-9.10 invariant: whatever the server answers, every request is a GET to a known read
    endpoint, no claim or reset URL is ever asked, and at most one heal turn is spent per read.
    Without a deadline: the property is not about time, and on Hypothesis's default 200 ms a loaded
    runner failed it (`DeadlineExceeded`, the first review of #133). The `slow_s` example is that
    runner: its first answer takes 0.3 s."""
    bodies = {cc.PROFILE_URL: fixture("profile_active"), cc.CARDS_USAGE_URL: fixture("usage_used_card"),
              cc.CLOUD_CREDIT_STATUS_URL: fixture("promo_cloud_credit_active")}
    answers = {}
    for url, code in zip((cc.PROFILE_URL, cc.CARDS_USAGE_URL, cc.CLOUD_CREDIT_STATUS_URL), codes):
        if code == "neterr":
            answers[url] = [(OSError("x"), None, None)]
        elif code == 200:
            answers[url] = [(200, bodies[url], None)]
        else:
            answers[url] = [(urllib.error.HTTPError(url, code, "x", {"Retry-After": "5"}, None), None, None)]
    wire, login = Wire(answers), Login(expires_in_s=expires_in_s, renews=renews)
    slow = (lambda request, timeout: (time.sleep(slow_s if not wire.requests else 0), wire(request, timeout))[1])
    row = sensor(slow, login).read(tmp_path / "a", allow_heal=allow_heal)
    assert row["status"] in cc.STATUSES
    assert all(r.get_method() == "GET" and r.full_url in GOOD_URLS for r in wire.requests)
    assert not any("reset_rate_limits" in r.full_url or "claim" in r.full_url for r in wire.requests)
    assert len(login.heals) <= (1 if allow_heal else 0)
    assert "tok-secret" not in json.dumps(row)


def test_module_never_names_a_claim_endpoint_as_a_url():
    """C-9.10: the only URLs the module can reach are the three reads."""
    urls = {value for name, value in vars(cc).items() if name.endswith("_URL")}
    assert urls == GOOD_URLS


# --- one pass over every login -------------------------------------------------------


LANES = [
    {"lane_id": "claude-2", "identity": None, "label": "max@pe.example", "account_key": "claude:max@pe.example", "held": True},
    {"lane_id": "claude-11", "identity": None, "label": "max@ax.example", "account_key": "claude:max@ax.example", "held": False},
    {"lane_id": "claude-18", "identity": None, "label": "max@ax.example", "account_key": "claude:max@ax.example", "held": False},
    {"lane_id": "claude-30", "identity": "00000000-0000-4000-8000-000000000001:00000000-0000-4000-8000-0000000000aa",
     "label": "renamed@example", "account_key": "claude:renamed@example", "held": False},
]


class Many:
    """Logins by folder name, each with its own `Login`."""

    def __init__(self, logins):
        self.logins = logins

    def read(self, home):
        return self.logins[home.name].read(home)

    def heal(self, home):
        return self.logins[home.name].heal(home)


def test_refresh_binds_heals_and_holds(tmp_path):
    """C-9.10, C-10.6: bind by identity when a lane recorded one, else by exact name; never spend a turn
    under an operator hold or on a login that backs no lane."""
    names = ["max@pe.example", "max@ax.example", "max@pe.example+team", "fresh@example"]
    logins = {name: Login(expires_in_s=-60) for name in names[:3]}
    logins["fresh@example"] = Login()
    many = Many(logins)
    sense = cc.Sensor(login_reader=many.read, heal=many.heal, opener=Wire(healthy()), now=lambda: NOW)
    snap = cc.refresh(sense, logins=[tmp_path / name for name in names], lanes=LANES, previous=None,
                      heal=True, heal_after_s=43200)
    rows = {row["login"]: row for row in snap["accounts"]}
    assert rows["max@pe.example"]["status"] == "held" and logins["max@pe.example"].heals == []
    assert rows["max@pe.example"]["lanes"] == ["claude-2"] and rows["max@pe.example"]["lanes_by"] == "label"
    assert logins["max@ax.example"].heals == ["max@ax.example"]
    assert rows["max@pe.example+team"]["status"] == "login-expired" and logins["max@pe.example+team"].heals == []
    assert rows["max@pe.example+team"]["lanes"] == []
    # `fresh@example` reads the fixture profile, whose identity claude-30 recorded.
    assert rows["fresh@example"]["lanes"] == ["claude-30"] and rows["fresh@example"]["lanes_by"] == "identity"
    # After its read, max@ax.example's identity is claude-30's; the lanes that recorded no identity
    # stay bound by name beside it, so their holds and declared ends still apply.
    assert rows["max@ax.example"]["lanes"] == ["claude-11", "claude-18", "claude-30"]
    assert rows["max@ax.example"]["lanes_by"] == "identity+label"


def test_a_held_same_named_lane_still_holds_once_identity_is_known(tmp_path):
    """C-9.10: a lane with no recorded identity, bound by name and held, keeps its hold over the
    login after the login's identity is known and matches another lane."""
    lanes = [{"lane_id": "claude-30", "identity": "00000000-0000-4000-8000-000000000001:00000000-0000-4000-8000-0000000000aa",
              "label": "x", "account_key": "claude:x", "held": False},
             {"lane_id": "claude-31", "identity": None, "label": "who@example", "account_key": "claude:who@example",
              "held": True}]
    previous = {"version": 1, "accounts": [{"login": "who@example", "status": "ok", "lanes": [],
                                            "identity": lanes[0]["identity"]}]}
    login = Login(expires_in_s=-60)
    snap = cc.refresh(cc.Sensor(login_reader=login.read, heal=login.heal, opener=Wire(healthy()),
                                now=lambda: NOW),
                      logins=[tmp_path / "who@example"], lanes=lanes, previous=previous, heal=True, heal_after_s=1)
    [row] = snap["accounts"]
    assert row["status"] == "held" and login.heals == [] and row["lanes"] == ["claude-30", "claude-31"]


def test_identity_lane_login_first_seen_expired_can_heal_and_bind(tmp_path):
    """C-9.10: a login first seen with an expired token, whose lane recorded an identity, is
    matched by name for the heal, then bound by the identity its profile returns."""
    lanes = [{"lane_id": "claude-30", "identity": "00000000-0000-4000-8000-000000000001:00000000-0000-4000-8000-0000000000aa",
              "label": "who@example", "account_key": "claude:x", "held": False}]
    login = Login(expires_in_s=-60)
    snap = cc.refresh(cc.Sensor(login_reader=login.read, heal=login.heal, opener=Wire(healthy()),
                                now=lambda: NOW),
                      logins=[tmp_path / "who@example"], lanes=lanes, previous=None, heal=True, heal_after_s=1)
    [row] = snap["accounts"]
    assert login.heals == ["who@example"] and row["lanes"] == ["claude-30"] and row["lanes_by"] == "identity"


def test_a_login_that_raises_does_not_stop_the_pass(tmp_path):
    """C-9.10: a login whose read raises keeps its last snapshot; the others are read."""
    class Bad(Login):
        def read(self, home):
            if home.name == "bad":
                raise RuntimeError("boom")
            return super().read(home)
    previous = {"version": 1, "accounts": [{"login": "bad", "status": "ok", "cards": {"grants": []}, "lanes": []}]}
    snap = cc.refresh(cc.Sensor(login_reader=Bad().read, heal=None, opener=Wire(healthy()),
                                now=lambda: NOW),
                      logins=[tmp_path / "bad", tmp_path / "good"], lanes=[], previous=previous, heal=False, heal_after_s=1)
    rows = {row["login"]: row for row in snap["accounts"]}
    assert rows["bad"]["status"] == "unavailable" and rows["bad"]["cards"] == {"grants": []}
    assert rows["good"]["status"] == "ok"


def test_settled_login_is_not_read_again_within_a_day(tmp_path):
    """C-9.10: a lapsed or dead login is read at most daily unless its stored login changes."""
    wire = Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]})
    login = Login(expires_in_s=30 * 86400)
    sense = lambda when: cc.Sensor(login_reader=login.read, heal=login.heal, opener=wire, now=lambda: when)
    first = cc.refresh(sense(NOW), logins=[tmp_path / "a"], lanes=[], previous=None, heal=True, heal_after_s=1)
    count = len(wire.requests)
    cc.refresh(sense(NOW + timedelta(hours=6)), logins=[tmp_path / "a"], lanes=[], previous=first, heal=True, heal_after_s=1)
    assert len(wire.requests) == count
    cc.refresh(sense(NOW + timedelta(hours=25)), logins=[tmp_path / "a"], lanes=[], previous=first, heal=True, heal_after_s=1)
    assert len(wire.requests) == count + 1


def test_stopped_pass_keeps_unread_logins(tmp_path):
    """C-9.10: a pass stopped part way keeps the last snapshot of every login it did not reach."""
    previous = {"version": 1, "accounts": [{"login": "b", "status": "ok", "cards": {"grants": []}}]}
    wire = Wire(healthy())
    sense = cc.Sensor(login_reader=Login().read, heal=None, opener=wire, now=lambda: NOW)
    snap = cc.refresh(sense, logins=[tmp_path / "a", tmp_path / "b"], lanes=[], previous=previous,
                      heal=False, heal_after_s=1, stop=lambda: len(wire.requests) >= 3)   # after a's read
    assert [row["login"] for row in snap["accounts"]] == ["a", "b"] and snap["accounts"][1]["status"] == "ok"


def test_lapse_records_lost_cards_and_credits_once(tmp_path):
    """C-9.10: the read that first sees a lapse records what the last good read held (an unused card,
    money on a credit), one entry each, alerts once per item, and records nothing again."""
    login = Login(expires_in_s=30 * 86400)
    good = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(healthy()), now=lambda: NOW),
                      logins=[tmp_path / "a"], lanes=[], previous=None, heal=False, heal_after_s=1)
    lapsed_wire = Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]})
    later = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=lapsed_wire,
                                 now=lambda: NOW + timedelta(days=1)),
                       logins=[tmp_path / "a"], lanes=[], previous=good, heal=False, heal_after_s=1)
    lost = later["accounts"][0]["lost"]
    assert [(item.get("grant") or item.get("credit"), item["reason"]) for item in lost] == [
        (CARD, "lapse"), ("iguana_necktie", "lapse")]
    shown = cc.view(later, NOW + timedelta(days=1), warn_days=5)
    assert kinds(shown["warnings"]) == ["card-lost", "credit-lost"]
    again = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=lapsed_wire,
                                 now=lambda: NOW + timedelta(days=3)),
                       logins=[tmp_path / "a"], lanes=[], previous=later, heal=False, heal_after_s=1)
    assert again["accounts"][0]["lost"] == lost
    assert cc.view(again, NOW + timedelta(days=7), warn_days=5)["warnings"] == []


def test_card_unused_at_its_end_is_lost_and_a_used_one_is_not(tmp_path):
    """C-9.10: an `ok` read after a card's end that still shows it unused records it lost; one that
    shows it used does not."""
    login = Login(expires_in_s=60 * 86400)
    good = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(healthy()), now=lambda: NOW),
                      logins=[tmp_path / "a"], lanes=[], previous=None, heal=False, heal_after_s=1)
    after_end = NOW + timedelta(days=18)                            # the card ends 2026-10-22T16:00Z
    expired = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(healthy()),
                                   now=lambda: after_end),
                         logins=[tmp_path / "a"], lanes=[], previous=good, heal=False, heal_after_s=1)
    assert expired["accounts"][0]["lost"] == [{"grant": CARD, "at": cc.iso_utc(after_end), "reason": "expired"}]
    used = healthy()
    used[cc.CARDS_USAGE_URL] = [(200, fixture("usage_used_card"), None)]
    spent = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(used), now=lambda: after_end),
                       logins=[tmp_path / "a"], lanes=[], previous=good, heal=False, heal_after_s=1)
    assert "lost" not in spent["accounts"][0]


def test_an_end_with_a_fraction_of_a_second_does_not_pass_early(tmp_path):
    """C-9.10 (#383 review): the file keeps whole seconds, so an end is rounded up. A card listed in the
    second it ends, but before it ends, isn't lost; the next read that still lists it records it."""
    login, end = Login(expires_in_s=60 * 86400), NOW + timedelta(days=2)
    payload = fixture("usage_unused_card_at_limit")
    payload["cedar_ember"]["grants"][0]["ends_at"] = (end + timedelta(milliseconds=900)).isoformat()

    def read(when, previous):
        wire = {**healthy(), cc.CARDS_USAGE_URL: [(200, payload, None)]}
        return cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(wire), now=lambda: when),
                          logins=[tmp_path / "a"], lanes=[], previous=previous, heal=False, heal_after_s=1)

    before = read(end + timedelta(milliseconds=100), read(NOW, None))
    assert before["accounts"][0]["cards"]["grants"][0]["ends_at"] == cc.iso_utc(end + timedelta(seconds=1))
    assert "lost" not in before["accounts"][0]
    after = read(end + timedelta(seconds=1), before)
    assert after["accounts"][0]["lost"] == [
        {"grant": CARD, "at": cc.iso_utc(end + timedelta(seconds=1)), "reason": "expired"}]


@pytest.mark.parametrize("text, kept", [
    ("2026-12-10T16:20:00Z", "2026-12-10T16:20:00Z"),
    ("2026-12-10T16:20:00.000001Z", "2026-12-10T16:20:01Z"),
    ("2026-12-31T23:59:59.5Z", "2027-01-01T00:00:00Z"),
    ("2026-12-10T16:20:00", None),
    (None, None),
])
def test_an_end_is_kept_rounded_up(text, kept):
    """C-9.10: whole seconds stay as they are; a naive or missing end stays unknown."""
    assert cc.parse_grant({"id": "x", "resets_left": 1, "ends_at": text})["ends_at"] == kept


def test_a_stale_snapshot_never_asserts_a_loss_or_repeats_one(tmp_path):
    """C-9.10: an account no read can see (here: expired, no lane, no heal) is never said to have lost
    a card or credit at its end, however long it stays stale; and once a loss is recorded, two
    things ending on different days are each told once, never again."""
    login = Login(expires_in_s=3600)
    good = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(healthy()), now=lambda: NOW),
                      logins=[tmp_path / "a"], lanes=[], previous=None, heal=False, heal_after_s=1)
    snap, alerts = good, set()
    for step in range(0, 45 * 4):                                   # 45 days of 6-hourly passes
        when = NOW + timedelta(hours=6 * (step + 1))
        snap = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=Wire(healthy()),
                                    now=lambda: when),
                          logins=[tmp_path / "a"], lanes=[], previous=snap, heal=False, heal_after_s=1)
        assert snap["accounts"][0]["status"] == "login-expired"
        alerts |= {row["key"] for row in cc.view(snap, when, warn_days=5)["warnings"] if row["kind"].endswith("-lost")}
    assert "lost" not in snap["accounts"][0] and alerts == set()
    # Fresh reads after each end: one card-lost and one credit-lost, each told once.
    login.expires_ms = (NOW + timedelta(days=90)).timestamp() * 1000
    gone = healthy()
    gone[cc.CARDS_USAGE_URL] = [(200, {**fixture("usage_unused_card_at_limit"), "iguana_necktie": None}, None)]
    snap, keys = good, []
    for when in (NOW + timedelta(days=18), NOW + timedelta(days=32), NOW + timedelta(days=33), NOW + timedelta(days=40)):
        opener = Wire(gone if when > NOW + timedelta(days=30) else healthy())
        snap = cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=opener, now=lambda: when),
                          logins=[tmp_path / "a"], lanes=[], previous=snap, heal=False, heal_after_s=1)
        keys += [row["key"] for row in cc.view(snap, when, warn_days=5)["warnings"] if row["kind"].endswith("-lost")]
    assert sorted(set(keys)) == ["a:credit-lost:iguana_necktie", "a:lost:" + CARD]
    assert [item.get("grant") or item.get("credit") for item in snap["accounts"][0]["lost"]] == [CARD, "iguana_necktie"]


def test_stopped_pass_reports_no_heal(tmp_path):
    """C-9.10: a login a stopped pass did not reach is not reported as healed in that pass."""
    previous = {"version": 1, "accounts": [{"login": "a", "status": "ok", "healed": True, "lanes": []}]}
    snap = cc.refresh(cc.Sensor(login_reader=Login().read, heal=None, opener=Wire(healthy()),
                                now=lambda: NOW),
                      logins=[tmp_path / "a"], lanes=[], previous=previous, heal=False, heal_after_s=1, stop=lambda: True)
    assert snap["accounts"][0]["healed"] is False


def test_heal_is_checkpointed_before_the_next_login(tmp_path):
    """C-9.10: after a heal the snapshot is written before the next login is read, so a pass that dies
    later cannot spend the same turn again."""
    logins = {"a": Login(expires_in_s=-60), "b": Login()}
    many = Many(logins)
    written = []
    cc.refresh(cc.Sensor(login_reader=many.read, heal=many.heal, opener=Wire(healthy()), now=lambda: NOW),
               logins=[tmp_path / "a", tmp_path / "b"],
               lanes=[{"lane_id": "claude-1", "identity": None, "label": "a", "account_key": "claude:a", "held": False}],
               previous=None, heal=True, heal_after_s=1, checkpoint=written.append)
    assert len(written) == 1 and [row["login"] for row in written[0]["accounts"]] == ["a"]
    assert written[0]["accounts"][0]["heal"]["refreshed"] is True


def test_claim_status_goes_stale(tmp_path):
    """C-9.10: a claim status not read for two days no longer says claimable."""
    claim = {"eligible": True, "claimed": False, "state": "not_claimed", "checked_at": cc.iso_utc(NOW)}
    assert cc.claimable(claim, NOW + timedelta(days=1))
    assert not cc.claimable(claim, NOW + timedelta(days=3))
    assert not cc.claimable({**claim, "state": "expired"}, NOW)


def test_snapshot_is_private(tmp_path):
    """C-8.1, C-9.10: the snapshot is published mode 0600 by temp, fsync and rename."""
    path = tmp_path / cc.SNAPSHOT_FILE
    cc.write_snapshot(path, {"version": 1, "accounts": []})
    assert (path.stat().st_mode & 0o777) == 0o600 and cc.read_snapshot(path) == {"version": 1, "accounts": []}


def test_snapshot_round_trip_and_view(tmp_path):
    """C-9.10: what is written is what is read back; the view counts unused cards and names warnings."""
    snap = cc.refresh(cc.Sensor(login_reader=Login().read, heal=None, opener=Wire(healthy()),
                                now=lambda: NOW),
                      logins=[tmp_path / "max@ax.example"], lanes=LANES, previous=None, heal=False, heal_after_s=1)
    path = tmp_path / cc.SNAPSHOT_FILE
    cc.write_snapshot(path, snap)
    assert cc.read_snapshot(path) == json.loads(json.dumps(snap))
    shown = cc.view(cc.read_snapshot(path), datetime(2026, 10, 18, tzinfo=timezone.utc), warn_days=5)
    assert shown["accounts"][0]["unused_cards"] == 1
    assert kinds(shown["warnings"]) == ["card-expiring"]
    path.write_text('{"version": 99}')
    assert cc.read_snapshot(path) == {}


def test_default_opener_is_the_adapters_network_seam(tmp_path, monkeypatch):
    """C-9.10: with no opener injected the sensor goes through `adapters.claude._urlopen`, the one
    seam the suite's `no_network` fixture replaces, so no test can reach Anthropic by accident."""
    from subfleet.adapters import claude as adapter
    seen = []

    def opener(request, timeout):
        seen.append(request.full_url)
        return 200, json.dumps(fixture("profile_lapsed")).encode()
    monkeypatch.setattr(adapter, "_urlopen", opener)
    row = cc.Sensor(login_reader=Login().read, heal=None, now=lambda: NOW).read(tmp_path / "a", allow_heal=False)
    assert seen == [cc.PROFILE_URL] and row["status"] == "lapsed"


# --- the heal turn (C-23.47) -----------------------------------------------------------


def test_heal_turn_argv_environment_and_session(tmp_path, monkeypatch):
    """C-9.10, C-23.47: one Haiku turn under the login's folder, no MCP server, its own process
    group, and no inherited credential that could answer instead of the login."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "leaked-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leaked-key")
    seen = {}

    class Child:
        pid, returncode = 4242, 0

        def __init__(self, argv, **kwargs):
            seen.update(argv=argv, **kwargs)

        def communicate(self, timeout=None):
            return "ok", ""
    import signal
    kills = []           # the fake pid is no process of the test's; nothing is signalled for real
    monkeypatch.setattr(cc, "_kill_group", lambda pid, sig=signal.SIGKILL: kills.append((pid, sig)))
    rc, out, _err = cc.heal_turn(tmp_path / "max@example.org", claude_bin="claude", model="claude-haiku-5-5",
                                 prompt="Reply with exactly: ok", popen=Child)
    assert (rc, out) == (0, "ok") and kills == [(4242, signal.SIGKILL)]
    assert seen["argv"] == ["claude", "-p", "Reply with exactly: ok", "--model", "claude-haiku-5-5",
                            "--max-turns", "1", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                            "--settings", '{"env":{"CLAUDE_CODE_RETRY_WATCHDOG":"0"}}']    # d1031
    assert seen["start_new_session"] is True and seen["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max@example.org")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"] and "ANTHROPIC_API_KEY" not in seen["env"]
    assert seen["cwd"] != str(tmp_path) and seen["stdin"] is not None
    assert (seen["text"], seen["encoding"], seen["errors"]) == (True, "utf-8", "replace")


def test_heal_turn_missing_cli_is_127(tmp_path):
    """C-23.47: a CLI that cannot start is reported, not raised."""
    def refuse(*args, **kwargs):
        raise FileNotFoundError("claude")
    assert cc.heal_turn(tmp_path, model="m", prompt="p", popen=refuse)[0] == 127


def test_heal_turn_timeout_kills_the_whole_group(tmp_path):
    """C-23.47: a heal that outlives its deadline is killed with every process it started."""
    import os
    import time as clock
    marker = tmp_path / "grandchild.pid"
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {marker}\nsleep 60\n")
    fake.chmod(0o755)
    started = clock.monotonic()
    rc, _out, err = cc.heal_turn(tmp_path / "home", claude_bin=str(fake), model="m", prompt="p", timeout=1)
    assert rc == 124 and "timed out" in err and clock.monotonic() - started < 30
    grandchild = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        clock.sleep(.1)
    else:
        pytest.fail("the heal's background child outlived the group kill")


def test_heal_turn_stops_when_the_daemon_stops(tmp_path):
    """C-9.10, C-5.8a: a heal in flight when the daemon stops is killed within a second or two,
    so a stop never waits out the heal's 120 s."""
    import threading
    import time as clock
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\nsleep 60\n")
    fake.chmod(0o755)
    cancel = threading.Event()
    threading.Timer(.5, cancel.set).start()
    started = clock.monotonic()
    rc, _out, err = cc.heal_turn(tmp_path / "home", claude_bin=str(fake), model="m", prompt="p", cancel=cancel)
    assert rc == 130 and "stopping" in err and clock.monotonic() - started < 10


def test_heal_turn_leaves_nothing_running_after_a_normal_exit(tmp_path):
    """C-9.10: whatever the turn started in its group is killed when it exits."""
    import os
    import time as clock
    marker = tmp_path / "child.pid"
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\nsleep 60 >/dev/null 2>&1 &\necho $! > {marker}\necho ok\n")
    fake.chmod(0o755)
    rc, out, _err = cc.heal_turn(tmp_path / "home", claude_bin=str(fake), model="m", prompt="p", timeout=30)
    assert rc == 0 and out.strip() == "ok"
    child = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        clock.sleep(.1)
    else:
        pytest.fail("the heal's background child outlived the turn")


# --- review round 3 ------------------------------------------------------------------


def _usage_with(ends=None, credit_resets=None, cedar=None):
    payload = json.loads(json.dumps(fixture("usage_unused_card_at_limit")))
    if ends:
        payload["cedar_ember"]["grants"][0]["ends_at"] = ends
    if credit_resets:
        payload["iguana_necktie"]["resets_at"] = credit_resets
    if cedar is not None:
        payload["cedar_ember"] = cedar
    return payload


def _pass(login, opener, when, previous, tmp_path, **kwargs):
    return cc.refresh(cc.Sensor(login_reader=login.read, heal=None, opener=opener, now=lambda: when),
                      logins=[tmp_path / "a"], lanes=[], previous=previous, heal=False, heal_after_s=1, **kwargs)


def test_a_card_whose_end_moved_later_is_not_lost_until_its_new_end(tmp_path):
    """C-9.10: a card judged by the end the read now gives: still live at its new end is not lost;
    unused past it is."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    moved = healthy()
    moved[cc.CARDS_USAGE_URL] = [(200, _usage_with(ends="2026-10-29T16:00:00Z"), None)]
    later = _pass(login, Wire(moved), NOW + timedelta(days=18), good, tmp_path)
    assert "lost" not in later["accounts"][0]
    past = _pass(login, Wire(moved), NOW + timedelta(days=25), later, tmp_path)
    assert [item["grant"] for item in past["accounts"][0]["lost"]] == [CARD]


def test_a_read_that_lists_no_cards_proves_no_loss(tmp_path):
    """C-9.10: an `ok` read whose cards block is missing or ineligible says nothing about a card."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    for cedar in (None, {"eligible": False, "ineligible_reason": "surface", "grants": []}):
        blind = healthy()
        payload = _usage_with()
        payload.pop("cedar_ember")
        if cedar is not None:
            payload["cedar_ember"] = cedar
        blind[cc.CARDS_USAGE_URL] = [(200, payload, None)]
        later = _pass(login, Wire(blind), NOW + timedelta(days=18), good, tmp_path)
        assert later["accounts"][0]["status"] == "ok" and "lost" not in later["accounts"][0]


def test_another_account_in_the_folder_records_no_loss(tmp_path):
    """C-9.10: a login folder signed into another account starts afresh; the old account's cards and
    credits are neither shown for it nor recorded lost."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    other = json.loads(json.dumps(fixture("profile_lapsed")))
    other["account"]["uuid"], other["organization"]["uuid"] = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    later = _pass(login, Wire({cc.PROFILE_URL: [(200, other, None)]}), NOW + timedelta(days=1), good, tmp_path)
    row = later["accounts"][0]
    assert row["status"] == "lapsed" and "lost" not in row and row["cards"] is None and row["credits"] == []


def test_holds_are_read_again_for_every_login(tmp_path):
    """C-9.10: a hold placed while a pass runs covers the logins read after it."""
    logins = {"a": Login(expires_in_s=-60), "b": Login(expires_in_s=-60)}
    many = Many(logins)
    lanes = [{"lane_id": "claude-1", "identity": None, "label": "a", "account_key": "claude:a", "held": False},
             {"lane_id": "claude-2", "identity": None, "label": "b", "account_key": "claude:b", "held": False}]
    def current():
        if logins["a"].heals:                      # the operator holds b once a has been healed
            lanes[1]["held"] = True
        return lanes
    cc.refresh(cc.Sensor(login_reader=many.read, heal=many.heal, opener=Wire(healthy()), now=lambda: NOW),
               logins=[tmp_path / "a", tmp_path / "b"], lanes=current, previous=None, heal=True, heal_after_s=1)
    assert logins["a"].heals == ["a"] and logins["b"].heals == []


def test_no_heal_starts_once_the_daemon_is_stopping(tmp_path):
    """C-9.10: a heal asked for after a stop began starts no process."""
    import threading
    stopping = threading.Event()
    stopping.set()
    def refuse(*args, **kwargs):
        raise AssertionError("a heal was started during a stop")
    assert cc.heal_turn(tmp_path, model="m", prompt="p", cancel=stopping, popen=refuse)[0] == 130


def test_a_stop_ends_a_read_between_requests(tmp_path):
    """C-9.10: a stop that lands during a read sends no further request."""
    wire = Wire(healthy())
    row = sensor(wire, Login()).read(tmp_path / "a", allow_heal=False, stop=lambda: len(wire.requests) >= 1)
    assert row["status"] == "unavailable" and [r.full_url for r in wire.requests] == [cc.PROFILE_URL]


def test_generic_auth_failure_is_not_a_dead_login(tmp_path):
    """C-9.10: only the CLI saying the login cannot be renewed makes it dead; a bare auth failure is retried."""
    login = Login(expires_in_s=-60, renews=False)
    login.heal = lambda home: (login.heals.append(home.name), (1, "", "Failed to authenticate. API Error: 401"))[1]
    row = sensor(Wire(healthy()), login).read(tmp_path / "a", allow_heal=True)
    assert row["status"] == "unavailable" and row["heal"]["transient"] is True


def test_cloud_credit_expiry_comes_from_the_claim_first(tmp_path):
    """C-9.10: as the claude.ai frontend does, the cloud credit's expiry is the claim status's
    `expires_at`, and the usage block's `resets_at` only when there is none."""
    answers = healthy()
    answers[cc.CARDS_USAGE_URL] = [(200, _usage_with(credit_resets="2026-12-31T00:00:00Z"), None)]
    row = sensor(Wire(answers), Login()).read(tmp_path / "a", allow_heal=False)
    [credit] = row["credits"]
    assert credit["expires_at"] == "2026-11-05T07:59:00Z" and credit["expires_from"] == "claim"


def test_ended_card_is_shown_as_ended_not_usable(tmp_path):
    """C-9.10: a card past its end with a reset left never reads 'usable now'. A read after its end
    that still lists it unused shows it 'ended unused'; with no read since its end, its use is
    unknown (D-CARDS-UA1)."""
    from subfleet import render
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    after = NOW + timedelta(days=18)
    for snapshot, said in ((_pass(login, Wire(healthy()), after, good, tmp_path),
                            "reset card ended unused (opus55-launch-promax-20260921"),
                           (good, f"reset card (opus55-launch-promax-20260921) ended 2026-10-22T16:00:00Z, "
                                  f"use unknown (not read since {cc.iso_utc(NOW)})")):
        shown = cc.view(snapshot, after, warn_days=5)
        text = "\n".join(render.card_lines(shown))
        assert said in text and "usable now" not in text
        compact = "\n".join(render.card_lines(shown, compact=True))
        assert "card used" not in compact


# --- the #132 review's follow-ups --------------------------------------------------


def _blind(cedar):
    """Healthy answers whose usage read carries `cedar` as its cards block, or none at all."""
    answers, payload = healthy(), _usage_with()
    payload.pop("cedar_ember")
    if cedar is not None:
        payload["cedar_ember"] = cedar
    answers[cc.CARDS_USAGE_URL] = [(200, payload, None)]
    return answers


def test_a_read_that_lists_no_cards_keeps_the_last_listed_grants(tmp_path):
    """C-9.10: an `ok` read whose cards block is missing or ineligible keeps the cards the last
    listing read saw, records that read beside them, and goes on warning on what they hold."""
    from subfleet import render, status_json
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    listed = good["accounts"][0]
    when = NOW + timedelta(days=13)          # the card ends 2026-10-22T16:00Z, inside five days
    [plain] = cc.view(good, when, warn_days=5)["warnings"]         # a listed card: no caveat
    assert "unlisted" not in plain and "last listed" not in card_condition(plain, when)["body"]
    for cedar, reason, missing in ((None, None, True),
                                   ({"eligible": False, "ineligible_reason": "surface", "grants": []}, "surface", False)):
        later = _pass(login, Wire(_blind(cedar)), when, good, tmp_path)
        row = later["accounts"][0]
        assert row["status"] == "ok" and row["cards"] == listed["cards"]
        assert row["cards_unlisted"] == {"at": cc.iso_utc(when), "since": cc.iso_utc(when), "ineligible_reason": reason,
                                         "missing": missing, "listed_at": listed["read_at"]}
        shown = cc.view(later, when, warn_days=5)
        assert shown["accounts"][0]["unused_cards"] == 1 and kinds(shown["warnings"]) == ["card-expiring"]
        text = "\n".join(render.card_lines(shown))
        assert "1 unused reset card (opus55-launch-promax-20260921" in text
        # D-CARDS-UA1: `surface` is about the caller, so the cards are not readable here, not "listed none".
        assert (f"cards as listed {listed['read_at']}; the read at {cc.iso_utc(when)} listed none (no cards block)"
                if missing else f"cards as listed {listed['read_at']}; not readable outside Claude Code since "
                                f"{cc.iso_utc(when)} (server: surface)") in text
        assert "nothing held" not in "\n".join(render.card_lines(shown, compact=True))
        [menu] = status_json._cards({"claude_cards": shown})["accounts"]
        assert menu["cards_unlisted"] == row["cards_unlisted"] and menu["cards"][0]["id"] == CARD
        assert menu["cards_readable"] is missing
        [warning] = shown["warnings"]
        assert warning["listed_at"] == listed["read_at"] and warning["key"] == f"{listed['login']}:{CARD}"
        assert warning["unlisted_at"] == cc.iso_utc(when)
        assert (f"This is the card as last listed {listed['read_at']}; the read at {cc.iso_utc(when)} listed "
                f"none (no cards block)" if missing else
                f"This is the card as last listed {listed['read_at']}; the sensor cannot read reset cards outside "
                f"Claude Code (server: surface; read at {cc.iso_utc(when)})") in card_condition(warning, when)["body"]
        # Another read that lists nothing still knows when the cards were last listed, and since when
        # it has had this answer ...
        again = _pass(login, Wire(_blind(cedar)), when + timedelta(hours=6), later, tmp_path)
        assert again["accounts"][0]["cards_unlisted"]["listed_at"] == listed["read_at"]
        assert again["accounts"][0]["cards_unlisted"]["since"] == cc.iso_utc(when)
        again_text = "\n".join(render.card_lines(cc.view(again, when + timedelta(hours=6), warn_days=5)))
        assert missing or (f"since {cc.iso_utc(when)} (server: surface)" in again_text
                           and f"since {cc.iso_utc(when + timedelta(hours=6))}" not in again_text)
        # ... and a read that lists cards again ends the record.
        back = _pass(login, Wire(healthy()), when + timedelta(hours=12), again, tmp_path)
        assert back["accounts"][0]["cards_unlisted"] is None and back["accounts"][0]["cards"] == listed["cards"]


def test_an_ineligible_first_read_is_shown_as_ineligible(tmp_path):
    """C-9.10: with no listing read before it, an ineligible block is what is shown, with its reason;
    a reason about the caller (`surface`, `cli_version`) says the cards are not readable outside
    Claude Code, never that there is no card or that the account is ineligible (D-CARDS-UA1)."""
    from subfleet import render
    for reason, said in (("surface", "reset cards not readable outside Claude Code (server: surface)"),
                         ("cli_version", "reset cards not readable outside Claude Code (server: cli_version)"),
                         ("tier", "no reset card (ineligible: tier)")):
        later = _pass(Login(expires_in_s=90 * 86400), Wire(_blind({"eligible": False, "ineligible_reason": reason,
                                                                   "grants": []})), NOW, None, tmp_path)
        row = later["accounts"][0]
        assert row["cards"]["eligible"] is False and row["cards_unlisted"] is None
        text = "\n".join(render.card_lines(cc.view(later, NOW, warn_days=5)))
        assert said in text
        assert ("ineligible" in text) is (reason == "tier") and ("no reset card" in text) is (reason == "tier")


def test_another_account_never_inherits_the_old_claims_credit_expiry(tmp_path):
    """C-9.10: a folder signed into another account, whose claim-status read fails, dates its cloud
    credit from its own usage block, never from the old account's claim; and keeps none of the old
    account's cards when its own read lists none."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    assert good["accounts"][0]["credits"][0]["expires_at"] == "2026-11-05T07:59:00Z"
    other = json.loads(json.dumps(fixture("profile_active")))
    other["account"]["uuid"], other["organization"]["uuid"] = ("11111111-1111-4111-8111-111111111111",
                                                               "22222222-2222-4222-8222-222222222222")
    answers = {cc.PROFILE_URL: [(200, other, None)],
               cc.CARDS_USAGE_URL: [(200, _usage_with(credit_resets="2026-12-31T00:00:00Z",
                                                       cedar={"eligible": False, "ineligible_reason": "surface"}), None)],
               cc.CLOUD_CREDIT_STATUS_URL: [(urllib.error.HTTPError(cc.CLOUD_CREDIT_STATUS_URL, 503, "x", {}, None),
                                             None, None)]}
    for row in (_pass(login, Wire(answers), NOW + timedelta(hours=6), good, tmp_path)["accounts"][0],
                sensor(Wire(answers), login, now=lambda: NOW + timedelta(hours=6)).read(
                    tmp_path / "a", allow_heal=False, previous=good["accounts"][0])):
        assert row["status"] == "ok" and row["identity"].startswith("11111111")
        [credit] = row["credits"]
        assert credit["expires_at"] == "2026-12-31T00:00:00Z" and "expires_from" not in credit
        assert row["cloud_credit_claim"] is None
        assert row["cards"]["eligible"] is False and row["cards"]["grants"] == [] and not row.get("cards_unlisted")


def test_another_account_whose_usage_read_fails_shows_nothing_of_the_old_one(tmp_path):
    """C-9.10: the folder's new account, its profile read and its usage read failed, shows none of
    the old account's cards, credits or claim status, and no time they were read."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    other = json.loads(json.dumps(fixture("profile_active")))
    other["account"]["uuid"] = "11111111-1111-4111-8111-111111111111"
    row = sensor(Wire({cc.PROFILE_URL: [(200, other, None)], cc.CARDS_USAGE_URL: [(OSError("down"), None, None)]}),
                 login).read(tmp_path / "a", allow_heal=False, previous=good["accounts"][0])
    assert row["status"] == "unavailable" and row["identity"].startswith("11111111")
    assert (row["cards"], row["credits"], row["cloud_credit_claim"], row["read_at"]) == (None, [], None, None)


def test_heal_turn_output_that_is_not_utf8_is_replaced_not_raised(tmp_path):
    """C-9.10: a byte the CLI writes that is not UTF-8 is replaced: the turn's rc and output come
    back, and what the turn left running is killed."""
    import os
    import time as clock
    marker = tmp_path / "child.pid"
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\nsleep 60 >/dev/null 2>&1 &\necho $! > {marker}\n"
                    "printf 'ok \\377\\n'\nprintf 'note \\376\\n' >&2\n")
    fake.chmod(0o755)
    rc, out, err = cc.heal_turn(tmp_path / "home", claude_bin=str(fake), model="m", prompt="p", timeout=30)
    assert (rc, out, err) == (0, "ok �\n", "note �\n")
    child = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        clock.sleep(.1)
    else:
        pytest.fail("the heal's background child outlived the turn")


def test_heal_turn_kills_its_group_however_the_turn_ends(tmp_path, monkeypatch):
    """C-9.10: an error while the turn's output is read still kills the turn's process group."""
    import signal
    kills = []
    monkeypatch.setattr(cc, "_kill_group", lambda pid, sig=signal.SIGKILL: kills.append((pid, sig)))

    class Child:
        pid, returncode = 4243, None

        def __init__(self, argv, **kwargs):
            pass

        def communicate(self, timeout=None):
            raise RuntimeError("the pipe broke")
    with pytest.raises(RuntimeError):
        cc.heal_turn(tmp_path / "home", model="m", prompt="p", popen=Child)
    assert kills == [(4243, signal.SIGKILL)]


@pytest.mark.parametrize(("org", "status", "gone"), [
    ("claude_free", "canceled", True),       # what the five lapsed accounts read (2026-10-05)
    ("claude_free", "active", True),
    ("claude_max", "canceled", True),        # C-9.10: `canceled` alone is `lapsed`
    ("claude_max", "active", False),
    ("claude_max", "past_due", False),       # lapsing, not lapsed: its cards are read and warned on
    ("claude_max", None, False),
    (None, None, False)])
def test_lapsed_is_the_contracts_rule(org, status, gone):
    """C-9.10: "`claude_free` or `canceled` is `lapsed`": either one, each on its own."""
    assert cc.lapsed({"organization_type": org, "subscription_status": status}) is gone


_OTHER = "11111111-1111-4111-8111-111111111111"
_CLAIM_ENDS = {"a": "2026-11-05T07:59:00Z", "b": "2026-11-20T07:59:00Z"}
_USAGE_ENDS = "2026-12-31T00:00:00Z"
_READS = st.lists(st.tuples(st.sampled_from("ab"),
                            st.sampled_from(["unused", "used", "ineligible", "missing", "fails"]),
                            st.booleans()), min_size=1, max_size=8)


def _cedar(kind):
    cedar = json.loads(json.dumps(fixture("usage_unused_card_at_limit")["cedar_ember"]))
    if kind == "used":
        cedar["grants"][0]["resets_left"] = 0
    return {"eligible": False, "ineligible_reason": "surface", "grants": []} if kind == "ineligible" else cedar


@given(_READS)
@example([("a", "unused", True), ("a", "ineligible", True), ("b", "fails", True)])   # a's record, b's failed read
@example([("a", "unused", True), ("b", "unused", False)])                           # b's claim read fails
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_kept_cards_and_claims_never_cross_accounts(tmp_path, reads):
    """C-9.10 invariants over any run of reads, by a model of the rules:
    * the cards shown are the last listing read's for the account the folder now holds, and a read
      that lists none (missing, ineligible, failed) never erases them;
    * `cards_unlisted` is set exactly when an `ok` read listed none while listed cards are kept;
    * the cloud credit's expiry is this account's own claim's, else its usage block's, never another
      account's; nothing is recorded lost while no card or credit has ended."""
    login, snapshot = Login(expires_in_s=90 * 86400), None
    who = cards = claim_ends = credit_ends = None
    unlisted = False
    for step, (account_id, usage, claim_ok) in enumerate(reads):
        profile = json.loads(json.dumps(fixture("profile_active")))
        if account_id == "b":
            profile["account"]["uuid"] = _OTHER
        payload = _usage_with(credit_resets=_USAGE_ENDS)
        payload.pop("cedar_ember")
        if usage not in ("missing", "fails"):
            payload["cedar_ember"] = _cedar(usage)
        claim = {**fixture("promo_cloud_credit_active"), "expires_at": _CLAIM_ENDS[account_id]}
        answers = {cc.PROFILE_URL: [(200, profile, None)],
                   cc.CARDS_USAGE_URL: [(OSError("down"), None, None) if usage == "fails" else (200, payload, None)],
                   cc.CLOUD_CREDIT_STATUS_URL: [(200, claim, None) if claim_ok else
                                                (urllib.error.HTTPError(cc.CLOUD_CREDIT_STATUS_URL, 503, "x", {}, None),
                                                 None, None)]}
        snapshot = _pass(login, Wire(answers), NOW + timedelta(hours=6 * step), snapshot, tmp_path)
        row = snapshot["accounts"][0]
        # The model.
        if who is not None and who != account_id:
            cards, unlisted, claim_ends, credit_ends = None, False, None, None
        who = account_id
        if usage != "fails":
            block = cc.parse_cards(payload.get("cedar_ember"))
            if block is not None and block["eligible"]:
                cards, unlisted = block, False
            elif cards is not None and cards["eligible"]:
                unlisted = True
            else:
                cards, unlisted = block, False
            if claim_ok:
                claim_ends = _CLAIM_ENDS[account_id]
            credit_ends = claim_ends or _USAGE_ENDS
        assert row["status"] == ("unavailable" if usage == "fails" else "ok")
        assert row["cards"] == cards and bool(row.get("cards_unlisted")) is unlisted
        assert [credit["expires_at"] for credit in row["credits"]] == ([credit_ends] if credit_ends else [])
        assert (row["cloud_credit_claim"] or {}).get("expires_at") in (None, _CLAIM_ENDS[account_id])
        assert "lost" not in row


# --- the review of #133 --------------------------------------------------------------


def _fails_usage():
    return {**healthy(), cc.CARDS_USAGE_URL: [(OSError("down"), None, None)]}


_BETWEEN = {"blind": lambda: _blind({"eligible": False, "ineligible_reason": "surface", "grants": []}),
            "missing": lambda: _blind(None), "failed": lambda: _fails_usage()}


@pytest.mark.parametrize("between", sorted(_BETWEEN))
def test_a_card_that_ends_while_reads_list_none_is_lost_at_the_next_listing(tmp_path, between):
    """C-9.10: a card the last listing held unused, that ends while the reads between list no cards
    (an ineligible or a missing block) or fail, is recorded lost by the next read that lists it
    unused after its end."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    mid = _pass(login, Wire(_BETWEEN[between]()), NOW + timedelta(days=18), good, tmp_path)   # the card ended Oct 22
    after = _pass(login, Wire(healthy()), NOW + timedelta(days=19), mid, tmp_path)
    assert after["accounts"][0]["lost"] == [{"grant": CARD, "at": cc.iso_utc(NOW + timedelta(days=19)),
                                             "reason": "expired"}]


@pytest.mark.parametrize("between", sorted(_BETWEEN))
def test_a_lapse_after_reads_that_list_none_over_a_cards_end(tmp_path, between):
    """C-9.10: a lapse after failed reads across a card's end records the card the last listing held
    unused as `expired`: it was past its end before the lapse was seen, so its alert says it ended
    unused, not that it went with its plan (the second review of #133, R2-3). After reads that listed
    none (a refusal or a missing block) nothing saw the card at its end, so whether it was used before
    then is unknown and no loss is recorded for it (D-CARDS-UA1). The credit, read by every `ok` read
    and ending after the lapse, went with the plan either way."""
    from subfleet import render
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    mid = _pass(login, Wire(_BETWEEN[between]()), NOW + timedelta(days=18), good, tmp_path)
    when = NOW + timedelta(days=19)
    lapsed = _pass(login, Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}), when, mid, tmp_path)
    card = [(CARD, "expired")] if between == "failed" else []
    assert [(item.get("grant") or item.get("credit"), item["reason"]) for item in lapsed["accounts"][0]["lost"]] == [
        *card, ("iguana_necktie", "lapse")]
    shown = cc.view(lapsed, when, warn_days=5)
    lost = [row for row in shown["warnings"] if row["kind"] == "card-lost"]
    if between == "failed":
        assert card_condition(lost[0], when)["subject"] == "claude: a limit reset on a was lost unused at its end"
    else:
        assert lost == [] and CARD not in "\n".join(render.card_lines(shown))


def test_credits_are_judged_from_the_read_that_last_read_them(tmp_path):
    """C-9.10: a read that lists no cards still reads credits, so a credit is judged from that read,
    not from when the cards were last listed: one it first shows already ended was never held with
    money left, and is never recorded lost."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    answers = _blind({"eligible": False, "ineligible_reason": "surface", "grants": []})
    answers[cc.CARDS_USAGE_URL][0][1]["zephyr_promo"] = {
        "limit_dollars": 50, "remaining_dollars": 50.0, "used_dollars": 0.0, "resets_at": "2026-10-07T00:00:00+00:00"}
    blind = _pass(login, Wire(answers), NOW + timedelta(days=3), good, tmp_path)
    after = _pass(login, Wire(healthy()), NOW + timedelta(days=4), blind, tmp_path)
    assert not [item for item in after["accounts"][0].get("lost") or [] if item.get("credit")]


def test_a_kept_cards_lapse_risk_says_when_it_was_listed_and_keeps_its_key(tmp_path):
    """C-9.10: a `card-lapse-risk` built from kept cards carries `listed_at` and `unlisted`, its alert
    says the card is as last listed, and its key is the listed card's; a credit, read by that same
    read, carries neither."""
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    profile = json.loads(json.dumps(fixture("profile_active")))
    profile["organization"]["subscription_status"] = "past_due"
    answers = _blind({"eligible": False, "ineligible_reason": "surface", "grants": []})
    answers[cc.PROFILE_URL] = [(200, profile, None)]
    when = NOW + timedelta(days=1)
    kept = cc.view(_pass(login, Wire(answers), when, good, tmp_path), when, warn_days=5)["warnings"]
    [risk] = [warning for warning in kept if warning["kind"] == "card-lapse-risk"]
    assert risk["key"] == f"a:{CARD}:lapse" and risk["listed_at"] == good["accounts"][0]["read_at"]
    assert risk["unlisted"] == "server: surface" and risk["cards_readable"] is False
    assert (f"the sensor cannot read reset cards outside Claude Code (server: surface; read at {cc.iso_utc(when)})"
            in card_condition(risk, when)["body"])
    [credit] = [warning for warning in kept if warning["kind"] == "credit-lapse-risk"]
    assert "unlisted" not in credit and "listed none" not in card_condition(credit, when)["body"]


def test_a_kept_cards_alert_names_the_read_that_listed_none_not_a_later_failed_one(tmp_path):
    """C-9.10: after a read that listed none, a failed read leaves the cards kept; the alert names
    the read that listed none (here a `surface` answer: not readable outside Claude Code), never the
    failed one, and keeps its key."""
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    blind_at = NOW + timedelta(days=13)          # the card ends 2026-10-22T16:00Z, inside five days
    blind = _pass(login, Wire(_BETWEEN["blind"]()), blind_at, good, tmp_path)
    failed_at = blind_at + timedelta(hours=6)
    failed = _pass(login, Wire(_fails_usage()), failed_at, blind, tmp_path)
    assert failed["accounts"][0]["status"] == "unavailable"
    [warning] = cc.view(failed, failed_at, warn_days=5)["warnings"]
    assert warning["key"] == f"a:{CARD}" and warning["unlisted_at"] == cc.iso_utc(blind_at)
    body = card_condition(warning, failed_at)["body"]
    assert f"(server: surface; read at {cc.iso_utc(blind_at)})" in body and "latest" not in body
    assert cc.iso_utc(failed_at) not in body


def test_reads_that_list_none_keep_when_cards_were_listed_and_name_the_latest(tmp_path):
    """C-9.10: `listed_at` survives failed reads between blind ones; `at` names the latest blind read."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    snapshot = good
    surface = {"eligible": False, "ineligible_reason": "surface", "grants": []}
    for step, answers in enumerate((_blind(surface), _fails_usage(), _blind(None), _fails_usage()), start=1):
        snapshot = _pass(login, Wire(answers), NOW + timedelta(hours=6 * step), snapshot, tmp_path)
        assert snapshot["accounts"][0]["cards_unlisted"]["listed_at"] == good["accounts"][0]["read_at"]
    assert snapshot["accounts"][0]["cards_unlisted"]["at"] == cc.iso_utc(NOW + timedelta(hours=18))


def test_a_lapse_after_a_read_that_listed_none(tmp_path):
    """C-9.10: a lapse records the card a read that listed none kept, and leaves no `cards_unlisted`.
    Nothing saw the card since its last listing, so the record says its use is unknown and when it
    was last listed, and its alert and line say it went with the plan only if it was not used since
    (D-CARDS-UA1)."""
    from subfleet import render
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    lapsed_wire = Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]})
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    blind = _pass(login, Wire(_blind(None)), NOW + timedelta(days=1), good, tmp_path)
    when = NOW + timedelta(days=2)
    row = _pass(login, lapsed_wire, when, blind, tmp_path)["accounts"][0]
    assert row["cards"] is None and row["cards_unlisted"] is None
    assert [(item.get("grant") or item.get("credit"), item["reason"]) for item in row["lost"]] == [
        (CARD, "lapse"), ("iguana_necktie", "lapse")]
    listed, seen = good["accounts"][0]["read_at"], cc.iso_utc(when)
    assert row["lost"][0] == {"grant": CARD, "at": seen, "reason": "lapse", "use_unknown": True,
                              "listed_at": listed, "cards_readable": True}
    assert "use_unknown" not in row["lost"][1]
    shown = cc.view({"version": 1, "read_at": seen, "accounts": [row]}, when, warn_days=5)
    [warning] = [warning for warning in shown["warnings"] if warning["kind"] == "card-lost"]
    alert = card_condition(warning, when)
    assert alert["subject"] == "claude: a limit reset on a may have been lost with its plan"
    assert alert["body"] == (f"a (no lane) held {CARD} unused as last listed {listed}; if it was not used since, it "
                             f"was lost with its plan (seen {seen}). The reads since then listed no cards, so whether "
                             f"it was used since is unknown.")
    full = "\n".join(render.card_lines(shown))
    assert (f"reset card lost with the plan if not used since its last listing ({CARD}, listed unused {listed}, "
            f"seen {seen})") in full and "reset card lost with the plan (" not in full
    # Nothing to lose (a used card, no credit): the lapsed read itself clears the record.
    used = _usage_with()
    used["cedar_ember"]["grants"][0]["resets_left"] = 0
    used.pop("iguana_necktie")
    first = _pass(login, Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, used, None)]}), NOW, None, tmp_path)
    unlisted = {key: value for key, value in used.items() if key != "cedar_ember"}
    blind = _pass(login, Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, unlisted, None)]}), NOW + timedelta(days=1),
                  first, tmp_path)
    assert blind["accounts"][0]["cards_unlisted"]
    row = _pass(login, lapsed_wire, NOW + timedelta(days=2), blind, tmp_path)["accounts"][0]
    assert row["cards_unlisted"] is None and "lost" not in row


@pytest.mark.parametrize("lapse_days", [3, 19], ids=["lapse-before-the-end", "lapse-after-the-end"])
def test_a_lapse_after_a_caller_refusal_records_no_guessed_loss(tmp_path, lapse_days):
    """C-9.10 (D-CARDS-UA1): after a refusal about the caller kept the last listing's card, a lapse
    seen once the card's end has passed records nothing for it, since nothing saw it at its end. One
    seen before its end records it `lapse` with its use unknown, and the alert says the sensor cannot
    read reset cards outside Claude Code, never that it held the card unused at the last read."""
    from subfleet import render
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    refused = _pass(login, Wire(_blind({"eligible": False, "ineligible_reason": "surface", "grants": []})),
                    NOW + timedelta(days=2), good, tmp_path)
    when = NOW + timedelta(days=lapse_days)          # the card ends 2026-10-22T16:00Z, 17 days after NOW
    row = _pass(login, Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}), when, refused,
                tmp_path)["accounts"][0]
    cards = [item for item in row.get("lost") or [] if item.get("grant")]
    shown = cc.view({"version": 1, "read_at": cc.iso_utc(when), "accounts": [row]}, when, warn_days=5)
    lost = [warning for warning in shown["warnings"] if warning["kind"] == "card-lost"]
    if lapse_days > 17:
        assert cards == [] and lost == [] and CARD not in "\n".join(render.card_lines(shown))
        return
    listed = good["accounts"][0]["read_at"]
    assert cards == [{"grant": CARD, "at": cc.iso_utc(when), "reason": "lapse", "use_unknown": True,
                      "listed_at": listed, "cards_readable": False}]
    body = card_condition(lost[0], when)["body"]
    assert body == (f"a (no lane) held {CARD} unused as last listed {listed}; if it was not used since, it was "
                    f"lost with its plan (seen {cc.iso_utc(when)}). The sensor cannot read reset cards outside "
                    f"Claude Code, so whether it was used since is unknown.")
    assert "at the last read" not in body


def test_the_old_accounts_loss_record_is_never_the_new_ones(tmp_path):
    """C-9.10: what the old account was recorded losing is not shown, or alerted, for the new one."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    lapsed = _pass(login, Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}),
                   NOW + timedelta(days=1), good, tmp_path)
    assert lapsed["accounts"][0]["lost"]
    other = json.loads(json.dumps(fixture("profile_active")))
    other["account"]["uuid"] = "11111111-1111-4111-8111-111111111111"
    login.expires_ms += 1000            # a new sign-in: the settled login is read again at once
    new = _pass(login, Wire({**healthy(), cc.PROFILE_URL: [(200, other, None)]}),
                NOW + timedelta(days=1, hours=1), lapsed, tmp_path)
    row = new["accounts"][0]
    assert row["identity"].startswith("11111111") and "lost" not in row
    assert not [warning for warning in cc.view(new, NOW + timedelta(days=1, hours=1), warn_days=5)["warnings"]
                if warning["kind"].endswith("-lost")]


def test_heal_turn_kills_the_group_before_its_bounded_wait(tmp_path, monkeypatch):
    """C-23.47: a CLI that ignores SIGTERM has its whole group killed two seconds later, before the
    bounded wait for its output, never only its leader."""
    import signal
    import subprocess
    import threading
    kills, cancel = [], threading.Event()
    monkeypatch.setattr(cc, "_kill_group", lambda pid, sig=signal.SIGKILL: kills.append((pid, sig)))

    class Child:
        pid, returncode, killed = 4245, None, False

        def __init__(self, argv, **kwargs):
            pass

        def communicate(self, timeout=None):
            cancel.set()                    # the daemon stops while the turn runs
            if (self.pid, signal.SIGKILL) in kills:
                return "", ""
            raise subprocess.TimeoutExpired("claude", timeout)

        def kill(self):
            Child.killed = True
    rc, _out, err = cc.heal_turn(tmp_path / "home", model="m", prompt="p", popen=Child, cancel=cancel)
    assert rc == 130 and "stopping" in err and not Child.killed
    assert kills == [(4245, signal.SIGTERM), (4245, signal.SIGKILL), (4245, signal.SIGKILL)]


_CARD_READS = st.lists(st.tuples(st.sampled_from(["unused", "used", "absent", "blind", "fails"]),
                                 st.integers(min_value=1, max_value=6)), min_size=1, max_size=8)


def _card_answers(kind):
    if kind == "fails":
        return _fails_usage()
    if kind == "blind":
        return _blind({"eligible": False, "ineligible_reason": "surface", "grants": []})
    payload = _usage_with()
    if kind == "used":
        payload["cedar_ember"]["grants"][0]["resets_left"] = 0
    elif kind == "absent":
        payload["cedar_ember"]["grants"] = []
    return {**healthy(), cc.CARDS_USAGE_URL: [(200, payload, None)]}


@given(_CARD_READS)
@example([("unused", 1), ("blind", 18), ("unused", 1)])      # a card that ends inside a blind spell
@example([("unused", 1), ("blind", 18), ("absent", 1)])      # ... and a listing that comes back without it
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_a_read_that_lists_no_cards_counts_as_a_failed_one_for_card_loss(tmp_path, reads):
    """C-9.10, differential: for the cards' loss record, an `ok` read whose cards block lists none is
    a read that failed, except that a listing that comes back without a card that ended after such a
    read records nothing (D-CARDS-UA1: its use is unknown). Replacing every such read by a failed one
    adds no card entry, and changes none while no listing omits the card."""
    login = Login(expires_in_s=400 * 86400)

    def card_losses(sequence):
        snapshot, when = None, NOW
        for kind, days in sequence:
            when += timedelta(days=days)
            snapshot = _pass(login, Wire(_card_answers(kind)), when, snapshot, tmp_path)
        return [(item["grant"], item["at"], item["reason"])
                for item in snapshot["accounts"][0].get("lost") or [] if item.get("grant")]
    blind, failed = card_losses(reads), card_losses([("fails" if kind == "blind" else kind, days) for kind, days in reads])
    assert set(blind) <= set(failed)
    if not any(kind == "absent" for kind, _days in reads):
        assert blind == failed


# --- the reviews of #133: what a login's line says, and why a loss is recorded ---------------------


def _line(grants, *, eligible=True, reason=None, kept=None):
    """`subfleet cards`'s line for one `ok` login whose cards block lists `grants`, through `view`.
    With `kept` the block was listed two days before this read, which listed none for that reason
    (`missing`: no cards block) and is recorded beside it (`cards_unlisted`)."""
    from subfleet import render
    snapshot = {"version": 1, "read_at": cc.iso_utc(NOW), "accounts": [{
        "login": "a", "lanes": ["claude-1"], "status": "ok", "read_at": cc.iso_utc(NOW),
        "plan": {"organization_type": "claude_max", "subscription_status": "active"},
        "cards": {"eligible": eligible, "ineligible_reason": reason, "grants": grants}, "credits": []}]}
    if kept is not None:
        snapshot["accounts"][0]["cards_unlisted"] = {
            "at": cc.iso_utc(NOW), "since": cc.iso_utc(NOW), "ineligible_reason": None if kept == "missing" else kept,
            "missing": kept == "missing", "listed_at": cc.iso_utc(NOW - timedelta(days=2))}
    view = cc.view(snapshot, NOW, warn_days=5)
    [line] = [line for line in render.card_lines(view) if line.startswith("  a ")]
    return line, render.card_lines(view, compact=True)


def test_a_card_that_ended_unused_is_not_also_no_reset_card():
    """C-9.10: a login whose only card ended unused says so, and not also "no reset card" (it read
    "reset card ended unused (…); no reset card"); nor does one holding a used card beside it.
    "No reset card" is for a block that lists none."""
    ended_at = cc.iso_utc(NOW - timedelta(days=1))
    ended = {"id": CARD, "resets_left": 1, "resets_total": 1, "ends_at": ended_at, "usable_now": False}
    line, compact = _line([ended])
    assert line == f"  a [claude-1]: reset card ended unused ({CARD}, ended {ended_at})"
    assert "  others: 1 card ended unused (subfleet cards)" in compact
    used = {**ended, "id": "opus5-launch-20260801", "resets_left": 0}
    line, _compact = _line([used, ended])
    assert f"reset card ended unused ({CARD}" in line and "no reset card" not in line
    assert _line([used])[0] == "  a [claude-1]: reset card used"
    assert _line([])[0] == "  a [claude-1]: no reset card"
    assert _line([], eligible=False, reason="tier")[0] == "  a [claude-1]: no reset card (ineligible: tier)"
    # D-CARDS-UA1: a reason about the caller is not "no reset card".
    assert _line([], eligible=False, reason="surface")[0] == (
        "  a [claude-1]: reset cards not readable outside Claude Code (server: surface)")


_GRANTS = st.lists(st.tuples(st.integers(0, 2), st.one_of(st.none(), st.integers(-30 * 24, 30 * 24))),
                   max_size=4).map(lambda rows: [
                       {"id": f"card-{index}", "resets_left": left, "resets_total": max(left, 1),
                        "ends_at": None if hours is None else cc.iso_utc(NOW + timedelta(hours=hours)),
                        "usable_now": left > 0} for index, (left, hours) in enumerate(rows)])


@given(_GRANTS, st.sampled_from([None, "surface", "cli_version", "tier"]),
       st.sampled_from([None, "surface", "cli_version", "tier", "missing"]))
@example([{"id": CARD, "resets_left": 1, "resets_total": 1, "ends_at": "2026-10-04T15:30:00Z",
           "usable_now": False}], None, None)                    # the only card ended unused
@example([], "surface", None)                                   # D-CARDS-UA1: not readable, not "no reset card"
@example([], None, "surface")                                   # ... nor beside a kept listing of no card
@settings(max_examples=300, deadline=None)
def test_a_logins_line_names_each_card_and_never_contradicts_itself(grants, reason, kept):
    """C-9.10 invariant, for any cards block an `ok` read lists (eligible when `reason` is None), or
    keeps from a listing two days back beside a read that listed none (`kept`): the login's line
    names each card with a reset left, as ended unused once its end has passed (with its use unknown
    when that end came after the listing) and as unused before; says "reset card used" exactly when
    every card listed is used; says "no reset card" exactly when none is and neither the block nor
    the read beside it is refused for a reason about the caller. A caller-refused block supplies
    no grants and the line says "not readable outside Claude Code" (D-CARDS-UA1)."""
    reason = None if kept is not None else reason        # only a block that listed cards is kept
    line, _compact = _line(grants, eligible=reason is None, reason=reason, kept=kept)
    callers = ("surface", "cli_version")
    if reason in callers:
        grants = []
    listed = NOW - timedelta(days=2) if kept is not None else NOW
    for grant in grants:
        ends = cc.parse_time(grant["ends_at"])
        if grant["resets_left"] and ends is not None and ends <= NOW:
            assert (f"reset card ({grant['id']}) ended {grant['ends_at']}, use unknown" if ends > listed
                    else f"reset card ended unused ({grant['id']}, ended {grant['ends_at']})") in line
        elif grant["resets_left"]:
            assert f"{grant['resets_left']} unused reset card ({grant['id']}), expires" in line
    assert ("reset card used" in line) == (bool(grants) and all(not grant["resets_left"] for grant in grants))
    assert ("no reset card" in line) == (not grants and reason not in callers and kept not in callers)
    assert ("not readable outside Claude Code" in line) == (reason in callers or kept in callers)


_LOSSES = st.lists(st.sampled_from([
    {"grant": CARD, "reason": "lapse"}, {"grant": "opus5-launch-20260801", "reason": "expired"},
    {"credit": "iguana_necktie", "label": "cloud-session credit", "reason": "lapse", "remaining_dollars": 250.0},
    {"credit": "brass_thimble", "label": "brass_thimble", "reason": "expired", "remaining_dollars": 12.5}]),
    max_size=4, unique_by=lambda item: item.get("grant") or item.get("credit"))


@given(st.lists(ACCOUNTS, min_size=1, max_size=3), _LOSSES)
@settings(max_examples=200, deadline=None)
def test_every_warning_line_names_what_it_is_about(rows, losses):
    """C-9.10 invariant: each "!" line of `subfleet cards` names the card or credit its warning is
    about, a loss's card (`grants`) or credit (`credits`) included. The `card-lost` and `credit-lost`
    lines read `grant` and named nothing (the first review of #133, F6)."""
    from subfleet import render
    for index, row in enumerate(rows):
        row["login"] = f"login-{index}"
    rows[0]["lost"] = [{**item, "at": cc.iso_utc(NOW - timedelta(hours=1))} for item in losses]
    view = cc.view({"version": 1, "read_at": cc.iso_utc(NOW), "accounts": rows}, NOW, warn_days=5)
    lines = [line for line in render.card_lines(view) if line.startswith("  ! ")]
    assert len(lines) == len(view["warnings"])
    for warning, line in zip(view["warnings"], lines):
        names = [warning.get("grant"), warning.get("credit"), *(warning.get("grants") or ()),
                 *(credit["key"] for credit in warning.get("credits") or ())]
        assert any(names) and line.startswith(f"  ! {warning['kind']}: {warning['login']} ")
        assert all(f" {name}" in line for name in names if name), (warning, line)


def test_a_loss_line_names_the_card_and_the_credit():
    """C-9.10: the loss lines as printed: "! card-lost: <login> <card> at …", "! credit-lost: <login> <credit> at …"."""
    from subfleet import render
    at = cc.iso_utc(NOW - timedelta(hours=1))
    row = {"login": "a", "lanes": [], "status": "lapsed", "read_at": at, "cards": None, "credits": [],
           "plan": {"organization_type": "claude_free", "subscription_status": "canceled"},
           "lost": [{"grant": CARD, "at": at, "reason": "lapse"},
                    {"credit": "iguana_necktie", "label": "cloud-session credit", "at": at, "reason": "lapse",
                     "remaining_dollars": 250.0}]}
    lines = render.card_lines(cc.view({"version": 1, "read_at": at, "accounts": [row]}, NOW, warn_days=5))
    assert [line for line in lines if line.startswith("  ! ")] == [
        f"  ! card-lost: a {CARD} at {at}", f"  ! credit-lost: a iguana_necktie at {at}"]


def _claim_ending(answers, ends):
    """`answers` with the cloud credit's claim status, and so the credit, ending at `ends`."""
    return {**answers, cc.CLOUD_CREDIT_STATUS_URL: [(200, {**fixture("promo_cloud_credit_active"), "expires_at": ends},
                                                     None)]}


@pytest.mark.parametrize("between", sorted(_BETWEEN))
def test_a_credit_past_its_end_at_a_lapse_is_recorded_expired(tmp_path, between):
    """C-9.10: as for a card, a credit with money left at the last read, whose end has passed by the
    read that finds the plan lapsed, is recorded `expired`, and its alert says it ended unspent; one
    ending after that read went with the plan."""
    from subfleet.alerts import card_condition
    login, ends = Login(expires_in_s=90 * 86400), "2026-10-24T00:00:00Z"       # between the two reads below
    good = _pass(login, Wire(_claim_ending(healthy(), ends)), NOW, None, tmp_path)
    mid = _pass(login, Wire(_claim_ending(_BETWEEN[between](), ends)), NOW + timedelta(days=18), good, tmp_path)
    when = NOW + timedelta(days=19)
    lapsed = _pass(login, Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}), when, mid, tmp_path)
    # The card ended inside the stretch between: `expired` over failed reads only, and not recorded
    # over reads that listed none, which never saw it at its end (D-CARDS-UA1).
    card = [(CARD, "expired")] if between == "failed" else []
    assert [(item.get("grant") or item.get("credit"), item["reason"]) for item in lapsed["accounts"][0]["lost"]] == [
        *card, ("iguana_necktie", "expired")]
    [warning] = [row for row in cc.view(lapsed, when, warn_days=5)["warnings"] if row["kind"] == "credit-lost"]
    assert card_condition(warning, when)["subject"] == "claude: a promotional credit on a ended unspent"
    # The same reads, the credit ending a day after the lapse: it went with the plan.
    later = "2026-10-25T15:30:00Z"
    good = _pass(login, Wire(_claim_ending(healthy(), later)), NOW, None, tmp_path)
    mid = _pass(login, Wire(_claim_ending(_BETWEEN[between](), later)), NOW + timedelta(days=18), good, tmp_path)
    lapsed = _pass(login, Wire({cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}), when, mid, tmp_path)
    assert [(item.get("grant") or item.get("credit"), item["reason"]) for item in lapsed["accounts"][0]["lost"]] == [
        *card, ("iguana_necktie", "lapse")]


#: The card's end as each listing read gives it.
_LISTED_ENDS = {"unused": "2026-10-22T16:00:00Z", "late": "2026-10-29T16:00:00Z", "early": "2026-10-12T16:00:00Z",
                "used": "2026-10-22T16:00:00Z", "absent": None}


def _oracle_answers(kind):
    """One read: a listing (`unused`, `late`, `early`, `used`, `absent`), one that lists none
    (`missing`, `ineligible`), one that fails (`fails`), or one that finds the plan lapsed (`lapse`)."""
    if kind == "lapse":
        return {cc.PROFILE_URL: [(200, fixture("profile_lapsed"), None)]}
    if kind == "fails":
        return _fails_usage()
    if kind in ("missing", "ineligible"):
        return _blind(None if kind == "missing" else {"eligible": False, "ineligible_reason": "surface", "grants": []})
    payload = _usage_with(ends=_LISTED_ENDS[kind])
    if kind == "used":
        payload["cedar_ember"]["grants"][0]["resets_left"] = 0
    elif kind == "absent":
        payload["cedar_ember"]["grants"] = []
    return {**healthy(), cc.CARDS_USAGE_URL: [(200, payload, None)]}


def _card_losses_by_the_contract(reads):
    """C-9.10's rule for the one card, written from its words, not from the code. A card the last
    listing read held unused, live at that listing, is recorded once: `expired` by the next listing
    read at or after its end (the end as that read gives it, else as last seen) that still shows it unused
    or no longer lists it, unless an `ok` read since that listing listed none and this one no longer
    lists it (D-CARDS-UA1: its use is unknown); or, by the read that finds the plan lapsed, `expired`
    when its end as last seen has passed by then and `lapse` when it has not, except that after an
    `ok` read since that listing listed none, one whose end has passed is not recorded (its use is
    unknown) and one whose end has not is recorded `lapse` with its use unknown. Reads that list
    none, and failed reads, change nothing else."""
    card = listed_at = None             # the last listing's card, (resets_left, ends), and when it listed it
    unlisted = False                    # an `ok` read since a listing listed none (`cards_unlisted`)
    out, when = [], NOW
    for kind, hours in reads:
        when += timedelta(hours=hours)
        held = card is not None and not out and card[0] > 0 and cc.parse_time(card[1]) > listed_at
        if kind == "lapse":
            ended = held and cc.parse_time(card[1]) <= when
            if held and not (unlisted and ended):
                out.append((CARD, cc.iso_utc(when), "expired" if ended else "lapse"))
            return out
        if kind in ("missing", "ineligible") and listed_at is not None:
            unlisted = True
        if kind in _LISTED_ENDS:
            now_card = None if kind == "absent" else (0 if kind == "used" else 1, _LISTED_ENDS[kind])
            judged = now_card or card
            if held and cc.parse_time(judged[1]) <= when and judged[0] > 0 and not (unlisted and now_card is None):
                out.append((CARD, cc.iso_utc(when), "expired"))
            card, listed_at, unlisted = now_card, when, False
    return out


_ORACLE_READS = st.tuples(
    st.lists(st.tuples(st.sampled_from(["unused", "late", "early", "used", "absent", "missing", "ineligible", "fails"]),
                       st.integers(1, 24).map(lambda n: 6 * n)), min_size=1, max_size=10),
    st.one_of(st.none(), st.integers(1, 40).map(lambda n: 6 * n))).map(
        lambda pair: pair[0] + ([] if pair[1] is None else [("lapse", pair[1])]))


@given(_ORACLE_READS)
@example([("unused", 24), ("ineligible", 24 * 18), ("lapse", 24)])     # ended in a blind spell, then a lapse: none
@example([("unused", 24), ("fails", 24 * 18), ("lapse", 24)])          # the same over failed reads: `expired` (R2-3)
@example([("unused", 6), ("lapse", 24 * 18)])                          # ended with no read between
@example([("unused", 24), ("missing", 24 * 3), ("lapse", 24)])         # lapsed before its end: `lapse`
@example([("unused", 24), ("ineligible", 24 * 3), ("lapse", 24)])      # the same beside a caller refusal
@example([("unused", 24), ("ineligible", 24 * 3), ("fails", 24 * 15), ("lapse", 24)])  # ended blind, then failed
@example([("unused", 24), ("ineligible", 24 * 18), ("absent", 24)])    # D-CARDS-UA1: back without it, use unknown
@example([("unused", 24), ("ineligible", 24 * 3), ("fails", 24 * 15), ("absent", 24)])
@example([("unused", 24), ("fails", 24 * 18), ("absent", 24)])         # failed reads only: still recorded
@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_card_losses_follow_the_contracts_rule(tmp_path, reads):
    """C-9.10, against an oracle written from the contract's words (the second review of #133's O1,
    with the lapse rule of R2-3): over any run of listing, unlisted, failed reads and a final lapse,
    the card's loss record, when and why, is the oracle's."""
    login, snapshot, when = Login(expires_in_s=400 * 86400), None, NOW
    for kind, hours in reads:
        when += timedelta(hours=hours)
        snapshot = _pass(login, Wire(_oracle_answers(kind)), when, snapshot, tmp_path)
    got = [(item["grant"], item["at"], item["reason"])
           for item in snapshot["accounts"][0].get("lost") or [] if item.get("grant")]
    assert got == _card_losses_by_the_contract(reads), reads


# --- D-CARDS-UA1: an honest agent, and what it cannot read ------------------------------------------


def test_the_agent_names_subfleet_and_no_other_product():
    """C-9.10 (D-CARDS-UA1): the sensor's one agent names Subfleet's sensor and claims no other
    product; it needs no CLI version, so nothing asks the installed CLI for one."""
    assert cc.USER_AGENT == f"subfleet/{SUBFLEET_VERSION} (claude-cards sensor)"
    assert "claude-cli" not in cc.USER_AGENT and "claude-code" not in cc.USER_AGENT
    for name in ("cli_version", "FALLBACK_CLI_VERSION", "_CLI_VERSION"):
        assert not hasattr(cc, name), name
    with pytest.raises(TypeError, match="version"):
        cc.Sensor(login_reader=Login().read, heal=None, version=lambda: "2.1.286")
    sensor = cc.Sensor(login_reader=Login().read, heal=None)
    assert not any(hasattr(sensor, name) for name in ("_version", "_agent", "_user_agent")), vars(sensor)


def _honest_answers(kind):
    """The answers for one row of the design's table: the profile and claim reads are healthy and
    the usage read answers `kind`."""
    if kind == "listing":
        return healthy()
    if kind in ("surface", "cli_version", "tier"):
        return _blind({"eligible": False, "ineligible_reason": kind, "grants": []})
    if kind == "missing":
        return _blind(None)
    code = {"403": 403, "500": 500}.get(kind)
    failure = urllib.error.HTTPError(cc.CARDS_USAGE_URL, code, "x", {}, None) if code else OSError("down")
    return {**healthy(), cc.CARDS_USAGE_URL: [(failure, None, None)]}


_LISTED = cc.iso_utc(NOW)
_LATER = cc.iso_utc(NOW + timedelta(days=1))
_UNUSED = f"1 unused reset card ({CARD})"
#: kind -> (status, what the login's line says with no earlier listing, after a listing of one card,
#: after a listing of no card, cards_readable)
_HONEST_TABLE = {
    "listing": ("ok", [_UNUSED], [_UNUSED], [_UNUSED], True),
    "surface": ("ok", ["reset cards not readable outside Claude Code (server: surface)"],
                [_UNUSED, f"cards as listed {_LISTED}; not readable outside Claude Code since {_LATER} (server: surface)"],
                [f"cards as listed {_LISTED}: none; not readable outside Claude Code since {_LATER} (server: surface)"],
                False),
    "cli_version": ("ok", ["reset cards not readable outside Claude Code (server: cli_version)"],
                    [_UNUSED, f"cards as listed {_LISTED}; not readable outside Claude Code since {_LATER} "
                              f"(server: cli_version)"],
                    [f"cards as listed {_LISTED}: none; not readable outside Claude Code since {_LATER} "
                     f"(server: cli_version)"], False),
    "tier": ("ok", ["no reset card (ineligible: tier)"],
             [_UNUSED, f"cards as listed {_LISTED}; the read at {_LATER} listed none (ineligible: tier)"],
             [f"no reset card; cards as listed {_LISTED}; the read at {_LATER} listed none (ineligible: tier)"], True),
    "missing": ("ok", ["cloud-session credit $250.00 of $250.00 left"],
                [_UNUSED, f"cards as listed {_LISTED}; the read at {_LATER} listed none (no cards block)"],
                [f"no reset card; cards as listed {_LISTED}; the read at {_LATER} listed none (no cards block)"], True),
    "403": ("no-scope", ["no-scope: usage HTTP 403"], ["no-scope: usage HTTP 403", f"as last read {_LISTED}", _UNUSED],
            ["no-scope: usage HTTP 403", f"as last read {_LISTED}", "no reset card"], True),
    "500": ("unavailable", ["unavailable: usage HTTP 500"],
            ["unavailable: usage HTTP 500", f"as last read {_LISTED}", _UNUSED],
            ["unavailable: usage HTTP 500", f"as last read {_LISTED}", "no reset card"], True),
    "transport": ("unavailable", ["unavailable: usage HTTP None"],
                  ["unavailable: usage HTTP None", f"as last read {_LISTED}", _UNUSED],
                  ["unavailable: usage HTTP None", f"as last read {_LISTED}", "no reset card"], True),
}


def _listing_of_none():
    """Healthy answers whose usage read lists cards (eligible) and holds none."""
    payload = _usage_with()
    payload["cedar_ember"]["grants"] = []
    return {**healthy(), cc.CARDS_USAGE_URL: [(200, payload, None)]}


@pytest.mark.parametrize("earlier", [None, "card", "none"],
                         ids=["first-read", "after-a-listing", "after-a-listing-of-none"])
@pytest.mark.parametrize("kind", sorted(_HONEST_TABLE))
def test_each_answer_to_the_honest_agent_is_shown_for_what_it_is(tmp_path, kind, earlier):
    """C-9.10 (D-CARDS-UA1), the design's table: a listing, a refusal about the caller (`surface`,
    `cli_version`) and one about the account (`tier`), a missing block, 403, 500 and a transport
    failure, each with no earlier listing, after one that listed a card and after one that listed
    none. Every request is a GET with Subfleet's own agent; full and compact output say what the read
    showed, never "ineligible" or "no reset card" for a refusal about the caller, even beside a kept
    listing that held no card; `status.json` says whether the cards could be read."""
    from subfleet import render, status_json
    status, first, after, after_none, readable = _HONEST_TABLE[kind]
    login, wires, previous = Login(expires_in_s=90 * 86400), [], None
    if earlier:
        wires.append(Wire(healthy() if earlier == "card" else _listing_of_none()))
        previous = _pass(login, wires[-1], NOW, None, tmp_path)
    wires.append(Wire(_honest_answers(kind)))
    snapshot = _pass(login, wires[-1], NOW + timedelta(days=1), previous, tmp_path)
    requests = [request for wire in wires for request in wire.requests]
    assert requests and {r.full_url for r in requests} <= GOOD_URLS and all(r.get_method() == "GET" for r in requests)
    assert {r.get_header("User-agent") for r in requests} == {cc.USER_AGENT}
    assert snapshot["accounts"][0]["status"] == status
    shown = cc.view(snapshot, NOW + timedelta(days=1), warn_days=5)
    full = "\n".join(render.card_lines(shown))
    compact = "\n".join(render.card_lines(shown, compact=True))
    caller = kind in ("surface", "cli_version")
    for piece in {None: first, "card": after, "none": after_none}[earlier]:
        assert piece in full, (piece, full)
        if status == "ok" or earlier:          # shown in compact: it holds a card or a credit
            assert piece in compact, (piece, compact)
    if status != "ok" and not earlier:
        assert f"  others: 1 {status} (subfleet cards)" in compact
    if caller:
        assert "ineligible" not in full + compact and "no reset card" not in full + compact
        assert "listed none" not in full + compact
    else:
        assert "not readable" not in full + compact
    [menu] = status_json._cards({"claude_cards": shown})["accounts"]
    assert menu["cards_readable"] is readable


@pytest.mark.parametrize("between", ["surface", "missing", "tier", "failed", "stale"])
def test_a_card_that_ended_after_its_last_listing_is_never_called_unused(tmp_path, between):
    """C-9.10 (D-CARDS-UA1): a card kept beside reads that listed none (whatever the reason), kept
    through failed reads, or in a snapshot not read since, whose end passed after the read that last
    listed it, is shown as ended with its use unknown, never as ended unused, in full and compact
    output. A listing after its end that still shows it unused says ended unused: that is the
    server's own word."""
    from subfleet import render
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    when = NOW + timedelta(days=18)              # the card ended 2026-10-22T16:00Z
    answers = {"surface": lambda: _blind({"eligible": False, "ineligible_reason": "surface", "grants": []}),
               "missing": lambda: _blind(None),
               "tier": lambda: _blind({"eligible": False, "ineligible_reason": "tier", "grants": []}),
               "failed": _fails_usage}
    snapshot = good if between == "stale" else _pass(login, Wire(answers[between]()), when, good, tmp_path)
    shown = cc.view(snapshot, when, warn_days=5)
    said = f"reset card ({CARD}) ended 2026-10-22T16:00:00Z, use unknown (not read since {_LISTED})"
    for text in ("\n".join(render.card_lines(shown)), "\n".join(render.card_lines(shown, compact=True))):
        assert said in text and "ended unused" not in text, text
    listed = cc.view(_pass(login, Wire(healthy()), when, good, tmp_path), when, warn_days=5)
    full = "\n".join(render.card_lines(listed))
    assert f"reset card ended unused ({CARD}, ended 2026-10-22T16:00:00Z)" in full and "use unknown" not in full


def test_compact_status_never_tallies_an_unreadable_or_unknown_card_as_nothing_or_unused():
    """C-9.10 (D-CARDS-UA1): in `status`'s tally of logins holding nothing, a login whose cards cannot
    be read outside Claude Code is "cards not readable", not "nothing held", whether or not a kept
    earlier listing held no card, and one whose card ended after its last listing is "card ended (use
    unknown)", not "card ended unused". The full line for the kept listing of no card never says "no
    reset card"."""
    from subfleet import render
    ended = {"id": CARD, "resets_left": 1, "resets_total": 1, "ends_at": cc.iso_utc(NOW - timedelta(days=1)),
             "usable_now": False}
    plan = {"organization_type": "claude_max", "subscription_status": "active"}
    earlier = cc.iso_utc(NOW - timedelta(days=3))
    rows = [{"login": "a", "lanes": [], "status": "ok", "read_at": _LISTED, "plan": plan, "credits": [],
             "cards": {"eligible": False, "ineligible_reason": "surface", "grants": []}},
            {"login": "b", "lanes": [], "status": "ok", "read_at": cc.iso_utc(NOW - timedelta(days=2)), "plan": plan,
             "credits": [], "cards": {"eligible": True, "grants": [ended]}},
            {"login": "c", "lanes": [], "status": "ok", "read_at": _LISTED, "plan": plan, "credits": [],
             "cards": {"eligible": True, "grants": [ended]}},
            {"login": "d", "lanes": [], "status": "ok", "read_at": _LISTED, "plan": plan, "credits": [],
             "cards": {"eligible": True, "grants": []},
             "cards_unlisted": {"at": _LISTED, "since": _LISTED, "ineligible_reason": "surface", "missing": False,
                                "listed_at": earlier}}]
    view = cc.view({"version": 1, "read_at": _LISTED, "accounts": rows}, NOW, warn_days=5)
    assert "  others: 1 card ended (use unknown), 1 card ended unused, 2 cards not readable (subfleet cards)" in (
        render.card_lines(view, compact=True))
    assert [account["cards_readable"] for account in view["accounts"]] == [False, True, True, False]
    [line] = [line for line in render.card_lines(view) if line.startswith("  d")]
    assert line == (f"  d: cards as listed {earlier}: none; not readable outside Claude Code since {_LISTED} "
                    f"(server: surface)")


def test_compact_status_keeps_unknown_card_use_and_failed_read_without_credit(tmp_path):
    from subfleet import render

    usage = {"cedar_ember": _usage_with()["cedar_ember"]}
    listed = _pass(Login(expires_in_s=90 * 86400),
                   Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, usage, None)]}), NOW, None, tmp_path)
    after = NOW + timedelta(days=18)
    failed = _pass(Login(expires_in_s=90 * 86400), Wire(_honest_answers("500")), after, listed, tmp_path)
    view = cc.view(failed, after, warn_days=5)
    assert view["accounts"][0]["credits"] == [] and view["warnings"] == []
    compact = render.card_lines(view, compact=True)
    expected = (f"  a: unavailable: usage HTTP 500; as last read {_LISTED}; reset card ({CARD}) ended "
                f"2026-10-22T16:00:00Z, use unknown (not read since {_LISTED})")
    assert expected in compact


@pytest.mark.parametrize("failed_after", [False, True], ids=["refused", "then-failed"])
def test_compact_status_keeps_caller_refusal_after_a_used_card(tmp_path, failed_after):
    from subfleet import render

    login = Login(expires_in_s=90 * 86400)
    usage = {"cedar_ember": fixture("usage_used_card")["cedar_ember"]}
    available = _pass(login, Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, usage, None)]}), NOW, None, tmp_path)
    usage = {"cedar_ember": {"eligible": False, "ineligible_reason": "surface", "grants": []}}
    when = NOW + timedelta(days=1)
    refused = _pass(login, Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, usage, None)]}), when, available, tmp_path)
    if failed_after:
        later = when + timedelta(days=1)
        failed = _pass(login, Wire(_honest_answers("500")), later, refused, tmp_path)
        view = cc.view(failed, later, warn_days=5)
        compact = render.card_lines(view, compact=True)
        assert (f"  a: unavailable: usage HTTP 500; as last read {_LATER}; reset card used; cards as listed {_LISTED}; "
                f"not readable outside Claude Code since {_LATER} (server: surface)") in compact
    else:
        view = cc.view(refused, when, warn_days=5)
        assert "  others: 1 cards not readable (subfleet cards)" in render.card_lines(view, compact=True)
    assert view["accounts"][0]["credits"] == [] and view["warnings"] == []


def test_card_expiry_uses_the_usage_response_time(tmp_path):
    from subfleet import render

    ends = NOW + timedelta(days=1)
    before_end, after_end = ends - timedelta(seconds=1), ends + timedelta(seconds=1)
    usage = _usage_with(ends=cc.iso_utc(ends))
    answers = {**healthy(), cc.CARDS_USAGE_URL: [(200, usage, None)]}
    login = Login(expires_in_s=90 * 86400)
    listed = _pass(login, Wire(answers), NOW, None, tmp_path)
    clock = ends - timedelta(seconds=2)
    wire = Wire(answers)

    def opener(request, timeout):
        nonlocal clock
        response = wire(request, timeout)
        if request.full_url == cc.CARDS_USAGE_URL:
            clock = before_end
        if request.full_url == cc.CLOUD_CREDIT_STATUS_URL:
            clock = after_end
        return response

    sensor = cc.Sensor(login_reader=login.read, heal=None, opener=opener, now=lambda: clock)
    crossed = cc.refresh(sensor, logins=[tmp_path / "a"], lanes=[], previous=listed, heal=False, heal_after_s=1)
    [row] = crossed["accounts"]
    assert "lost" not in row
    assert row["read_at"] == cc.iso_utc(before_end)
    view = cc.view(crossed, after_end, warn_days=5)
    full = "\n".join(render.card_lines(view))
    assert f"use unknown (not read since {cc.iso_utc(before_end)})" in full
    assert "lost unused at its end" not in full and "card-lost" not in kinds(view["warnings"])

    later = _pass(login, Wire(answers), after_end, crossed, tmp_path)
    assert later["accounts"][0]["lost"] == [{"grant": CARD, "at": cc.iso_utc(after_end), "reason": "expired"}]
    view = cc.view(later, after_end, warn_days=5)
    full = "\n".join(render.card_lines(view))
    assert "ended unused" in full and "lost unused at its end" in full and "use unknown" not in full
    assert "card-lost" in kinds(view["warnings"])


def test_card_expiry_at_the_usage_response_time(tmp_path):
    ends = NOW + timedelta(days=1)
    grant_id = "sf383-test-boundary-grant"
    answers = _blind({"eligible": True, "grants": [
        {"id": grant_id, "resets_left": 1, "ends_at": cc.iso_utc(ends)},
        {"id": "sf383-test-undated-grant", "resets_left": 1},
    ]})
    login = Login(expires_in_s=90 * 86400)
    listed = _pass(login, Wire(answers), NOW, None, tmp_path)
    expired = _pass(login, Wire(answers), ends, listed, tmp_path)
    assert expired["accounts"][0]["lost"] == [{"grant": grant_id, "at": cc.iso_utc(ends), "reason": "expired"}]
    view = cc.view(expired, ends, warn_days=5)
    card, undated = view["accounts"][0]["cards"]["grants"]
    assert card["ended"] and not card["use_unknown"] and not undated["ended"]
    assert "card-lost" in kinds(view["warnings"])


@pytest.mark.parametrize("source", ["first-response", "older-snapshot", "kept-listing"])
def test_a_caller_refused_block_contributes_no_grants(tmp_path, source):
    from subfleet import render, status_json

    when = NOW + timedelta(days=13)  # The fixture's card end is inside the warning window.
    login = Login(expires_in_s=90 * 86400)
    listing = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    grant = {**_usage_with()["cedar_ember"]["grants"][0], "id": "grant-from-refusal"}
    refusal = {"eligible": False, "ineligible_reason": "surface", "grants": [grant]}
    if source == "older-snapshot":
        listed_row = listing["accounts"][0]
        snapshot = {**listing, "accounts": [{**listed_row, "read_at": cc.iso_utc(when), "cards": refusal}]}
    else:
        prior = listing if source == "kept-listing" else None
        snapshot = _pass(login, Wire(_blind(refusal)), when, prior, tmp_path)
    view = cc.view(snapshot, when, warn_days=5)
    [menu] = status_json._cards({"claude_cards": view})["accounts"]
    assert menu["cards_readable"] is False
    full = "\n".join(render.card_lines(view))
    if source == "kept-listing":
        assert f"1 unused reset card ({CARD})" in full
        assert f"cards as listed {_LISTED}; not readable outside Claude Code" in full
        assert [card["id"] for card in menu["cards"]] == [CARD]
        assert [warning.get("grant") for warning in view["warnings"]] == [CARD]
    else:
        assert "reset cards not readable outside Claude Code (server: surface)" in full
        assert "usable now" not in full
        assert view["warnings"] == [] and menu["cards"] == []
        if source == "first-response":
            assert snapshot["accounts"][0]["cards"]["grants"] == []
    assert "grant-from-refusal" not in full
    if source == "older-snapshot":
        after_end = cc.parse_time(grant["ends_at"]) + timedelta(seconds=1)
        answers = _blind({"eligible": True, "grants": []})
        later = _pass(login, Wire(answers), after_end, snapshot, tmp_path)
        [row] = later["accounts"]
        assert row["status"] == "ok" and "lost" not in row
        assert "card-lost" not in kinds(cc.view(later, after_end, warn_days=5)["warnings"])


def test_cards_unlisted_since_falls_back_to_a_legacy_rows_at(tmp_path):
    login = Login(expires_in_s=90 * 86400)
    listed = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    refused_at = NOW + timedelta(days=1)
    legacy = _pass(login, Wire(_honest_answers("surface")), refused_at, listed, tmp_path)
    del legacy["accounts"][0]["cards_unlisted"]["since"]
    again_at = refused_at + timedelta(hours=6)
    again = _pass(login, Wire(_honest_answers("surface")), again_at, legacy, tmp_path)
    assert again["accounts"][0]["cards_unlisted"] == {
        "at": cc.iso_utc(again_at), "since": cc.iso_utc(refused_at), "ineligible_reason": "surface",
        "missing": False, "listed_at": _LISTED,
    }


def test_cards_unlisted_since_resets_when_the_reason_changes(tmp_path):
    login = Login(expires_in_s=90 * 86400)
    listed = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    refused = _pass(login, Wire(_honest_answers("surface")), NOW + timedelta(days=1), listed, tmp_path)
    changed_at = NOW + timedelta(days=2)
    changed = _pass(login, Wire(_honest_answers("cli_version")), changed_at, refused, tmp_path)
    assert changed["accounts"][0]["cards_unlisted"] == {
        "at": cc.iso_utc(changed_at), "since": cc.iso_utc(changed_at), "ineligible_reason": "cli_version",
        "missing": False, "listed_at": _LISTED,
    }


@pytest.mark.parametrize("blind_days", [13, 18], ids=["unlisted-before-the-end", "unlisted-after-the-end"])
def test_a_listing_that_comes_back_without_a_card_that_ended_unseen_records_no_loss(tmp_path, blind_days):
    """C-9.10 (D-CARDS-UA1): a card the last listing held unused, whose end fell while reads listed
    none, is not recorded lost by a listing that comes back without it: whether it was used before
    its end is unknown. A listing that still shows it past its end with a reset left records it,
    on the server's own word."""
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    blind = _pass(login, Wire(_blind({"eligible": False, "ineligible_reason": "surface", "grants": []})),
                  NOW + timedelta(days=blind_days), good, tmp_path)
    gone = _usage_with()
    gone["cedar_ember"]["grants"] = []
    back = NOW + timedelta(days=19)
    without = _pass(login, Wire({**healthy(), cc.CARDS_USAGE_URL: [(200, gone, None)]}), back, blind, tmp_path)
    assert without["accounts"][0]["status"] == "ok" and "lost" not in without["accounts"][0]
    still = _pass(login, Wire(healthy()), back, blind, tmp_path)
    assert still["accounts"][0]["lost"] == [{"grant": CARD, "at": cc.iso_utc(back), "reason": "expired"}]


def test_a_kept_cards_expiry_alert_says_the_sensor_cannot_read_cards_outside_claude_code(tmp_path):
    """C-9.10 (D-CARDS-UA1): the expiry alert of a card kept beside a refusal about the caller says
    the sensor cannot read reset cards outside Claude Code and to check Settings, Usage, never that
    the account is ineligible; beside a refusal about the account it keeps today's wording. The body
    names the place one way only: "Settings, Usage", as its first sentence does."""
    from subfleet.alerts import card_condition
    login = Login(expires_in_s=90 * 86400)
    good = _pass(login, Wire(healthy()), NOW, None, tmp_path)
    when = NOW + timedelta(days=13)              # the card ends 2026-10-22T16:00Z, inside five days
    for reason in ("surface", "cli_version", "tier"):
        kept = _pass(login, Wire(_blind({"eligible": False, "ineligible_reason": reason, "grants": []})), when,
                     good, tmp_path)
        [warning] = cc.view(kept, when, warn_days=5)["warnings"]
        body = card_condition(warning, when)["body"]
        assert warning["kind"] == "card-expiring" and warning["cards_readable"] is (reason == "tier")
        if reason == "tier":
            assert warning["unlisted"] == "ineligible: tier"
            assert f"the read at {cc.iso_utc(when)} listed none (ineligible: tier), so check Settings, Usage." in body
            assert "outside Claude Code" not in body
        else:
            assert warning["unlisted"] == f"server: {reason}"
            assert (f"This is the card as last listed {_LISTED}; the sensor cannot read reset cards outside Claude "
                    f"Code (server: {reason}; read at {cc.iso_utc(when)}), so whether it has been used since is "
                    f"unknown: check Settings, Usage." in body)
            assert "ineligible" not in body and "listed none" not in body
        assert "Settings > Usage" not in body and "Use it from Settings, Usage, Reset for free" in body


def test_c9_10_last_second():
    assert cc._iso_end("9999-12-31T23:59:59.5Z") == "9999-12-31T23:59:59Z"
