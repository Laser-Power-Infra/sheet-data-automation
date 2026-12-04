"""Registry + entry point used by the upload UI (api/app.py)."""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..archive.config import load_archive_config
from ..archive.form import FormError, submit_pdf
from ..cacmai_conductors.config import load_cacmai_config
from ..common.config import AppConfig, load_app_config
from ..common.errors import ConfigError, ParseError
from ..common.google import open_worksheet, sheet_op
from ..common.pdftext import extract_text
from . import cacmai_circular, ieema_cables_circular, ieema_circular, ieema_mvcc_circular
from .cacmai_circular import sync_rows

LOGGER = logging.getLogger(__name__)

MAX_PDF_BYTES = 10 * 1024 * 1024
FORM_TAB = "Form Responses 1"  # the "Monthly and Quarterly Circular" Google Form
BLANK_YEAR_WINDOW = dt.timedelta(days=60)

# "REF: BASIC PRICE INDEX CIRCULAR 07 A –JULY 2026" (A = mid-month LOT 2) / "... 09 SEPTEMBER 2026"
CACMAI_REF = re.compile(
    r"BASIC\s+PRICE\s+INDEX\s+CIRCULAR\s+\d+\s*(?:(A)\b)?[^A-Za-z0-9]*([A-Za-z]+)\s+(\d{4})",
    re.IGNORECASE,
)


def _month(name: str, year: str) -> dt.date:
    try:
        return dt.datetime.strptime(f"{name} {year}", "%B %Y").date()
    except ValueError as exc:
        raise ParseError(f"Could not read the circular month from {name!r} {year}.") from exc


def cacmai_form_entry(text: str, _parsed: object = None) -> tuple[str, dt.date]:
    match = CACMAI_REF.search(text)
    if not match:
        raise ParseError(
            "Could not find 'REF: BASIC PRICE INDEX CIRCULAR <no> <MONTH> <YEAR>' in this PDF, "
            "so the LOT and month for the form are unknown."
        )
    lot = "Cacmai-LOT 2" if match.group(1) else "Cacmai-LOT 1"
    return lot, _month(match.group(2), match.group(3))


def single_month(days) -> dt.date:
    months = {day.replace(day=1) for day in days}
    if len(months) != 1:
        raise ParseError("The circular's dates span more than one month; cannot pick the form month.")
    return months.pop()


@dataclass(frozen=True)
class Importer:
    label: str
    marker: str  # case-insensitive text every circular of this kind contains
    parse: Callable[[str], object]
    build_rows: Callable[[object], dict]
    columns: tuple[str, ...]
    backup_prefix: str
    tab_name: Callable[[], str]
    date_column: Callable[[], str] = lambda: "A"
    number_format_columns: tuple[str, ...] = ()  # given "0.00" after a write (rows may be unformatted)
    # (pdf text, parsed) -> (form "Type of Circular", first of month); None = not logged to the form
    form_entry: Callable[[str, object], tuple[str, dt.date]] | None = None


IMPORTERS: dict[str, Importer] = {
    "cacmai": Importer(
        label="CACMAI circular",
        marker="BASIC PRICE INDEX CIRCULAR",
        parse=cacmai_circular.parse_circular_text,
        build_rows=cacmai_circular.build_circular_rows,
        columns=cacmai_circular.TARGET_COLUMNS,
        backup_prefix="cacmai-import",
        tab_name=lambda: load_cacmai_config().tab_name,
        date_column=lambda: load_cacmai_config().date_column,
        form_entry=cacmai_form_entry,
    ),
    "ieema-conductor": Importer(
        label="IEEMA Conductor circular",
        marker="AL Conductor-LME",
        parse=ieema_circular.parse_ieema_text,
        build_rows=ieema_circular.build_ieema_rows,
        columns=ieema_circular.TARGET_COLUMNS,
        backup_prefix="ieema-import",
        tab_name=lambda: "IEEMA CONDUCTOR",
        form_entry=lambda _text, parsed: ("Ieema Conductor", single_month(parsed.dates)),
    ),
    "ieema-cables": Importer(
        label="IEEMA Cables circular",
        marker="IEEMA(PVC)CABLE",
        parse=ieema_cables_circular.parse_cables_text,
        build_rows=ieema_cables_circular.build_cables_rows,
        columns=ieema_cables_circular.TARGET_COLUMNS,
        backup_prefix="ieema-cables-import",
        tab_name=lambda: "IEEMA CABLES",
        number_format_columns=("W", "X", "Y", "Z", "AA", "AB", "AC"),
        form_entry=lambda _text, parsed: ("IEEMA Cable", parsed.month_start),
    ),
    "ieema-mvcc": Importer(
        label="IEEMA MVCC circular",
        marker="IEEMA(PVC)/MVCC",
        parse=ieema_mvcc_circular.parse_mvcc_text,
        build_rows=ieema_cables_circular.build_cables_rows,
        columns=ieema_mvcc_circular.TARGET_COLUMNS,
        backup_prefix="ieema-mvcc-import",
        tab_name=lambda: "IEEMA CABLES",
        number_format_columns=("AD",),
    ),
}


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).upper()


