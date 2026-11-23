from __future__ import annotations

import datetime as dt

import pytest

from sheet_data_automation.common.errors import ParseError
from sheet_data_automation.oneoff.importers import check_rows

TODAY = dt.date(2026, 11, 16)


def test_good_rows_pass() -> None:
    check_rows({dt.date(2026, 10, 1): {"C": 387650, "E": 2900.5}}, TODAY)


@pytest.mark.parametrize("value", [0, -5, 9_999_999, float("nan"), "12"])
def test_bad_value_rejected(value) -> None:
    with pytest.raises(ParseError, match="Unreasonable value"):
        check_rows({dt.date(2026, 10, 1): {"C": value}}, TODAY)


@pytest.mark.parametrize("day", [dt.date(2030, 1, 1), dt.date(2020, 1, 1)])
def test_bad_dates_rejected(day) -> None:
    with pytest.raises(ParseError, match="look wrong"):
        check_rows({day: {"C": 1}}, TODAY)


def test_empty_rejected() -> None:
    with pytest.raises(ParseError, match="No dates"):
        check_rows({}, TODAY)


def test_cacmai_ref_line_gives_lot_and_month() -> None:
    import datetime as dt

    import pytest

    from sheet_data_automation.common.errors import ParseError
    from sheet_data_automation.oneoff.importers import cacmai_form_entry

    assert cacmai_form_entry("REF: BASIC PRICE INDEX CIRCULAR 07 A –JULY 2026 17.07.2026") == (
        "Cacmai-LOT 2", dt.date(2026, 7, 1))
    assert cacmai_form_entry("REF: BASIC PRICE INDEX CIRCULAR 09 SEPTEMBER 2026 01.09.2026") == (
        "Cacmai-LOT 1", dt.date(2026, 9, 1))
    # "A" of AUGUST must not be read as the LOT 2 marker
    assert cacmai_form_entry("REF:  Basic Price Index Circular 08 AUGUST 2026") == (
        "Cacmai-LOT 1", dt.date(2026, 8, 1))
    assert cacmai_form_entry("BASIC PRICE INDEX CIRCULAR 08A-AUGUST 2026") == (
        "Cacmai-LOT 2", dt.date(2026, 8, 1))
    with pytest.raises(ParseError):
        cacmai_form_entry("no reference line here")


def test_find_form_row_matches_type_month_year() -> None:
    import datetime as dt

    from sheet_data_automation.oneoff.importers import find_form_row

    rows = [
        ["Timestamp", "Email", "year", "Month", "Type", "link"],
        ["11/23/2026 15:16:24", "", "2025", "October", "IEEMA Cable", "https://a"],
        ["11/23/2026 14:55:23", "", "2026", "November", "Cacmai-LOT 1", "https://b"],
        ["11/20/2026 10:00:00", "", "", "October", "Ieema Conductor", "https://c"],
        ["1/31/2026 11:57:58", "", "", "October", "Ieema Cable", "https://d"],
    ]
    today = dt.date(2026, 11, 23)
    oct26, nov26 = dt.date(2026, 10, 1), dt.date(2026, 11, 1)
    assert find_form_row(rows, "Cacmai-LOT 1", nov26, today)["row"] == 3
    assert find_form_row(rows, "cacmai-lot 1", nov26, today)["link"] == "https://b"
    assert find_form_row(rows, "Cacmai-LOT 2", nov26, today) is None
    # Year 2025 typo row is not counted as Oct 2026; old blank-year row is too old.
    assert find_form_row(rows, "IEEMA Cable", oct26, today) is None
    # Recent blank-year row counts.
    assert find_form_row(rows, "Ieema Conductor", oct26, today)["row"] == 4
