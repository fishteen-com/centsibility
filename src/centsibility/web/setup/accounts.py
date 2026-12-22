"""Setup Module 2 routes: Accounts, Balances, and Roth Conversion Cohorts."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.config import LotSelectionStrategy, RothConversionCohortConfig, TaxBucket
from centsibility.money import ZERO, quantize_cents
from centsibility.storage.models import UiAccount
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_dec,
    parse_int,
    parse_pct,
    set_flash,
    slugify,
)
from centsibility.web.templating import templates

router = APIRouter()


def effective_account_balances(
    accounts: Sequence[UiAccount],
    lots_value_by_account: dict[str, Decimal],
    positions_value_by_account: dict[str, Decimal],
) -> dict[str, Decimal]:
    """Resolve effective balance per account (tax lots > positions > manual balance)."""
    return {
        a.id: quantize_cents(
            lots_value_by_account.get(
                a.id, positions_value_by_account.get(a.id, a.balance_usd)
            )
        )
        for a in accounts
    }


_STALE_SYNC_DAYS = 90
_LAGGING_SYNC_DAYS = 30


def _fmt_age_days(days: int) -> str:
    if days <= 0:
        return "Today"
    if days == 1:
        return "1d ago"
    if days < 45:
        return f"{days}d ago"
    months = max(1, round(days / 30))
    return f"{months} mo ago"


def _parse_iso_utc(raw_ts: str | None) -> datetime | None:
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _build_account_sync_info(
    accounts: Sequence[UiAccount],
    sync_map: dict[str, tuple[str, str]],
    *,
    now: datetime | None = None,
) -> tuple[dict[str, dict[str, object]], list[UiAccount], list[UiAccount]]:
    """Compute per-account last-synced date, staleness (>=90d), and peer lag (>=30d)."""
    ref_now = now or datetime.now(UTC)
    parsed: dict[str, tuple[datetime | None, str]] = {}
    for acct in accounts:
        raw_ts, src = sync_map.get(acct.id, ("", "manual"))
        parsed[acct.id] = (_parse_iso_utc(raw_ts), src)

    valid_dts = [dt for dt, _ in parsed.values() if dt is not None]
    freshest_dt = max(valid_dts) if valid_dts else None

    info: dict[str, dict[str, object]] = {}
    stale_accounts: list[UiAccount] = []
    lagging_accounts: list[UiAccount] = []

    for acct in accounts:
        dt, src = parsed[acct.id]
        if dt is None:
            info[acct.id] = {
                "date_str": "—",
                "age_days": None,
                "age_label": "Unknown",
                "source": src,
                "is_stale": False,
                "is_lagging": False,
                "lag_days": 0,
                "lag_label": "",
            }
            continue
        age_days = max(0, (ref_now - dt).days)
        lag_days = max(0, (freshest_dt - dt).days) if freshest_dt is not None else 0
        is_stale = age_days >= _STALE_SYNC_DAYS
        is_lagging = (len(accounts) > 1) and (lag_days >= _LAGGING_SYNC_DAYS)
        if is_stale:
            stale_accounts.append(acct)
        if is_lagging:
            lagging_accounts.append(acct)
        lag_months = max(1, round(lag_days / 30))
        lag_label = f"{lag_months} mo behind" if lag_days >= 45 else f"{lag_days}d behind"
        info[acct.id] = {
            "date_str": dt.date().isoformat(),
            "age_days": age_days,
            "age_label": _fmt_age_days(age_days),
            "source": src,
            "is_stale": is_stale,
            "is_lagging": is_lagging,
            "lag_days": lag_days,
            "lag_label": lag_label,
        }

    return info, stale_accounts, lagging_accounts


@router.get("/accounts", response_class=HTMLResponse)
def setup_accounts_view(
    request: Request, store: StoreDep, edit: str | None = None
) -> Response:
    profile = store.get_profile()
    all_accounts = store.list_accounts(include_closed=True)
    accounts = [a for a in all_accounts if not a.is_closed]
    closed_accounts = [a for a in all_accounts if a.is_closed]
    lots = store.list_lots()
    progress = store.get_setup_progress()

    lots_value_by_account: dict[str, Decimal] = {}
    for lot in lots:
        lots_value_by_account[lot.account_id] = quantize_cents(
            lots_value_by_account.get(lot.account_id, ZERO) + lot.current_value_usd
        )
    lots_div_yield_by_account = store.lots_dividend_yield_by_account()
    positions_value_by_account = store.positions_value_by_account()

    effective_balances = effective_account_balances(
        all_accounts, lots_value_by_account, positions_value_by_account
    )
    effective_div_yields = {
        a.id: lots_div_yield_by_account.get(a.id, a.dividend_yield) for a in accounts
    }
    total_portfolio = quantize_cents(sum((effective_balances[a.id] for a in accounts), ZERO))
    editing = store.get_account(edit) if edit else None

    sync_map = store.account_last_synced_map()
    sync_info, stale_accounts, lagging_accounts = _build_account_sync_info(accounts, sync_map)

    member_ids = [m.id for m in profile.household.members] if profile else ["primary"]

    return templates.TemplateResponse(
        request,
        "setup_accounts.html",
        {
            "active_tab": "accounts",
            "progress": progress,
            "accounts": accounts,
            "closed_accounts": closed_accounts,
            "effective_balances": effective_balances,
            "effective_div_yields": effective_div_yields,
            "lots_value_by_account": lots_value_by_account,
            "lots_div_yield_by_account": lots_div_yield_by_account,
            "positions_value_by_account": positions_value_by_account,
            "total_portfolio": total_portfolio,
            "sync_info": sync_info,
            "stale_accounts": stale_accounts,
            "lagging_accounts": lagging_accounts,
            "stale_days_threshold": _STALE_SYNC_DAYS,
            "editing": editing,
            "member_ids": member_ids,
            "tax_buckets": list(TaxBucket),
            "lot_strategies": list(LotSelectionStrategy),
        },
    )


@router.post("/accounts/save")
async def save_account(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        name = fstr(form, "name")
        if not name:
            raise ValueError("Account Name is required")
        account_id = fstr(form, "account_id") or slugify(name, prefix="acct")
        existing = store.get_account(account_id)
        cohorts = list(existing.conversion_cohorts) if existing else []

        weights: dict[str, Decimal] = {}
        for asset_key, field_name in (
            ("us_equity", "w_us_equity_pct"),
            ("intl_equity", "w_intl_equity_pct"),
            ("bonds", "w_bonds_pct"),
            ("cash_treasury", "w_cash_pct"),
        ):
            raw_w = fstr(form, field_name)
            if raw_w:
                w_val = parse_pct(raw_w, f"{asset_key} weight %")
                if w_val > ZERO:
                    weights[asset_key] = w_val
        if not weights:
            raise ValueError("Asset allocation weights must sum to 100%")

        acct = UiAccount(
            id=account_id,
            name=name,
            owner_id=fstr(form, "owner_id", "primary"),
            tax_bucket=TaxBucket(fstr(form, "tax_bucket")),
            balance_usd=parse_dec(fstr(form, "balance_usd", "0"), "Current Balance (USD)"),
            lot_selection_strategy=LotSelectionStrategy(
                fstr(form, "lot_selection_strategy", "high_basis_first")
            ),
            ca_treasury_exempt_pct=parse_pct(
                fstr(form, "ca_treasury_exempt_pct", "0"), "CA Treasury Exempt %", default=ZERO
            ),
            dividend_yield=parse_pct(
                fstr(form, "dividend_yield_pct", "0"), "Dividend Yield %", default=ZERO
            ),
            qualified_dividend_ratio=parse_pct(
                fstr(form, "qualified_dividend_ratio_pct", "0"),
                "Qualified Dividend Ratio %",
                default=ZERO,
            ),
            rule_of_55_eligible=fbool(form, "rule_of_55_eligible"),
            original_contributions_usd=parse_dec(
                fstr(form, "original_contributions_usd", "0"),
                "Roth Original Contributions",
                default=ZERO,
            ),
            conversion_cohorts=cohorts,
            ca_hsa_cost_basis_usd=parse_dec(
                fstr(form, "ca_hsa_cost_basis_usd", "0"), "CA HSA Cost Basis", default=ZERO
            ),
            annual_turnover_gain_rate=parse_pct(
                fstr(form, "annual_turnover_gain_pct", "0"),
                "HSA Annual Turnover Gain %",
                default=ZERO,
            ),
            unreimbursed_medical_receipts_usd=parse_dec(
                fstr(form, "unreimbursed_medical_receipts_usd", "0"),
                "Unreimbursed Medical Receipts",
                default=ZERO,
            ),
            asset_class_weights=weights,
            is_closed=existing.is_closed if existing else False,
        )
        store.upsert_account(acct, sort_order=len(store.list_accounts(include_closed=True)))
        set_flash(request, ok=f"Saved account '{acct.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Account error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/touch")
async def touch_account(
    request: Request, account_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    acct = store.get_account(account_id)
    if acct is not None and store.touch_account_synced(account_id):
        set_flash(request, ok=f"Confirmed '{acct.name}' is up to date.")
    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/close")
async def close_account(
    request: Request, account_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    acct = store.get_account(account_id)
    if acct is not None and store.set_account_closed(account_id, closed=True):
        set_flash(
            request,
            ok=f"Marked '{acct.name}' as closed (excluded from active portfolio and sync alerts).",
        )
    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/reopen")
async def reopen_account(
    request: Request, account_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    acct = store.get_account(account_id)
    if acct is not None and store.set_account_closed(account_id, closed=False):
        set_flash(request, ok=f"Reopened account '{acct.name}'.")
    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/delete")
async def delete_account(
    request: Request, account_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    if store.delete_account(account_id):
        set_flash(request, ok="Deleted account and any linked lots.")
    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/cohorts/add")
async def add_roth_cohort(
    request: Request, account_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    acct = store.get_account(account_id)
    if acct is None:
        set_flash(request, err="Account not found.")
        return RedirectResponse("/setup/accounts", status_code=303)
    try:
        cohort = RothConversionCohortConfig(
            tax_year=parse_int(fstr(form, "tax_year"), "Conversion Tax Year"),
            taxable_converted_usd=parse_dec(
                fstr(form, "taxable_converted_usd", "0"), "Taxable Converted USD"
            ),
            nontaxable_converted_usd=parse_dec(
                fstr(form, "nontaxable_converted_usd", "0"),
                "Nontaxable Converted USD",
                default=ZERO,
            ),
        )
        updated = acct.model_copy(
            update={"conversion_cohorts": [*acct.conversion_cohorts, cohort]}
        )
        store.upsert_account(updated)
        set_flash(request, ok=f"Added {cohort.tax_year} Roth conversion cohort to '{acct.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Roth cohort error: {format_validation_error(exc)}")
    return RedirectResponse("/setup/accounts", status_code=303)


@router.post("/accounts/{account_id}/cohorts/{idx}/delete")
async def delete_roth_cohort(
    request: Request, account_id: str, idx: int, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    acct = store.get_account(account_id)
    if acct is not None and 0 <= idx < len(acct.conversion_cohorts):
        cohorts = [c for i, c in enumerate(acct.conversion_cohorts) if i != idx]
        store.upsert_account(acct.model_copy(update={"conversion_cohorts": cohorts}))
        set_flash(request, ok="Removed Roth conversion cohort.")
    return RedirectResponse("/setup/accounts", status_code=303)
