"""CSV and multi-sheet Excel (.xlsx) exports for the Phase 8 Spending Analyzer.

All free-text fields (bank descriptions, comments, category labels) are neutralized against
spreadsheet formula injection (`=`, `+`, `-`, `@`, `\\t`, `\\r`).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from centsibility.domain.expense_analyzer import (
    AnnualExpenseSummary,
    NestedAnnualCategoryReport,
    NestedYoyCategoryReport,
    ReconciliationReport,
    YoyComparisonReport,
    YoyYearCell,
)
from centsibility.export._excel_style import (
    BOLD_FONT,
    CURRENCY_FMT,
    GROUP_FILL,
    SECTION_FILL,
    SIGNED_PCT_FMT,
    autosize_columns,
    style_header_row,
)
from centsibility.storage.models import BankTransaction

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SUMMARY_BUCKET_ORDER: tuple[str, ...] = (
    "Fixed",
    "Discretionary",
    "Confirmed",
    "Maybe",
    "UpperBound",
    "Unreviewed",
    "Excluded",
)
_BOLD_BUCKET_KEYS = frozenset({"Fixed", "Discretionary", "Confirmed", "UpperBound"})

_BUCKET_DISPLAY: dict[str, str] = {
    "Fixed": "Fixed",
    "Discretionary": "Flexible",
    "Maybe": "Maybe",
    "Excluded": "Excluded",
    "Unreviewed": "Needs Review",
    "Confirmed": "Total Spend",
    "UpperBound": "Max Spend (+ Maybe)",
}


def _bucket_label(val: object) -> str:
    raw = str(getattr(val, "value", val)).strip()
    return _BUCKET_DISPLAY.get(raw, raw)


def neutralize_spreadsheet_text(value: str) -> str:
    """Prefix spreadsheet formula triggers with a single quote so exports stay safe in Excel."""
    if not value:
        return ""
    if value[0] in _FORMULA_PREFIXES or value.lstrip().startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def _excel_num(val: Decimal) -> float:
    """Convert exact Decimal to float strictly at the OpenPyXL cell-formatting boundary."""
    return float(val)


def _fmt_share_pct(share: Decimal | None) -> str:
    return f"{(share * Decimal(100)):.2f}%" if share is not None else ""


def _fmt_yoy_delta(delta: Decimal | None) -> str:
    return f"{(delta * Decimal(100)):+.1f}%" if delta is not None else ""


def _yoy_year_suffix(report: YoyComparisonReport, year: int) -> str:
    is_ann = report.annualize_partial and report.months_by_year.get(year, 12) < 12
    return "_Ann" if is_ann else ""


def _write_yoy_csv_row(
    writer: Any,
    section: str,
    eligible: str,
    label: str,
    years: tuple[int, ...],
    cells: Mapping[int, YoyYearCell],
    avg_annual: Decimal,
    avg_monthly: Decimal,
    yoy_delta_pct: Decimal | None,
) -> None:
    line: list[str] = [section, eligible, neutralize_spreadsheet_text(label)]
    for yr in years:
        cell = cells[yr]
        line.extend([str(cell.annual_usd), str(cell.monthly_usd)])
    line.extend([str(avg_annual), str(avg_monthly), _fmt_yoy_delta(yoy_delta_pct)])
    writer.writerow(line)


def _append_yoy_excel_row(
    ws: Worksheet,
    col_a: str,
    col_b: str,
    years: tuple[int, ...],
    cells: Mapping[int, YoyYearCell],
    avg_annual: Decimal,
    avg_monthly: Decimal,
    yoy_delta_pct: Decimal | None,
    *,
    bold: bool = False,
    fill: PatternFill | None = None,
) -> None:
    vals: list[object] = [col_a, neutralize_spreadsheet_text(col_b)]
    for yr in years:
        cell = cells[yr]
        vals.extend([_excel_num(cell.annual_usd), _excel_num(cell.monthly_usd)])
    vals.extend(
        [
            _excel_num(avg_annual),
            _excel_num(avg_monthly),
            float(yoy_delta_pct) if yoy_delta_pct is not None else None,
        ]
    )
    ws.append(vals)
    r = ws.max_row
    col_count = len(vals)
    for c in range(3, col_count):
        ws.cell(row=r, column=c).number_format = CURRENCY_FMT
    ws.cell(row=r, column=col_count).number_format = SIGNED_PCT_FMT
    if bold or fill is not None:
        for c in range(1, col_count + 1):
            cell_obj = ws.cell(row=r, column=c)
            if bold:
                cell_obj.font = BOLD_FONT
            if fill is not None:
                cell_obj.fill = fill


def _append_nested_annual_excel_row(
    ws: Worksheet,
    spend_type: str,
    label: str,
    tx_count: int,
    gross: Decimal,
    refunds: Decimal,
    net_annual: Decimal,
    monthly: Decimal,
    *,
    bold: bool = False,
    fill: PatternFill | None = None,
) -> None:
    ws.append(
        [
            spend_type,
            neutralize_spreadsheet_text(label),
            tx_count,
            _excel_num(gross),
            _excel_num(refunds),
            _excel_num(net_annual),
            _excel_num(monthly),
        ]
    )
    r = ws.max_row
    for c in (4, 5, 6, 7):
        ws.cell(row=r, column=c).number_format = CURRENCY_FMT
    if bold or fill is not None:
        for c in range(1, 8):
            cell_obj = ws.cell(row=r, column=c)
            if bold:
                cell_obj.font = BOLD_FONT
            if fill is not None:
                cell_obj.fill = fill


def export_annual_summary_csv_bytes(
    summary: AnnualExpenseSummary,
    recon: ReconciliationReport,
    nested: NestedAnnualCategoryReport | None = None,
) -> bytes:
    """Export `[YYYY] Aggregate Expenses` (Eligibility + Nested + Categories + Reconciliation)."""
    buf = io.StringIO()
    writer = csv.writer(buf)

    writer.writerow([f"{summary.tax_year} Spend Bucket Summary"])
    writer.writerow(
        [
            "Spend_Bucket",
            "Transactions",
            "Gross_USD",
            "Refunds_USD",
            "Net_Annual_USD",
            "Monthly_USD",
        ]
    )
    for key in _SUMMARY_BUCKET_ORDER:
        sub = summary.by_eligibility[key]
        writer.writerow(
            [
                neutralize_spreadsheet_text(sub.label),
                str(sub.tx_count),
                str(sub.gross_withdrawals_usd),
                str(sub.refund_offsets_usd),
                str(sub.net_annual_usd),
                str(sub.monthly_usd),
            ]
        )

    if nested is not None and nested.sections:
        writer.writerow([])
        writer.writerow([f"{summary.tax_year} Nested Category Report ({nested.scope_label})"])
        writer.writerow(
            [
                "Spend_Bucket",
                "Level",
                "Category_Group",
                "Category",
                "Transactions",
                "Gross_USD",
                "Refunds_USD",
                "Net_Annual_USD",
                "Monthly_USD",
                "Share_Pct",
            ]
        )
        for sec in nested.sections:
            writer.writerow(
                [
                    _bucket_label(sec.eligible_expense),
                    "type_subtotal",
                    neutralize_spreadsheet_text(sec.label),
                    "",
                    str(sec.tx_count),
                    str(sec.gross_withdrawals_usd),
                    str(sec.refund_offsets_usd),
                    str(sec.net_annual_usd),
                    str(sec.monthly_usd),
                    _fmt_share_pct(sec.share_of_total_pct),
                ]
            )
            for node in sec.flattened_nodes or sec.groups:
                if node.depth == 0:
                    level = "group"
                    parent_col = node.parent_group
                    exp_col = "" if node.has_nested_children else node.parent_group
                else:
                    level = "subgroup" if node.has_nested_children else "subcategory"
                    parent_col = (
                        " > ".join(node.path[:-1])
                        if len(node.path) > 1
                        else node.parent_group
                    )
                    exp_col = node.parent_group
                writer.writerow(
                    [
                        _bucket_label(sec.eligible_expense),
                        level,
                        neutralize_spreadsheet_text(parent_col),
                        neutralize_spreadsheet_text(exp_col),
                        str(node.tx_count),
                        str(node.gross_withdrawals_usd),
                        str(node.refund_offsets_usd),
                        str(node.net_annual_usd),
                        str(node.monthly_usd),
                        _fmt_share_pct(node.share_of_total_pct),
                    ]
                )
        writer.writerow(
            [
                "TOTAL",
                "total",
                neutralize_spreadsheet_text(nested.scope_label),
                "",
                str(nested.total_tx_count),
                str(nested.total_gross_withdrawals_usd),
                str(nested.total_refund_offsets_usd),
                str(nested.total_net_annual_usd),
                str(nested.total_monthly_usd),
                "100.00%" if nested.total_net_annual_usd > Decimal("0.00") else "",
            ]
        )

    writer.writerow([])
    writer.writerow([f"{summary.tax_year} Expenses by Category"])
    writer.writerow(
        [
            "Spend_Bucket",
            "Category",
            "Transactions",
            "Gross_USD",
            "Refunds_USD",
            "Net_Annual_USD",
            "Monthly_USD",
        ]
    )
    for row in summary.category_rows:
        writer.writerow(
            [
                _bucket_label(row.eligible_expense),
                neutralize_spreadsheet_text(row.expense_type),
                str(row.tx_count),
                str(row.gross_withdrawals_usd),
                str(row.refund_offsets_usd),
                str(row.net_annual_usd),
                str(row.monthly_usd),
            ]
        )

    writer.writerow([])
    writer.writerow([f"{summary.tax_year} Breakdown & Difference ({recon.target_label})"])
    writer.writerow(["Bucket", "Kind", "Source", "Annual_USD", "Monthly_USD", "Notes"])
    writer.writerow(
        [
            neutralize_spreadsheet_text(recon.target_label),
            "target",
            "computed",
            str(recon.target_eligible_annual_usd),
            str(recon.target_eligible_monthly_usd),
            "",
        ]
    )
    for rrow in recon.rows:
        writer.writerow(
            [
                neutralize_spreadsheet_text(rrow.item.label),
                rrow.item.bucket_kind.value,
                rrow.item.source_mode.value,
                str(rrow.resolved_annual_usd),
                str(rrow.monthly_usd),
                neutralize_spreadsheet_text(rrow.item.notes),
            ]
        )
    writer.writerow(
        [
            "Itemized Subtotal",
            "subtotal",
            "computed",
            str(recon.itemized_subtotal_annual_usd),
            str(recon.itemized_subtotal_monthly_usd),
            "",
        ]
    )
    writer.writerow(
        [
            "Residual Difference (Everyday / Unitemized)",
            "difference",
            "computed",
            str(recon.residual_difference_annual_usd),
            str(recon.residual_difference_monthly_usd),
            "",
        ]
    )
    return buf.getvalue().encode("utf-8")


def export_yoy_csv_bytes(
    report: YoyComparisonReport,
    nested: NestedYoyCategoryReport | None = None,
) -> bytes:
    """Export `[YoY] Aggregate Expenses` side-by-side matrix as UTF-8 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)

    headers: list[str] = ["Section", "Eligible_Expense", "Category"]
    for yr in report.years:
        suffix = _yoy_year_suffix(report, yr)
        headers.extend([f"{yr}{suffix}_Annual_USD", f"{yr}{suffix}_Monthly_USD"])
    headers.extend(["Avg_Annual_USD", "Avg_Monthly_USD", "YoY_Change_Pct"])
    writer.writerow(headers)

    for srow in report.summary_rows:
        _write_yoy_csv_row(
            writer,
            "Summary",
            srow.key,
            srow.label,
            report.years,
            srow.cells,
            srow.avg_annual_usd,
            srow.avg_monthly_usd,
            srow.yoy_delta_pct,
        )

    if nested is not None and nested.sections:
        for sec in nested.sections:
            _write_yoy_csv_row(
                writer,
                "Nested_Type",
                sec.eligible_expense.value,
                sec.label,
                report.years,
                sec.cells,
                sec.avg_annual_usd,
                sec.avg_monthly_usd,
                sec.yoy_delta_pct,
            )
            for node in sec.flattened_nodes or sec.groups:
                if node.depth == 0:
                    sec_tag = "Nested_Group"
                    cat_label = node.parent_group
                else:
                    sec_tag = (
                        "Nested_Subgroup"
                        if node.has_nested_children
                        else "Nested_Subcategory"
                    )
                    cat_label = " > ".join(node.path) if node.path else node.parent_group
                _write_yoy_csv_row(
                    writer,
                    sec_tag,
                    sec.eligible_expense.value,
                    cat_label,
                    report.years,
                    node.cells,
                    node.avg_annual_usd,
                    node.avg_monthly_usd,
                    node.yoy_delta_pct,
                )

    for crow in report.category_rows:
        _write_yoy_csv_row(
            writer,
            "Category",
            crow.eligible_expense.value,
            crow.expense_type,
            report.years,
            crow.cells,
            crow.avg_annual_usd,
            crow.avg_monthly_usd,
            crow.yoy_delta_pct,
        )

    return buf.getvalue().encode("utf-8")


