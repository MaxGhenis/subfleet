"""C-6.17a. Synthetic observations only, including the two disk budgets in #408."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st

from subfleet.capacity import (
    Booking, Commitment, Dropped, Observation, Request, Reservation, Verdict, evaluate,
)

GB = 1_000_000_000
NOW = datetime(2026, 12, 13, 15, 17, tzinfo=UTC)
TICK = timedelta(seconds=1)
VOLUME = Observation(now=NOW, free_bytes=49 * GB, floor_bytes=42 * GB,
                     margin_bytes=0, stop=False, ledger_present=True)
BUILD = Booking("fake-booking", "fake-builder", "fake-build", 5 * GB, 2 * GB, NOW + TICK, True)
ATTEMPT = Reservation("fake-attempt", "fake-build", 4 * GB, 0)
REQUEST = Request("fake-next", "fake-caller", 4 * GB)


@pytest.mark.parametrize("peak, decision, shortfall", [
    (3 * GB, "fit", 0),
    (4 * GB, "fit", 0),
    (4 * GB + 1, "shortfall", 1),
    (5 * GB, "shortfall", GB),
])
def test_fits_and_shortfalls(peak, decision, shortfall):
    request = replace(REQUEST, peak_bytes=peak)
    result = evaluate(replace(VOLUME, bookings=(BUILD,)), request)
    assert isinstance(result, Verdict)
    assert result.coverage == "complete"
    assert result.decision == decision
    assert result.counted == (Commitment(BUILD, BUILD.owner, 3 * GB),)
    assert result.counted[0].outstanding_gb == result.outstanding_gb == 3
    assert result.headroom_bytes == 4 * GB
    assert result.request == request
    assert result.additional_bytes == request.peak_bytes
    assert result.shortfall_bytes == shortfall


def test_margin_can_put_headroom_below_zero():
    volume = replace(VOLUME, free_bytes=66_040_000_000, floor_bytes=63 * GB,
                     margin_bytes=5_480_000_000)
    result = evaluate(volume, replace(REQUEST, peak_bytes=260_000_000))
    assert result.decision == "shortfall"
    assert result.now == NOW
    assert (result.free_gb, result.margin_gb, result.floor_gb) == (66.04, 5.48, 63.0)
    assert result.peak_gb == result.additional_gb == 0.26
    assert result.headroom_bytes == -2_440_000_000
    assert result.headroom_gb == -2.44
    assert result.shortfall_bytes == 2_700_000_000
    assert result.shortfall_gb == 2.70


def test_one_byte_matters_even_above_float_precision():
    volume = replace(VOLUME, free_bytes=VOLUME.floor_bytes + 2**54)
    result = evaluate(volume, replace(REQUEST, peak_bytes=2**54 + 1))
    assert result.decision == "shortfall"
    assert result.shortfall_bytes == 1


def test_largest_remaining_write_wins_and_distinct_requests_add():
    replay = replace(BUILD, booking_id="fake-replay", realized_bytes=4 * GB)
    other = replace(ATTEMPT, attempt_id="fake-other-attempt", request_id="fake-other",
                    realized_bytes=2 * GB)
    volume = replace(VOLUME, bookings=(BUILD, replay, BUILD), reservations=(other, ATTEMPT, ATTEMPT))
    result = evaluate(volume, REQUEST)
    assert result.counted == (
        Commitment(ATTEMPT, BUILD.owner, 4 * GB),
        Commitment(other, "daemon", 2 * GB),
    )
    assert [item.request_id for item in result.counted] == ["fake-build", "fake-other"]
    assert result.outstanding_bytes == 6 * GB
    assert result.headroom_bytes == GB
    assert result.shortfall_bytes == 3 * GB
    assert [item.source for item in result.dropped] == [BUILD, replay]
    assert all("same request" in item.reason for item in result.dropped)


@pytest.mark.parametrize("realized", [GB, 2 * GB])
def test_booking_wins_a_tie_or_a_smaller_reservation(realized):
    attempt = replace(ATTEMPT, realized_bytes=realized)
    result = evaluate(replace(VOLUME, bookings=(BUILD,), reservations=(attempt,)), REQUEST)
    assert result.counted == (Commitment(BUILD, BUILD.owner, 3 * GB),)
    assert [item.source for item in result.dropped] == [attempt]


@pytest.mark.parametrize("winner, loser, outstanding", [
    ((4, 1), (5, 2), 3 * GB),  # Equal outstanding, lower peak wins.
    ((4, 6), (5, 5), 0),       # Both clamped to zero, peak still comes first.
    ((4, 4), (4, 5), 0),       # Equal peak too, lower realized wins.
])
def test_same_attempt_ties_are_resolved_in_both_orders(winner, loser, outstanding):
    first = replace(ATTEMPT, peak_bytes=winner[0] * GB, realized_bytes=winner[1] * GB)
    second = replace(ATTEMPT, peak_bytes=loser[0] * GB, realized_bytes=loser[1] * GB)
    for rows in ((first, second), (second, first)):
        result = evaluate(replace(VOLUME, reservations=rows), REQUEST)
        assert result.counted == (Commitment(first, "daemon", outstanding),)
        assert [item.source for item in result.dropped] == [second]


def test_replay_keeps_its_remaining_commitment_without_a_second_charge():
    request = Request(BUILD.request_id, BUILD.owner, BUILD.peak_bytes)
    volume = replace(VOLUME, free_bytes=45 * GB, bookings=(BUILD,))
    result = evaluate(volume, request)
    assert result.outstanding_bytes == 3 * GB
    assert result.headroom_bytes == result.additional_bytes == result.shortfall_bytes == 0
    assert result.decision == "fit"


def test_replay_charges_growth_above_the_booked_peak():
    volume = replace(VOLUME, free_bytes=45 * GB, bookings=(BUILD,))
    result = evaluate(volume, Request(BUILD.request_id, BUILD.owner, 6 * GB))
    assert result.outstanding_bytes == 3 * GB
    assert result.headroom_bytes == 0
    assert result.additional_bytes == result.shortfall_bytes == GB
    assert result.decision == "shortfall"


def test_replay_uses_the_largest_eligible_peak_even_when_another_row_wins():
    expired = replace(BUILD, booking_id="fake-expired", peak_bytes=9 * GB,
                      expires_at=NOW, writer_alive=False)
    attempt = replace(ATTEMPT, peak_bytes=6 * GB, realized_bytes=4 * GB)
    volume = replace(VOLUME, bookings=(BUILD, expired), reservations=(attempt,))
    request = Request(BUILD.request_id, BUILD.owner, 7 * GB)
    result = evaluate(volume, request)
    assert result.counted == (Commitment(BUILD, BUILD.owner, 3 * GB),)
    assert result.additional_bytes == GB
    assert evaluate(volume, replace(request, peak_bytes=4 * GB)).additional_bytes == 0


def test_matching_attempts_and_replayed_request_share_one_charge():
    request = Request(BUILD.request_id, BUILD.owner, BUILD.peak_bytes)
    retry = replace(ATTEMPT, attempt_id="fake-retry", realized_bytes=2 * GB)
    other = replace(BUILD, booking_id="fake-other-booking", request_id="fake-other")
    volume = replace(VOLUME, bookings=(BUILD, other), reservations=(retry, ATTEMPT))
    result = evaluate(volume, request)
    assert result.counted == (
        Commitment(ATTEMPT, BUILD.owner, 4 * GB),
        Commitment(other, BUILD.owner, 3 * GB),
    )
    assert result.outstanding_bytes == 7 * GB
    assert result.peak_gb == 5
    assert result.additional_gb == 0
    assert result.decision == "fit"


def test_writes_past_peak_give_no_credit_and_daemon_replay_adds_nothing():
    attempt = replace(ATTEMPT, request_id=REQUEST.request_id, realized_bytes=5 * GB)
    result = evaluate(replace(VOLUME, reservations=(attempt,)), REQUEST)
    assert result.counted == (Commitment(attempt, REQUEST.owner, 0),)
    assert result.headroom_bytes == 7 * GB
    assert result.additional_bytes == 0


@pytest.mark.parametrize("alive", [True, None, False])
def test_expired_booking_needs_confirmed_death_to_release(alive):
    booking = replace(BUILD, expires_at=NOW - TICK, writer_alive=alive)
    result = evaluate(replace(VOLUME, bookings=(booking,)), REQUEST)
    if alive is False:
        assert result.counted == ()
        assert result.dropped == (Dropped(booking, "expired and writer confirmed dead"),)
        assert result.headroom_bytes == 7 * GB
    else:
        assert result.counted == (Commitment(booking, BUILD.owner, 3 * GB),)
        assert result.dropped == ()
        assert result.headroom_bytes == 4 * GB


def test_expiry_boundary_precedes_matching_and_does_not_release_an_attempt():
    dead = replace(BUILD, writer_alive=False)
    attempt = replace(ATTEMPT, realized_bytes=3 * GB)
    volume = replace(VOLUME, bookings=(dead,), reservations=(attempt,))
    assert evaluate(volume, REQUEST).outstanding_bytes == 3 * GB
    expired = replace(volume, now=dead.expires_at)
    assert evaluate(expired, REQUEST).counted == (Commitment(attempt, "daemon", GB),)
    retry = replace(REQUEST, request_id=dead.request_id)
    assert evaluate(replace(expired, reservations=()), retry).additional_bytes == retry.peak_bytes


@pytest.mark.parametrize("peak", [GB, 4 * GB])
def test_missing_ledger_preserves_known_numbers_but_cannot_predict_fit(peak):
    volume = replace(VOLUME, ledger_present=False, reservations=(ATTEMPT,))
    result = evaluate(volume, replace(REQUEST, peak_bytes=peak))
    assert result.coverage == "incomplete"
    assert result.decision == "unknown"
    assert result.outstanding_bytes == 4 * GB
    assert result.headroom_bytes == 3 * GB
    assert result.shortfall_bytes == max(0, peak - 3 * GB)


def test_stop_overrides_even_an_absent_ledger_with_room():
    result = evaluate(replace(VOLUME, stop=True, ledger_present=False), REQUEST)
    assert result.decision == "stop"
    assert result.coverage == "incomplete"
    assert result.headroom_bytes == 7 * GB
    assert result.shortfall_bytes == 0


def test_restart_reconstructs_the_same_explanation():
    before = evaluate(replace(VOLUME, bookings=(BUILD,), reservations=(ATTEMPT,)), REQUEST)
    evaluate(replace(VOLUME, stop=True, now=NOW + TICK), REQUEST)
    rebuilt = replace(VOLUME, bookings=(replace(BUILD),), reservations=(replace(ATTEMPT),))
    assert evaluate(rebuilt, replace(REQUEST)) == before


@pytest.mark.parametrize("record, field", [
    (BUILD, "peak_bytes"),
    (BUILD, "realized_bytes"),
    (ATTEMPT, "peak_bytes"),
    (ATTEMPT, "realized_bytes"),
    (VOLUME, "free_bytes"),
    (VOLUME, "floor_bytes"),
    (VOLUME, "margin_bytes"),
    (REQUEST, "peak_bytes"),
])
@pytest.mark.parametrize("invalid", [-1, True, 0.5, 2**63])
def test_rejects_invalid_byte_counts(record, field, invalid):
    with pytest.raises(ValueError):
        replace(record, **{field: invalid})


def test_largest_byte_count_is_valid_for_display():
    peak = 2**63 - 1
    result = evaluate(replace(VOLUME, free_bytes=peak), replace(REQUEST, peak_bytes=peak))
    assert result.free_gb == result.peak_gb == peak / GB
    assert result.shortfall_bytes == VOLUME.floor_bytes


@pytest.mark.parametrize("invalid", [NOW.replace(tzinfo=None), NOW.astimezone(timezone(TICK)), None])
def test_timestamps_require_aware_utc_at_construction(invalid):
    with pytest.raises(ValueError, match="now"):
        replace(VOLUME, now=invalid)
    with pytest.raises(ValueError, match="expires_at") as error:
        replace(BUILD, expires_at=invalid)
    assert BUILD.booking_id in str(error.value)


def test_named_zero_offset_is_utc():
    now = NOW.astimezone(timezone(timedelta(0), "UTC+00"))
    booking = replace(BUILD, expires_at=now, writer_alive=False)
    assert evaluate(replace(VOLUME, now=now, bookings=(booking,)), REQUEST).counted == ()


@pytest.mark.parametrize("invalid", [0, 1, "false"])
def test_writer_status_requires_bool_or_none_at_construction(invalid):
    with pytest.raises(ValueError, match="writer_alive"):
        replace(BUILD, writer_alive=invalid)


# Small ID pools deliberately generate replays, ties and conflicting observations.
ids = st.sampled_from(["fake-build", "fake-other", "fake-next"])
sizes = st.integers(0, 10 * GB)
bookings = st.builds(
    Booking, st.sampled_from(["fake-b1", "fake-b2"]), st.sampled_from(["fake-x", "fake-y"]),
    ids, sizes, sizes, st.sampled_from([NOW - TICK, NOW, NOW + TICK]), st.none() | st.booleans(),
)
reservations = st.builds(Reservation, st.sampled_from(["fake-a1", "fake-a2"]), ids, sizes, sizes)
volumes = st.builds(
    Observation, now=st.just(NOW), free_bytes=sizes, floor_bytes=sizes, margin_bytes=sizes,
    stop=st.booleans(), ledger_present=st.booleans(),
    bookings=st.lists(bookings, max_size=6).map(tuple),
    reservations=st.lists(reservations, max_size=6).map(tuple),
)
requests = st.builds(Request, ids, st.just("fake-caller"), sizes)


# Hypothesis also uses the deadline to budget input generation. The first
# volume draws can take several seconds on a shared build host.
@settings(deadline=timedelta(seconds=2))
@given(volumes, requests, st.data())
def test_input_order_does_not_change_the_entire_verdict(volume, request, data):
    shuffled = replace(volume, bookings=tuple(data.draw(st.permutations(volume.bookings))),
                       reservations=tuple(data.draw(st.permutations(volume.reservations))))
    assert evaluate(shuffled, request) == evaluate(volume, request)


@given(volumes, requests, bookings | reservations)
def test_exact_duplicate_does_not_change_even_the_explanation(volume, request, row):
    field = "bookings" if isinstance(row, Booking) else "reservations"
    rows = getattr(volume, field)
    once = replace(volume, **{field: (*rows, row)})
    twice = replace(volume, **{field: (*rows, row, row)})
    assert evaluate(twice, request) == evaluate(once, request)


@given(volumes, requests, sizes)
def test_more_free_bytes_increase_headroom_by_the_same_amount(volume, request, extra):
    more = replace(volume, free_bytes=volume.free_bytes + extra)
    assert evaluate(more, request).headroom_bytes == evaluate(volume, request).headroom_bytes + extra


@given(volumes, requests)
def test_stop_always_blocks(volume, request):
    assert evaluate(replace(volume, stop=True), request).decision == "stop"
