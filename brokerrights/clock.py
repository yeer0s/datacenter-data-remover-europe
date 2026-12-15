"""Deadline arithmetic for the statutory response clock (PLAN.md WP06a).

The clock follows D12 and the EDPB examples E03/E04:

* the receipt date is the local calendar date of the SMTP ``250`` reply to
  ``DATA`` (D12, B04);
* one month means the same day number in the next month, falling back to the
  last day of a shorter month (E03);
* a Saturday or Sunday rolls to the following Monday (E04);
* an extension notified inside the first month moves the deadline to the later
  of ``add_months(receipt, 3)`` and ``add_months(add_months(receipt, 1), 2)``
  (L03, E05; the later-of-two-readings rule is our own reading, B01);
* a pause adds its whole days to the due date (D12, B19).

Every value handled here is a :class:`datetime.date`; the clock does no
time-of-day arithmetic.  Public holidays are not modelled (B02).
"""

from __future__ import annotations

import calendar
import datetime as _dt
from collections.abc import MutableMapping
from typing import Any


# ---------------------------------------------------------------------------
# Calendar arithmetic
# ---------------------------------------------------------------------------


def add_months(d: _dt.date, n: int) -> _dt.date:
    """Return *d* moved by *n* months, keeping the day number where possible.

    When the target month is shorter than the day number, its last day is
    used: 31 August + 1 month is 30 September (E03 Example 33).
    """
    month_index = d.year * 12 + (d.month - 1) + n
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    last_day = calendar.monthrange(year, month)[1]
    return _dt.date(year, month, min(d.day, last_day))


def roll_weekend(d: _dt.date) -> _dt.date:
    """Move a Saturday or Sunday to the following Monday (E04).

    No holiday calendar is applied: B02 records that national holidays are not
    modelled.
    """
    weekday = d.weekday()
    if weekday == 5:  # Saturday
        return d + _dt.timedelta(days=2)
    if weekday == 6:  # Sunday
        return d + _dt.timedelta(days=1)
    return d


# ---------------------------------------------------------------------------
# Statutory deadlines
# ---------------------------------------------------------------------------


def response_due(receipt: _dt.date, paused_days: int = 0) -> _dt.date:
    """Return the one-month statutory response date for *receipt*.

    Paused whole days are added first, then a weekend roll is applied (E02,
    E03, E04).
    """
    due = add_months(receipt, 1) + _dt.timedelta(days=paused_days)
    return roll_weekend(due)


def extended_due(receipt: _dt.date, paused_days: int = 0) -> _dt.date:
    """Return the extended (three-month) date for an Article 12(3) extension.

    The date is the later of the two readings of L03/E05, so a month-end
    fallback can never make a reminder come early (B01).  Paused whole days
    are added before the weekend roll.
    """
    three_months = add_months(receipt, 3)
    first_then_two = add_months(add_months(receipt, 1), 2)
    due = max(three_months, first_then_two) + _dt.timedelta(days=paused_days)
    return roll_weekend(due)


def extension_valid(
    receipt: _dt.date, notice_date: _dt.date, paused_days: int = 0
) -> bool:
    """True when an extension notice arrived within one month of receipt (L03)."""
    return notice_date <= response_due(receipt, paused_days)


#: Time zone for turning a stored UTC timestamp into a local date; ``None`` = the machine's own.
#: Tests set it to put the clock west of UTC (the ``TZ`` variable does not work on Windows).
LOCAL_TZ: _dt.tzinfo | None = None


def receipt_date_from_smtp(local_dt: _dt.datetime) -> _dt.date:
    """Return the local calendar date of the SMTP ``250`` reply to ``DATA`` (D12).

    An aware datetime is converted to the local time zone first; a naive one is
    already local, as its name says (B04).
    """
    if local_dt.tzinfo is not None:
        return local_dt.astimezone(LOCAL_TZ).date()
    return local_dt.date()


# ---------------------------------------------------------------------------
# Pausing a deadline
# ---------------------------------------------------------------------------


def _get(row: Any, key: str, default: Any = None) -> Any:
    """Read *key* from a mapping or a simple attribute object."""
    if isinstance(row, MutableMapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _set(row: Any, key: str, value: Any) -> None:
    """Write *key* on a mutable mapping or a simple attribute object."""
    if isinstance(row, MutableMapping):
        row[key] = value
        return
    setattr(row, key, value)


def _as_date(value: Any) -> _dt.date:
    """Turn a date, datetime or ISO-8601 date string into a date."""
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    return _dt.date.fromisoformat(str(value))


def pause(deadline_row: Any, on: _dt.date) -> None:
    """Start a pause on *on* if the deadline is not paused already (D12, B19).

    The row is a mutable mapping (or a simple object) with the columns of the
    ``deadlines`` table; this function only changes ``paused_from``.
    """
    if _get(deadline_row, "paused_from") is None:
        _set(deadline_row, "paused_from", _as_date(on).isoformat())


def resume(deadline_row: Any, on: _dt.date) -> int:
    """End a pause on *on* and return the deadline's total paused days.

    The number of whole days between ``paused_from`` and *on* is added to
    ``paused_days`` and ``paused_from`` is cleared (D12, B19).  A deadline
    that is not paused is left unchanged.
    """
    paused_from = _get(deadline_row, "paused_from")
    paused_days = int(_get(deadline_row, "paused_days", 0) or 0)
    if paused_from is None:
        return paused_days
    paused_days += (_as_date(on) - _as_date(paused_from)).days
    _set(deadline_row, "paused_days", paused_days)
    _set(deadline_row, "paused_from", None)
    return paused_days
