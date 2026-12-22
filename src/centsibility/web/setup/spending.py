"""Setup Module 4 routes: Monthly Expense Estimator and Itemized Spending Categories."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.config import InflationCurve, SpendingBehavior
from centsibility.domain.expenses.reporting import compute_annual_expense_summary
from centsibility.domain.real_estate import compute_monthly_housing_summary
from centsibility.money import TWELVE, ZERO, quantize_cents
from centsibility.storage.models import (
    SpendBucket,
    SpendingEndOnDateItem,
    SpendingItem,
    SpendingMode,
    SpendingPeriod,
    SpendingState,
)
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_date,
    parse_dec,
    parse_int,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()

_HOUSING_KEYWORDS: tuple[str, ...] = (
    "housing",
    "mortgage",
    "property tax",
    "home insurance",
    "home maintenance",
    "hoa",
    "heloc",
    "rent",
)


def _is_housing_category(name: str) -> bool:
    low = name.strip().lower()
    if not low:
        return False
    return any(kw in low for kw in _HOUSING_KEYWORDS)


def _compute_tracker_seed(
    store: StoreDep,
    *,
    requested_year: str = "",
    exclude_housing: bool = True,
    include_maybe: bool = False,
) -> dict[str, object] | None:
    """Compute monthly Fixed & Discretionary baseline from Spending Analyzer actuals."""
    years = store.list_bank_transaction_years()
    if not years:
        return None

    prev_year = date.today().year - 1
    selected_year: int | None = None
    if requested_year.strip().isdigit() and int(requested_year.strip()) in years:
        selected_year = int(requested_year.strip())
    elif prev_year in years:
        selected_year = prev_year
    else:
        selected_year = years[0]

    txs = store.list_bank_transactions(tax_year=selected_year, include_split_parents=False)
    summary = compute_annual_expense_summary(txs, tax_year=selected_year)
    is_current_partial = summary.is_partial_year and selected_year >= date.today().year
    divisor = Decimal(max(1, summary.months_covered)) if is_current_partial else TWELVE

    essential_ann = ZERO
    discretionary_ann = ZERO
    maybe_ann = ZERO
    excluded_housing_ann = ZERO

    for row in summary.category_rows:
        elig = row.eligible_expense
        if elig not in (
            SpendBucket.FIXED,
            SpendBucket.DISCRETIONARY,
            SpendBucket.MAYBE,
        ):
            continue
        if exclude_housing and _is_housing_category(row.expense_type):
            excluded_housing_ann = quantize_cents(excluded_housing_ann + row.net_annual_usd)
            continue
        if elig is SpendBucket.FIXED:
            essential_ann = quantize_cents(essential_ann + row.net_annual_usd)
        elif elig is SpendBucket.DISCRETIONARY:
            discretionary_ann = quantize_cents(discretionary_ann + row.net_annual_usd)
        elif elig is SpendBucket.MAYBE:
            maybe_ann = quantize_cents(maybe_ann + row.net_annual_usd)

    disc_effective_ann = quantize_cents(discretionary_ann + (maybe_ann if include_maybe else ZERO))
    return {
        "years": years,
        "selected_year": selected_year,
        "is_partial_year": summary.is_partial_year,
        "months_covered": summary.months_covered,
        "unreviewed_count": summary.unreviewed_withdrawal_count,
        "exclude_housing": exclude_housing,
        "include_maybe": include_maybe,
        "monthly_essential_usd": quantize_cents(max(ZERO, essential_ann) / divisor),
        "monthly_discretionary_usd": quantize_cents(max(ZERO, disc_effective_ann) / divisor),
        "monthly_maybe_usd": quantize_cents(max(ZERO, maybe_ann) / divisor),
        "excluded_housing_monthly_usd": quantize_cents(max(ZERO, excluded_housing_ann) / divisor),
    }


@router.get("/spending", response_class=HTMLResponse)
def setup_spending_view(request: Request, store: StoreDep, seed_year: str = "") -> Response:
    spending = store.get_spending() or SpendingState()
    profile = store.get_profile()
    spending_profile = spending.to_spending_profile()
    housing = compute_monthly_housing_summary(
        profile.primary_residence_ca if profile else None,
        profile.foreign_rental_properties if profile else (),
    )
    non_housing_annual = quantize_cents(
        spending_profile.essential_ongoing_usd
        + spending_profile.discretionary_ongoing_usd
        + spending_profile.ends_at_retirement_usd
        + sum((amt for _, amt, _ in spending_profile.dated_expenses), ZERO)
    )
    total_monthly_spend = quantize_cents(
        spending.total_monthly_usd + housing.net_housing_monthly_usd
    )
    total_annual_spend = quantize_cents(non_housing_annual + housing.net_housing_annual_usd)
    has_any_real_estate = housing.has_any_housing or bool(profile and profile.properties)
    tracker_seed = _compute_tracker_seed(
        store,
        requested_year=seed_year,
        exclude_housing=has_any_real_estate,
    )

    return templates.TemplateResponse(
        request,
        "setup_spending.html",
        {
            "active_tab": "spending",
            "progress": store.get_setup_progress(),
            "spending": spending,
            "spending_profile": spending_profile,
            "housing": housing,
            "has_home": housing.primary.enabled,
            "tracker_seed": tracker_seed,
            "non_housing_annual_usd": non_housing_annual,
            "total_monthly_spend_usd": total_monthly_spend,
            "total_annual_spend_usd": total_annual_spend,
            "behaviors": [
                SpendingBehavior.ESSENTIAL_ONGOING,
                SpendingBehavior.DISCRETIONARY_ONGOING,
                SpendingBehavior.ENDS_AT_RETIREMENT,
                SpendingBehavior.ENDS_ON_DATE,
            ],
            "periods": list(SpendingPeriod),
            "curves": [InflationCurve.CPI, InflationCurve.HEALTHCARE_CPI],
        },
    )


@router.post("/spending/seed-from-tracker")
async def seed_spending_from_tracker(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    try:
        yr_raw = fstr(form, "seed_year")
        yr = parse_int(yr_raw, "Year")
        exclude_housing = fbool(form, "exclude_housing")
        include_maybe = fbool(form, "include_maybe")
        seed = _compute_tracker_seed(
            store,
            requested_year=str(yr),
            exclude_housing=exclude_housing,
            include_maybe=include_maybe,
        )
        if seed is None:
            raise ValueError("No Spending Analyzer transactions found to seed from.")
        existing = store.get_spending() or SpendingState()
        ess = seed["monthly_essential_usd"]
        disc = seed["monthly_discretionary_usd"]
        assert isinstance(ess, Decimal) and isinstance(disc, Decimal)
        updated = existing.model_copy(
            update={
                "mode": SpendingMode.ESTIMATOR,
                "monthly_essential_usd": ess,
                "monthly_discretionary_usd": disc,
            }
        )
        store.save_spending(updated)
        set_flash(
            request,
            ok=(
                f"Seeded Monthly Estimator from {seed['selected_year']} Spending Analyzer actuals: "
                f"Essential ${ess:,.2f}/mo, Discretionary ${disc:,.2f}/mo."
            ),
        )
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Could not seed spending: {format_validation_error(exc)}")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/estimator")
async def save_spending_estimator(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_spending() or SpendingState()
    try:
        updated = existing.model_copy(
            update={
                "mode": SpendingMode.ESTIMATOR,
                "monthly_essential_usd": parse_dec(
                    fstr(form, "monthly_essential_usd", "0"),
                    "Monthly Essential Ongoing",
                    default=ZERO,
                ),
                "monthly_healthcare_usd": parse_dec(
                    fstr(form, "monthly_healthcare_usd", "0"),
                    "Monthly Healthcare",
                    default=ZERO,
                ),
                "monthly_discretionary_usd": parse_dec(
                    fstr(form, "monthly_discretionary_usd", "0"),
                    "Monthly Discretionary",
                    default=ZERO,
                ),
                "monthly_ends_at_retirement_usd": parse_dec(
                    fstr(form, "monthly_ends_at_retirement_usd", "0"),
                    "Monthly Ends at Retirement",
                    default=ZERO,
                ),
            }
        )
        store.save_spending(updated)
        set_flash(request, ok="Saved Monthly Expense Estimate (active for simulations).")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Spending estimate error: {format_validation_error(exc)}")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/dated/add")
async def add_spending_dated_item(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_spending() or SpendingState()
    try:
        name = fstr(form, "dated_name")
        end_d = parse_date(fstr(form, "dated_end_date"), "End Date")
        assert end_d is not None
        item = SpendingEndOnDateItem(
            id=f"dt_{uuid.uuid4().hex[:8]}",
            name=name,
            monthly_usd=parse_dec(fstr(form, "dated_monthly_usd"), "Monthly Amount"),
            end_date=end_d,
        )
        store.save_spending(
            existing.model_copy(update={"ends_on_date_items": [*existing.ends_on_date_items, item]})
        )
        set_flash(request, ok=f"Added temporary expense '{item.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Temporary expense error: {format_validation_error(exc)}")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/dated/{item_id}/delete")
async def delete_spending_dated_item(
    request: Request, item_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_spending()
    if existing is not None:
        kept = [i for i in existing.ends_on_date_items if i.id != item_id]
        store.save_spending(existing.model_copy(update={"ends_on_date_items": kept}))
        set_flash(request, ok="Removed temporary expense.")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/items/add")
async def add_spending_item(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_spending() or SpendingState()
    try:
        behavior = SpendingBehavior(fstr(form, "behavior", "essential_ongoing"))
        end_d = parse_date(
            fstr(form, "end_date"),
            "End Date",
            allow_blank=(behavior is not SpendingBehavior.ENDS_ON_DATE),
        )
        item = SpendingItem(
            id=f"sp_{uuid.uuid4().hex[:8]}",
            name=fstr(form, "item_name"),
            behavior=behavior,
            amount_usd=parse_dec(fstr(form, "amount_usd"), "Amount (USD)"),
            period=SpendingPeriod(fstr(form, "period", "monthly")),
            inflation_curve=InflationCurve(fstr(form, "inflation_curve", "cpi")),
            end_date=end_d,
        )
        store.save_spending(
            existing.model_copy(
                update={"mode": SpendingMode.ITEMIZED, "items": [*existing.items, item]}
            )
        )
        set_flash(request, ok=f"Added itemized category '{item.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Spending item error: {format_validation_error(exc)}")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/items/{item_id}/delete")
async def delete_spending_item(
    request: Request, item_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_spending()
    if existing is not None:
        kept = [i for i in existing.items if i.id != item_id]
        store.save_spending(existing.model_copy(update={"items": kept}))
        set_flash(request, ok="Removed itemized spending entry.")
    return RedirectResponse("/setup/spending", status_code=303)


@router.post("/spending/mode")
async def switch_spending_mode(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_spending() or SpendingState()
    try:
        mode = SpendingMode(fstr(form, "mode", "estimator"))
        store.save_spending(existing.model_copy(update={"mode": mode}))
        set_flash(request, ok=f"Active spending mode set to '{mode.value}'.")
    except ValueError as exc:
        set_flash(request, err=str(exc))
    return RedirectResponse("/setup/spending", status_code=303)
