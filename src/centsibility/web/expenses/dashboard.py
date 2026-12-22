"""Executive Spending Dashboard (`/expenses`) mirroring the Planning Dashboard."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from centsibility.domain.expenses.reporting import (
    build_nested_annual_report,
    compute_annual_expense_summary,
    compute_yoy_comparison,
)
from centsibility.domain.expenses.trips import summarize_travel_trips
from centsibility.money import HUNDRED, TWELVE, ZERO, quantize_cents
from centsibility.storage.models import BankTransaction, SpendBucket
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import load_category_tree, resolve_summary_year
from centsibility.web.setup.spending import _is_housing_category
from centsibility.web.templating import templates

router = APIRouter()

_MONTH_NAMES: tuple[str, ...] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

_CAT_BAR_COLORS: tuple[str, ...] = (
    "seg-taxable",
    "seg-trad",
    "seg-roth",
    "seg-home",
    "seg-rental",
    "seg-cash",
    "seg-intl-eq",
    "seg-other",
)


def _normalize_merchant_label(desc: str) -> str:
    cleaned = re.sub(r"\s+", " ", desc.strip())
    cleaned = re.sub(r"[#*]?\d{4,}$", "", cleaned).strip()
    return (cleaned[:36] + "…") if len(cleaned) > 37 else (cleaned or "(Unknown)")


def _build_monthly_svg_chart(
    year_txs: list[BankTransaction],
    *,
    budget_monthly_usd: Decimal | None = None,
) -> dict[str, Any]:
    """Compute CSP-safe SVG stacked monthly bar chart (viewBox 0 0 600 185)."""
    by_month: dict[int, dict[str, Decimal]] = {
        m: {"fixed": ZERO, "disc": ZERO, "maybe": ZERO} for m in range(1, 13)
    }
    for tx in year_txs:
        if tx.is_split_parent:
            continue
        m = tx.tx_date.month
        if tx.withdrawals_usd > ZERO:
            if tx.eligible_expense is SpendBucket.FIXED:
                by_month[m]["fixed"] = quantize_cents(by_month[m]["fixed"] + tx.withdrawals_usd)
            elif tx.eligible_expense is SpendBucket.DISCRETIONARY:
                by_month[m]["disc"] = quantize_cents(by_month[m]["disc"] + tx.withdrawals_usd)
            elif tx.eligible_expense is SpendBucket.MAYBE:
                by_month[m]["maybe"] = quantize_cents(by_month[m]["maybe"] + tx.withdrawals_usd)
        elif tx.deposits_usd > ZERO and tx.is_refund_offset:
            if tx.eligible_expense is SpendBucket.FIXED:
                by_month[m]["fixed"] = max(
                    ZERO, quantize_cents(by_month[m]["fixed"] - tx.deposits_usd)
                )
            elif tx.eligible_expense is SpendBucket.DISCRETIONARY:
                by_month[m]["disc"] = max(
                    ZERO, quantize_cents(by_month[m]["disc"] - tx.deposits_usd)
                )
            elif tx.eligible_expense is SpendBucket.MAYBE:
                by_month[m]["maybe"] = max(
                    ZERO, quantize_cents(by_month[m]["maybe"] - tx.deposits_usd)
                )

    totals = [
        quantize_cents(by_month[m]["fixed"] + by_month[m]["disc"] + by_month[m]["maybe"])
        for m in range(1, 13)
    ]
    budget_vals = [float(budget_monthly_usd)] if budget_monthly_usd else []
    max_val = max([float(t) for t in totals] + budget_vals + [1.0])
    h_top, h_bottom = 14.0, 155.0
    chart_h = h_bottom - h_top
    x_start, col_w, bar_w = 54.0, 44.0, 28.0

    bars: list[dict[str, Any]] = []
    for idx in range(12):
        m = idx + 1
        f_val = by_month[m]["fixed"]
        d_val = by_month[m]["disc"]
        mb_val = by_month[m]["maybe"]
        tot = totals[idx]
        x = round(x_start + idx * col_w, 1)

        f_h = round(chart_h * float(f_val) / max_val, 1) if f_val > ZERO else 0.0
        d_h = round(chart_h * float(d_val) / max_val, 1) if d_val > ZERO else 0.0
        mb_h = round(chart_h * float(mb_val) / max_val, 1) if mb_val > ZERO else 0.0

        f_y = round(h_bottom - f_h, 1)
        d_y = round(f_y - d_h, 1)
        mb_y = round(d_y - mb_h, 1)

        bars.append(
            {
                "month_num": m,
                "label": _MONTH_NAMES[idx],
                "x": x,
                "label_x": round(x + bar_w / 2, 1),
                "bar_w": bar_w,
                "fixed_usd": f_val,
                "disc_usd": d_val,
                "maybe_usd": mb_val,
                "total_usd": tot,
                "f_y": f_y,
                "f_h": f_h,
                "d_y": d_y,
                "d_h": d_h,
                "mb_y": mb_y,
                "mb_h": mb_h,
            }
        )

    y_ticks = []
    for frac in (0.0, 0.5, 1.0):
        yv = max_val * frac
        yy = round(h_bottom - chart_h * frac, 1)
        lbl = f"${yv / 1000:.1f}k" if yv >= 1000 else f"${yv:.0f}"
        y_ticks.append({"y": yy, "label": lbl})

    budget_line_y: float | None = None
    if budget_monthly_usd is not None and budget_monthly_usd > ZERO:
        budget_line_y = round(h_bottom - chart_h * min(1.0, float(budget_monthly_usd) / max_val), 1)

    return {
        "bars": bars,
        "y_ticks": y_ticks,
        "budget_line_y": budget_line_y,
        "budget_monthly_usd": budget_monthly_usd,
    }


@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
def expenses_dashboard_view(
    request: Request,
    store: StoreDep,
    year: str = "",
) -> Response:
    years = store.list_bank_transaction_years()
    if not years:
        return templates.TemplateResponse(
            request,
            "expenses_dashboard.html",
            {"has_data": False, "years": [], "selected_year": date.today().year},
        )

    selected_year = resolve_summary_year(years, year)
    year_txs = store.list_bank_transactions(tax_year=selected_year, include_split_parents=False)
    summary = compute_annual_expense_summary(year_txs, tax_year=selected_year)
    _, _, _, cat_configs = load_category_tree(store)
    nested = build_nested_annual_report(
        summary, scope="confirmed", category_configs=cat_configs
    )

    is_current_partial = summary.is_partial_year and selected_year >= date.today().year
    months_divisor = Decimal(max(1, summary.months_covered)) if is_current_partial else TWELVE

    sub_fixed = summary.by_eligibility["Fixed"]
    sub_disc = summary.by_eligibility["Discretionary"]
    sub_conf = summary.by_eligibility["Confirmed"]
    sub_maybe = summary.by_eligibility["Maybe"]
    sub_unrev = summary.by_eligibility["Unreviewed"]

    conf_monthly = quantize_cents(sub_conf.net_annual_usd / months_divisor)
    fixed_share = (
        (sub_fixed.net_annual_usd / sub_conf.net_annual_usd).quantize(Decimal("0.0001"))
        if sub_conf.net_annual_usd > ZERO
        else ZERO
    )
    disc_share = (
        (sub_disc.net_annual_usd / sub_conf.net_annual_usd).quantize(Decimal("0.0001"))
        if sub_conf.net_annual_usd > ZERO
        else ZERO
    )

    # Compare non-housing actuals against configured Retirement Spending Budget
    spending_cfg = store.get_spending()
    profile = store.get_profile()
    has_real_estate = bool(
        profile
        and (
            (profile.primary_residence_ca and profile.primary_residence_ca.enabled)
            or profile.foreign_rental_properties
            or profile.properties
        )
    )
    non_housing_conf_ann = ZERO
    for crow in summary.category_rows:
        if crow.eligible_expense not in (SpendBucket.FIXED, SpendBucket.DISCRETIONARY):
            continue
        if has_real_estate and _is_housing_category(crow.expense_type):
            continue
        non_housing_conf_ann = quantize_cents(non_housing_conf_ann + crow.net_annual_usd)
    non_housing_monthly = quantize_cents(non_housing_conf_ann / months_divisor)
    budget_monthly = (
        spending_cfg.total_monthly_usd
        if (spending_cfg is not None and spending_cfg.is_configured)
        else None
    )
    budget_delta_monthly = (
        quantize_cents(non_housing_monthly - budget_monthly)
        if budget_monthly is not None
        else None
    )

    # Monthly stacked bar chart
    monthly_chart = _build_monthly_svg_chart(year_txs, budget_monthly_usd=budget_monthly)

    # Top category groups (top-level nodes across Confirmed sections)
    cat_group_totals: dict[str, Decimal] = {}
    for sec in nested.sections:
        for node in sec.flattened_nodes:
            if node.depth == 0 and node.net_annual_usd > ZERO:
                cat_group_totals[node.parent_group] = quantize_cents(
                    cat_group_totals.get(node.parent_group, ZERO) + node.net_annual_usd
                )
    sorted_groups = sorted(cat_group_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    top_groups_raw = sorted_groups[:7]
    if len(sorted_groups) > 7:
        other_sum = quantize_cents(sum((v for _, v in sorted_groups[7:]), ZERO))
        if other_sum > ZERO:
            top_groups_raw.append(("Other Categories", other_sum))

    top_groups_total = quantize_cents(sum((v for _, v in top_groups_raw), ZERO))
    cat_slices: list[dict[str, Any]] = []
    cursor = ZERO
    for idx, (gname, gamt) in enumerate(top_groups_raw):
        pct = (
            (gamt / top_groups_total).quantize(Decimal("0.0001"))
            if top_groups_total > ZERO
            else ZERO
        )
        raw_w = quantize_cents(pct * HUNDRED)
        width = (
            max(ZERO, quantize_cents(HUNDRED - cursor))
            if idx == len(top_groups_raw) - 1
            else min(max(ZERO, quantize_cents(HUNDRED - cursor)), max(ZERO, raw_w))
        )
        cat_slices.append(
            {
                "label": gname,
                "amount_usd": gamt,
                "monthly_usd": quantize_cents(gamt / months_divisor),
                "pct": pct,
                "color_class": _CAT_BAR_COLORS[idx % len(_CAT_BAR_COLORS)],
                "bar_x": cursor,
                "bar_width": width,
                "is_other": gname == "Other Categories",
            }
        )
        cursor = quantize_cents(cursor + width)

    # Top Merchants & Largest Individual Charges (Confirmed)
    merchant_totals: dict[str, tuple[Decimal, int]] = {}
    largest_charges: list[BankTransaction] = []
    for tx in year_txs:
        if tx.withdrawals_usd > ZERO and tx.eligible_expense in (
            SpendBucket.FIXED,
            SpendBucket.DISCRETIONARY,
            SpendBucket.MAYBE,
        ):
            m_lbl = (tx.display_merchant or "").strip() or _normalize_merchant_label(tx.description)
            prev_amt, prev_cnt = merchant_totals.get(m_lbl, (ZERO, 0))
            merchant_totals[m_lbl] = (quantize_cents(prev_amt + tx.withdrawals_usd), prev_cnt + 1)
            largest_charges.append(tx)

    top_merchants = [
        {"name": name, "total_usd": amt, "tx_count": cnt}
        for name, (amt, cnt) in sorted(
            merchant_totals.items(), key=lambda kv: (-kv[1][0], kv[0])
        )[:8]
    ]
    largest_charges.sort(key=lambda t: (-t.withdrawals_usd, t.tx_date))
    top_charges = largest_charges[:5]

    # Action inbox: Double-Count, Lagging Statements, Trips
    dc_summaries = store.get_double_count_summaries()
    dc_for_year = dc_summaries.get(selected_year)
    stats = store.get_bank_transaction_stats()
    raw_batches = (
        stats.get("batches", []) if isinstance(stats, dict) else getattr(stats, "batches", [])
    )
    year_batches = [
        b
        for b in raw_batches
        if (b["tax_year"] if isinstance(b, dict) else b.tax_year) == selected_year
    ]
    lagging_accounts: list[dict[str, Any]] = []
    if year_batches and summary.max_date is not None:
        for b in year_batches:
            b_max_str = str(b["max_date"] if isinstance(b, dict) else b.max_date)
            b_acct = str(b["account_name"] if isinstance(b, dict) else b.account_name)
            b_max = date.fromisoformat(b_max_str)
            lag_days = (summary.max_date - b_max).days
            if lag_days >= 35:
                lagging_accounts.append(
                    {"account": b_acct, "max_date": b_max_str, "lag_days": lag_days}
                )

    all_trips = store.list_travel_trips()
    year_trips = [
        t
        for t in all_trips
        if t.start_date.year == selected_year or t.end_date.year == selected_year
    ]
    trip_summaries = (
        summarize_travel_trips(
            year_trips, year_txs, dismissed_by_trip=store.list_dismissed_trip_tx_ids()
        )
        if year_trips
        else []
    )
    total_trip_spend = quantize_cents(
        sum((ts.travel_tagged_net_usd for ts in trip_summaries), ZERO)
    )
    pending_trip_rows = sum(ts.pending_candidate_count for ts in trip_summaries)

    # Compact YoY strip across up to 4 recent years
    yoy_years = sorted(years)[-4:]
    all_txs_for_yoy = store.list_bank_transactions(include_split_parents=False)
    yoy_report = compute_yoy_comparison(
        all_txs_for_yoy, years=yoy_years, annualize_partial=True
    )
    yoy_confirmed_row = next(
        (r for r in yoy_report.summary_rows if r.key == "Confirmed"), None
    )
    yoy_delta_pct = (
        yoy_confirmed_row.yoy_delta_pct
        if (yoy_confirmed_row and selected_year == yoy_years[-1])
        else None
    )

    net_cash_flow = quantize_cents(summary.total_deposits_annual_usd - sub_conf.net_annual_usd)

    from centsibility.domain.expenses.budget_pacing import compute_budget_pacing

    budget_targets = store.list_monthly_budget_targets()
    pacing_report = compute_budget_pacing(year_txs, budget_targets, tax_year=selected_year)
    _, flat_cat_nodes, _, _ = load_category_tree(store)
    pacing_category_options = [n.name for n in flat_cat_nodes]

    return templates.TemplateResponse(
        request,
        "expenses_dashboard.html",
        {
            "has_data": True,
            "years": years,
            "selected_year": selected_year,
            "summary": summary,
            "is_current_partial": is_current_partial,
            "sub_fixed": sub_fixed,
            "sub_disc": sub_disc,
            "sub_conf": sub_conf,
            "sub_maybe": sub_maybe,
            "sub_unrev": sub_unrev,
            "conf_monthly": conf_monthly,
            "fixed_share": fixed_share,
            "disc_share": disc_share,
            "non_housing_monthly": non_housing_monthly,
            "budget_monthly": budget_monthly,
            "budget_delta_monthly": budget_delta_monthly,
            "net_cash_flow": net_cash_flow,
            "monthly_chart": monthly_chart,
            "cat_slices": cat_slices,
            "top_groups_total": top_groups_total,
            "top_merchants": top_merchants,
            "top_charges": top_charges,
            "dc_for_year": dc_for_year,
            "lagging_accounts": lagging_accounts,
            "trip_count": len(year_trips),
            "total_trip_spend": total_trip_spend,
            "pending_trip_rows": pending_trip_rows,
            "yoy_years": yoy_years,
            "yoy_confirmed_row": yoy_confirmed_row,
            "yoy_months": yoy_report.months_by_year,
            "yoy_delta_pct": yoy_delta_pct,
            "pacing_report": pacing_report,
            "pacing_category_options": pacing_category_options,
        },
    )


@router.post("/budget-targets/save")
async def save_monthly_budget_target(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    from fastapi.responses import RedirectResponse

    from centsibility.domain.expenses.budget_pacing import BUCKET_KEY_FIXED, BUCKET_KEY_FLEXIBLE
    from centsibility.money import parse_number
    from centsibility.storage.models import MonthlyBudgetTarget
    from centsibility.web.forms import fbool, fstr, set_flash

    raw_key = fstr(form, "category_key")
    raw_amt = fstr(form, "monthly_target_usd")
    rollover = fbool(form, "rollover_enabled")
    year_param = fstr(form, "year")
    try:
        if not raw_key:
            raise ValueError("Select a bucket or category.")
        amt = quantize_cents(parse_number(raw_amt))
        if amt <= ZERO:
            raise ValueError("Monthly target must be greater than $0.00.")
        if raw_key == BUCKET_KEY_FIXED:
            label = "Fixed (All Fixed Categories)"
        elif raw_key == BUCKET_KEY_FLEXIBLE:
            label = "Flexible (All Flexible Categories)"
        else:
            label = raw_key
        store.upsert_monthly_budget_target(
            MonthlyBudgetTarget(
                category_key=raw_key,
                label=label,
                monthly_target_usd=amt,
                rollover_enabled=rollover,
            )
        )
        set_flash(request, ok=f"Saved monthly budget target for {label} (${amt:,.2f}/mo).")
    except ValueError as exc:
        set_flash(request, err=str(exc))
    qs = f"?year={year_param}" if year_param else ""
    return RedirectResponse(f"/expenses{qs}#flex-pacing", status_code=303)


@router.post("/budget-targets/delete")
async def delete_monthly_budget_target(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    from fastapi.responses import RedirectResponse

    from centsibility.web.forms import fstr, set_flash

    raw_key = fstr(form, "category_key")
    year_param = fstr(form, "year")
    if raw_key:
        store.delete_monthly_budget_target(raw_key)
        set_flash(request, ok="Removed monthly budget target.")
    qs = f"?year={year_param}" if year_param else ""
    return RedirectResponse(f"/expenses{qs}#flex-pacing", status_code=303)
