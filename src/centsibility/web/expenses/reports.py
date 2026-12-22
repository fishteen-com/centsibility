"""Spending Analyzer routes: Annual Summary, Reconciliation Buckets, and Year-over-Year views."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.domain.expenses.budget_pacing import build_cash_flow_sankey
from centsibility.domain.expenses.monthly_trends import (
    build_mom_trend_chart,
    build_monthly_breakdown,
)
from centsibility.domain.expenses.reporting import (
    build_nested_annual_report,
    build_nested_yoy_report,
    compute_annual_expense_summary,
    compute_reconciliation_report,
    compute_yoy_comparison,
)
from centsibility.domain.expenses.taxonomy import NESTED_SCOPE_SPECS
from centsibility.money import ZERO, quantize_cents
from centsibility.storage.models import (
    AnnualReconciliationItem,
    ReconciliationBucketKind,
    ReconciliationSourceMode,
    SpendBucket,
)
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import (
    expense_type_options_from_tree,
    load_category_tree,
    resolve_summary_year,
)
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_dec,
    parse_int,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()


@router.get("/summary", response_class=HTMLResponse)
def expenses_summary_view(
    request: Request,
    store: StoreDep,
    year: str = "",
    include_maybe: str = "0",
    scope: str = "",
    edit_recon: str = "",
) -> Response:
    years = store.list_bank_transaction_years()
    selected_year = resolve_summary_year(years, year)
    inc_maybe = include_maybe.strip().lower() in {"1", "true", "yes", "on"}
    raw_scope = scope.strip() or "upper_bound"

    all_txs = store.list_bank_transactions(tax_year=selected_year, include_split_parents=False)
    summary = compute_annual_expense_summary(all_txs, tax_year=selected_year)
    _, flat_cat_nodes, cat_by_key, cat_configs = load_category_tree(store)
    nested_report = build_nested_annual_report(
        summary, scope=raw_scope, category_configs=cat_configs
    )
    recon_items = store.list_reconciliation_items(selected_year)
    recon = compute_reconciliation_report(summary, recon_items, include_maybe=inc_maybe)

    dc_summaries = store.get_double_count_summaries()
    dc_for_year = dc_summaries.get(selected_year)

    expense_type_options = expense_type_options_from_tree(flat_cat_nodes)
    prior_years = [y for y in years if y != selected_year]
    editing_recon = (
        next((it for it in recon_items if it.id == edit_recon.strip()), None)
        if edit_recon.strip()
        else None
    )

    monthly_rows, m_fixed, m_disc = build_monthly_breakdown(all_txs, selected_year)
    sankey = build_cash_flow_sankey(summary, nested_report)

    raw_mom_cats = [v.strip() for v in request.query_params.getlist("mom_cat") if v.strip()]
    mom_cats: list[str] = list(dict.fromkeys(raw_mom_cats))
    mom_cats_lower = {c.lower() for c in mom_cats}
    mom_chart = build_mom_trend_chart(
        all_txs,
        selected_year=selected_year,
        mom_cats=mom_cats,
        cat_by_key=cat_by_key,
        m_fixed=m_fixed,
        m_disc=m_disc,
    )

    return templates.TemplateResponse(
        request,
        "expenses_summary.html",
        {
            "years": years,
            "prior_years": prior_years,
            "selected_year": selected_year,
            "include_maybe": inc_maybe,
            "nested_scope": nested_report.scope,
            "nested_scope_choices": [(slug, lbl) for slug, lbl, _ in NESTED_SCOPE_SPECS],
            "summary": summary,
            "nested": nested_report,
            "sankey": sankey,
            "mom_cats": mom_cats,
            "mom_cats_lower": mom_cats_lower,
            "mom_chart": mom_chart,
            "monthly_rows": monthly_rows,
            "recon": recon,
            "editing_recon": editing_recon,
            "dc_for_year": dc_for_year,
            "expense_type_options": expense_type_options,
            "bucket_kinds": list(ReconciliationBucketKind),
            "source_modes": list(ReconciliationSourceMode),
        },
    )


@router.post("/summary/reconciliation/save")
async def expenses_reconciliation_save(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    tax_year = parse_int(fstr(form, "tax_year"), "Tax Year", default=2025)
    inc_maybe = "1" if fbool(form, "include_maybe") else "0"
    item_id = fstr(form, "item_id") or uuid.uuid4().hex
    try:
        source_mode = ReconciliationSourceMode(
            fstr(form, "source_mode", ReconciliationSourceMode.MANUAL.value)
        )
        linked = fstr(form, "linked_expense_type") or None
        raw_amt = fstr(form, "annual_amount_usd")
        amt = (
            ZERO
            if source_mode is ReconciliationSourceMode.LINKED_EXPENSE_TYPE
            else quantize_cents(parse_dec(raw_amt, "Annual Amount", default=ZERO))
        )
        if source_mode is ReconciliationSourceMode.LINKED_EXPENSE_TYPE and not linked:
            raise ValueError("Select a Linked Expense Type when using Linked Category mode.")
        item = AnnualReconciliationItem(
            id=item_id,
            tax_year=tax_year,
            label=fstr(form, "label"),
            bucket_kind=ReconciliationBucketKind(
                fstr(form, "bucket_kind", ReconciliationBucketKind.CATEGORY.value)
            ),
            source_mode=source_mode,
            linked_expense_type=linked,
            annual_amount_usd=amt,
            notes=fstr(form, "notes"),
            sort_order=parse_int(fstr(form, "sort_order", "0"), "Sort Order", default=0),
        )
        store.upsert_reconciliation_item(item)
        set_flash(request, ok=f"Saved reconciliation bucket '{item.label}'.")
    except ValidationError as exc:
        set_flash(request, err=f"Reconciliation error: {format_validation_error(exc)}")
    except ValueError as exc:
        set_flash(request, err=f"Reconciliation error: {exc}")
    return RedirectResponse(
        f"/expenses/summary?year={tax_year}&include_maybe={inc_maybe}", status_code=303
    )


@router.post("/summary/reconciliation/{item_id}/delete")
async def expenses_reconciliation_delete(
    request: Request, item_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    tax_year = parse_int(fstr(form, "tax_year"), "Tax Year", default=2025)
    inc_maybe = "1" if fbool(form, "include_maybe") else "0"
    store.delete_reconciliation_item(item_id)
    set_flash(request, ok="Deleted reconciliation bucket.")
    return RedirectResponse(
        f"/expenses/summary?year={tax_year}&include_maybe={inc_maybe}", status_code=303
    )


@router.post("/summary/reconciliation/copy")
async def expenses_reconciliation_copy(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    target_year = parse_int(fstr(form, "target_year"), "Target Year", default=2025)
    source_year = parse_int(fstr(form, "source_year"), "Source Year", default=target_year - 1)
    inc_maybe = "1" if fbool(form, "include_maybe") else "0"
    copied = store.copy_reconciliation_items_from_year(source_year, target_year)
    if copied > 0:
        set_flash(
            request,
            ok=f"Copied {copied} reconciliation bucket(s) from {source_year} to {target_year}.",
        )
    else:
        set_flash(
            request,
            ok=f"No new buckets copied from {source_year} (already present or empty).",
        )
    return RedirectResponse(
        f"/expenses/summary?year={target_year}&include_maybe={inc_maybe}", status_code=303
    )


@router.get("/yoy", response_class=HTMLResponse)
def expenses_yoy_view(
    request: Request,
    store: StoreDep,
    annualize_partial: str = "0",
    scope: str = "upper_bound",
    sort_by: str = "latest_year",
) -> Response:
    all_years = sorted(store.list_bank_transaction_years())
    has_explicit_selection = (
        "years" in request.query_params or "yoy_submitted" in request.query_params
    )
    raw_selected = [v.strip() for v in request.query_params.getlist("years") if v.strip()]
    selected_years: list[int] | None = None
    if has_explicit_selection:
        parsed_yrs: list[int] = []
        for raw in raw_selected:
            try:
                yr_val = int(raw)
                if yr_val in all_years:
                    parsed_yrs.append(yr_val)
            except ValueError:
                continue
        if parsed_yrs:
            selected_years = sorted(set(parsed_yrs))
            excluded = [yr for yr in all_years if yr not in set(selected_years)]
            store.set_ui_preference("yoy_excluded_years", json.dumps(excluded))
        else:
            store.set_ui_preference("yoy_excluded_years", "[]")
    elif all_years:
        saved_raw = store.get_ui_preference("yoy_excluded_years")
        if saved_raw:
            try:
                saved_excluded = {int(v) for v in json.loads(saved_raw)}
            except (ValueError, TypeError):
                saved_excluded = set()
            remaining = [yr for yr in all_years if yr not in saved_excluded]
            if remaining:
                selected_years = remaining

    ann_partial = annualize_partial.strip().lower() in {"1", "true", "yes", "on"}
    all_txs = store.list_bank_transactions(include_split_parents=False)
    report = compute_yoy_comparison(
        all_txs,
        years=selected_years,
        annualize_partial=ann_partial,
    )
    from centsibility.domain.expenses.reporting import YOY_SORT_CHOICES

    valid_sorts = {slug for slug, _ in YOY_SORT_CHOICES}
    clean_sort_by = sort_by.strip().lower()
    if clean_sort_by not in valid_sorts:
        clean_sort_by = "latest_year"

    cat_configs = store.list_expense_categories()
    nested_report = build_nested_yoy_report(
        report, scope=scope, category_configs=cat_configs, sort_by=clean_sort_by
    )

    export_params: list[tuple[str, str]] = [
        ("annualize_partial", "1" if ann_partial else "0"),
        ("scope", nested_report.scope),
    ]
    for yr in report.years:
        export_params.append(("years", str(yr)))
    export_qs = urlencode(export_params)

    # CSP-safe SVG Year-over-Year stacked bar chart (Fixed + Discretionary) & Biggest Movers
    yoy_chart: dict[str, object] | None = None
    biggest_increases: list[dict[str, object]] = []
    biggest_decreases: list[dict[str, object]] = []
    if report.years:
        fixed_row = next((r for r in report.summary_rows if r.key == "Fixed"), None)
        disc_row = next((r for r in report.summary_rows if r.key == "Discretionary"), None)
        if fixed_row and disc_row:
            totals = [
                quantize_cents(fixed_row.cells[y].annual_usd + disc_row.cells[y].annual_usd)
                for y in report.years
            ]
            max_v = max([float(t) for t in totals] + [1.0])
            h_top, h_bottom = 14.0, 155.0
            chart_h = h_bottom - h_top
            n_yrs = len(report.years)
            slot_w = min(110.0, 520.0 / max(1, n_yrs))
            bar_w = min(48.0, slot_w * 0.58)
            x_origin = 64.0 + (520.0 - slot_w * n_yrs) / 2.0
            bars = []
            for idx, yr in enumerate(report.years):
                fv = fixed_row.cells[yr].annual_usd
                dv = disc_row.cells[yr].annual_usd
                fh = round(chart_h * float(fv) / max_v, 1) if fv > ZERO else 0.0
                dh = round(chart_h * float(dv) / max_v, 1) if dv > ZERO else 0.0
                fy = round(h_bottom - fh, 1)
                dy = round(fy - dh, 1)
                x = round(x_origin + idx * slot_w + (slot_w - bar_w) / 2.0, 1)
                bars.append(
                    {
                        "year": yr,
                        "x": x,
                        "bar_w": round(bar_w, 1),
                        "label_x": round(x + bar_w / 2.0, 1),
                        "fixed_usd": fv,
                        "disc_usd": dv,
                        "total_usd": totals[idx],
                        "f_y": fy,
                        "f_h": fh,
                        "d_y": dy,
                        "d_h": dh,
                    }
                )
            y_ticks = []
            for frac in (0.0, 0.5, 1.0):
                yv = max_v * frac
                yy = round(h_bottom - chart_h * frac, 1)
                lbl = f"${yv / 1000:.0f}k" if yv >= 1000 else f"${yv:.0f}"
                y_ticks.append({"y": yy, "label": lbl})
            yoy_chart = {"bars": bars, "y_ticks": y_ticks}

        if len(report.years) >= 2:
            y_prev, y_curr = report.years[-2], report.years[-1]
            deltas: list[tuple[Decimal, dict[str, object]]] = []
            for crow in report.category_rows:
                if crow.eligible_expense not in (SpendBucket.FIXED, SpendBucket.DISCRETIONARY):
                    continue
                prev_amt = crow.cells[y_prev].annual_usd
                curr_amt = crow.cells[y_curr].annual_usd
                diff = quantize_cents(curr_amt - prev_amt)
                if diff != ZERO:
                    deltas.append(
                        (
                            diff,
                            {
                                "category": crow.expense_type,
                                "prev_usd": prev_amt,
                                "curr_usd": curr_amt,
                                "delta_usd": diff,
                            },
                        )
                    )
            biggest_increases = [
                item
                for _, item in sorted(
                    ((d, it) for d, it in deltas if d > ZERO),
                    key=lambda pair: -pair[0],
                )[:3]
            ]
            biggest_decreases = [
                item
                for _, item in sorted(
                    ((d, it) for d, it in deltas if d < ZERO),
                    key=lambda pair: pair[0],
                )[:3]
            ]

    return templates.TemplateResponse(
        request,
        "expenses_yoy.html",
        {
            "all_years": all_years,
            "selected_years_set": set(report.years),
            "annualize_partial": ann_partial,
            "nested_scope": nested_report.scope,
            "nested_scope_choices": [(slug, lbl) for slug, lbl, _ in NESTED_SCOPE_SPECS],
            "sort_by": clean_sort_by,
            "yoy_sort_choices": YOY_SORT_CHOICES,
            "report": report,
            "nested": nested_report,
            "yoy_chart": yoy_chart,
            "biggest_increases": biggest_increases,
            "biggest_decreases": biggest_decreases,
            "export_qs": export_qs,
        },
    )
