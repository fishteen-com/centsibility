"""Shared OpenPyXL styling, column-spec table writer, and auto-sizing helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

HEADER_FILL = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
SECTION_FILL = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
GROUP_FILL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)
BOLD_FONT = Font(bold=True)

CURRENCY_FMT = "$#,##0.00;($#,##0.00);$0.00"
PCT_FMT = "0.00%"
SIGNED_PCT_FMT = "+0.0%;-0.0%;0.0%"

CellFmt = Literal["currency", "pct", "signed_pct"] | None


@dataclass(frozen=True)
class ColumnSpec[T]:
    """Declarative column spec tying header text, row extractor, and number format together."""

    header: str
    getter: Callable[[T], Any]
    fmt: CellFmt = None


def style_header_row(ws: Worksheet, row_idx: int, col_count: int) -> None:
    """Apply standard dark-slate bold styling to a header row."""
    for col in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT


def autosize_columns(ws: Worksheet, *, max_rows: int = 250, max_width: int = 44) -> None:
    """Set readable column widths by sampling up to `max_rows` rows."""
    scan_limit = min(ws.max_row + 1, max_rows + 1)
    for col_idx in range(1, ws.max_column + 1):
        max_len = 10
        for row_idx in range(1, scan_limit):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, min(len(str(val)) + 3, max_width))
        ws.column_dimensions[get_column_letter(col_idx)].width = max_len


def style_table_sheet(
    ws: Worksheet,
    *,
    currency_cols: set[int] | None = None,
    pct_cols: set[int] | None = None,
    max_width: int = 42,
) -> None:
    """Freeze top row, style header row, apply column formats, and autosize columns."""
    ws.freeze_panes = "A2"
    style_header_row(ws, 1, ws.max_column)
    curr = currency_cols or set()
    pcts = pct_cols or set()

    for row_idx in range(2, ws.max_row + 1):
        for col_idx in curr:
            c = ws.cell(row=row_idx, column=col_idx)
            if isinstance(c.value, (Decimal, int, float)):
                c.number_format = CURRENCY_FMT
        for col_idx in pcts:
            c = ws.cell(row=row_idx, column=col_idx)
            if isinstance(c.value, (Decimal, int, float)):
                c.number_format = PCT_FMT

    autosize_columns(ws, max_rows=200, max_width=max_width)


def populate_sheet_from_specs[T](
    ws: Worksheet,
    columns: tuple[ColumnSpec[T], ...],
    rows: Iterable[T],
) -> None:
    """Write headers, rows, and matching number formats from declarative `ColumnSpec` tuples."""
    ws.append([c.header for c in columns])
    for item in rows:
        ws.append([c.getter(item) for c in columns])
    currency_cols = {idx for idx, c in enumerate(columns, start=1) if c.fmt == "currency"}
    pct_cols = {idx for idx, c in enumerate(columns, start=1) if c.fmt == "pct"}
    style_table_sheet(ws, currency_cols=currency_cols, pct_cols=pct_cols)
