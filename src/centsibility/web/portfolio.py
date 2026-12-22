"""Unified Portfolio & Holdings view (`/portfolio`) aggregating taxable lots & retirement positions.

Answers:
- How much of stock/fund X do I hold across all accounts (taxable + IRA/401k + Roth + HSA)?
- Filter by tax type (Taxable, Tax-Deferred, Tax-Free, Cash/Treasury), account, and ticker search.
- Expand any ticker row for per-account/lot detail, concentration warnings, and asset location.
- 1-click Refresh All Live Prices & Dividends across both taxable lots and retirement holdings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from centsibility.config import TaxBucket
from centsibility.ingestion.valuation import term_for
from centsibility.money import HUNDRED, ZERO, quantize_cents
from centsibility.services.price_sync import refresh_holdings_prices
from centsibility.storage.models import UiAccount
from centsibility.web.dashboard_summary import (
    _DIVERSIFIED_INDEX_SYMBOLS,
    CONCENTRATION_ALERT_THRESHOLD,
)
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import set_flash
from centsibility.web.setup.accounts import effective_account_balances
from centsibility.web.templating import templates

portfolio_router = APIRouter()

_TAX_GROUP_META: dict[str, tuple[str, str]] = {
    "taxable": ("Taxable", "badge-info"),
    "tax_deferred": ("Tax-Deferred", "badge-muted"),
    "tax_free": ("Tax-Free (Roth/HSA)", "badge-ok"),
    "cash": ("Cash / Treasury", "badge"),
}


def _tax_group_for_bucket(bucket: TaxBucket) -> str:
    if bucket is TaxBucket.TAXABLE_BROKERAGE:
        return "taxable"
    if bucket in (
        TaxBucket.TRADITIONAL_401K,
        TaxBucket.TRADITIONAL_403B,
        TaxBucket.TRADITIONAL_IRA,
    ):
        return "tax_deferred"
    if bucket in (TaxBucket.ROTH_IRA, TaxBucket.ROTH_401K, TaxBucket.HSA):
        return "tax_free"
    return "cash"


@dataclass(frozen=True)
class HoldingEntry:
    source_kind: str  # "lot" | "position"
    entry_id: str
    account_id: str
    account_name: str
    tax_bucket: TaxBucket
    tax_group: str
    symbol: str
    shares: Decimal
    unit_price_usd: Decimal | None
    market_value_usd: Decimal
    cost_basis_usd: Decimal | None
    gain_usd: Decimal | None
    term: str | None
    acquired_date: date | None
    dividend_yield: Decimal | None
    edit_href: str


def _collect_holding_entries(
    store: StoreDep,
    accounts: list[UiAccount],
) -> tuple[list[HoldingEntry], set[str]]:
    acct_by_id = {a.id: a for a in accounts}
    today = date.today()
    entries: list[HoldingEntry] = []
    itemized_acct_ids: set[str] = set()

    for lot in store.list_lots():
        acct = acct_by_id.get(lot.account_id)
        if acct is None:
            continue
        itemized_acct_ids.add(acct.id)
        gain = quantize_cents(lot.current_value_usd - lot.cost_basis_usd)
        unit_p = lot.current_price_usd
        if unit_p is None and lot.quantity > ZERO:
            unit_p = quantize_cents(lot.current_value_usd / lot.quantity)
        entries.append(
            HoldingEntry(
                source_kind="lot",
                entry_id=lot.id,
                account_id=acct.id,
                account_name=acct.name,
                tax_bucket=acct.tax_bucket,
                tax_group=_tax_group_for_bucket(acct.tax_bucket),
                symbol=lot.symbol.strip().upper(),
                shares=lot.quantity,
                unit_price_usd=unit_p,
                market_value_usd=lot.current_value_usd,
                cost_basis_usd=lot.cost_basis_usd,
                gain_usd=gain,
                term=term_for(lot.acquired_date, today),
                acquired_date=lot.acquired_date,
                dividend_yield=lot.dividend_yield,
                edit_href=f"/setup/lots?edit={lot.id}",
            )
        )

    for pos in store.list_positions():
        acct = acct_by_id.get(pos.account_id)
        if acct is None:
            continue
        itemized_acct_ids.add(acct.id)
        unit_p = pos.current_price_usd
        if unit_p is None and pos.quantity > ZERO:
            unit_p = quantize_cents(pos.current_value_usd / pos.quantity)
        entries.append(
            HoldingEntry(
                source_kind="position",
                entry_id=pos.id,
                account_id=acct.id,
                account_name=acct.name,
                tax_bucket=acct.tax_bucket,
                tax_group=_tax_group_for_bucket(acct.tax_bucket),
                symbol=pos.symbol.strip().upper(),
                shares=pos.quantity,
                unit_price_usd=unit_p,
                market_value_usd=pos.current_value_usd,
                cost_basis_usd=None,
                gain_usd=None,
                term=None,
                acquired_date=None,
                dividend_yield=None,
                edit_href=f"/setup/positions?edit={pos.id}",
            )
        )

    return entries, itemized_acct_ids


@portfolio_router.get("/portfolio", response_class=HTMLResponse)
def portfolio_view(
    request: Request,
    store: StoreDep,
    tax_type: str = "",
    account_id: str = "",
    q: str = "",
    view: str = "ticker",
) -> Response:
    accounts = store.list_accounts()
    lots = store.list_lots()
    lots_val_by_acct: dict[str, Decimal] = {}
    for lot in lots:
        lots_val_by_acct[lot.account_id] = quantize_cents(
            lots_val_by_acct.get(lot.account_id, ZERO) + lot.current_value_usd
        )
    positions_val_by_acct = store.positions_value_by_account()
    eff_balances = effective_account_balances(accounts, lots_val_by_acct, positions_val_by_acct)

    # Full-portfolio KPIs by tax group
    group_totals: dict[str, Decimal] = {
        "taxable": ZERO,
        "tax_deferred": ZERO,
        "tax_free": ZERO,
        "cash": ZERO,
    }
    asset_location: dict[str, dict[str, Decimal]] = {
        "us_equity": {"taxable": ZERO, "tax_deferred": ZERO, "tax_free": ZERO, "cash": ZERO},
        "intl_equity": {"taxable": ZERO, "tax_deferred": ZERO, "tax_free": ZERO, "cash": ZERO},
        "bonds": {"taxable": ZERO, "tax_deferred": ZERO, "tax_free": ZERO, "cash": ZERO},
        "cash_treasury": {"taxable": ZERO, "tax_deferred": ZERO, "tax_free": ZERO, "cash": ZERO},
    }
    for acct in accounts:
        bal = eff_balances.get(acct.id, acct.balance_usd)
        grp = _tax_group_for_bucket(acct.tax_bucket)
        group_totals[grp] = quantize_cents(group_totals[grp] + bal)
        for cls_key, wt in acct.asset_class_weights.items():
            if cls_key in asset_location:
                asset_location[cls_key][grp] = quantize_cents(
                    asset_location[cls_key][grp] + bal * wt
                )

    total_investable = quantize_cents(sum(group_totals.values(), ZERO))
    total_taxable_gain = quantize_cents(
        sum((lot.current_value_usd - lot.cost_basis_usd for lot in lots), ZERO)
    )

    all_entries, itemized_acct_ids = _collect_holding_entries(store, accounts)

    # Apply filters
    tax_filter = tax_type.strip().lower()
    acct_filter = account_id.strip()
    search_q = q.strip().upper()
    view_mode = "detail" if view.strip().lower() == "detail" else "ticker"

    filtered_entries = [
        e
        for e in all_entries
        if (not tax_filter or e.tax_group == tax_filter)
        and (not acct_filter or e.account_id == acct_filter)
        and (not search_q or search_q in e.symbol or search_q in e.account_name.upper())
    ]
    filtered_total = quantize_cents(sum((e.market_value_usd for e in filtered_entries), ZERO))

    # Aggregate by ticker across accounts
    by_symbol: dict[str, list[HoldingEntry]] = {}
    for e in filtered_entries:
        by_symbol.setdefault(e.symbol, []).append(e)

    ticker_rows: list[dict[str, Any]] = []
    for sym, items in by_symbol.items():
        val = quantize_cents(sum((i.market_value_usd for i in items), ZERO))
        shares = sum((i.shares for i in items), ZERO)
        price = next((i.unit_price_usd for i in items if i.unit_price_usd is not None), None)
        if price is None and shares > ZERO:
            price = quantize_cents(val / shares)

        acct_names = sorted({i.account_name for i in items})
        grp_sums: dict[str, Decimal] = {}
        taxable_gain = ZERO
        has_taxable = False
        est_div = ZERO
        for i in items:
            grp_sums[i.tax_group] = quantize_cents(
                grp_sums.get(i.tax_group, ZERO) + i.market_value_usd
            )
            if i.gain_usd is not None:
                has_taxable = True
                taxable_gain = quantize_cents(taxable_gain + i.gain_usd)
            if i.dividend_yield is not None:
                est_div = quantize_cents(est_div + i.market_value_usd * i.dividend_yield)

        tax_splits = [
            (_TAX_GROUP_META[g][0], _TAX_GROUP_META[g][1], amt)
            for g, amt in grp_sums.items()
            if amt > ZERO
        ]
        pct_of_total = (
            (val / total_investable).quantize(Decimal("0.0001"))
            if total_investable > ZERO
            else ZERO
        )
        is_concentrated = (
            sym not in _DIVERSIFIED_INDEX_SYMBOLS
            and " " not in sym
            and pct_of_total >= CONCENTRATION_ALERT_THRESHOLD
        )
        ticker_rows.append(
            {
                "symbol": sym,
                "row_id": f"ticker-{sym.replace(' ', '-').replace('/', '-')}",
                "total_shares": shares,
                "unit_price_usd": price,
                "total_value_usd": val,
                "pct_of_total": pct_of_total,
                "is_concentrated": is_concentrated,
                "accounts": acct_names,
                "tax_splits": tax_splits,
                "has_taxable": has_taxable,
                "taxable_gain_usd": taxable_gain if has_taxable else None,
                "est_annual_div_usd": est_div if est_div > ZERO else None,
                "entries": sorted(items, key=lambda x: (-x.market_value_usd, x.account_name)),
            }
        )

    ticker_rows.sort(key=lambda r: (-r["total_value_usd"], r["symbol"]))
    top5_pct = quantize_cents(sum((r["pct_of_total"] for r in ticker_rows[:5]), ZERO) * HUNDRED)

    unitemized_accounts: list[dict[str, Any]] = [
        {
            "account": a,
            "tax_group_label": _TAX_GROUP_META[_tax_group_for_bucket(a.tax_bucket)][0],
            "balance_usd": eff_balances.get(a.id, a.balance_usd),
            "manage_href": (
                "/setup/lots" if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE else "/setup/positions"
            ),
        }
        for a in accounts
        if a.id not in itemized_acct_ids
        and (not tax_filter or _tax_group_for_bucket(a.tax_bucket) == tax_filter)
        and (not acct_filter or a.id == acct_filter)
    ]
    unitemized_total = quantize_cents(
        sum((Decimal(str(u["balance_usd"])) for u in unitemized_accounts), ZERO)
    )

    return templates.TemplateResponse(
        request,
        "portfolio.html",
        {
            "accounts": accounts,
            "total_investable_usd": total_investable,
            "group_totals": group_totals,
            "total_taxable_gain_usd": total_taxable_gain,
            "has_lots": bool(lots),
            "filtered_total_usd": filtered_total,
            "ticker_rows": ticker_rows,
            "detail_entries": sorted(
                filtered_entries, key=lambda x: (-x.market_value_usd, x.symbol, x.account_name)
            ),
            "unitemized_accounts": unitemized_accounts,
            "unitemized_total_usd": unitemized_total,
            "asset_location": asset_location,
            "top5_pct": top5_pct,
            "tax_filter": tax_filter,
            "account_filter": acct_filter,
            "search_q": q.strip(),
            "view_mode": view_mode,
            "has_any_holdings": bool(all_entries),
        },
    )


@portfolio_router.post("/portfolio/refresh-prices")
async def refresh_all_portfolio_prices(
    request: Request,
    form: CsrfFormDep,
    store: StoreDep,
) -> Response:
    _ = form
    provider = getattr(request.app.state, "price_provider", None)
    try:
        res = await refresh_holdings_prices(
            store, provider=provider, include_lots=True, include_positions=True
        )
    except Exception as exc:
        set_flash(request, err=f"Price refresh failed: {exc}")
        return RedirectResponse("/portfolio", status_code=303)

    if not res.had_holdings:
        set_flash(request, err="Add taxable lots or retirement holdings first to refresh prices.")
    elif res.total_updated > 0:
        set_flash(
            request,
            ok=(
                f"Refreshed live prices & dividends: updated {res.lots_updated} taxable lot(s) "
                f"and {res.positions_updated} retirement holding(s)."
            ),
        )
    else:
        set_flash(request, err="No live quotes returned for your tickers.")
    return RedirectResponse("/portfolio", status_code=303)