def export_transactions_csv_bytes(txs: list[BankTransaction]) -> bytes:
    """Export transactions list as formula-safe exact-Decimal UTF-8 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Date",
            "Year",
            "Institution",
            "Account",
            "Account_Kind",
            "Statement_Text",
            "Issuer_Category",
            "Outflows_USD",
            "Category",
            "Spend_Bucket",
            "Inflows_USD",
            "Income_Category",
            "Include_In_Income",
            "Is_Refund_Offset",
            "Notes",
        ]
    )
    for tx in txs:
        if tx.is_split_parent:
            continue
        writer.writerow(
            [
                tx.tx_date.isoformat(),
                str(tx.tax_year),
                neutralize_spreadsheet_text(tx.source_bank),
                neutralize_spreadsheet_text(tx.account_name),
                tx.account_kind.value,
                neutralize_spreadsheet_text(tx.description),
                neutralize_spreadsheet_text(tx.issuer_category),
                str(tx.withdrawals_usd),
                neutralize_spreadsheet_text(tx.expense_type),
                _bucket_label(tx.eligible_expense),
                str(tx.deposits_usd),
                neutralize_spreadsheet_text(tx.deposit_type),
                tx.eligible_deposit.value,
                "Yes" if tx.is_refund_offset else "No",
                neutralize_spreadsheet_text(tx.comments),
            ]
        )
    return buf.getvalue().encode("utf-8")


def _build_aggregate_sheet(
    ws: Worksheet,
    *,
    summary: AnnualExpenseSummary,
    recon: ReconciliationReport,
    nested_summary: NestedAnnualCategoryReport | None,
) -> None:
    ws.title = f"{summary.tax_year} Aggregate"
    ws.append(
        ["Bucket", "Transactions", "Gross USD", "Refunds USD", "Net Annual USD", "Monthly USD"]
    )
    style_header_row(ws, 1, 6)
    for key in _SUMMARY_BUCKET_ORDER:
        sub = summary.by_eligibility[key]
        ws.append(
            [
                neutralize_spreadsheet_text(sub.label),
                sub.tx_count,
                _excel_num(sub.gross_withdrawals_usd),
                _excel_num(sub.refund_offsets_usd),
                _excel_num(sub.net_annual_usd),
                _excel_num(sub.monthly_usd),
            ]
        )
        r = ws.max_row
        for c in (3, 4, 5, 6):
            ws.cell(row=r, column=c).number_format = CURRENCY_FMT
        if key in _BOLD_BUCKET_KEYS:
            for c in range(1, 7):
                ws.cell(row=r, column=c).font = BOLD_FONT

    if nested_summary is not None and nested_summary.sections:
        ws.append([])
        nest_hdr_row = ws.max_row + 1
        ws.append(
            [
                "Spend Bucket",
                f"Nested Category ({nested_summary.scope_label})",
                "Rows",
                "Gross USD",
                "Refunds USD",
                "Net Annual USD",
                "Monthly USD",
            ]
        )
        style_header_row(ws, nest_hdr_row, 7)
        for sec in nested_summary.sections:
            _append_nested_annual_excel_row(
                ws,
                _bucket_label(sec.eligible_expense),
                sec.label,
                sec.tx_count,
                sec.gross_withdrawals_usd,
                sec.refund_offsets_usd,
                sec.net_annual_usd,
                sec.monthly_usd,
                bold=True,
                fill=SECTION_FILL,
            )
            for node in sec.flattened_nodes or sec.groups:
                indent = "  " * (node.depth + 1)
                _append_nested_annual_excel_row(
                    ws,
                    _bucket_label(sec.eligible_expense),
                    f"{indent}{node.parent_group}",
                    node.tx_count,
                    node.gross_withdrawals_usd,
                    node.refund_offsets_usd,
                    node.net_annual_usd,
                    node.monthly_usd,
                    bold=(node.depth == 0 or node.has_nested_children),
                    fill=GROUP_FILL if node.depth == 0 else None,
                )

    ws.append([])
    cat_hdr_row = ws.max_row + 1
    ws.append(
        [
            "Spend Bucket",
            "Category",
            "Rows",
            "Gross USD",
            "Refunds USD",
            "Net Annual USD",
            "Monthly USD",
        ]
    )
    style_header_row(ws, cat_hdr_row, 7)
    for crow in summary.category_rows:
        _append_nested_annual_excel_row(
            ws,
            _bucket_label(crow.eligible_expense),
            crow.expense_type,
            crow.tx_count,
            crow.gross_withdrawals_usd,
            crow.refund_offsets_usd,
            crow.net_annual_usd,
            crow.monthly_usd,
        )

    ws.append([])
    rec_hdr_row = ws.max_row + 1
    ws.append(["Reconciliation Bucket", "Kind", "Source", "Annual USD", "Monthly USD", "Notes"])
    style_header_row(ws, rec_hdr_row, 6)
    recon_entries: list[tuple[str, str, str, Decimal, Decimal, str, bool]] = [
        (
            recon.target_label,
            "target",
            "computed",
            recon.target_eligible_annual_usd,
            recon.target_eligible_monthly_usd,
            "",
            False,
        ),
        *[
            (
                rrow.item.label,
                rrow.item.bucket_kind.value,
                rrow.item.source_mode.value,
                rrow.resolved_annual_usd,
                rrow.monthly_usd,
                rrow.item.notes,
                False,
            )
            for rrow in recon.rows
        ],
        (
            "Residual Difference (Everyday Spending)",
            "difference",
            "computed",
            recon.residual_difference_annual_usd,
            recon.residual_difference_monthly_usd,
            "",
            True,
        ),
    ]
    for label, kind, src, annual, monthly, notes, is_bold in recon_entries:
        ws.append(
            [
                neutralize_spreadsheet_text(label),
                kind,
                src,
                _excel_num(annual),
                _excel_num(monthly),
                neutralize_spreadsheet_text(notes),
            ]
        )
        r = ws.max_row
        for c in (4, 5):
            ws.cell(row=r, column=c).number_format = CURRENCY_FMT
        if is_bold:
            for c in range(1, 7):
                ws.cell(row=r, column=c).font = BOLD_FONT
    autosize_columns(ws)


def _yoy_excel_headers(
    col_a: str, col_b: str, yoy: YoyComparisonReport
) -> list[str]:
    hdrs: list[str] = [col_a, col_b]
    for yr in yoy.years:
        suffix = _yoy_year_suffix(yoy, yr)
        hdrs.extend([f"{yr}{suffix} Annual", f"{yr}{suffix} Monthly"])
    hdrs.extend(["Avg Annual", "Avg Monthly", "YoY %"])
    return hdrs


def _build_yoy_sheet(
    ws: Worksheet,
    *,
    yoy: YoyComparisonReport,
    nested_yoy: NestedYoyCategoryReport | None,
) -> None:
    yoy_hdrs = _yoy_excel_headers("Spend Bucket", "Category", yoy)
    ws.append(yoy_hdrs)
    style_header_row(ws, 1, len(yoy_hdrs))

    for srow in yoy.summary_rows:
        _append_yoy_excel_row(
            ws,
            _bucket_label(srow.key),
            srow.label,
            yoy.years,
            srow.cells,
            srow.avg_annual_usd,
            srow.avg_monthly_usd,
            srow.yoy_delta_pct,
            bold=srow.key in _BOLD_BUCKET_KEYS,
        )

    if nested_yoy is not None and nested_yoy.sections:
        ws.append([])
        ny_hdr_row = ws.max_row + 1
        ny_hdrs = _yoy_excel_headers(
            "Spend Bucket", f"Nested Category ({nested_yoy.scope_label})", yoy
        )
        ws.append(ny_hdrs)
        style_header_row(ws, ny_hdr_row, len(ny_hdrs))
        for ysec in nested_yoy.sections:
            _append_yoy_excel_row(
                ws,
                _bucket_label(ysec.eligible_expense),
                ysec.label,
                yoy.years,
                ysec.cells,
                ysec.avg_annual_usd,
                ysec.avg_monthly_usd,
                ysec.yoy_delta_pct,
                bold=True,
                fill=SECTION_FILL,
            )
            for ynode in ysec.flattened_nodes or ysec.groups:
                indent = "  " * (ynode.depth + 1)
                _append_yoy_excel_row(
                    ws,
                    _bucket_label(ysec.eligible_expense),
                    f"{indent}{ynode.parent_group}",
                    yoy.years,
                    ynode.cells,
                    ynode.avg_annual_usd,
                    ynode.avg_monthly_usd,
                    ynode.yoy_delta_pct,
                    bold=(ynode.depth == 0 or ynode.has_nested_children),
                    fill=GROUP_FILL if ynode.depth == 0 else None,
                )

    ws.append([])
    for ycrow in yoy.category_rows:
        _append_yoy_excel_row(
            ws,
            _bucket_label(ycrow.eligible_expense),
            ycrow.expense_type,
            yoy.years,
            ycrow.cells,
            ycrow.avg_annual_usd,
            ycrow.avg_monthly_usd,
            ycrow.yoy_delta_pct,
        )
    autosize_columns(ws)


def _build_transactions_sheet(ws: Worksheet, year_transactions: list[BankTransaction]) -> None:
    tx_hdrs = [
        "Date",
        "Institution",
        "Account",
        "Kind",
        "Statement Text",
        "Outflows USD",
        "Category",
        "Spend Bucket",
        "Inflows USD",
        "Income Category",
        "Refund Offset",
        "Notes",
    ]
    ws.append(tx_hdrs)
    style_header_row(ws, 1, len(tx_hdrs))
    for tx in year_transactions:
        if tx.is_split_parent:
            continue
        ws.append(
            [
                tx.tx_date.isoformat(),
                neutralize_spreadsheet_text(tx.source_bank),
                neutralize_spreadsheet_text(tx.account_name),
                tx.account_kind.value,
                neutralize_spreadsheet_text(tx.description),
                _excel_num(tx.withdrawals_usd),
                neutralize_spreadsheet_text(tx.expense_type),
                _bucket_label(tx.eligible_expense),
                _excel_num(tx.deposits_usd),
                neutralize_spreadsheet_text(tx.deposit_type),
                "Yes" if tx.is_refund_offset else "No",
                neutralize_spreadsheet_text(tx.comments),
            ]
        )
        r = ws.max_row
        ws.cell(row=r, column=6).number_format = CURRENCY_FMT
        ws.cell(row=r, column=9).number_format = CURRENCY_FMT
    autosize_columns(ws)


def export_expenses_workbook_bytes(
    *,
    summary: AnnualExpenseSummary,
    recon: ReconciliationReport,
    yoy: YoyComparisonReport,
    year_transactions: list[BankTransaction],
    nested_summary: NestedAnnualCategoryReport | None = None,
    nested_yoy: NestedYoyCategoryReport | None = None,
) -> bytes:
    """Build a 3-sheet `.xlsx` workbook matching the household's spreadsheet workflow."""
    wb = Workbook()
    ws1 = wb.active
    assert ws1 is not None
    _build_aggregate_sheet(ws1, summary=summary, recon=recon, nested_summary=nested_summary)
    _build_yoy_sheet(wb.create_sheet("YoY Aggregate"), yoy=yoy, nested_yoy=nested_yoy)
    _build_transactions_sheet(
        wb.create_sheet(f"{summary.tax_year} Transactions"), year_transactions
    )

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
