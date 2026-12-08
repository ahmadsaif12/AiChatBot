"""Bikram Sambat (BS) <-> Gregorian (AD) date conversion helpers.

The BS calendar is a per-year lookup table, so conversion uses the
maintained ``nepali-datetime`` package - never a formula or a web date API.
Report filtering still uses the accounting API's own ``Month_Name``/``Vmiti``
fields; these helpers are for display and for validating user-typed BS dates.
"""

from datetime import date

import nepali_datetime


class NepaliDateError(ValueError):
    """Raised when a value is not a valid BS/AD date."""


def ad_to_bs(day: date) -> str:
    """Convert a Gregorian date to a BS date string (YYYY-MM-DD)."""
    try:
        converted = nepali_datetime.date.from_datetime_date(day)
    except (TypeError, ValueError, AttributeError) as exc:
        raise NepaliDateError(f"cannot convert AD date {day.isoformat()}") from exc
    return converted.strftime("%Y-%m-%d")


def bs_to_ad(value: str) -> date:
    """Convert a BS date string (YYYY-MM-DD) to a Gregorian date."""
    text = value.strip()
    if not text:
        raise NepaliDateError("BS date is required")
    try:
        year, month, day_number = (int(part) for part in text.split("-"))
        converted = nepali_datetime.date(year, month, day_number)
    except (TypeError, ValueError) as exc:
        raise NepaliDateError(f"invalid BS date {value!r}; expected YYYY-MM-DD") from exc
    return converted.to_datetime_date()


def validate_bs_date(value: str) -> bool:
    """Whether a string is a real BS date."""
    try:
        bs_to_ad(value)
    except NepaliDateError:
        return False
    return True
