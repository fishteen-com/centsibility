"""Spending Analyzer routes: CSV and Excel workbook downloads."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from centsibility.domain.expenses.reporting import (
    build_nested_annual_report,
    build_nested_yoy_report,
    compute_annual_expense_summary,
    compute_reconciliation_report,
    compute_yoy_comparison,
)
from centsibility.domain.expenses.trips import trip_comment_tag
from centsibility.export.expense_export import (
    export_annual_summary_csv_bytes,
    export_expenses_workbook_bytes,
    export_transactions_csv_bytes,
    export_yoy_csv_bytes,
)
from centsibility.storage.db import resolve_tx_sort_clause
from centsibility.storage.models import AccountKind
from centsibility.web.deps import StoreDep
from centsibility.web.expenses._common import (
    collect_flagged_double_count_ids,
    load_category_tree,
    parse_optional_iso_date,
    resolve_summary_year,
    resolve_tx_category_filter,
)
from centsibility.web.forms import MEDIA_TYPE_CSV, MEDIA_TYPE_XLSX, download_response

router = APIRouter()


@router.get("/export/summary.csv")
def expenses_export_summary_csv(
    store: StoreDep, year: str = "", include_maybe: str = "0", scope: str = ""
) -> Response:
    years = store.list_bank_transaction_years()
    selected_year = resolve_summary_year(years, year)
    inc_maybe = include_maybe.strip().lower() in {"1", "true", "yes", "on"}
    raw_scope = scope.strip() or "upper_bound"
    txs = store.list_bank_transactions(tax_year=selected_year, include_split_parents=False)
    summary = compute_annual_expense_summary(txs, tax_year=selected_year)
    nested = build_nested_annual_report(
        summary, scope=raw_scope, category_configs=store.list_expense_categories()
    )
    recon = compute_reconciliation_report(
        summary, store.list_reconciliation_items(selected_year), include_maybe=inc_maybe
    )
    data = export_annual_summary_csv_bytes(summary, recon, nested=nested)
    return download_response(
        data, f"expenses_{selected_year}_summary.csv", media_type=MEDIA_TYPE_CSV
    )


@router.get("/export/summary.xlsx")
def expenses_export_summary_xlsx(
    store: StoreDep, year: str = "", include_maybe: str = "0", scope: str = ""
) -> Response:
    years = store.list_bank_transaction_years()
    selected_year = resolve_summary_year(years, year)
    inc_maybe = include_maybe.strip().lower() in {"1", "true", "yes", "on"}
    raw_scope = scope.strip() or "upper_bound"
    all_txs = store.list_bank_transactions(include_split_parents=False)
    year_txs = [t for t in all_txs if t.tax_year == selected_year]
    summary = compute_annual_expense_summary(year_txs, tax_year=selected_year)
    cat_configs = store.list_expense_categories()
    nested_summary = build_nested_annual_report(
        summary, scope=raw_scope, category_configs=cat_configs
    )
    recon = compute_reconciliation_report(
        summary, store.list_reconciliation_items(selected_year), include_maybe=inc_maybe
    )
    yoy = compute_yoy_comparison(all_txs)
    nested_yoy = build_nested_yoy_report(yoy, scope=raw_scope, category_configs=cat_configs)
    data = export_expenses_workbook_bytes(
        summary=summary,
        recon=recon,
        yoy=yoy,
        year_transactions=year_txs,
        nested_summary=nested_summary,
        nested_yoy=nested_yoy,
    )
    return download_response(
        data, f"expenses_{selected_year}_analyzer.xlsx", media_type=MEDIA_TYPE_XLSX
    )


@router.get("/export/yoy.csv")
def expenses_export_yoy_csv(
    request: Request,
    store: StoreDep,
    annualize_partial: str = "0",
    scope: str = "upper_bound",
) -> Response:
    all_years = sorted(store.list_bank_transaction_years())
    raw_selected = [v.strip() for v in request.query_params.getlist("years") if v.strip()]
    selected_years: list[int] | None = None
    if raw_selected:
        parsed_yrs = [int(r) for r in raw_selected if r.isdigit() and int(r) in all_years]
        if parsed_yrs:
            selected_years = sorted(set(parsed_yrs))
    ann_partial = annualize_partial.strip().lower() in {"1", "true", "yes", "on"}
    all_txs = store.list_bank_transactions(include_split_parents=False)
    report = compute_yoy_comparison(
        all_txs, years=selected_years, annualize_partial=ann_partial
    )
    nested = build_nested_yoy_report(
        report, scope=scope, category_configs=store.list_expense_categories()
    )
    data = export_yoy_csv_bytes(report, nested=nested)
    return download_response(data, "expenses_yoy_aggregate.csv", media_type=MEDIA_TYPE_CSV)


@router.get("/export/transactions.csv")
def expenses_export_transactions_csv(
    store: StoreDep,
    year: str = "",
    bank: str = "",
    account_kind: str = "",
    expense_type: str = "",
    exact_cat: str = "",
    eligible: str = "",
    direction: str = "",
    date_from: str = "",
    date_to: str = "",
    trip: str = "",
    q: str = "",
    sort: str = "",
    dir: str = "",
) -> Response:
    tax_year: int | None = None
    if year.strip() and year.strip() != "all":
        try:
            tax_year = int(year.strip())
        except ValueError:
            tax_year = None
    acct_kind_enum: AccountKind | None = None
    if account_kind.strip():
        try:
            acct_kind_enum = AccountKind(account_kind.strip())
        except ValueError:
            acct_kind_enum = None
    parsed_from = parse_optional_iso_date(date_from)
    parsed_to = parse_optional_iso_date(date_to)
    trip_obj = store.get_travel_trip(trip.strip()) if trip.strip() else None
    trip_tag_val = trip_comment_tag(trip_obj.name) if trip_obj is not None else None
    existing_types = store.list_distinct_expense_types()
    _, _, by_key, _ = load_category_tree(store)
    exp_single, exp_multi, _ = resolve_tx_category_filter(
        expense_type,
        exact_only=exact_cat.strip() in {"1", "true", "yes", "on"},
        existing_types=existing_types,
        by_key=by_key,
    )
    raw_sort = sort.strip().lower() or "date"
    default_dir_for_col = "desc" if raw_sort in {"date", "amount"} else "asc"
    active_sort, active_dir, _ = resolve_tx_sort_clause(
        raw_sort, dir.strip().lower() or default_dir_for_col
    )
    _, all_flagged_ids = collect_flagged_double_count_ids(store)

    txs, _, _, _, _ = store.query_bank_transactions(
        tax_year=tax_year,
        source_bank=bank.strip() or None,
        account_kind=acct_kind_enum,
        expense_type=exp_single,
        expense_types=exp_multi,
        eligible_filter=eligible.strip() or None,
        direction=direction.strip() or None,
        date_from=parsed_from,
        date_to=parsed_to,
        trip_tag=trip_tag_val,
        search=q.strip() or None,
        flagged_tx_ids=all_flagged_ids,
        sort_by=active_sort,
        sort_dir=active_dir,
        limit=100_000,
        offset=0,
    )
    data = export_transactions_csv_bytes(txs)
    if trip_obj is not None:
        safe_slug = "".join(
            ch if ch.isalnum() else "_" for ch in trip_obj.name.strip().lower()
        ).strip("_")
        suffix = f"trip_{safe_slug or trip_obj.id}"
    elif parsed_from or parsed_to:
        lo = parsed_from.isoformat() if parsed_from else "start"
        hi = parsed_to.isoformat() if parsed_to else "end"
        suffix = f"{lo}_to_{hi}"
    else:
        suffix = str(tax_year) if tax_year is not None else "all_years"
    return download_response(
        data, f"expenses_{suffix}_transactions.csv", media_type=MEDIA_TYPE_CSV
    )