def validate_pdf(kind: str, data: bytes) -> str:
    """Return the PDF text, or raise ParseError with a user-facing message."""
    importer = IMPORTERS[kind]
    if not data.startswith(b"%PDF"):
        raise ParseError("That file is not a PDF.")
    if len(data) > MAX_PDF_BYTES:
        raise ParseError(f"PDF is larger than {MAX_PDF_BYTES // (1024 * 1024)} MB.")
    text = extract_text(data, layout=True)
    if not text.strip():
        raise ParseError("No text could be read from this PDF (scanned image?).")
    squashed = _squash(text)
    if _squash(importer.marker) not in squashed:
        for other_kind, other in IMPORTERS.items():
            if other_kind != kind and _squash(other.marker) in squashed:
                raise ParseError(
                    f"This looks like the {other.label}, not the {importer.label}. "
                    "Upload it in the matching section."
                )
        raise ParseError(f"This PDF does not look like a {importer.label}.")
    return text


@sheet_op
def _apply_number_format(worksheet, columns: tuple[str, ...], first_row: int, last_row: int) -> None:
    for column in columns:
        worksheet.format(
            f"{column}{first_row}:{column}{last_row}",
            {"numberFormat": {"type": "NUMBER", "pattern": "0.00"}},
        )


MAX_VALUE = 5_000_000  # Rs/MT prices are ~3-4 lakh; anything beyond is a mis-parse
DATE_WINDOW = (dt.timedelta(days=400), dt.timedelta(days=45))  # (past, future) vs today


def check_rows(rows: dict, today: dt.date | None = None) -> None:
    """Sanity-check parsed rows before the sheet is touched; raises ParseError."""
    today = today or dt.date.today()
    if not rows:
        raise ParseError("No dates could be read from this PDF.")
    first, last = min(rows), max(rows)
    if first < today - DATE_WINDOW[0] or last > today + DATE_WINDOW[1]:
        raise ParseError(
            f"Dates {first.isoformat()} to {last.isoformat()} look wrong for today ({today.isoformat()}). "
            "Check that this is the right circular."
        )
    for day, cells in rows.items():
        for column, value in cells.items():
            if not isinstance(value, int | float) or not 0 < value < MAX_VALUE:
                raise ParseError(f"Unreasonable value {value!r} for column {column} on {day.isoformat()}.")


def _timestamp(value: str) -> dt.date | None:
    try:
        return dt.datetime.strptime(value.strip(), "%m/%d/%Y %H:%M:%S").date()
    except ValueError:
        return None


def find_form_row(
    values: list[list[str]], form_type: str, month: dt.date, today: dt.date | None = None
) -> dict[str, object] | None:
    """Find an existing form row (A:F, header included) for this type + month + year."""
    today = today or dt.date.today()
    month_name = month.strftime("%B").casefold()
    for index, row in enumerate(values[1:], start=2):
        cells = [str(cell).strip() for cell in row] + [""] * 6
        stamp, _, year, name, kind, link = cells[:6]
        if kind.casefold() != form_type.casefold() or name.casefold() != month_name:
            continue
        logged = _timestamp(stamp)
        # Some hand entries left the year blank; trust them only when recent.
        if year == str(month.year) or (
            not year and logged is not None and today - logged <= BLANK_YEAR_WINDOW
        ):
            return {"row": index, "timestamp": stamp, "link": link}
    return None


@sheet_op
def _read_form_rows(app: AppConfig) -> list[list[str]]:
    return open_worksheet(app, tab_name=FORM_TAB).get_values("A:F")


def _form_status(app: AppConfig, entry: tuple[str, dt.date] | None) -> dict[str, object] | None:
    if entry is None:
        return None
    form_type, month = entry
    found = find_form_row(_read_form_rows(app), form_type, month)
    status: dict[str, object] = {
        "type": form_type,
        "month": month.strftime("%B"),
        "year": month.year,
        "status": "already" if found else "pending",
    }
    return {**status, **found} if found else status


def _log_form(form: dict[str, object], month: dt.date, filename: str, data: bytes) -> dict[str, object]:
    try:
        reply = submit_pdf(load_archive_config(), str(form["type"]), month, filename, data)
    except (FormError, ConfigError) as exc:
        # The sheet cells are already written; report, don't undo.
        LOGGER.warning("Form log failed for %s (%s): %s", form["type"], filename, exc)
        return {**form, "status": "failed", "error": str(exc)}
    return {**form, "status": "already" if reply.get("duplicate") else "added", "link": reply.get("url")}


def run_import(
    kind: str, data: bytes, *, apply: bool, filename: str = "circular.pdf"
) -> dict[str, object]:
    importer = IMPORTERS[kind]
    text = validate_pdf(kind, data)
    parsed = importer.parse(text)
    rows = importer.build_rows(parsed)
    check_rows(rows)
    entry = importer.form_entry(text, parsed) if importer.form_entry else None
    days = sorted(rows)
    app = load_app_config()
    form = _form_status(app, entry)
    worksheet = open_worksheet(app, tab_name=importer.tab_name())
    summary = sync_rows(
        worksheet,
        rows,
        date_column=importer.date_column(),
        apply=apply,
        columns=importer.columns,
        backup_prefix=importer.backup_prefix,
    )
    preview = summary["preview"]
    if apply and preview and importer.number_format_columns:
        written = [item["row"] for item in preview]
        _apply_number_format(worksheet, importer.number_format_columns, min(written), max(written))
    if apply and form and form["status"] == "pending" and entry:
        form = _log_form(form, entry[1], filename, data)
    return {
        "form": form,
        **summary,
        "kind": kind,
        "label": importer.label,
        "tab": importer.tab_name(),
        "applied": apply,
        "first_date": days[0].isoformat(),
        "last_date": days[-1].isoformat(),
    }
