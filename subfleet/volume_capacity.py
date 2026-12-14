"""Observation-only disk capacity for one volume (C-6.17a).

The caller supplies the entire snapshot, including comparable UTC timestamps.
All arithmetic is in bytes. Only the display properties convert to decimal GB.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
from typing import Literal

_GB = 1_000_000_000


def _check_bytes(*amounts: int) -> None:
    for amount in amounts:
        if type(amount) is not int or not 0 <= amount < 2**63:
            raise ValueError("byte counts must be integers from 0 through 2**63 - 1")


def _check_utc(value: datetime, field: str) -> None:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError(f"{field} must be a timezone-aware UTC datetime")


@dataclass(frozen=True)
class Booking:
    booking_id: str
    owner: str
    request_id: str
    peak_bytes: int
    realized_bytes: int
    expires_at: datetime
    writer_alive: bool | None

    def __post_init__(self) -> None:
        _check_bytes(self.peak_bytes, self.realized_bytes)
        _check_utc(self.expires_at, f"Booking.expires_at for {self.booking_id!r}")
        if self.writer_alive is not None and type(self.writer_alive) is not bool:
            raise ValueError(f"Booking.writer_alive for {self.booking_id!r} must be True, False or None")


@dataclass(frozen=True)
class Reservation:
    attempt_id: str
    request_id: str
    peak_bytes: int
    realized_bytes: int

    def __post_init__(self) -> None:
        _check_bytes(self.peak_bytes, self.realized_bytes)


@dataclass(frozen=True)
class Observation:
    now: datetime
    free_bytes: int
    floor_bytes: int
    margin_bytes: int
    stop: bool
    ledger_present: bool
    bookings: tuple[Booking, ...] = ()
    reservations: tuple[Reservation, ...] = ()

    def __post_init__(self) -> None:
        _check_bytes(self.free_bytes, self.floor_bytes, self.margin_bytes)
        _check_utc(self.now, "Observation.now")


@dataclass(frozen=True)
class Request:
    request_id: str
    owner: str
    peak_bytes: int

    def __post_init__(self) -> None:
        _check_bytes(self.peak_bytes)


@dataclass(frozen=True)
class Commitment:
    """The source that set the charge, with the original request's owner."""

    source: Booking | Reservation
    owner: str
    outstanding_bytes: int

    @property
    def request_id(self) -> str:
        return self.source.request_id

    @property
    def outstanding_gb(self) -> float:
        return self.outstanding_bytes / _GB


@dataclass(frozen=True)
class Dropped:
    source: Booking | Reservation
    reason: str


@dataclass(frozen=True)
class Verdict:
    """The arithmetic is available even for a stop or incomplete coverage."""

    decision: Literal["fit", "shortfall", "stop", "unknown"]
    coverage: Literal["complete", "incomplete"]
    now: datetime
    free_bytes: int
    floor_bytes: int
    margin_bytes: int
    counted: tuple[Commitment, ...]
    dropped: tuple[Dropped, ...]
    outstanding_bytes: int
    headroom_bytes: int
    request: Request
    additional_bytes: int
    shortfall_bytes: int

    @property
    def free_gb(self) -> float:
        return self.free_bytes / _GB

    @property
    def floor_gb(self) -> float:
        return self.floor_bytes / _GB

    @property
    def margin_gb(self) -> float:
        return self.margin_bytes / _GB

    @property
    def outstanding_gb(self) -> float:
        return self.outstanding_bytes / _GB

    @property
    def headroom_gb(self) -> float:
        return self.headroom_bytes / _GB

    @property
    def peak_gb(self) -> float:
        return self.request.peak_bytes / _GB

    @property
    def additional_gb(self) -> float:
        return self.additional_bytes / _GB

    @property
    def shortfall_gb(self) -> float:
        return self.shortfall_bytes / _GB


def _outstanding(row: Booking | Reservation) -> int:
    return max(row.peak_bytes - row.realized_bytes, 0)


def _order(row: Booking | Reservation) -> tuple:
    """Largest outstanding first per request. Prefer a booking on a tie.

    Break even conflicting observations of the same source deterministically.
    """
    if isinstance(row, Booking):
        source = (0, row.booking_id, row.owner, row.expires_at, str(row.writer_alive))
    else:
        source = (1, row.attempt_id)
    return row.request_id, -_outstanding(row), source, row.peak_bytes, row.realized_bytes


def evaluate(observation: Observation, request: Request) -> Verdict:
    """Explain whether this request fits, without reserving anything.

    Identical copies are a single observation, even in the explanation.
    A replay adds only growth above its largest eligible declared peak.
    """
    rows = dict.fromkeys(chain(observation.bookings, observation.reservations))
    largest: dict[str, Booking | Reservation] = {}
    owners: dict[str, str] = {}
    previous_peak = 0
    dropped = []
    for row in sorted(rows, key=_order):
        if isinstance(row, Booking):
            if row.expires_at <= observation.now and row.writer_alive is False:
                dropped.append(Dropped(row, "expired and writer confirmed dead"))
                continue
            owners.setdefault(row.request_id, row.owner)
        # The largest declared peak and largest outstanding can come from different rows.
        if row.request_id == request.request_id:
            previous_peak = max(previous_peak, row.peak_bytes)
        if row.request_id in largest:
            dropped.append(Dropped(row, "same request counted at its largest outstanding amount"))
        else:
            largest[row.request_id] = row

    # A reservation carries no owner. Use the matching booking's owner even
    # when the reservation won, then the caller for a replay, else the daemon.
    owners.setdefault(request.request_id, request.owner)
    counted = tuple(
        Commitment(row, owners.get(key, "daemon"), _outstanding(row))
        for key, row in largest.items()
    )
    outstanding = sum(item.outstanding_bytes for item in counted)
    headroom = observation.free_bytes - observation.floor_bytes - observation.margin_bytes - outstanding
    additional = max(request.peak_bytes - previous_peak, 0)
    shortfall = max(additional - headroom, 0)
    if observation.stop:
        decision = "stop"
    elif not observation.ledger_present:
        decision = "unknown"
    elif shortfall:
        decision = "shortfall"
    else:
        decision = "fit"

    return Verdict(
        decision=decision,
        coverage="complete" if observation.ledger_present else "incomplete",
        now=observation.now,
        free_bytes=observation.free_bytes,
        floor_bytes=observation.floor_bytes,
        margin_bytes=observation.margin_bytes,
        counted=counted,
        dropped=tuple(dropped),
        outstanding_bytes=outstanding,
        headroom_bytes=headroom,
        request=request,
        additional_bytes=additional,
        shortfall_bytes=shortfall,
    )
