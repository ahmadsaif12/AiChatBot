from datetime import date

import pytest

from app.nepali_calendar import NepaliDateError, ad_to_bs, bs_to_ad, validate_bs_date


def test_conversion_matches_verified_api_records() -> None:
    # Shrawan 2082 started on 2025-07-17 according to the sales API records.
    assert bs_to_ad("2082-04-01") == date(2025, 7, 17)
    assert ad_to_bs(date(2025, 7, 17)) == "2082-04-01"


def test_round_trip() -> None:
    for day in (date(2025, 12, 16), date(2026, 1, 14), date(2026, 4, 15)):
        assert bs_to_ad(ad_to_bs(day)) == day


def test_rejects_invalid_dates() -> None:
    assert validate_bs_date("2082-13-01") is False
    assert validate_bs_date("not-a-date") is False
    assert validate_bs_date("") is False
    with pytest.raises(NepaliDateError):
        bs_to_ad("2082-13-01")
